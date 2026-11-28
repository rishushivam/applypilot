import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from applypilot.discovery.base import AdapterError, BoardNotFound, Http, JobRef, UnsupportedUrl
from applypilot.discovery.pinpoint import PinpointAdapter

FX = Path(__file__).resolve().parents[1] / "fixtures" / "ats"
URL = "https://acme.pinpointhq.com/postings.json"


def fx() -> Any:
    return json.loads((FX / "pinpoint_list.json").read_text())


def http(retries: int = 1) -> Http:
    return Http(retries=retries, sleep=lambda _s: None, resolver=lambda _h: ["93.184.216.34"])


@respx.mock
def test_maps_fields_and_plain_text() -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, json=fx()))
    jobs = PinpointAdapter(http()).list_jobs("acme", company="Acme")
    src = fx()["data"][0]
    j = jobs[0]
    uuid = src["url"].rsplit("/", 1)[1]
    assert len(jobs) == 3
    assert j.id == f"pinpoint:acme:{uuid}" and j.company == "Acme"
    assert j.title == src["title"] and j.url == src["url"] == j.apply_url
    assert j.location == src["location"]["name"]
    assert j.posted_at is None
    assert "<" not in j.description and "&lt;" not in j.description
    assert src["key_responsibilities_header"] in j.description
    assert j.departments == [src["job"]["department"]["name"]]
    assert PinpointAdapter(http()).parse_url(j.url).job_id == j.job_id


@respx.mock
def test_remote_flag_and_salary() -> None:
    data = fx()
    data["data"][0]["workplace_type"] = "remote"
    data["data"][1]["workplace_type"] = "something"
    respx.get(URL).mock(return_value=httpx.Response(200, json=data))
    jobs = PinpointAdapter(http()).list_jobs("acme")
    assert jobs[0].remote is True and jobs[1].remote is None and jobs[2].remote is False
    assert jobs[0].salary_min is None  # no yearly pay listed
    src = fx()["data"][1]
    assert jobs[1].salary_min == int(src["compensation_minimum"])
    assert jobs[1].salary_max == int(src["compensation_maximum"])
    assert jobs[1].salary_currency == src["compensation_currency"]


@respx.mock
def test_non_yearly_pay_ignored() -> None:
    data = fx()
    data["data"][1]["compensation_frequency"] = "hour"
    respx.get(URL).mock(return_value=httpx.Response(200, json=data))
    j = PinpointAdapter(http()).list_jobs("acme")[1]
    assert j.salary_min is None and j.salary_currency is None


@respx.mock
def test_invisible_characters_removed() -> None:
    data = fx()
    data["data"][0]["description"] = "<p>Hello​ <b>world</b></p><script>x()</script>"
    respx.get(URL).mock(return_value=httpx.Response(200, json=data))
    desc = PinpointAdapter(http()).list_jobs("acme")[0].description
    assert "​" not in desc and "Hello world" in desc and "x()" not in desc


@respx.mock
def test_empty_and_malformed() -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, json={"data": []}))
    assert PinpointAdapter(http()).list_jobs("acme") == []
    data = fx()
    data["data"] += [{"id": "9"}, "junk", {"title": "no id"}]
    respx.get(URL).mock(return_value=httpx.Response(200, json=data))
    assert len(PinpointAdapter(http()).list_jobs("acme")) == 3


@respx.mock
def test_404_and_bad_json() -> None:
    respx.get(URL).mock(return_value=httpx.Response(404))
    with pytest.raises(BoardNotFound):
        PinpointAdapter(http()).list_jobs("acme")
    respx.get(URL).mock(return_value=httpx.Response(200, text="<html>"))
    with pytest.raises(AdapterError):
        PinpointAdapter(http()).list_jobs("acme")
    respx.get(URL).mock(return_value=httpx.Response(200, json=[1]))
    with pytest.raises(AdapterError):
        PinpointAdapter(http()).list_jobs("acme")


def test_invalid_board_rejected() -> None:
    with pytest.raises(AdapterError):
        PinpointAdapter(http()).list_jobs("a/b")


def test_matches_and_parse_url() -> None:
    a = PinpointAdapter(http())
    uuid = "23c7e89d-d51f-4b19-a173-b5264615b433"
    for good in (
        f"https://acme.pinpointhq.com/en/postings/{uuid}",
        f"https://acme.pinpointhq.com/postings/{uuid}?src=x",
    ):
        ref = a.parse_url(good)
        assert (ref.ats, ref.board, ref.job_id) == ("pinpoint", "acme", uuid)
    assert a.matches("https://acme.pinpointhq.com/")
    assert not a.matches("https://careers.parentpaygroup.com/en/postings/" + uuid)
    for bad in (
        "https://acme.pinpointhq.com/en/postings",
        f"https://example.com/en/postings/{uuid}",
    ):
        with pytest.raises(UnsupportedUrl):
            a.parse_url(bad)


@respx.mock
def test_get_job_and_form_unreadable() -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, json=fx()))
    a = PinpointAdapter(http())
    uuid = fx()["data"][0]["url"].rsplit("/", 1)[1]
    ref = JobRef(ats="pinpoint", board="acme", job_id=uuid)
    assert a.get_job(ref).title == fx()["data"][0]["title"]
    assert a.get_form_schema(ref).readable is False

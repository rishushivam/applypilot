import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from applypilot.discovery.bamboohr import BambooHrAdapter
from applypilot.discovery.base import AdapterError, BoardNotFound, Http, JobRef, UnsupportedUrl

FX = Path(__file__).resolve().parents[1] / "fixtures" / "ats"
LIST = "https://acme.bamboohr.com/careers/list"


def fx(name: str = "bamboohr_list.json") -> Any:
    return json.loads((FX / name).read_text())


def http(retries: int = 1) -> Http:
    return Http(retries=retries, sleep=lambda _s: None, resolver=lambda _h: ["93.184.216.34"])


@respx.mock
def test_maps_fields() -> None:
    respx.get(LIST).mock(return_value=httpx.Response(200, json=fx()))
    jobs = BambooHrAdapter(http()).list_jobs("acme", company="Acme")
    src = fx()["result"][0]
    j = jobs[0]
    assert len(jobs) == 3
    assert j.id == f"bamboohr:acme:{src['id']}" and j.company == "Acme"
    assert j.title == "Software Test Engineer"  # trailing space trimmed
    assert j.url == f"https://acme.bamboohr.com/careers/{src['id']}" == j.apply_url
    assert j.location == "Hyderabad, TS"
    assert j.departments == [src["departmentLabel"]]
    assert j.description == "" and j.posted_at is None and j.remote is None


@respx.mock
def test_remote_flag() -> None:
    data = fx()
    data["result"][0]["isRemote"] = True
    data["result"][1]["locationType"] = "2"
    respx.get(LIST).mock(return_value=httpx.Response(200, json=data))
    jobs = BambooHrAdapter(http()).list_jobs("acme")
    assert jobs[0].remote is True and jobs[1].remote is False and jobs[2].remote is None


@respx.mock
def test_empty_and_malformed() -> None:
    respx.get(LIST).mock(return_value=httpx.Response(200, json={"meta": {}, "result": []}))
    assert BambooHrAdapter(http()).list_jobs("acme") == []
    data = fx()
    data["result"] += [{"id": "9"}, "junk", {"jobOpeningName": "no id"}]
    respx.get(LIST).mock(return_value=httpx.Response(200, json=data))
    assert len(BambooHrAdapter(http()).list_jobs("acme")) == 3


@respx.mock
def test_404_and_bad_json() -> None:
    respx.get(LIST).mock(return_value=httpx.Response(404))
    with pytest.raises(BoardNotFound):
        BambooHrAdapter(http()).list_jobs("acme")
    respx.get(LIST).mock(return_value=httpx.Response(200, text="<html>"))
    with pytest.raises(AdapterError):
        BambooHrAdapter(http()).list_jobs("acme")
    respx.get(LIST).mock(return_value=httpx.Response(200, json=[]))
    with pytest.raises(AdapterError):
        BambooHrAdapter(http()).list_jobs("acme")


def test_invalid_board_rejected() -> None:
    with pytest.raises(AdapterError):
        BambooHrAdapter(http()).list_jobs("a b")


@respx.mock
def test_get_job_fetches_plain_text_detail() -> None:
    detail = fx("bamboohr_detail.json")
    detail["result"]["jobOpening"]["description"] = "<p>Build <b>things</b>​</p><script>x()</script>"
    route = respx.get("https://acme.bamboohr.com/careers/220/detail").mock(
        return_value=httpx.Response(200, json=detail)
    )
    a = BambooHrAdapter(http())
    j = a.get_job(JobRef(ats="bamboohr", board="acme", job_id="220"))
    assert route.called
    assert j.description == "Build things"
    assert j.posted_at == "2026-08-27T00:00:00+00:00"
    assert j.title == "Software Test Engineer" and j.location == "Hyderabad, TS, India"
    assert a.get_form_schema(JobRef(ats="bamboohr", board="acme", job_id="220")).readable is False


@respx.mock
def test_get_job_errors() -> None:
    respx.get("https://acme.bamboohr.com/careers/1/detail").mock(return_value=httpx.Response(404))
    with pytest.raises(BoardNotFound):
        BambooHrAdapter(http()).get_job(JobRef(ats="bamboohr", board="acme", job_id="1"))
    respx.get("https://acme.bamboohr.com/careers/2/detail").mock(
        return_value=httpx.Response(200, json={"result": {}})
    )
    with pytest.raises(AdapterError):
        BambooHrAdapter(http()).get_job(JobRef(ats="bamboohr", board="acme", job_id="2"))
    with pytest.raises(AdapterError):
        BambooHrAdapter(http()).get_job(JobRef(ats="bamboohr", board="acme", job_id="../x"))


def test_matches_and_parse_url() -> None:
    a = BambooHrAdapter(http())
    for good in (
        "https://acme.bamboohr.com/careers/220",
        "https://acme.bamboohr.com/careers/220/detail",
        "https://acme.bamboohr.com/jobs/view.php?id=220",
    ):
        ref = a.parse_url(good)
        assert (ref.ats, ref.board, ref.job_id) == ("bamboohr", "acme", "220")
    assert a.matches("https://acme.bamboohr.com/careers")
    assert not a.matches("https://example.com/careers/220")
    for bad in (
        "https://acme.bamboohr.com/careers",
        "https://acme.bamboohr.com/jobs/view.php?id=abc",
        "https://example.com/careers/220",
    ):
        with pytest.raises(UnsupportedUrl):
            a.parse_url(bad)

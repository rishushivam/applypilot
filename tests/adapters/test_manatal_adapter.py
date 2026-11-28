import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from applypilot.discovery.base import AdapterError, BoardNotFound, Http, JobRef, UnsupportedUrl
from applypilot.discovery.manatal import MAX_PAGES, ManatalAdapter

FX = Path(__file__).resolve().parents[1] / "fixtures" / "ats"
URL = "https://www.careers-page.com/api/v1.0/c/acme/jobs/"


def fx() -> Any:
    return json.loads((FX / "manatal_list.json").read_text())


def http() -> Http:
    return Http(retries=1, sleep=lambda _s: None, resolver=lambda _h: ["93.184.216.34"])


@respx.mock
def test_list_maps_fields() -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, json=fx()))
    jobs = ManatalAdapter(http()).list_jobs("acme", company="Acme")
    assert len(jobs) == 3
    j = jobs[0]
    src = fx()["results"][0]
    assert j.id == f"manatal:acme:{src['hash']}" and j.company == "Acme"
    assert j.title == src["position_name"] and j.location == src["location_display"]
    assert j.url == f"https://www.careers-page.com/acme/job/{src['hash']}" == j.apply_url
    assert j.posted_at is None and j.remote is None
    assert j.salary_min is None and ManatalAdapter(http()).ats == "manatal"


@respx.mock
def test_remote_flag_and_plain_description() -> None:
    data = fx()
    data["results"][0]["position_name"] = "Engineer (Remote)"
    data["results"][0]["description"] = "<p>Hi​ <b>there</b></p><style>a{}</style>"
    respx.get(URL).mock(return_value=httpx.Response(200, json=data))
    j = ManatalAdapter(http()).list_jobs("acme")[0]
    assert j.remote is True and "<" not in j.description and "​" not in j.description
    assert "there" in j.description and "a{}" not in j.description


@respx.mock
def test_pagination_follows_same_host_only() -> None:
    p1 = {"count": 4, "next": URL + "?page=2", "previous": None, "results": fx()["results"][:2]}
    p2 = {"count": 4, "next": None, "previous": URL, "results": fx()["results"][2:]}
    respx.get(URL, params={"page": "2"}).mock(return_value=httpx.Response(200, json=p2))
    respx.get(URL).mock(return_value=httpx.Response(200, json=p1))
    assert len(ManatalAdapter(http()).list_jobs("acme")) == 3
    evil = dict(p1, next="https://evil.example.com/x?page=2")
    respx.get(URL).mock(return_value=httpx.Response(200, json=evil))
    assert len(ManatalAdapter(http()).list_jobs("acme")) == 2


@respx.mock
def test_pagination_is_capped() -> None:
    page = {"count": 99, "next": URL + "?page=2", "results": fx()["results"][:1]}
    route = respx.get(url__startswith=URL).mock(return_value=httpx.Response(200, json=page))
    ManatalAdapter(http()).list_jobs("acme")
    assert route.call_count == MAX_PAGES


@respx.mock
def test_empty_and_malformed() -> None:
    respx.get(URL).mock(
        return_value=httpx.Response(200, json={"count": 0, "next": None, "results": []})
    )
    assert ManatalAdapter(http()).list_jobs("acme") == []
    data = fx()
    data["results"] = [None, 3, {"position_name": "no hash"}, *data["results"]]
    respx.get(URL).mock(return_value=httpx.Response(200, json=data))
    assert len(ManatalAdapter(http()).list_jobs("acme")) == 3


@respx.mock
def test_errors() -> None:
    respx.get(URL).mock(return_value=httpx.Response(404))
    with pytest.raises(BoardNotFound):
        ManatalAdapter(http()).list_jobs("acme")
    respx.get(URL).mock(return_value=httpx.Response(200, text="<html>"))
    with pytest.raises(AdapterError):
        ManatalAdapter(http()).list_jobs("acme")
    respx.get(URL).mock(return_value=httpx.Response(200, json=[]))
    with pytest.raises(AdapterError):
        ManatalAdapter(http()).list_jobs("acme")


@pytest.mark.parametrize("board", ["../x", "a/b", "a b", "", "-x", "a?b"])
def test_invalid_board(board: str) -> None:
    with pytest.raises(AdapterError, match="invalid board"):
        ManatalAdapter(http()).list_jobs(board)


def test_matches_and_parse_url() -> None:
    a = ManatalAdapter(http())
    ref = a.parse_url("https://www.careers-page.com/groundzero/job/638w733r")
    assert (ref.ats, ref.board, ref.job_id) == ("manatal", "groundzero", "638W733R")
    assert a.matches("https://www.careers-page.com/groundzero/job/638W733R")
    assert not a.matches("https://www.careers-page.com/groundzero")
    assert not a.matches("https://example.com/groundzero/job/638W733R")
    for bad in ("https://www.careers-page.com/groundzero", "https://x.com/a/job/B", "nonsense"):
        with pytest.raises(UnsupportedUrl):
            a.parse_url(bad)


@respx.mock
def test_get_job_and_form_schema() -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, json=fx()))
    a = ManatalAdapter(http())
    h = fx()["results"][1]["hash"]
    ref = JobRef(ats="manatal", board="acme", job_id=h)
    assert a.get_job(ref).job_id == h
    assert a.get_form_schema(ref).readable is False

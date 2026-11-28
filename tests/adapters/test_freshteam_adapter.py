import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from applypilot.discovery.base import AdapterError, BoardNotFound, Http, JobRef, UnsupportedUrl
from applypilot.discovery.freshteam import FreshteamAdapter

FX = Path(__file__).resolve().parents[1] / "fixtures" / "ats"
URL = "https://acme-team.freshteam.com/hire/widgets/jobs.json"


def fx() -> Any:
    return json.loads((FX / "freshteam_list.json").read_text())


def http() -> Http:
    return Http(retries=1, sleep=lambda _s: None, resolver=lambda _h: ["93.184.216.34"])


@respx.mock
def test_list_maps_fields() -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, json=fx()))
    jobs = FreshteamAdapter(http()).list_jobs("acme-team", company="Acme")
    assert len(jobs) == 3
    j = jobs[0]
    src = fx()["jobs"][0]
    assert j.id == f"freshteam:acme-team:{src['unique_id']}" and j.company == "Acme"
    assert j.title == src["title"] and j.location
    assert j.url == src["url"] and j.apply_url == src["url"]
    assert j.remote is True and jobs[2].remote is None
    assert j.posted_at == "2026-07-24T08:14:31+00:00" or (j.posted_at or "").endswith("+00:00")
    assert j.departments
    assert FreshteamAdapter(http()).ats == "freshteam"


@respx.mock
def test_description_is_plain_text() -> None:
    data = fx()
    data["jobs"][0]["description"] = "<div>Hi​ there<br><b>Bold</b>&nbsp;x</div><script>x()</script>"
    respx.get(URL).mock(return_value=httpx.Response(200, json=data))
    d = FreshteamAdapter(http()).list_jobs("acme-team")[0].description
    assert "<" not in d and "​" not in d and "Hi there" in d and "x()" not in d


@respx.mock
def test_company_falls_back_to_board_and_empty_list() -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, json=fx()))
    assert FreshteamAdapter(http()).list_jobs("acme-team")[0].company == "acme-team"
    respx.get(URL).mock(return_value=httpx.Response(200, json={"jobs": []}))
    assert FreshteamAdapter(http()).list_jobs("acme-team") == []


@respx.mock
def test_malformed_item_skipped() -> None:
    data = fx()
    data["jobs"] = [None, 5, {"title": "no id"}, *data["jobs"]]
    respx.get(URL).mock(return_value=httpx.Response(200, json=data))
    assert len(FreshteamAdapter(http()).list_jobs("acme-team")) == 3


@respx.mock
def test_errors() -> None:
    respx.get(URL).mock(return_value=httpx.Response(404))
    with pytest.raises(BoardNotFound):
        FreshteamAdapter(http()).list_jobs("acme-team")
    respx.get(URL).mock(return_value=httpx.Response(200, text="<html>nope"))
    with pytest.raises(AdapterError):
        FreshteamAdapter(http()).list_jobs("acme-team")
    respx.get(URL).mock(return_value=httpx.Response(200, json=[1]))
    with pytest.raises(AdapterError):
        FreshteamAdapter(http()).list_jobs("acme-team")


@pytest.mark.parametrize("board", ["../x", "a/b", "a b", "", "-x", "a?b"])
def test_invalid_board(board: str) -> None:
    with pytest.raises(AdapterError, match="invalid board"):
        FreshteamAdapter(http()).list_jobs(board)


def test_matches_and_parse_url() -> None:
    a = FreshteamAdapter(http())
    u = "https://acme-team.freshteam.com/jobs/R_3d9D-PtSW1/agentic-ai-engineer?x=1"
    assert a.matches(u)
    ref = a.parse_url(u)
    assert (ref.ats, ref.board, ref.job_id) == ("freshteam", "acme-team", "R_3d9D-PtSW1")
    assert a.parse_url("https://acme-team.freshteam.com/jobs/abc").job_id == "abc"
    assert not a.matches("https://example.com/jobs/abc")
    assert not a.matches("https://freshteam.com/jobs/abc")
    for bad in ("https://acme-team.freshteam.com/", "https://acme.com/jobs/abc", "nonsense"):
        with pytest.raises(UnsupportedUrl):
            a.parse_url(bad)


@respx.mock
def test_get_job_and_form_schema() -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, json=fx()))
    a = FreshteamAdapter(http())
    code = fx()["jobs"][1]["unique_id"]
    ref = JobRef(ats="freshteam", board="acme-team", job_id=code)
    assert a.get_job(ref).job_id == code
    assert a.get_form_schema(ref).readable is False
    with pytest.raises(AdapterError):
        a.get_job(JobRef(ats="freshteam", board="acme-team", job_id="gone"))

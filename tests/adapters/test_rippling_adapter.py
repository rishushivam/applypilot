import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from applypilot.discovery.base import AdapterError, BoardNotFound, Http, JobRef, UnsupportedUrl
from applypilot.discovery.rippling import RipplingAdapter

FX = Path(__file__).resolve().parents[1] / "fixtures" / "ats"
API = "https://api.rippling.com/platform/api/ats/v1/board"
URL = f"{API}/acme/jobs"


def fx(name: str = "rippling_list.json") -> Any:
    return json.loads((FX / name).read_text())


def http() -> Http:
    return Http(retries=1, sleep=lambda _s: None, resolver=lambda _h: ["93.184.216.34"])


@respx.mock
def test_list_maps_fields() -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, json=fx()))
    jobs = RipplingAdapter(http()).list_jobs("acme", company="Acme")
    assert len(jobs) == 3
    j, src = jobs[0], fx()[0]
    assert j.id == f"rippling:acme:{src['uuid']}" and j.company == "Acme"
    assert j.title == src["name"].strip() and j.location == src["workLocation"]["label"]
    assert j.url == src["url"] == j.apply_url
    assert j.departments == [src["department"]["label"]]
    assert j.description == "" and j.posted_at is None and j.remote is None
    assert RipplingAdapter(http()).ats == "rippling"


@respx.mock
def test_remote_flag_and_company_fallback() -> None:
    data = fx()
    data[0]["workLocation"] = {"label": "Remote (US)", "id": "x"}
    respx.get(URL).mock(return_value=httpx.Response(200, json=data))
    jobs = RipplingAdapter(http()).list_jobs("acme")
    assert jobs[0].remote is True and jobs[1].remote is None and jobs[0].company == "acme"


@respx.mock
def test_empty_and_malformed() -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, json=[]))
    assert RipplingAdapter(http()).list_jobs("acme") == []
    respx.get(URL).mock(return_value=httpx.Response(200, json=[None, 4, {"name": "x"}, *fx()]))
    assert len(RipplingAdapter(http()).list_jobs("acme")) == 3


@respx.mock
def test_errors() -> None:
    respx.get(URL).mock(return_value=httpx.Response(404))
    with pytest.raises(BoardNotFound):
        RipplingAdapter(http()).list_jobs("acme")
    respx.get(URL).mock(return_value=httpx.Response(200, text="<html>"))
    with pytest.raises(AdapterError):
        RipplingAdapter(http()).list_jobs("acme")
    respx.get(URL).mock(return_value=httpx.Response(200, json={"a": 1}))
    with pytest.raises(AdapterError):
        RipplingAdapter(http()).list_jobs("acme")


@pytest.mark.parametrize("board", ["../x", "a/b", "a b", "", "-x", "a?b"])
def test_invalid_board(board: str) -> None:
    with pytest.raises(AdapterError, match="invalid board"):
        RipplingAdapter(http()).list_jobs(board)


def test_matches_and_parse_url() -> None:
    a = RipplingAdapter(http())
    u = "https://ats.rippling.com/rippling/jobs/EF0B7266-678C-4A23-A439-1A5E7362B604?x=1"
    assert a.matches(u)
    ref = a.parse_url(u)
    assert (ref.board, ref.job_id) == ("rippling", "ef0b7266-678c-4a23-a439-1a5e7362b604")
    assert not a.matches("https://ats.rippling.com/rippling/jobs")
    assert not a.matches("https://example.com/rippling/jobs/ef0b7266-678c-4a23-a439-1a5e7362b604")
    for bad in ("https://ats.rippling.com/rippling", "https://x.com/a/jobs/1", "nonsense"):
        with pytest.raises(UnsupportedUrl):
            a.parse_url(bad)


@respx.mock
def test_get_job_reads_detail_with_plain_description() -> None:
    d = fx("rippling_job.json")
    d["description"]["role"] = "<p>Do​ <b>things</b></p><script>x()</script>"
    route = respx.get(f"{API}/acme/jobs/{d['uuid']}").mock(return_value=httpx.Response(200, json=d))
    ref = JobRef(ats="rippling", board="acme", job_id=d["uuid"])
    j = RipplingAdapter(http()).get_job(ref)
    assert route.called and j.job_id == d["uuid"]
    assert "things" in j.description and "<" not in j.description
    assert "​" not in j.description and "x()" not in j.description
    assert j.posted_at == "2026-10-06T23:36:07+00:00"
    assert j.location == "AR" and j.departments == ["Sales"]
    assert RipplingAdapter(http()).get_form_schema(ref).readable is False

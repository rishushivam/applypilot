import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from applypilot.discovery import oracle
from applypilot.discovery.base import AdapterError, Http, JobRef, UnsupportedUrl
from applypilot.discovery.oracle import OracleAdapter, parse_board

FX = Path(__file__).resolve().parents[1] / "fixtures" / "ats"
PUBLIC = lambda _h: ["93.184.216.34"]  # noqa: E731
BOARD = "hcbt.em2.CX"
API = "https://hcbt.fa.em2.oraclecloud.com/hcmRestApi/resources/latest"
LIST = f"{API}/recruitingCEJobRequisitions"


def fx(name: str) -> Any:
    return json.loads((FX / name).read_text())


def adapter() -> OracleAdapter:
    return OracleAdapter(Http(retries=1, sleep=lambda _s: None, resolver=PUBLIC))


def page(n: int, total: int, start: int = 0) -> dict[str, Any]:
    reqs = [
        {"Id": str(i), "Title": f"T{i}", "PostedDate": "2026-10-27"}
        for i in range(start, start + n)
    ]
    return {"items": [{"TotalJobsCount": total, "requisitionList": reqs}]}


def test_board_parsing() -> None:
    assert parse_board(BOARD) == ("hcbt", "em2", "CX")
    assert parse_board("acme.us2.CX_1001") == ("acme", "us2", "CX_1001")
    for bad in [
        "hcbt",
        "hcbt.em2",
        "hcbt.em2.",
        "a/b.em2.CX",
        "hcbt.em2.C-X",
        "hcbt.e.CX",
        "hcbt.em2.C/X",
    ]:
        with pytest.raises(AdapterError):
            parse_board(bad)


@respx.mock
def test_list_maps_fields() -> None:
    route = respx.get(LIST).mock(return_value=httpx.Response(200, json=fx("oracle_list.json")))
    jobs = adapter().list_jobs(BOARD, company="Kotak")
    assert len(jobs) == 4
    p = route.calls[0].request.url.params
    assert (
        p["finder"] == "findReqs;siteNumber=CX,limit=200,offset=0"
        and p["expand"] == "requisitionList"
    )
    j = jobs[0]
    assert j.company == "Kotak" and j.ats == "oracle" and j.job_id == "232262"
    assert j.id == "oracle:hcbt.em2.cx:232262"
    assert (
        j.url
        == "https://hcbt.fa.em2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX/job/232262"
    )
    assert j.apply_url == j.url and j.posted_at == "2026-10-27T00:00:00+00:00"
    assert j.location and j.remote is False
    assert adapter().list_jobs(BOARD)[0].company == "hcbt"


@respx.mock
def test_pagination_to_total_and_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(oracle, "PAGE", 3)

    def handler(request: httpx.Request) -> httpx.Response:
        off = int(request.url.params["finder"].rsplit("offset=", 1)[1])
        return httpx.Response(200, json=page(min(3, 8 - off), 8, off))

    route = respx.get(LIST).mock(side_effect=handler)
    assert len(adapter().list_jobs(BOARD)) == 8
    assert route.call_count == 3

    route.reset()
    monkeypatch.setattr(oracle, "MAX_JOBS", 6)
    respx.get(LIST).mock(side_effect=lambda r: httpx.Response(200, json=page(3, 9999, 0)))
    assert len(adapter().list_jobs(BOARD)) == 6

    # the company probe asks for a first sample only, and still learns the real total
    route.reset()
    monkeypatch.setattr(oracle, "MAX_JOBS", 2000)
    route2 = respx.get(LIST).mock(side_effect=handler)
    sampler = adapter()
    sampler.max_jobs = 3
    assert len(sampler.list_jobs(BOARD)) == 3 and route2.call_count == 1
    assert sampler.last_total == 8


@respx.mock
def test_empty_and_malformed() -> None:
    respx.get(LIST).mock(return_value=httpx.Response(200, json=page(0, 0)))
    assert adapter().list_jobs(BOARD) == []
    d = fx("oracle_list.json")
    d["items"][0]["requisitionList"] += [{"Title": "no id"}, "junk", {"Id": "../x", "Title": "bad"}]
    respx.get(LIST).mock(return_value=httpx.Response(200, json=d))
    assert len(adapter().list_jobs(BOARD)) == 4


@respx.mock
def test_404_and_non_json() -> None:
    respx.get(LIST).mock(return_value=httpx.Response(404))
    with pytest.raises(AdapterError):
        adapter().list_jobs(BOARD)
    respx.get(LIST).mock(return_value=httpx.Response(200, text="<html></html>"))
    with pytest.raises(AdapterError):
        adapter().list_jobs(BOARD)
    respx.get(LIST).mock(return_value=httpx.Response(200, json={"items": []}))
    with pytest.raises(AdapterError):
        adapter().list_jobs(BOARD)


def test_matches_and_parse_url() -> None:
    a = adapter()
    u = "https://hcbt.fa.em2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/12345"
    assert a.matches(u) and not a.matches("https://example.com/")
    ref = a.parse_url(u)
    assert (ref.board, ref.job_id) == ("hcbt.em2.CX_1", "12345")
    for bad in [
        "https://hcbt.fa.em2.oraclecloud.com/other",
        "https://evil.com/hcmUI/CandidateExperience/en/sites/CX/job/1",
    ]:
        with pytest.raises(UnsupportedUrl):
            a.parse_url(bad)


@respx.mock
def test_get_job_plain_text() -> None:
    d = fx("oracle_detail.json")
    d["ExternalDescriptionStr"] = "<p>Sell <b>loans</b></p><script>x()</script>"
    route = respx.get(f"{API}/recruitingCEJobRequisitionDetails/232262").mock(
        return_value=httpx.Response(200, json=d)
    )
    j = adapter().get_job(JobRef(ats="oracle", board=BOARD, job_id="232262"))
    assert route.called and j.description.startswith("Sell loans")
    assert "<" not in j.description and "x()" not in j.description
    assert j.posted_at and j.posted_at.startswith("2026-")


@respx.mock
def test_get_job_404() -> None:
    respx.get(f"{API}/recruitingCEJobRequisitionDetails/1").mock(return_value=httpx.Response(404))
    with pytest.raises(AdapterError):
        adapter().get_job(JobRef(ats="oracle", board=BOARD, job_id="1"))


def test_form_schema_unreadable() -> None:
    fs = adapter().get_form_schema(JobRef(ats="oracle", board=BOARD, job_id="1"))
    assert fs.readable is False

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from applypilot.discovery.base import AdapterError, BoardNotFound, Http, JobRef, UnsupportedUrl
from applypilot.discovery.smartrecruiters import SmartRecruitersAdapter

FX = Path(__file__).resolve().parents[1] / "fixtures" / "ats"
PUBLIC = lambda _h: ["93.184.216.34"]  # noqa: E731  (tests never touch DNS)


def fx(name: str) -> Any:
    return json.loads((FX / name).read_text())


def http(retries: int = 1) -> Http:
    return Http(retries=retries, sleep=lambda _s: None, resolver=PUBLIC)


API = "https://api.smartrecruiters.com/v1/companies/Acme1/postings"


@respx.mock
def test_list_maps_fields() -> None:
    route = respx.get(API).mock(
        return_value=httpx.Response(200, json=fx("smartrecruiters_list.json"))
    )
    jobs = SmartRecruitersAdapter(http()).list_jobs("Acme1")
    assert route.calls[0].request.url.params["limit"] == "100"
    assert route.call_count == 1 and len(jobs) == 3
    raw = fx("smartrecruiters_list.json")["content"][0]
    j = jobs[0]
    assert j.id == f"smartrecruiters:acme1:{raw['id']}"
    assert j.company == "WNS Global Services" and j.title == "Lead Associate - Admin"
    assert "Cape Town" in j.location and j.remote is None
    assert j.url == f"https://jobs.smartrecruiters.com/Acme1/{raw['id']}"
    assert j.posted_at == "2026-10-29T08:22:26+00:00"
    assert j.description == ""


@respx.mock
def test_company_argument_wins() -> None:
    respx.get(API).mock(return_value=httpx.Response(200, json=fx("smartrecruiters_list.json")))
    assert SmartRecruitersAdapter(http()).list_jobs("Acme1", company="Mine")[0].company == "Mine"


@respx.mock
def test_pagination_by_offset() -> None:
    def page(n: int) -> dict[str, Any]:
        return {"totalFound": 150, "content": [{"id": f"{i}", "name": "t"} for i in range(n)]}

    route = respx.get(API).mock(
        side_effect=[httpx.Response(200, json=page(100)), httpx.Response(200, json=page(50))]
    )
    jobs = SmartRecruitersAdapter(http()).list_jobs("Acme1")
    assert len(jobs) == 150
    assert [c.request.url.params["offset"] for c in route.calls] == ["0", "100"]


@respx.mock
def test_pagination_is_capped() -> None:
    from applypilot.discovery import smartrecruiters

    route = respx.get(API).mock(
        return_value=httpx.Response(
            200, json={"totalFound": 10**9, "content": [{"id": "1", "name": "t"}]}
        )
    )
    SmartRecruitersAdapter(http()).list_jobs("Acme1")
    assert route.call_count == smartrecruiters.MAX_PAGES


@respx.mock
def test_empty_list() -> None:
    respx.get(API).mock(return_value=httpx.Response(200, json={"totalFound": 0, "content": []}))
    assert SmartRecruitersAdapter(http()).list_jobs("Acme1") == []


@respx.mock
def test_malformed_item_is_skipped() -> None:
    data = {"totalFound": 3, "content": ["junk", {"name": "no id"}, {"id": "9", "name": "Fine"}]}
    respx.get(API).mock(return_value=httpx.Response(200, json=data))
    assert [j.job_id for j in SmartRecruitersAdapter(http()).list_jobs("Acme1")] == ["9"]


@respx.mock
def test_404_and_non_json() -> None:
    respx.get(API).mock(return_value=httpx.Response(404))
    with pytest.raises(BoardNotFound):
        SmartRecruitersAdapter(http()).list_jobs("Acme1")
    respx.get(API).mock(return_value=httpx.Response(200, text="<html>x</html>"))
    with pytest.raises(AdapterError):
        SmartRecruitersAdapter(http()).list_jobs("Acme1")


def test_invalid_board_rejected() -> None:
    with pytest.raises(AdapterError):
        SmartRecruitersAdapter(http()).list_jobs("a/b")


@respx.mock
def test_remote_flag_values() -> None:
    data = {
        "totalFound": 3,
        "content": [
            {"id": "1", "name": "a", "location": {"remote": True}},
            {"id": "2", "name": "b", "location": {"remote": False, "hybrid": True}},
            {"id": "3", "name": "c", "location": {"remote": False, "hybrid": False}},
        ],
    }
    respx.get(API).mock(return_value=httpx.Response(200, json=data))
    assert [j.remote for j in SmartRecruitersAdapter(http()).list_jobs("Acme1")] == [
        True,
        False,
        None,
    ]


@respx.mock
def test_get_job_fetches_plain_text_description() -> None:
    d = fx("smartrecruiters_detail.json")
    d["jobAd"]["sections"]["jobDescription"]["text"] = "<p>Do <b>things</b></p>​<script>x()</script>"
    respx.get(f"{API}/744000158457129").mock(return_value=httpx.Response(200, json=d))
    job = SmartRecruitersAdapter(http()).get_job(
        JobRef(ats="smartrecruiters", board="Acme1", job_id="744000158457129")
    )
    assert "Do things" in job.description
    assert "<" not in job.description and "​" not in job.description
    assert job.url.endswith("744000158457129-lead-associate-admin")


def test_matches_and_parse_url() -> None:
    a = SmartRecruitersAdapter(http())
    url = "https://jobs.smartrecruiters.com/Acme1/744000158457129-lead-associate-admin"
    assert a.matches(url) and not a.matches("https://example.com/Acme1/1-x")
    ref = a.parse_url(url)
    assert (ref.ats, ref.board, ref.job_id) == ("smartrecruiters", "Acme1", "744000158457129")
    assert (
        a.parse_url("https://jobs.smartrecruiters.com/Acme1/744000158457129").job_id
        == "744000158457129"
    )
    for bad in (
        "https://jobs.smartrecruiters.com/Acme1",
        "https://jobs.smartrecruiters.com/Acme1/not-a-number",
        "https://evil.com/Acme1/744000158457129-x",
    ):
        with pytest.raises(UnsupportedUrl):
            a.parse_url(bad)


def test_form_schema_unreadable() -> None:
    ref = JobRef(ats="smartrecruiters", board="Acme1", job_id="1")
    assert SmartRecruitersAdapter(http()).get_form_schema(ref).readable is False

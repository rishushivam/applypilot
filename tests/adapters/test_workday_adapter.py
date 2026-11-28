import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from applypilot.discovery import workday
from applypilot.discovery.base import AdapterError, Http, JobRef, UnsupportedUrl
from applypilot.discovery.workday import WorkdayAdapter, parse_board, relative_date

FX = Path(__file__).resolve().parents[1] / "fixtures" / "ats"
PUBLIC = lambda _h: ["93.184.216.34"]  # noqa: E731
BOARD = "nvidia.wd5.NVIDIAExternalCareerSite"
LIST = "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/NVIDIAExternalCareerSite/jobs"


def fx(name: str) -> Any:
    return json.loads((FX / name).read_text())


def adapter(retries: int = 1) -> WorkdayAdapter:
    return WorkdayAdapter(Http(retries=retries, sleep=lambda _s: None, resolver=PUBLIC))


def test_board_parsing() -> None:
    assert parse_board(BOARD) == ("nvidia", "wd5", "NVIDIAExternalCareerSite")
    assert parse_board("a-b.wd1.Site.With.Dots") == ("a-b", "wd1", "Site.With.Dots")
    for bad in ["nvidia", "nvidia.wd5", "nvidia.x5.Site", "nv_idia.wd5.Site", "a.wd5.bad/site", ""]:
        with pytest.raises(AdapterError):
            parse_board(bad)


def test_relative_date() -> None:
    now = datetime(2026, 10, 29, 15, 0, tzinfo=UTC)
    assert relative_date("Posted Today", now) == "2026-10-29T00:00:00+00:00"
    assert relative_date("Posted Yesterday", now) == "2026-10-28T00:00:00+00:00"
    assert relative_date("Posted 3 Days Ago", now) == "2026-10-26T00:00:00+00:00"
    assert relative_date("Posted 30+ Days Ago", now) is None
    assert relative_date(None, now) is None


@respx.mock
def test_list_maps_fields_and_sends_body() -> None:
    route = respx.post(LIST).mock(return_value=httpx.Response(200, json=fx("workday_list.json")))
    jobs = adapter().list_jobs(BOARD, company="NVIDIA")
    assert len(jobs) == 4
    assert json.loads(route.calls[0].request.content) == {
        "limit": 20,
        "offset": 0,
        "searchText": "",
        "appliedFacets": {},
    }
    j = jobs[0]
    assert j.company == "NVIDIA" and j.ats == "workday" and j.description == ""
    assert j.job_id == "GPU-Verification-Engineer---New-College-Grad-2026_JR2022102"
    assert j.id == f"workday:{BOARD.lower()}:{j.job_id}"
    assert j.url == (
        "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"
        "/job/US-MA-Westford/GPU-Verification-Engineer---New-College-Grad-2026_JR2022102"
    )
    assert j.apply_url == j.url and j.location == "US, MA, Westford"
    assert j.posted_at is not None and j.posted_at.endswith("+00:00")
    assert adapter().list_jobs(BOARD)[0].company == "nvidia"


@respx.mock
def test_pagination_until_total_and_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    def item(i: int) -> dict[str, Any]:
        return {"title": f"T{i}", "externalPath": f"/job/X/T{i}_{i}", "locationsText": "L"}

    def handler(request: httpx.Request) -> httpx.Response:
        off = json.loads(request.content)["offset"]
        return httpx.Response(
            200, json={"total": 45, "jobPostings": [item(i) for i in range(off, min(off + 20, 45))]}
        )

    route = respx.post(LIST).mock(side_effect=handler)
    assert len(adapter().list_jobs(BOARD)) == 45
    assert route.call_count == 3

    route.reset()
    monkeypatch.setattr(workday, "MAX_PAGES", 2)
    assert len(adapter().list_jobs(BOARD)) == 40
    assert route.call_count == 2

    # the company probe asks for a first sample only, and still learns the real total
    route.reset()
    monkeypatch.setattr(workday, "MAX_PAGES", 100)
    sampler = adapter()
    sampler.max_jobs = 20
    assert len(sampler.list_jobs(BOARD)) == 20 and route.call_count == 1
    assert sampler.last_total == 45


@respx.mock
def test_empty_and_malformed() -> None:
    respx.post(LIST).mock(return_value=httpx.Response(200, json={"total": 0, "jobPostings": []}))
    assert adapter().list_jobs(BOARD) == []
    data = fx("workday_list.json")
    data["jobPostings"].insert(1, {"title": "No path"})
    data["jobPostings"].insert(2, "junk")
    respx.post(LIST).mock(return_value=httpx.Response(200, json=data))
    assert len(adapter().list_jobs(BOARD)) == 4


@respx.mock
def test_404_and_non_json() -> None:
    respx.post(LIST).mock(return_value=httpx.Response(404))
    with pytest.raises(AdapterError):
        adapter().list_jobs(BOARD)
    respx.post(LIST).mock(return_value=httpx.Response(200, text="<html>nope</html>"))
    with pytest.raises(AdapterError):
        adapter().list_jobs(BOARD)
    respx.post(LIST).mock(return_value=httpx.Response(200, json={"foo": 1}))
    with pytest.raises(AdapterError):
        adapter().list_jobs(BOARD)


def test_bad_board_makes_no_request() -> None:
    with respx.mock, pytest.raises(AdapterError):
        adapter().list_jobs("evil.wd5.a/../b")


def test_matches_and_parse_url() -> None:
    a = adapter()
    assert a.matches("https://nvidia.wd5.myworkdayjobs.com/en-US/X/job/a/b_1")
    assert not a.matches("https://example.com/x")
    ref = a.parse_url(
        "https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite/job/US-CA/Title_JR1"
    )
    assert (ref.board, ref.job_id) == (BOARD, "Title_JR1")
    ref = a.parse_url("https://dxctechnology.wd1.myworkdayjobs.com/DXCJobs/job/ESP-X/Dev_516")
    assert (ref.board, ref.job_id) == ("dxctechnology.wd1.DXCJobs", "Dev_516")
    for bad in [
        "https://nvidia.wd5.myworkdayjobs.com/en-US/Site",
        "https://example.com/Site/job/a/b",
    ]:
        with pytest.raises(UnsupportedUrl):
            a.parse_url(bad)


@respx.mock
def test_get_job_fetches_plain_text_description() -> None:
    d = fx("workday_detail.json")
    d["jobPostingInfo"]["jobDescription"] = "<p>Build <b>GPUs</b></p><script>x()</script>"
    slug = "GPU-Verification-Engineer---New-College-Grad-2026_JR2022102"
    route = respx.get(
        f"https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/NVIDIAExternalCareerSite/job/{slug}"
    ).mock(return_value=httpx.Response(200, json=d))
    j = adapter().get_job(JobRef(ats="workday", board=BOARD, job_id=slug))
    assert route.called
    assert j.description == "Build GPUs" and j.title.startswith("GPU Verification")
    assert j.job_id == slug and j.id == f"workday:{BOARD.lower()}:{slug}"


@respx.mock
def test_get_job_bad_shape() -> None:
    respx.get(url__regex=r".*/job/.*").mock(return_value=httpx.Response(200, json={"x": 1}))
    with pytest.raises(AdapterError):
        adapter().get_job(JobRef(ats="workday", board=BOARD, job_id="T_1"))


def test_form_schema_unreadable() -> None:
    fs = adapter().get_form_schema(JobRef(ats="workday", board=BOARD, job_id="T_1"))
    assert fs.readable is False

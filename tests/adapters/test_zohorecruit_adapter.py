import json
from pathlib import Path

import httpx
import pytest
import respx

from applypilot.discovery.base import AdapterError, BoardNotFound, Http, UnsupportedUrl
from applypilot.discovery.zohorecruit import ZohoRecruitAdapter

FX = Path(__file__).resolve().parents[1] / "fixtures" / "ats"
PUBLIC = lambda _h: ["93.184.216.34"]  # noqa: E731
PAGE = "https://thanal.zohorecruit.in/jobs/Careers"


def http() -> Http:
    return Http(retries=1, sleep=lambda _s: None, resolver=PUBLIC)


def page() -> str:
    return (FX / "zohorecruit_list.html").read_text()


@respx.mock
def test_list_maps_fields() -> None:
    respx.get(PAGE).mock(return_value=httpx.Response(200, text=page()))
    jobs = ZohoRecruitAdapter(http()).list_jobs("thanal.in", company="Thanal")
    assert len(jobs) == 3
    j = jobs[0]
    assert j.id == f"zohorecruit:thanal.in:{j.job_id}" and j.company == "Thanal"
    assert j.title == "Consultant Psychologist"
    assert j.location == "Kozhencherry, Kerala, India"
    assert j.url == f"https://thanal.zohorecruit.in/jobs/Careers/{j.job_id}"
    assert j.posted_at == "2026-10-28T00:00:00+00:00"
    assert j.departments == ["Health Care"]
    assert j.remote is None
    assert "<" not in j.description and "&" not in j.description[:20]


@respx.mock
def test_com_region_and_remote_flag() -> None:
    items = [
        {"Posting_Title": "Dev", "id": "1", "Remote_Job": True, "Job_Description": "<p>Hi</p>"}
    ]
    import html as h

    body = f'<input type="hidden" value="{h.escape(json.dumps(items))}" id="jobs">'
    respx.get("https://acme.zohorecruit.com/jobs/Careers").mock(
        return_value=httpx.Response(200, text=body)
    )
    jobs = ZohoRecruitAdapter(http()).list_jobs("acme")
    assert jobs[0].remote is True and jobs[0].description == "Hi"
    assert jobs[0].url == "https://acme.zohorecruit.com/jobs/Careers/1"
    assert jobs[0].company == "acme"


@respx.mock
def test_empty_malformed_and_unpublished() -> None:
    def body(items: list) -> str:  # type: ignore[type-arg]
        import html as h

        return f'<input type="hidden" value="{h.escape(json.dumps(items))}" id="jobs">'

    route = respx.get(PAGE)
    route.mock(return_value=httpx.Response(200, text=body([])))
    assert ZohoRecruitAdapter(http()).list_jobs("thanal.in") == []
    mixed = [
        {"Posting_Title": "ok", "id": "5"},
        "junk",
        {"id": "6"},
        {"Posting_Title": "x", "id": "7", "Publish": False},
    ]
    route.mock(return_value=httpx.Response(200, text=body(mixed)))
    assert [j.job_id for j in ZohoRecruitAdapter(http()).list_jobs("thanal.in")] == ["5"]


@respx.mock
def test_404_and_junk() -> None:
    respx.get("https://nope.zohorecruit.in/jobs/Careers").mock(return_value=httpx.Response(404))
    with pytest.raises(BoardNotFound):
        ZohoRecruitAdapter(http()).list_jobs("nope.in")
    respx.get(PAGE).mock(return_value=httpx.Response(200, text="<html>nothing</html>"))
    with pytest.raises(AdapterError):
        ZohoRecruitAdapter(http()).list_jobs("thanal.in")
    respx.get(PAGE).mock(
        return_value=httpx.Response(200, text='<input type="hidden" value="[{oops" id="jobs">')
    )
    with pytest.raises(AdapterError):
        ZohoRecruitAdapter(http()).list_jobs("thanal.in")


def test_urls_and_board_validation() -> None:
    a = ZohoRecruitAdapter(http())
    ref = a.parse_url("https://thanal.zohorecruit.in/jobs/Careers/123307000011885135")
    assert (ref.board, ref.job_id) == ("thanal.in", "123307000011885135")
    assert a.parse_url("https://acme.zohorecruit.com/jobs/Careers/9").board == "acme"
    assert a.parse_url("https://acme.zohorecruit.eu/jobs/Careers/9").board == "acme.eu"
    assert not a.matches("https://example.com/jobs/Careers/9")
    for bad in ("https://thanal.zohorecruit.in/jobs/Careers", "https://example.com/jobs/Careers/9"):
        with pytest.raises(UnsupportedUrl):
            a.parse_url(bad)
    for badb in ("bad/board", "a.b.c", ""):
        with pytest.raises(AdapterError):
            a.list_jobs(badb)


@respx.mock
def test_get_job_and_form_schema() -> None:
    respx.get(PAGE).mock(return_value=httpx.Response(200, text=page()))
    a = ZohoRecruitAdapter(http())
    first = a.list_jobs("thanal.in")[0]
    ref = a.parse_url(first.url)
    assert a.get_job(ref).job_id == first.job_id
    assert a.get_form_schema(ref).readable is False

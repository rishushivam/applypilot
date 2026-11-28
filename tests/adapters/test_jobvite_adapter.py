import json
from pathlib import Path

import httpx
import pytest
import respx

from applypilot.discovery.base import AdapterError, BoardNotFound, Http, UnsupportedUrl
from applypilot.discovery.jobvite import JobviteAdapter

FX = Path(__file__).resolve().parents[1] / "fixtures" / "ats"
PUBLIC = lambda _h: ["93.184.216.34"]  # noqa: E731
LIST = "https://jobs.jobvite.com/genpactexperience/jobs"


def http() -> Http:
    return Http(retries=1, sleep=lambda _s: None, resolver=PUBLIC)


def page() -> str:
    return (FX / "jobvite_list.html").read_text()


def detail(
    desc: str = "<p>Do <b>great</b> work</p>", title: str = "Senior – Strategic Alliances"
) -> str:
    ld = {
        "@type": "JobPosting",
        "title": title,
        "datePosted": "2026-08-18",
        "description": desc,
        "hiringOrganization": "Genpact",
        "industry": "Business Development",
        "jobLocation": [{"address": {"addressCountry": "India"}}],
    }
    return f'<html><script type="application/ld+json">{json.dumps(ld)}</script></html>'


@respx.mock
def test_list_maps_fields() -> None:
    respx.get(LIST).mock(return_value=httpx.Response(200, text=page()))
    jobs = JobviteAdapter(http()).list_jobs("genpactexperience", company="Genpact")
    assert len(jobs) == 3
    j = jobs[0]
    assert j.id == "jobvite:genpactexperience:oMfFAfw0" and j.company == "Genpact"
    assert j.title == "Senior – Strategic Alliances"
    assert j.location == "Bengaluru, India"
    assert j.departments == ["Business Development"]
    assert j.url == "https://jobs.jobvite.com/genpactexperience/job/oMfFAfw0"
    assert j.apply_url == j.url + "/apply" and j.description == "" and j.posted_at is None
    assert jobs[1].location == "3 Locations" and jobs[1].departments == ["Client Services"]


@respx.mock
def test_empty_list_and_foreign_links_skipped() -> None:
    respx.get(LIST).mock(
        return_value=httpx.Response(
            200, text='<article class="jv-page-body"><h2>Open</h2></article>'
        )
    )
    assert JobviteAdapter(http()).list_jobs("genpactexperience") == []
    mixed = (
        page()
        + '<a href="/othercompany/job/zzz">Other</a><a href="/genpactexperience/job/q1"> </a>'
    )
    respx.get(LIST).mock(return_value=httpx.Response(200, text=mixed))
    assert len(JobviteAdapter(http()).list_jobs("genpactexperience")) == 3


@respx.mock
def test_404_and_junk() -> None:
    respx.get("https://jobs.jobvite.com/nope/jobs").mock(return_value=httpx.Response(404))
    with pytest.raises(BoardNotFound):
        JobviteAdapter(http()).list_jobs("nope")
    respx.get(LIST).mock(return_value=httpx.Response(200, text="plain junk"))
    with pytest.raises(AdapterError):
        JobviteAdapter(http()).list_jobs("genpactexperience")


@respx.mock
def test_get_job_reads_description_as_plain_text() -> None:
    a = JobviteAdapter(http())
    ref = a.parse_url("https://jobs.jobvite.com/genpactexperience/job/oMfFAfw0")
    respx.get("https://jobs.jobvite.com/genpactexperience/job/oMfFAfw0").mock(
        return_value=httpx.Response(200, text=detail())
    )
    j = a.get_job(ref)
    assert j.description == "Do great work"
    assert j.company == "Genpact" and j.location == "India"
    assert j.posted_at == "2026-08-18T00:00:00+00:00" and j.departments == ["Business Development"]
    assert a.get_form_schema(ref).readable is False


@respx.mock
def test_get_job_escaped_description_and_missing() -> None:
    a = JobviteAdapter(http())
    ref = a.parse_url("https://jobs.jobvite.com/genpactexperience/job/abc")
    route = respx.get("https://jobs.jobvite.com/genpactexperience/job/abc")
    route.mock(return_value=httpx.Response(200, text=detail("&lt;p&gt;Hi&lt;/p&gt;")))
    assert a.get_job(ref).description == "Hi"
    route.mock(return_value=httpx.Response(200, text="<html></html>"))
    with pytest.raises(AdapterError):
        a.get_job(ref)


def test_urls_and_board_validation() -> None:
    a = JobviteAdapter(http())
    ref = a.parse_url("https://jobs.jobvite.com/genpactexperience/job/oMfFAfw0/apply")
    assert (ref.board, ref.job_id) == ("genpactexperience", "oMfFAfw0")
    assert not a.matches("https://example.com/x/job/1")
    for bad in ("https://jobs.jobvite.com/genpactexperience/jobs", "https://example.com/x/job/1"):
        with pytest.raises(UnsupportedUrl):
            a.parse_url(bad)
    with pytest.raises(AdapterError):
        a.list_jobs("bad/board")

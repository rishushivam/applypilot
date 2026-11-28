import json
from pathlib import Path

import httpx
import pytest
import respx

from applypilot.discovery.base import AdapterError, BoardNotFound, Http, UnsupportedUrl
from applypilot.discovery.trakstar import TrakstarAdapter

FX = Path(__file__).resolve().parents[1] / "fixtures" / "ats"
PUBLIC = lambda _h: ["93.184.216.34"]  # noqa: E731
LIST = "https://1lattice.hire.trakstar.com/jobs"


def http() -> Http:
    return Http(retries=1, sleep=lambda _s: None, resolver=PUBLIC)


def page() -> str:
    return (FX / "trakstar_list.html").read_text()


def detail(desc: str = "&lt;p&gt;Do &lt;b&gt;great&lt;/b&gt; work&lt;/p&gt;") -> str:
    ld = {
        "@type": "JobPosting",
        "title": "Account Manager",
        "description": desc,
        "datePosted": "2026-10-09",
        "jobLocation": {
            "address": {
                "addressLocality": "Mumbai",
                "addressRegion": "Maharashtra",
                "addressCountry": "India",
            }
        },
        "hiringOrganization": {"name": "Lattice Technologies Pvt Ltd"},
    }
    return f'<html><script type="application/ld+json"> {json.dumps(ld)} </script></html>'


@respx.mock
def test_list_maps_fields() -> None:
    respx.get(LIST).mock(return_value=httpx.Response(200, text=page()))
    jobs = TrakstarAdapter(http()).list_jobs("1lattice")
    assert len(jobs) == 3
    j = jobs[0]
    assert j.id == "trakstar:1lattice:fk0zl8p" and j.company == "1Lattice"
    assert j.title == "Account Manager - Business Development (BFSI)"
    assert j.location == "Mumbai, Maharashtra, India"
    assert j.url == "https://1lattice.hire.trakstar.com/jobs/fk0zl8p" and j.apply_url == j.url
    assert j.description == "" and j.remote is None
    assert TrakstarAdapter(http()).list_jobs("1lattice", company="X")[0].company == "X"


@respx.mock
def test_empty_and_malformed_card_skipped() -> None:
    respx.get(LIST).mock(
        return_value=httpx.Response(200, text='<div class="rb-x">No openings</div>')
    )
    assert TrakstarAdapter(http()).list_jobs("1lattice") == []
    bad = page().replace("</div>\n</body>", '<div data-href="/jobs/zzz9/"></div></div>\n</body>')
    respx.get(LIST).mock(return_value=httpx.Response(200, text=bad))
    assert len(TrakstarAdapter(http()).list_jobs("1lattice")) == 3


@respx.mock
def test_404_and_junk() -> None:
    respx.get("https://nope.hire.trakstar.com/jobs").mock(return_value=httpx.Response(404))
    with pytest.raises(BoardNotFound):
        TrakstarAdapter(http()).list_jobs("nope")
    respx.get(LIST).mock(return_value=httpx.Response(200, text="junk"))
    with pytest.raises(AdapterError):
        TrakstarAdapter(http()).list_jobs("1lattice")


@respx.mock
def test_get_job_plain_text_description() -> None:
    a = TrakstarAdapter(http())
    ref = a.parse_url("https://1lattice.hire.trakstar.com/jobs/fk0zl8p/")
    respx.get("https://1lattice.hire.trakstar.com/jobs/fk0zl8p").mock(
        return_value=httpx.Response(200, text=detail())
    )
    j = a.get_job(ref)
    assert j.description == "Do great work"
    assert (
        j.company == "Lattice Technologies Pvt Ltd" and j.location == "Mumbai, Maharashtra, India"
    )
    assert j.posted_at == "2026-10-09T00:00:00+00:00"
    assert a.get_form_schema(ref).readable is False


@respx.mock
def test_get_job_missing() -> None:
    a = TrakstarAdapter(http())
    ref = a.parse_url("https://1lattice.hire.trakstar.com/jobs/gone")
    respx.get("https://1lattice.hire.trakstar.com/jobs/gone").mock(
        return_value=httpx.Response(200, text="<html>no data</html>")
    )
    with pytest.raises(AdapterError):
        a.get_job(ref)


def test_urls_and_board_validation() -> None:
    a = TrakstarAdapter(http())
    ref = a.parse_url("https://1lattice.hire.trakstar.com/jobs/fk0zl8p")
    assert (ref.board, ref.job_id) == ("1lattice", "fk0zl8p")
    assert not a.matches("https://example.com/jobs/abc")
    for bad in ("https://1lattice.hire.trakstar.com/jobs", "https://example.com/jobs/abc"):
        with pytest.raises(UnsupportedUrl):
            a.parse_url(bad)
    with pytest.raises(AdapterError):
        a.list_jobs("bad/board")

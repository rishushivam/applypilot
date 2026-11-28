from pathlib import Path

import httpx
import pytest
import respx

from applypilot.discovery.base import AdapterError, BoardNotFound, Http, UnsupportedUrl
from applypilot.discovery.teamtailor import TeamtailorAdapter

FX = Path(__file__).resolve().parents[1] / "fixtures" / "ats"
PUBLIC = lambda _h: ["93.184.216.34"]  # noqa: E731
FEED = "https://pharmanovia.teamtailor.com/jobs.rss"


def http() -> Http:
    return Http(retries=1, sleep=lambda _s: None, resolver=PUBLIC)


def xml() -> str:
    return (FX / "teamtailor_list.xml").read_text()


@respx.mock
def test_list_maps_fields() -> None:
    respx.get(FEED).mock(return_value=httpx.Response(200, text=xml()))
    jobs = TeamtailorAdapter(http()).list_jobs("pharmanovia", company="Pharmanovia")
    assert len(jobs) == 3
    j = jobs[0]
    assert j.id == "teamtailor:pharmanovia:8631118" and j.company == "Pharmanovia"
    assert j.url.startswith("https://pharmanovia.teamtailor.com/jobs/8631118-")
    assert j.apply_url == j.url
    assert "Mumbai" in j.location and j.departments == ["Business Technology and Analytics"]
    assert j.posted_at == "2026-10-28T13:43:13+00:00"
    assert j.remote is None  # hybrid is not remote
    assert "<" not in j.description and "&lt;" not in j.description
    assert "Master Data Management" in j.description


@respx.mock
def test_company_defaults_to_board_and_fully_remote() -> None:
    body = xml().replace(
        "<remoteStatus>hybrid</remoteStatus>", "<remoteStatus>fully</remoteStatus>", 1
    )
    respx.get(FEED).mock(return_value=httpx.Response(200, text=body))
    jobs = TeamtailorAdapter(http()).list_jobs("pharmanovia")
    assert jobs[0].company == "pharmanovia"
    assert jobs[0].remote is True


@respx.mock
def test_empty_feed_and_malformed_entry_skipped() -> None:
    empty = '<?xml version="1.0"?><rss version="2.0"><channel><title>x</title></channel></rss>'
    respx.get(FEED).mock(return_value=httpx.Response(200, text=empty))
    assert TeamtailorAdapter(http()).list_jobs("pharmanovia") == []
    bad = xml().replace("</channel>", "<item><title>No link</title></item></channel>")
    respx.get(FEED).mock(return_value=httpx.Response(200, text=bad))
    assert len(TeamtailorAdapter(http()).list_jobs("pharmanovia")) == 3


@respx.mock
def test_doctype_and_entity_bomb_rejected() -> None:
    bomb = (
        '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY a "aaaaaaaaaa">'
        '<!ENTITY b "&a;&a;&a;&a;&a;">]><rss version="2.0"><channel>'
        "<item><title>&b;</title></item></channel></rss>"
    )
    respx.get(FEED).mock(return_value=httpx.Response(200, text=bomb))
    with pytest.raises(AdapterError, match="DOCTYPE"):
        TeamtailorAdapter(http()).list_jobs("pharmanovia")


@respx.mock
def test_404_and_junk() -> None:
    respx.get("https://nope.teamtailor.com/jobs.rss").mock(return_value=httpx.Response(404))
    with pytest.raises(BoardNotFound):
        TeamtailorAdapter(http()).list_jobs("nope")
    respx.get(FEED).mock(return_value=httpx.Response(200, text="<html>not a feed"))
    with pytest.raises(AdapterError):
        TeamtailorAdapter(http()).list_jobs("pharmanovia")


def test_urls_and_board_validation() -> None:
    a = TeamtailorAdapter(http())
    url = "https://pharmanovia.teamtailor.com/jobs/8631118-senior-manager"
    assert a.matches(url)
    ref = a.parse_url(url)
    assert (ref.board, ref.job_id) == ("pharmanovia", "8631118")
    assert not a.matches("https://example.com/jobs/1-x")
    for bad in ("https://pharmanovia.teamtailor.com/jobs", "https://example.com/jobs/1-x"):
        with pytest.raises(UnsupportedUrl):
            a.parse_url(bad)
    with pytest.raises(AdapterError):
        a.list_jobs("bad/board")


@respx.mock
def test_get_job_and_form_schema() -> None:
    respx.get(FEED).mock(return_value=httpx.Response(200, text=xml()))
    a = TeamtailorAdapter(http())
    ref = a.parse_url("https://pharmanovia.teamtailor.com/jobs/8631118-x")
    assert a.get_job(ref).title.endswith("(MDM)")
    assert a.get_form_schema(ref).readable is False

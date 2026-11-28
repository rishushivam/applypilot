import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from applypilot.discovery.base import AdapterError, BoardNotFound, Http, JobRef, UnsupportedUrl
from applypilot.discovery.recruitee import RecruiteeAdapter

FX = Path(__file__).resolve().parents[1] / "fixtures" / "ats"
PUBLIC = lambda _h: ["93.184.216.34"]  # noqa: E731  (tests never touch DNS)


def fx(name: str) -> Any:
    return json.loads((FX / name).read_text())


def http(retries: int = 1) -> Http:
    return Http(retries=retries, sleep=lambda _s: None, resolver=PUBLIC)


API = "https://acme.recruitee.com/api/offers/"


@respx.mock
def test_list_maps_fields() -> None:
    respx.get(API).mock(return_value=httpx.Response(200, json=fx("recruitee_list.json")))
    jobs = RecruiteeAdapter(http()).list_jobs("acme")
    raw = fx("recruitee_list.json")["offers"][0]
    assert len(jobs) == 3
    j = jobs[0]
    assert j.id == f"recruitee:acme:{raw['slug']}" and j.job_id == raw["slug"]
    assert j.company == "Infopro Learning" and j.title == raw["title"].strip()
    assert j.location == "Princeton, New Jersey, United States"
    assert j.url == raw["careers_url"] and j.apply_url == raw["careers_apply_url"]
    assert j.remote is False
    assert j.posted_at == "2026-10-27T18:08:43+00:00"
    assert (j.salary_min, j.salary_max, j.salary_currency) == (80000, 120000, "USD")
    assert jobs[1].salary_min is None and jobs[1].salary_currency is None


@respx.mock
def test_company_argument_wins() -> None:
    respx.get(API).mock(return_value=httpx.Response(200, json=fx("recruitee_list.json")))
    assert RecruiteeAdapter(http()).list_jobs("acme", company="Mine")[0].company == "Mine"


@respx.mock
def test_description_is_plain_text() -> None:
    offer = {
        "slug": "x",
        "title": "T",
        "description": "<h4>Role</h4><p>Build <b>it</b></p><script>x()</script>​",
        "requirements": "<ul><li>Python</li></ul>",
    }
    respx.get(API).mock(return_value=httpx.Response(200, json={"offers": [offer]}))
    d = RecruiteeAdapter(http()).list_jobs("acme")[0].description
    assert "Build it" in d and "Python" in d
    assert "<" not in d and "​" not in d and "x()" not in d


@respx.mock
def test_salary_only_when_yearly() -> None:
    offer = {
        "slug": "x",
        "title": "T",
        "salary": {"min": "30", "max": "40", "period": "hour", "currency": "EUR"},
    }
    respx.get(API).mock(return_value=httpx.Response(200, json={"offers": [offer]}))
    j = RecruiteeAdapter(http()).list_jobs("acme")[0]
    assert (j.salary_min, j.salary_max, j.salary_currency) == (None, None, None)


@respx.mock
def test_remote_flag_values() -> None:
    offers = [
        {"slug": "a", "title": "a", "remote": True},
        {"slug": "b", "title": "b", "remote": False, "hybrid": True},
        {"slug": "c", "title": "c", "remote": False, "on_site": True},
        {"slug": "d", "title": "d"},
    ]
    respx.get(API).mock(return_value=httpx.Response(200, json={"offers": offers}))
    assert [j.remote for j in RecruiteeAdapter(http()).list_jobs("acme")] == [
        True,
        False,
        False,
        None,
    ]


@respx.mock
def test_empty_and_malformed() -> None:
    respx.get(API).mock(return_value=httpx.Response(200, json={"offers": []}))
    assert RecruiteeAdapter(http()).list_jobs("acme") == []
    data = {"offers": ["junk", {"title": "no slug"}, {"slug": "ok", "title": "Fine"}]}
    respx.get(API).mock(return_value=httpx.Response(200, json=data))
    assert [j.job_id for j in RecruiteeAdapter(http()).list_jobs("acme")] == ["ok"]


@respx.mock
def test_404_and_non_json() -> None:
    respx.get(API).mock(return_value=httpx.Response(404))
    with pytest.raises(BoardNotFound):
        RecruiteeAdapter(http()).list_jobs("acme")
    respx.get(API).mock(return_value=httpx.Response(200, text="<html>x</html>"))
    with pytest.raises(AdapterError):
        RecruiteeAdapter(http()).list_jobs("acme")


def test_invalid_board_rejected() -> None:
    with pytest.raises(AdapterError):
        RecruiteeAdapter(http()).list_jobs("a/b")


@respx.mock
def test_get_job_finds_by_slug() -> None:
    respx.get(API).mock(return_value=httpx.Response(200, json=fx("recruitee_list.json")))
    slug = fx("recruitee_list.json")["offers"][1]["slug"]
    job = RecruiteeAdapter(http()).get_job(JobRef(ats="recruitee", board="acme", job_id=slug))
    assert job.job_id == slug


def test_matches_and_parse_url() -> None:
    a = RecruiteeAdapter(http())
    url = "https://acme.recruitee.com/o/senior-engineer"
    assert a.matches(url) and not a.matches("https://example.com/o/x")
    assert not a.matches("https://www.recruitee.com/o/x")
    ref = a.parse_url(url)
    assert (ref.ats, ref.board, ref.job_id) == ("recruitee", "acme", "senior-engineer")
    for bad in (
        "https://acme.recruitee.com/",
        "https://www.recruitee.com/o/x",
        "https://evil.com/o/x",
    ):
        with pytest.raises(UnsupportedUrl):
            a.parse_url(bad)


def test_form_schema_unreadable() -> None:
    ref = JobRef(ats="recruitee", board="acme", job_id="x")
    assert RecruiteeAdapter(http()).get_form_schema(ref).readable is False

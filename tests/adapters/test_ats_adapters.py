import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from applypilot.discovery.ashby import AshbyAdapter
from applypilot.discovery.base import (
    AdapterError,
    BoardNotFound,
    Http,
    JobRef,
    UnsupportedUrl,
)
from applypilot.discovery.greenhouse import GreenhouseAdapter
from applypilot.discovery.lever import LeverAdapter
from applypilot.discovery.registry import adapter_for, detect_adapter

FX = Path(__file__).resolve().parents[1] / "fixtures" / "ats"


def fx(name: str) -> Any:
    return json.loads((FX / name).read_text())


PUBLIC = lambda _h: ["93.184.216.34"]  # noqa: E731  (tests never touch DNS)


def http(retries: int = 2) -> Http:
    return Http(retries=retries, sleep=lambda _s: None, resolver=PUBLIC)


GH = "https://boards-api.greenhouse.io/v1/boards"
LV = "https://api.lever.co/v0/postings"
AS = "https://api.ashbyhq.com/posting-api/job-board"

# ---- Greenhouse ----------------------------------------------------------------------------------


@respx.mock
def test_greenhouse_list_maps_fields_and_unescapes_html() -> None:
    route = respx.get(f"{GH}/stripe/jobs").mock(
        return_value=httpx.Response(200, json=fx("greenhouse_list.json"))
    )
    jobs = GreenhouseAdapter(http()).list_jobs("stripe", company="Stripe")
    assert route.calls[0].request.url.params["content"] == "true"
    assert len(jobs) == 3
    j = jobs[0]
    assert j.id == "greenhouse:stripe:8172510" and j.company == "Stripe"
    assert j.title == "Abuse Investigator" and j.location.startswith("Seattle")
    assert j.apply_url == "https://boards.greenhouse.io/stripe/jobs/8172510"
    assert j.url.startswith("https://stripe.com/")
    assert "&lt;" not in j.description and "<h2>" not in j.description
    assert "Who we are" in j.description
    # last update, not first_published (2026-09-09): evergreen reqs keep an old first_published
    assert j.posted_at and j.posted_at.startswith("2026-10-22")
    assert j.departments


@respx.mock
def test_greenhouse_company_falls_back_to_company_name_then_board() -> None:
    respx.get(f"{GH}/stripe/jobs").mock(
        return_value=httpx.Response(200, json=fx("greenhouse_list.json"))
    )
    assert GreenhouseAdapter(http()).list_jobs("stripe")[0].company == "Stripe"


@respx.mock
def test_greenhouse_get_job() -> None:
    respx.get(f"{GH}/stripe/jobs/8172510").mock(
        return_value=httpx.Response(200, json=fx("greenhouse_job_questions.json"))
    )
    job = GreenhouseAdapter(http()).get_job(
        JobRef(ats="greenhouse", board="stripe", job_id="8172510")
    )
    assert job.job_id == "8172510" and job.description


@respx.mock
def test_greenhouse_form_schema_from_questions_fixture() -> None:
    route = respx.get(f"{GH}/stripe/jobs/8172510").mock(
        return_value=httpx.Response(200, json=fx("greenhouse_job_questions.json"))
    )
    ref = JobRef(ats="greenhouse", board="stripe", job_id="8172510")
    schema = GreenhouseAdapter(http()).get_form_schema(ref)
    assert route.calls[0].request.url.params["questions"] == "true"
    assert schema.readable
    by = {f.name: f for f in schema.fields}
    assert by["first_name"].type == "text" and by["first_name"].required
    assert by["resume"].type == "file" and not by["resume"].required
    assert by["resume_text"].type == "textarea"
    country = by["question_68935509"]
    assert country.type == "single_select" and len(country.options) == 31
    assert by["question_68935510[]"].type == "multi_select"
    assert by["latitude"].type == "hidden" and by["latitude"].section == "location"
    # self-identification questions are flagged so only FixedAnswers may fill them
    comp = [f for f in schema.fields if f.section == "compliance"]
    assert comp and all(f.sensitive for f in comp)
    assert not any(f.sensitive for f in schema.fields if f.section == "application")


@respx.mock
def test_greenhouse_unknown_field_type_is_marked_unknown() -> None:
    body = fx("greenhouse_job_questions.json")
    body["questions"][0]["fields"][0]["type"] = "input_telepathy"
    respx.get(f"{GH}/stripe/jobs/1").mock(return_value=httpx.Response(200, json=body))
    schema = GreenhouseAdapter(http()).get_form_schema(
        JobRef(ats="greenhouse", board="stripe", job_id="1")
    )
    assert schema.fields[0].type == "unknown"


@pytest.mark.parametrize(
    ("url", "board", "job_id"),
    [
        ("https://boards.greenhouse.io/stripe/jobs/8172510", "stripe", "8172510"),
        ("https://job-boards.greenhouse.io/stripe/jobs/8172510?gh_src=x", "stripe", "8172510"),
        ("https://boards.greenhouse.io/embed/job_app?for=stripe&token=77", "stripe", "77"),
    ],
)
def test_greenhouse_parse_url(url: str, board: str, job_id: str) -> None:
    ref = GreenhouseAdapter(http()).parse_url(url)
    assert (ref.board, ref.job_id) == (board, job_id)


def test_greenhouse_rejects_foreign_urls() -> None:
    a = GreenhouseAdapter(http())
    assert not a.matches("https://stripe.com/jobs/search?gh_jid=1")
    with pytest.raises(UnsupportedUrl):
        a.parse_url("https://stripe.com/jobs/search?gh_jid=1")
    with pytest.raises(UnsupportedUrl):
        a.parse_url("https://boards.greenhouse.io/stripe")


@respx.mock
def test_greenhouse_unexpected_shape_raises() -> None:
    respx.get(f"{GH}/x/jobs").mock(return_value=httpx.Response(200, json={"nope": 1}))
    with pytest.raises(AdapterError):
        GreenhouseAdapter(http()).list_jobs("x")


@respx.mock
def test_greenhouse_empty_board_is_empty_list() -> None:
    respx.get(f"{GH}/x/jobs").mock(return_value=httpx.Response(200, json={"jobs": []}))
    assert GreenhouseAdapter(http()).list_jobs("x") == []


# ---- Lever ---------------------------------------------------------------------------------------


@respx.mock
def test_lever_list_maps_fields() -> None:
    route = respx.get(f"{LV}/spotify").mock(
        return_value=httpx.Response(200, json=fx("lever_list.json"))
    )
    jobs = LeverAdapter(http()).list_jobs("spotify", company="Spotify")
    p = route.calls[0].request.url.params
    assert p["mode"] == "json" and p["limit"] == "100" and p["skip"] == "0"
    assert len(jobs) == 3
    j = jobs[0]
    assert j.id.startswith("lever:spotify:") and j.company == "Spotify"
    assert j.title and j.location and j.url.startswith("https://jobs.lever.co/spotify/")
    assert j.posted_at and j.posted_at.startswith("20")
    assert "What You'll Do" in j.description  # lists are appended
    assert j.remote in (True, False, None)


@respx.mock
def test_lever_paginates_until_short_page() -> None:
    page = [{"id": f"00000000-0000-0000-0000-{i:012d}", "text": f"Job {i}"} for i in range(100)]
    tail = [{"id": "11111111-1111-1111-1111-111111111111", "text": "Last"}]
    route = respx.get(f"{LV}/big").mock(
        side_effect=[httpx.Response(200, json=page), httpx.Response(200, json=tail)]
    )
    jobs = LeverAdapter(http()).list_jobs("big")
    assert len(jobs) == 101
    assert [c.request.url.params["skip"] for c in route.calls] == ["0", "100"]


@respx.mock
def test_lever_eu_region_uses_eu_host() -> None:
    respx.get("https://api.eu.lever.co/v0/postings/acme").mock(
        return_value=httpx.Response(200, json=[])
    )
    assert LeverAdapter(http(), region="eu").list_jobs("acme") == []


@respx.mock
def test_lever_salary_only_when_yearly() -> None:
    base = {"id": "22222222-2222-2222-2222-222222222222", "text": "Eng", "categories": {}}
    yearly = {
        **base,
        "salaryRange": {
            "min": 100000,
            "max": 150000,
            "currency": "USD",
            "interval": "per-year-salary",
        },
    }
    hourly = {
        **base,
        "salaryRange": {"min": 50, "max": 70, "currency": "USD", "interval": "per-hour-wage"},
    }
    respx.get(f"{LV}/a").mock(return_value=httpx.Response(200, json=[yearly]))
    respx.get(f"{LV}/b").mock(return_value=httpx.Response(200, json=[hourly]))
    y = LeverAdapter(http()).list_jobs("a")[0]
    h = LeverAdapter(http()).list_jobs("b")[0]
    assert (y.salary_min, y.salary_max, y.salary_currency) == (100000, 150000, "USD")
    assert (h.salary_min, h.salary_max, h.salary_currency) == (None, None, None)


@respx.mock
def test_lever_get_job_and_unreadable_form() -> None:
    one = fx("lever_list.json")[0]
    respx.get(f"{LV}/spotify/{one['id']}").mock(return_value=httpx.Response(200, json=one))
    a = LeverAdapter(http())
    ref = JobRef(ats="lever", board="spotify", job_id=one["id"])
    assert a.get_job(ref).job_id == one["id"]
    schema = a.get_form_schema(ref)
    assert schema.readable is False and schema.fields == [] and "browser" in schema.note


def test_lever_parse_url_and_region() -> None:
    a = LeverAdapter(http())
    ref = a.parse_url("https://jobs.lever.co/spotify/2a55d6c9-c564-443a-be3e-a3851db5a93b/apply")
    assert (ref.board, ref.job_id, ref.region) == (
        "spotify",
        "2a55d6c9-c564-443a-be3e-a3851db5a93b",
        "global",
    )
    eu = a.parse_url("https://jobs.eu.lever.co/acme/2a55d6c9-c564-443a-be3e-a3851db5a93b")
    assert eu.region == "eu"
    with pytest.raises(UnsupportedUrl):
        a.parse_url("https://jobs.lever.co/spotify")


@respx.mock
def test_lever_unexpected_shape_raises() -> None:
    respx.get(f"{LV}/x").mock(return_value=httpx.Response(200, json={"jobs": []}))
    with pytest.raises(AdapterError):
        LeverAdapter(http()).list_jobs("x")


# ---- Ashby ---------------------------------------------------------------------------------------


@respx.mock
def test_ashby_list_maps_fields_and_salary() -> None:
    route = respx.get(f"{AS}/Ashby").mock(
        return_value=httpx.Response(200, json=fx("ashby_list.json"))
    )
    jobs = AshbyAdapter(http()).list_jobs("Ashby", company="Ashby")
    assert route.calls[0].request.url.params["includeCompensation"] == "true"
    assert len(jobs) == 4
    j = jobs[0]
    assert j.id == "ashby:ashby:7458d4e9-da2e-47bd-98cb-adfda43d42b2"
    assert j.title == "Engineering Manager - EU" and j.remote is True
    assert j.url.startswith("https://jobs.ashbyhq.com/ashby/")
    assert j.departments[0] == "Engineering"
    assert j.description and "<p" not in j.description


@respx.mock
def test_ashby_skips_unlisted_and_derives_id_from_url_when_missing() -> None:
    uid = "33333333-3333-3333-3333-333333333333"
    body = {
        "jobs": [
            {
                "title": "Hidden",
                "isListed": False,
                "id": "x",
                "jobUrl": "https://jobs.ashbyhq.com/b/x",
            },
            {"title": "NoId", "isListed": True, "jobUrl": f"https://jobs.ashbyhq.com/b/{uid}"},
            {"title": "Nothing", "isListed": True},
        ]
    }
    respx.get(f"{AS}/b").mock(return_value=httpx.Response(200, json=body))
    jobs = AshbyAdapter(http()).list_jobs("b")
    assert [j.title for j in jobs] == ["NoId"] and jobs[0].job_id == uid


@respx.mock
def test_ashby_salary_requires_yearly_salary_component() -> None:
    comp = {
        "compensationTiers": [
            {
                "components": [
                    {
                        "compensationType": "Bonus",
                        "interval": "1 YEAR",
                        "currencyCode": "USD",
                        "minValue": 1,
                        "maxValue": 2,
                    },
                    {
                        "compensationType": "Salary",
                        "interval": "1 YEAR",
                        "currencyCode": "USD",
                        "minValue": 120000,
                        "maxValue": 160000,
                    },
                ]
            }
        ]
    }
    monthly = {"compensationTiers": [{"components": [
        {"compensationType": "Salary", "interval": "1 MONTH", "currencyCode": "USD", "minValue": 9000, "maxValue": 10000}
    ]}]}  # fmt: skip
    uid1, uid2 = "44444444-4444-4444-4444-444444444444", "55555555-5555-5555-5555-555555555555"
    body = {"jobs": [
        {"id": uid1, "title": "A", "compensation": comp},
        {"id": uid2, "title": "B", "compensation": monthly},
    ]}  # fmt: skip
    respx.get(f"{AS}/b").mock(return_value=httpx.Response(200, json=body))
    a, b = AshbyAdapter(http()).list_jobs("b")
    assert (a.salary_min, a.salary_max, a.salary_currency) == (120000, 160000, "USD")
    assert (b.salary_min, b.salary_max) == (None, None)


@respx.mock
def test_ashby_get_job_by_listing_and_missing() -> None:
    respx.get(f"{AS}/Ashby").mock(return_value=httpx.Response(200, json=fx("ashby_list.json")))
    a = AshbyAdapter(http())
    ok = a.get_job(
        JobRef(ats="ashby", board="Ashby", job_id="7458d4e9-da2e-47bd-98cb-adfda43d42b2")
    )
    assert ok.title == "Engineering Manager - EU"
    with pytest.raises(AdapterError, match="not found"):
        a.get_job(JobRef(ats="ashby", board="Ashby", job_id="00000000-0000-0000-0000-000000000000"))


def test_ashby_parse_url_and_unreadable_form() -> None:
    a = AshbyAdapter(http())
    ref = a.parse_url(
        "https://jobs.ashbyhq.com/Ashby/7458D4E9-DA2E-47BD-98CB-ADFDA43D42B2/application"
    )
    assert ref.board == "Ashby" and ref.job_id == "7458d4e9-da2e-47bd-98cb-adfda43d42b2"
    schema = a.get_form_schema(ref)
    assert schema.readable is False
    with pytest.raises(UnsupportedUrl):
        a.parse_url("https://jobs.ashbyhq.com/Ashby")


# ---- Http helper and registry --------------------------------------------------------------------


@respx.mock
def test_404_is_board_not_found() -> None:
    respx.get(f"{GH}/nope/jobs").mock(return_value=httpx.Response(404))
    with pytest.raises(BoardNotFound):
        GreenhouseAdapter(http()).list_jobs("nope")


@respx.mock
def test_retries_429_then_succeeds_and_honours_retry_after() -> None:
    sleeps: list[float] = []
    route = respx.get(f"{GH}/x/jobs").mock(
        side_effect=[
            httpx.Response(429, headers={"retry-after": "3"}),
            httpx.Response(200, json={"jobs": []}),
        ]
    )
    h = Http(sleep=sleeps.append, resolver=PUBLIC)
    assert GreenhouseAdapter(h).list_jobs("x") == []
    assert route.call_count == 2 and sleeps == [3.0]


@respx.mock
def test_gives_up_after_retries_on_5xx() -> None:
    route = respx.get(f"{GH}/x/jobs").mock(return_value=httpx.Response(503))
    with pytest.raises(AdapterError, match="giving up"):
        GreenhouseAdapter(http(retries=2)).list_jobs("x")
    assert route.call_count == 3


@respx.mock
def test_network_error_is_retried_then_raised() -> None:
    respx.get(f"{GH}/x/jobs").mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(AdapterError, match="ConnectError"):
        GreenhouseAdapter(http(retries=1)).list_jobs("x")


@respx.mock
def test_client_error_and_bad_json_raise_without_retry() -> None:
    r403 = respx.get(f"{GH}/a/jobs").mock(return_value=httpx.Response(403))
    with pytest.raises(AdapterError, match="403"):
        GreenhouseAdapter(http()).list_jobs("a")
    assert r403.call_count == 1
    respx.get(f"{GH}/b/jobs").mock(return_value=httpx.Response(200, content=b"<html>not json"))
    with pytest.raises(AdapterError, match="invalid JSON"):
        GreenhouseAdapter(http()).list_jobs("b")


def test_registry_detects_by_url_and_builds_by_name() -> None:
    adapter, ref = detect_adapter(
        "https://jobs.eu.lever.co/acme/2a55d6c9-c564-443a-be3e-a3851db5a93b"
    )
    assert adapter.ats == "lever" and ref.region == "eu"
    adapter, ref = detect_adapter("https://boards.greenhouse.io/stripe/jobs/1")
    assert adapter.ats == "greenhouse"
    with pytest.raises(UnsupportedUrl):
        detect_adapter("https://example.com/careers/1")
    with pytest.raises(AdapterError):
        adapter_for("taleo")  # a platform we do not read
    assert adapter_for("ashby").ats == "ashby"


JOB_LINKS = {
    "workable": "https://apply.workable.com/huggingface/j/DB4D7C0EC8/",
    "smartrecruiters": "https://jobs.smartrecruiters.com/WNSGlobalServices144/744000158449651-lead",
    "recruitee": "https://bunq.recruitee.com/o/support-experience-lead",
    "breezy": "https://atlasprimary.breezy.hr/p/da464d516375-account-manager",
    "pinpoint": "https://tradingtechnologies.pinpointhq.com/en/postings/23c7e89d-d51f-4b19-a173-b5264615b433",
    "bamboohr": "https://turium.bamboohr.com/careers/220",
    "teamtailor": "https://pharmanovia.teamtailor.com/jobs/8631118-senior-manager-mdm",
    "freshteam": "https://remotestar-team.freshteam.com/jobs/R_3d9D_PtSW1/agentic-ai-engineer",
    "manatal": "https://www.careers-page.com/aqilea/job/W396XVWW",
    "rippling": "https://ats.rippling.com/rippling/jobs/ef0b7266-678c-4a23-a439-1a5e7362b604",
    "workday": "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite/job/Israel-Yokneam/Role_JR2021981",
    "oracle": "https://hcbt.fa.em2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX/job/272679",
    "zohorecruit": "https://thanal.zohorecruit.in/jobs/Careers/123307000011885135",
    "jobvite": "https://jobs.jobvite.com/genpactexperience/job/oMfFAfw0",
    "trakstar": "https://1lattice.hire.trakstar.com/jobs/fk0zl8p",
}


@pytest.mark.parametrize(("ats", "url"), list(JOB_LINKS.items()))
def test_every_added_platform_is_recognised_from_a_pasted_job_link(ats: str, url: str) -> None:
    adapter, ref = detect_adapter(url)
    assert adapter.ats == ats and ref.ats == ats and ref.board and ref.job_id


def test_only_the_three_form_fillers_are_marked_fillable() -> None:
    from applypilot.discovery.registry import ADAPTERS, FILLABLE

    assert set(FILLABLE) == {"greenhouse", "lever", "ashby"} and set(FILLABLE) <= set(ADAPTERS)
    for ats in set(ADAPTERS) - set(FILLABLE):
        ref = JobRef(ats=ats, board="x", job_id="1")
        assert adapter_for(ats).get_form_schema(ref).readable is False


def test_job_id_and_content_hash_are_stable_and_change_with_content() -> None:
    from applypilot.discovery.base import JobPosting

    base: dict[str, Any] = {
        "id": "a:b:1", "ats": "a", "board": "b", "job_id": "1",
        "company": "Co", "title": "Eng", "description": "Do   things",
    }  # fmt: skip
    a, b = JobPosting(**base), JobPosting(**{**base, "description": "do things"})
    assert a.content_hash == b.content_hash  # whitespace and case do not matter
    assert a.content_hash != JobPosting(**{**base, "title": "Senior Eng"}).content_hash


# ---- review/QA findings (step 1 gate) -----------------------------------------------------------


@respx.mock
@pytest.mark.parametrize("board", ["../x", "a/b", "a?b=c", "a b", "", "-x", "a" * 101, "a#b"])
def test_hostile_board_names_never_reach_the_network(board: str) -> None:
    route = respx.route().mock(return_value=httpx.Response(200, json={"jobs": []}))
    for adapter, ref in (
        (GreenhouseAdapter(http()), JobRef(ats="greenhouse", board=board, job_id="1")),
        (LeverAdapter(http()), JobRef(ats="lever", board=board, job_id="1")),
        (AshbyAdapter(http()), JobRef(ats="ashby", board=board, job_id="1")),
    ):
        with pytest.raises(AdapterError, match="invalid board"):
            adapter.list_jobs(board)
        with pytest.raises(AdapterError, match="invalid board"):
            adapter.get_job(ref)
        with pytest.raises(AdapterError, match="invalid board"):
            adapter.get_form_schema(ref) if ref.ats == "greenhouse" else adapter.get_job(ref)
    assert route.call_count == 0


@respx.mock
def test_a_malformed_item_is_skipped_not_fatal_for_all_three_adapters() -> None:
    gh = fx("greenhouse_list.json")
    gh["jobs"].insert(1, "garbage")
    gh["jobs"].insert(2, {"id": 5, "title": None, "location": ["not", "a", "dict"], "content": 7})
    respx.get(f"{GH}/stripe/jobs").mock(return_value=httpx.Response(200, json=gh))
    lv = fx("lever_list.json")
    lv.insert(0, 42)
    lv.insert(1, {"id": "x", "text": "t", "createdAt": "not-a-number", "lists": "oops"})
    respx.get(f"{LV}/spotify").mock(return_value=httpx.Response(200, json=lv))
    ab = fx("ashby_list.json")
    ab["jobs"].insert(0, None)
    respx.get(f"{AS}/Ashby").mock(return_value=httpx.Response(200, json=ab))
    assert len(GreenhouseAdapter(http()).list_jobs("stripe")) >= 3
    assert len(LeverAdapter(http()).list_jobs("spotify")) >= 3
    assert len(AshbyAdapter(http()).list_jobs("Ashby")) == 4  # None skipped, the 4 good ones kept


@respx.mock
def test_response_size_cap_is_enforced_while_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    import applypilot.discovery.base as base

    monkeypatch.setattr(base, "MAX_BYTES", 1000)
    respx.get(f"{GH}/big/jobs").mock(
        return_value=httpx.Response(200, content=b'{"jobs": [' + b"1," * 2000 + b"1]}")
    )
    with pytest.raises(AdapterError, match="exceeds"):
        GreenhouseAdapter(http()).list_jobs("big")


def test_lever_accepts_uppercase_ids_and_normalises_them() -> None:
    ref = LeverAdapter(http()).parse_url(
        "https://jobs.lever.co/spotify/2A55D6C9-C564-443A-BE3E-A3851DB5A93B"
    )
    assert ref.job_id == "2a55d6c9-c564-443a-be3e-a3851db5a93b"


def test_greenhouse_eu_boards_are_refused_clearly_not_sent_to_the_wrong_host() -> None:
    a = GreenhouseAdapter(http())
    assert a.matches("https://boards.eu.greenhouse.io/acme/jobs/55")
    with pytest.raises(UnsupportedUrl, match="EU boards"):
        a.parse_url("https://boards.eu.greenhouse.io/acme/jobs/55")


# ---- link-intake fetch limits ---------------------------------------------------------------------


def test_a_slow_trickle_cannot_hold_a_page_fetch_open() -> None:
    import httpx

    now = [0.0]

    class Trickle(httpx.SyncByteStream):
        def __iter__(self) -> Any:
            for _ in range(10):
                now[0] += 15.0  # each chunk arrives 15 s after the last
                yield b"x"

    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, stream=Trickle(), headers={"content-type": "text/html"})
        )
    )
    http = Http(
        client=client,
        allowed_hosts=None,
        resolver=lambda h: ["93.184.216.34"],
        retries=0,
        clock=lambda: now[0],
    )
    with pytest.raises(AdapterError, match="took longer"):
        http.get_page("https://slow.example/")
    assert now[0] < 100  # it gave up after ~3 chunks, not after all ten


def test_page_fetch_returns_the_rate_limited_page_instead_of_raising() -> None:
    import httpx

    client = httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(429, text="slow down"))
    )
    http = Http(
        client=client,
        allowed_hosts=None,
        resolver=lambda h: ["93.184.216.34"],
        retries=1,
        sleep=lambda s: None,
    )
    page = http.get_page("https://x.example/")
    assert page.status == 429 and page.text == "slow down"


def test_link_intake_does_not_trust_proxy_environment_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    import httpx

    seen: list[bool] = []
    real = httpx.Client

    def spy(*a: Any, **kw: Any) -> Any:
        seen.append(kw.get("trust_env", True))
        return real(*a, **kw)

    monkeypatch.setattr(httpx, "Client", spy)
    Http(allowed_hosts=None, allow_http=True, trust_env=False)
    Http()
    assert seen == [False, True]


# ---- step 3.5: the checked address is the connected address ---------------------------------------


class _Recorder(httpx.BaseTransport):
    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        return httpx.Response(200, text="ok")


def test_pinned_transport_connects_to_the_verified_address_with_the_original_name() -> None:
    from applypilot.discovery.base import PinnedTransport

    answers = [["93.184.216.34"]]
    inner = _Recorder()
    client = httpx.Client(transport=PinnedTransport(inner, lambda h: answers[0]))
    client.get("https://jobs.example.com:8443/a?x=1")
    sent = inner.seen[0]
    assert sent.url.host == "93.184.216.34" and sent.url.port == 8443 and sent.url.path == "/a"
    assert sent.headers["host"] == "jobs.example.com:8443"
    assert sent.extensions["sni_hostname"] == "jobs.example.com"
    answers[0] = ["10.0.0.9"]  # DNS now lies: the next request is refused, not redirected inward
    with pytest.raises(httpx.ConnectError, match="non-public"):
        client.get("https://jobs.example.com/b")
    assert len(inner.seen) == 1


@pytest.mark.parametrize(
    "answer",
    [["127.0.0.1"], ["169.254.169.254"], ["93.184.216.34", "192.168.1.5"], ["fd00::1"], []],
)
def test_pinned_transport_refuses_any_non_public_answer(answer: list[str]) -> None:
    from applypilot.discovery.base import PinnedTransport

    inner = _Recorder()
    client = httpx.Client(transport=PinnedTransport(inner, lambda h: answer))
    with pytest.raises(httpx.ConnectError):
        client.get("https://x.example/")
    assert inner.seen == []


def test_pinned_transport_handles_ip_literals_and_resolver_errors() -> None:
    from applypilot.discovery.base import PinnedTransport

    def boom(h: str) -> list[str]:
        raise OSError("nxdomain")

    inner = _Recorder()
    with pytest.raises(httpx.ConnectError, match="cannot resolve"):
        httpx.Client(transport=PinnedTransport(inner, boom)).get("https://nope.example/")
    with pytest.raises(httpx.ConnectError, match="non-public"):
        httpx.Client(transport=PinnedTransport(inner, boom)).get("http://127.0.0.1:9/")
    httpx.Client(transport=PinnedTransport(inner, boom)).get("https://93.184.216.34/ok")
    assert inner.seen[0].url.host == "93.184.216.34"


def test_link_intake_clients_are_pinned_and_ats_clients_are_not() -> None:
    from applypilot.discovery.base import PinnedTransport

    intake = Http(allowed_hosts=None, allow_http=True, trust_env=False)
    assert isinstance(intake._client._transport, PinnedTransport)
    assert not isinstance(Http()._client._transport, PinnedTransport)

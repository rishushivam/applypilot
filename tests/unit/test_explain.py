"""Why a job matches: points built from the stored score, the posting and the user's own
preferences. No model is called, and nothing is said that the posting does not support."""

import json
from datetime import UTC, datetime
from typing import Any

from applypilot.discovery.base import JobPosting
from applypilot.discovery.targets import SearchCriteria
from applypilot.scoring.explain import explain_job

NOW = datetime(2026, 10, 29, tzinfo=UTC)


def post(**over: Any) -> JobPosting:
    base: dict[str, Any] = {
        "id": "greenhouse:acme:1", "ats": "greenhouse", "board": "acme", "job_id": "1",
        "company": "Acme", "title": "Senior Backend Engineer", "location": "Bengaluru, India",
        "description": "Build payment services in Python, Redis and Kafka.",
        "posted_at": "2026-10-19T00:00:00Z",
    }  # fmt: skip
    base.update(over)
    return JobPosting(**base)


def kinds(e: Any) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {"match": [], "mismatch": [], "note": []}
    for p in e.points:
        out[p.kind].append(p.text)
    return out


DETAIL = json.dumps(
    {
        "dimensions": [
            {"name": "role_fit", "position": 0.9, "label": "Excellent match: exactly the kind of role", "flag": "red"},
            {"name": "skills", "position": 0.2, "label": "Weak: most required skills are missing", "flag": "red"},
            {"name": "seniority", "position": 0.5, "label": "Stretch: above the level", "flag": "red"},
        ],
        "dealbreaker_details": [
            {"text": "requires on-site work in the US", "triggered": True},
            {"text": "requires a clearance", "triggered": False},
        ],
    }
)  # fmt: skip


def test_the_model_verdict_is_coloured_by_its_level_not_by_its_confidence_flag() -> None:
    e = explain_job(post(), SearchCriteria(), [], DETAIL, now=NOW)
    k = kinds(e)
    assert "Role fit: Excellent match" in k["match"]  # its stored flag says "red": irrelevant
    assert "Skills: Weak" in k["mismatch"] and "Seniority: Stretch" in k["note"]
    assert "Dealbreaker: requires on-site work in the US" in k["mismatch"]
    assert not any("clearance" in t for t in sum(k.values(), []))  # an untriggered one is silent
    assert e.headline_match.startswith("Role fit") and e.headline_mismatch.startswith("Skills")


def test_preferences_are_checked_against_the_posting_itself() -> None:
    s = SearchCriteria(
        roles=["backend engineer"], seniority=["mid", "senior"], locations=["Bengaluru", "remote"],
        tech_stack=["Python", "Go", "Kafka"], work_modes=["hybrid"], max_posting_age_days=60,
    )  # fmt: skip
    k = kinds(explain_job(post(), s, ["Redis", "Java", "C"], now=NOW))
    assert "Title fits your target role 'backend engineer'" in k["match"]
    assert "Level looks like senior, which you accept" in k["match"]
    assert "Location fits: Bengaluru" in k["match"]
    assert "Your preferred stack appears: Python, Kafka" in k["match"]
    assert "Preferred but not mentioned: Go" in k["note"]
    assert "Skills from your profile it mentions: Redis" in k["match"]  # "C" is too short to trust
    assert "The posting does not say remote, hybrid or on-site" in k["note"]
    assert "Posted 10 days ago" in k["note"]


def test_mismatches_are_named_not_hidden() -> None:
    s = SearchCriteria(
        roles=["data scientist"], seniority=["junior"], locations=["Pune"], work_modes=["remote"],
        min_salary=5_000_000, salary_currency="INR", max_posting_age_days=5,
    )  # fmt: skip
    p = post(location="Pune (Hybrid)", salary_max=3_000_000, salary_currency="INR")
    k = kinds(explain_job(p, s, [], now=NOW))
    assert "Title is not one of your target roles" in k["mismatch"]
    assert "Level looks like senior, outside ['junior']" in k["mismatch"]
    assert "Work mode is hybrid" in k["mismatch"]
    assert any(t.startswith("Listed pay tops out at 3,000,000") for t in k["mismatch"])
    assert "Posted 10 days ago" in k["mismatch"]  # older than the limit


def test_unknowns_are_notes_never_matches_or_mismatches() -> None:
    s = SearchCriteria(locations=["Pune"], min_salary=1, salary_currency="INR")
    k = kinds(explain_job(post(location="", posted_at=None), s, [], now=NOW))
    assert k["note"] == ["The posting does not state a location", "No salary listed"]
    assert k["match"] == [] and k["mismatch"] == []


def test_a_skipped_job_says_why_and_bad_or_missing_scores_do_not_break_it() -> None:
    e = explain_job(
        post(), SearchCriteria(), [], None, "refilter: seniority staff not in ['senior']", NOW
    )
    assert "Filtered out: seniority staff not in ['senior']" in kinds(e)["note"]
    undated = post(posted_at=None)
    assert explain_job(undated, SearchCriteria(), [], "not json", now=NOW).points == []
    assert explain_job(undated, SearchCriteria(), [], "[1, 2]", now=NOW).points == []


def test_remote_preference_matches_a_remote_posting() -> None:
    s = SearchCriteria(locations=["remote"])
    k = kinds(explain_job(post(location="Anywhere", remote=True), s, [], now=NOW))
    assert "Location fits: remote" in k["match"]

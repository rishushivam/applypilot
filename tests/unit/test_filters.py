from datetime import UTC, datetime
from typing import Any

import pytest

from applypilot.discovery.base import JobPosting
from applypilot.discovery.filters import filter_posting, seniority_of
from applypilot.discovery.targets import SearchCriteria

NOW = datetime(2026, 10, 25, tzinfo=UTC)


def post(**over: Any) -> JobPosting:
    base: dict[str, Any] = {
        "id": "greenhouse:acme:1", "ats": "greenhouse", "board": "acme", "job_id": "1",
        "company": "Acme", "title": "Backend Engineer", "location": "Bengaluru, India",
        "description": "Build payment services in Python.",
    }  # fmt: skip
    base.update(over)
    return JobPosting(**base)


def crit(**over: Any) -> SearchCriteria:
    return SearchCriteria(**over)


def run(p: JobPosting, c: SearchCriteria) -> tuple[bool, list[str]]:
    r = filter_posting(p, c, NOW)
    return r.keep, r.reasons


def test_empty_criteria_keeps_everything() -> None:
    assert run(post(), crit()) == (True, [])


@pytest.mark.parametrize(
    ("title", "level"),
    [
        ("Software Engineer Intern", "intern"),
        ("Chief Technology Officer", "executive"),
        ("VP of Engineering", "executive"),
        ("Head of Platform", "executive"),
        ("Director, Engineering", "director"),
        ("Junior Backend Engineer", "junior"),
        ("Associate Software Engineer", "junior"),
        ("New Grad Software Engineer", "junior"),
        ("Engineering Manager", "manager"),
        ("Senior Engineering Manager", "manager"),
        ("Tech Lead", "lead"),
        ("Staff Software Engineer", "staff"),
        ("Solutions Architect", "mid"),  # architect is not a seniority signal
        ("Senior Staff Software Engineer", "staff"),
        ("Principal Engineer", "staff"),
        ("Senior Backend Engineer", "senior"),
        ("Sr. Software Engineer", "senior"),
        ("Backend Engineer", "mid"),
        ("Software Engineer II", "mid"),
    ],
)
def test_seniority_of(title: str, level: str) -> None:
    assert seniority_of(title) == level


def test_seniority_filter_uses_allowed_levels_and_mid_default() -> None:
    c = crit(seniority=["junior", "mid"])
    assert run(post(title="Backend Engineer"), c)[0]
    assert run(post(title="Junior Backend Engineer"), c)[0]
    keep, reasons = run(post(title="Staff Backend Engineer"), c)
    assert not keep and "seniority" in reasons[0]


def test_roles_match_phrase_or_all_words() -> None:
    c = crit(roles=["backend engineer", "payments"])
    assert run(post(title="Senior Backend Engineer, Core"), c)[0]
    assert run(post(title="Engineer, Backend Platform"), c)[0]  # all words present
    assert run(post(title="Payments Lead"), c)[0]
    keep, reasons = run(post(title="Marketing Manager"), c)
    assert not keep and "role" in reasons[0]


def test_roles_do_not_match_substrings_of_words() -> None:
    assert not run(post(title="Frontend Engineering"), crit(roles=["end engineer"]))[0]


def test_locations_substring_and_remote_rules() -> None:
    c = crit(locations=["India", "remote"])
    assert run(post(location="Bengaluru, India"), c)[0]
    assert run(post(location="Berlin", remote=True), c)[0]
    assert run(post(location="Remote - EMEA"), c)[0]
    keep, reasons = run(post(location="Berlin, Germany", remote=False), c)
    assert not keep and "location" in reasons[0]


def test_unknown_location_is_kept() -> None:
    assert run(post(location="", remote=None), crit(locations=["India"]))[0]


def test_remote_not_wanted_when_not_listed() -> None:
    assert not run(post(location="Berlin", remote=True), crit(locations=["India"]))[0]


def test_excluded_companies_normalised() -> None:
    c = crit(excluded_companies=["acme", "Foo, Inc."])
    assert not run(post(company="ACME"), c)[0]
    assert not run(post(company="Foo Inc"), c)[0]
    assert run(post(company="Acme Labs"), c)[0]


def test_excluded_keywords_in_title_or_description_on_word_boundaries() -> None:
    c = crit(excluded_keywords=["clearance", "unpaid"])
    keep, reasons = run(post(description="Requires security clearance."), c)
    assert not keep and "clearance" in reasons[0]
    assert not run(post(title="Unpaid Intern"), c)[0]
    assert run(post(description="Clearances are not needed here"), c)[0]  # different word


def test_posting_age() -> None:
    c = crit(max_posting_age_days=30)
    assert run(post(posted_at="2026-10-10T10:00:00-04:00"), c)[0]
    keep, reasons = run(post(posted_at="2026-08-01T00:00:00Z"), c)
    assert not keep and "old" in reasons[0]
    assert run(post(posted_at=None), c)[0]
    assert run(post(posted_at="garbage"), c)[0]


def test_salary_only_applies_when_listed_in_same_currency() -> None:
    c = crit(min_salary=100000, salary_currency="USD")
    assert run(post(), c)[0]  # no salary listed
    assert run(post(salary_max=150000, salary_currency="USD"), c)[0]
    assert not run(post(salary_min=50000, salary_max=80000, salary_currency="USD"), c)[0]
    assert run(post(salary_max=80000, salary_currency="EUR"), c)[0]  # other currency: unknown, keep
    assert run(post(salary_min=50000, salary_currency="USD"), c)[0]  # only a floor listed: keep


def test_all_failing_rules_are_reported() -> None:
    c = crit(roles=["backend"], excluded_keywords=["python"], locations=["Mars"])
    keep, reasons = run(post(title="Chef"), c)
    assert not keep and len(reasons) == 3

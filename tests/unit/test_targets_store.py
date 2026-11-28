"""Targets v2: company metadata, the new preference fields and filters, friendly errors, and a save
that validates, writes atomically and keeps the previous file."""

import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from applypilot.discovery.base import JobPosting
from applypilot.discovery.filters import filter_posting, work_modes_of
from applypilot.discovery.store import KEEP_BACKUPS, render_targets, save_targets
from applypilot.discovery.targets import (
    Company,
    SearchCriteria,
    Targets,
    TargetsError,
    company_key,
    load_targets,
    parse_targets,
)

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 10, 29, tzinfo=UTC)


def post(**over: Any) -> JobPosting:
    base: dict[str, Any] = {
        "id": "greenhouse:acme:1", "ats": "greenhouse", "board": "acme", "job_id": "1",
        "company": "Acme", "title": "Backend Engineer", "location": "Bengaluru, India",
        "description": "Build payment services in Python and Redis.",
    }  # fmt: skip
    base.update(over)
    return JobPosting(**base)


def keep(p: JobPosting, **crit: Any) -> tuple[bool, list[str]]:
    r = filter_posting(p, SearchCriteria(**crit), NOW)
    return r.keep, r.reasons


# ---- the model ---------------------------------------------------------------------------------


def test_existing_files_still_load_and_new_company_fields_default_quietly() -> None:
    t = load_targets(ROOT / "data" / "targets.example.yaml")
    c = t.companies[0]
    assert c.enabled is True and c.industry == "" and c.note == ""
    assert company_key(Company(name="X", ats="lever", board="Acme", region="eu")) == "lever:acme:eu"


def test_form_style_lists_are_trimmed_deduplicated_and_blanks_dropped() -> None:
    s = SearchCriteria(
        roles=["  backend  engineer ", "Backend Engineer", "", "sde"],
        tech_stack=["Python", "python", " Redis "],
        work_modes=["remote", "remote", "hybrid"],
    )
    assert s.roles == ["backend engineer", "sde"]
    assert s.tech_stack == ["Python", "Redis"] and s.work_modes == ["remote", "hybrid"]


def test_unknown_work_mode_or_seniority_is_rejected() -> None:
    with pytest.raises(ValueError):
        SearchCriteria(work_modes=["office"])
    with pytest.raises(ValueError):
        SearchCriteria(seniority=["wizard"])


@pytest.mark.parametrize(
    ("text", "fragment"),
    [
        ("companies: [", "not valid YAML"),
        ("- just\n- a list", "mapping"),
        ("companies:\n  - {name: A, ats: taleo, board: a}", "companies.0.ats"),
        ("search: {work_modes: [office]}", "search.work_modes"),
        ("surprise: 1", "surprise"),
    ],
)
def test_a_bad_file_is_a_one_line_message_not_a_traceback(text: str, fragment: str) -> None:
    with pytest.raises(TargetsError) as exc:
        parse_targets(text)
    assert fragment in str(exc.value) and "\n" not in str(exc.value)


# ---- the new filters ---------------------------------------------------------------------------


def test_work_mode_is_applied_only_when_the_posting_states_one() -> None:
    assert work_modes_of(post(location="Remote - India")) == {"remote"}
    assert work_modes_of(post(location="Pune (Hybrid)")) == {"hybrid"}
    assert work_modes_of(post(location="Pune, on-site")) == {"onsite"}
    assert work_modes_of(post(remote=True, location="Anywhere")) == {"remote"}
    assert work_modes_of(post(remote=False)) == {"hybrid", "onsite"}  # "not remote" only
    assert work_modes_of(post()) is None
    assert keep(post(), work_modes=["remote"]) == (True, [])  # unknown mode: never dropped
    ok, why = keep(post(location="Pune (Hybrid)"), work_modes=["remote"])
    assert not ok and "hybrid" in why[0]
    assert keep(post(remote=False), work_modes=["hybrid"])[0]  # may be hybrid
    assert not keep(post(remote=False), work_modes=["remote"])[0]


def test_include_keywords_need_one_whole_word_match() -> None:
    assert keep(post(), include_keywords=["redis", "kafka"])[0]
    ok, why = keep(post(), include_keywords=["kafka"])
    assert not ok and why == ["mentions none of the wanted keywords"]
    assert not keep(post(description="Uses Redisson only."), include_keywords=["redis"])[0]
    assert keep(post(), include_keywords=[])[0]


# ---- saving ------------------------------------------------------------------------------------


def sample() -> Targets:
    return Targets(
        companies=[
            Company(name="Stripe", ats="greenhouse", board="stripe", industry="Payments", location="Bengaluru"),
            Company(name="Paytm", ats="lever", board="paytm", enabled=False, note="paused"),
        ],
        search=SearchCriteria(roles=["backend engineer"], tech_stack=["Python"], min_salary=2_000_000, salary_currency="INR"),
    )  # fmt: skip


def test_a_save_round_trips_and_leaves_defaults_out(tmp_path: Path) -> None:
    path = tmp_path / "targets.yaml"
    assert save_targets(path, sample(), NOW) is None  # nothing to back up the first time
    text = path.read_text()
    assert (
        "Written by ApplyPilot" in text and "excluded_keywords" not in text and "region" not in text
    )
    assert load_targets(path) == sample()
    assert render_targets(sample()) == text


def test_every_save_keeps_the_previous_file_and_old_backups_are_pruned(tmp_path: Path) -> None:
    path = tmp_path / "targets.yaml"
    path.write_text("companies: []\n# my hand-written file\n")
    backup = save_targets(path, sample(), NOW)
    assert backup is not None and backup.read_text() == "companies: []\n# my hand-written file\n"
    again = save_targets(path, sample(), NOW)  # same second: a different backup name
    assert again is not None and again != backup
    for i in range(KEEP_BACKUPS + 4):
        save_targets(path, sample(), datetime(2026, 1, 1, 0, 0, i, tzinfo=UTC))
    assert len(list(tmp_path.glob("targets.backup-*.yaml"))) == KEEP_BACKUPS


def test_a_failed_save_never_leaves_a_half_written_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    path = tmp_path / "targets.yaml"
    path.write_text("companies: []\n")

    def boom(_a: object, _b: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        save_targets(path, sample(), NOW)
    assert (
        path.read_text() == "companies: []\n"
    )  # untouched; a leftover temp file is the only trace


def test_a_save_that_would_not_parse_back_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import applypilot.discovery.store as store

    path = tmp_path / "targets.yaml"
    path.write_text("companies: []\n")
    monkeypatch.setattr(store, "render_targets", lambda _t: "companies: [")
    with pytest.raises(TargetsError, match="refusing to save"):
        save_targets(path, sample(), NOW)
    assert path.read_text() == "companies: []\n"

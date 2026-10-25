import csv
import json
from datetime import UTC, date, datetime, timedelta
from typing import Any

from test_apply_cli import JID, approved, env, package_hash_of, run  # noqa: F401

from applypilot.apply import service
from applypilot.apply.decisions import append_decision, decisions_path
from applypilot.apply.pilot_report import (
    FIELD_EDITED,
    REVIEW_SHOWN,
    build_pilot_report,
    format_pilot_report,
    window,
)
from applypilot.core.db import session_scope
from applypilot.core.models import Event, Job, LLMCall, Outcome, Resume, Score

T0 = datetime(2026, 10, 25, 9, 0, tzinfo=UTC)


def at(minutes: float) -> str:
    return (T0 + timedelta(minutes=minutes)).isoformat(timespec="seconds")


def ev(job: str, frm: str | None, to: str, minutes: float, note: str = "") -> Event:
    return Event(job_id=job, from_state=frm, to_state=to, at=at(minutes), note=note)


def seed(env: dict[str, Any]) -> None:
    """Three prepared applications: j1 approved after a 6 minute review with one manual fix, j2
    skipped after 2 minutes, j3 untouched; plus a manual link and an old duplicate attempt."""
    with session_scope(env["factory"]) as s:
        for jid, state in (
            ("j1", "approved"),
            ("j2", "skipped"),
            ("j3", "awaiting_review"),
            ("j4", "manual"),
        ):
            s.add(
                Job(
                    id=jid,
                    source="manual_link",
                    company="Acme",
                    title=f"Role {jid}",
                    state=state,
                    ats="greenhouse",
                )
            )
        s.add_all(
            [
                ev("j1", "filling", "awaiting_review", 0),
                ev("j1", "awaiting_review", REVIEW_SHOWN, 1),
                ev("j1", "awaiting_review", FIELD_EDITED, 3, "q_country|none"),
                ev("j1", "awaiting_review", "approved", 7),
                ev("j2", "filling", "awaiting_review", 10),
                ev("j2", "awaiting_review", REVIEW_SHOWN, 11),
                ev("j2", "awaiting_review", "skipped", 13),
                ev("j3", "filling", "awaiting_review", 20),
                ev("j4", None, "manual", 30, "Lever forms are read in the browser from Phase 5"),
                ev("j1", "approved", "submitting", 40),
                ev("j1", "approved", "submitting", 41),
            ]
        )
        s.add_all([LLMCall(job_id="j1", purpose="x", model="m", cost_usd=0.002, created_at=at(2)),
                   LLMCall(job_id="j2", purpose="x", model="m", cost_usd=0.004, created_at=at(12)),
                   LLMCall(job_id="j3", purpose="x", model="m", cost_usd=0.003, created_at=at(21))])  # fmt: skip
        s.add(
            Resume(
                job_id="j1",
                pdf_path="a",
                provenance_json=json.dumps({"check": {"ok": True}}),
                created_at=at(0),
            )
        )
        s.add(
            Resume(
                job_id="j2",
                pdf_path="b",
                provenance_json=json.dumps({"check": {"ok": False}}),
                created_at=at(10),
            )
        )
        s.add(Outcome(job_id="j1", status="wrong_submission", notes="x"))
        for n, (jid, score) in enumerate((("j1", 90), ("j2", 80), ("j3", 70))):
            s.add(
                Score(job_id=jid, score=score, bucket="shortlist", confidence=0.9, created_at=at(n))
            )


def test_the_report_measures_review_time_manual_fixes_cost_and_safety_counts(
    env: dict[str, Any],
) -> None:
    seed(env)
    start, end = window(date(2026, 10, 25), weekly=False)
    with session_scope(env["factory"]) as s:
        r = build_pilot_report(s, start, end)
    assert r.entered["approved"] == 1 and r.entered["skipped"] == 1 and r.entered["manual"] == 1
    assert REVIEW_SHOWN not in r.entered and FIELD_EDITED not in r.entered  # markers are not states
    assert r.prepared == 3 and sorted(r.review_minutes) == [2.0, 6.0]
    assert r.clean_forms == 2  # j1 was edited; j2 and j3 needed no manual fix
    assert r.edited_fields == {"q_country": 1}
    assert abs(r.cost_usd - 0.009) < 1e-9 and abs(r.cost_per_prepared - 0.003) < 1e-9  # type: ignore[operator]
    assert r.fabricated_claims == 1  # j2's resume failed its provenance check: a real alarm
    assert r.duplicate_submissions == 1 and r.wrong_submissions == 1
    assert r.manual_reasons == {"Lever forms are read in the browser from Phase 5": 1}
    (p,) = r.precision
    assert (p.top, p.approved, p.skipped, p.pending) == (3, 1, 1, 1)
    text = format_pilot_report(r)
    for needle in (
        "median 4.0 min",
        "2 of 3 (67%)",
        "q_country x1",
        "FABRICATED CLAIMS SHIPPED: 1",
        "DUPLICATE SUBMISSIONS: 1",
        "precision 50%",
        "Lever forms",
    ):
        assert needle in text


def test_a_quiet_period_reports_without_dividing_by_zero(env: dict[str, Any]) -> None:
    start, end = window(date(2020, 1, 1), weekly=True)
    with session_scope(env["factory"]) as s:
        r = build_pilot_report(s, start, end)
    text = format_pilot_report(r)
    assert r.prepared == 0 and "no approvals or skips" in text and "no forms prepared" in text
    assert "FABRICATED CLAIMS SHIPPED: 0" in text and "n/a" in text


def test_the_weekly_window_covers_seven_days_and_the_daily_one_day() -> None:
    a, b = window(date(2026, 10, 25), weekly=False)
    w0, w1 = window(date(2026, 10, 25), weekly=True)
    assert b - a == timedelta(days=1) and w1 - w0 == timedelta(days=7) and a.hour == 0


def test_review_shown_is_recorded_once_per_built_package(env: dict[str, Any]) -> None:
    run(env, "apply", "https://boards.greenhouse.io/acme/jobs/555", "--no-essays")
    run(env, "review", JID)
    run(env, "review", JID)  # looking again does not restart the clock
    with session_scope(env["factory"]) as s:
        shown = [e for e in s.query(Event).filter_by(job_id=JID) if e.to_state == REVIEW_SHOWN]
    assert len(shown) == 1


def test_the_cli_records_edits_decisions_and_reports_them(env: dict[str, Any]) -> None:
    run(env, "apply", "https://boards.greenhouse.io/acme/jobs/555", "--no-essays")
    run(env, "review", JID)
    run(env, "review", JID, "--set", "q_country=India")
    run(env, "review", JID, "--approve", package_hash_of(env)[:12])
    path = decisions_path(env["root"] / "data")
    rows = list(csv.DictReader(path.open()))
    assert list(rows[0]) == ["job_id", "company", "title", "location", "url", "label", "notes"]
    assert [(r["job_id"], r["label"]) for r in rows] == [(JID, "yes")]
    assert "approved at" in rows[0]["notes"] and "score 41" in rows[0]["notes"]
    out = run(env, "report").output
    assert "FILLED WITH NO MANUAL FIX: 0 of 1" in out and "q_country x1" in out
    assert "REVIEW TIME per application: median" in out and "FABRICATED CLAIMS SHIPPED: 0" in out
    assert run(env, "report", "--week", "--date", "2026-10-25").exit_code == 0
    assert run(env, "report", "--date", "nope").exit_code != 0


def test_a_skip_and_an_unapprove_then_skip_append_rows_and_never_rewrite(
    env: dict[str, Any],
) -> None:
    labels = env["root"] / "data" / "labels"
    labels.mkdir(parents=True, exist_ok=True)
    mine = labels / "to_label.csv"
    mine.write_text("job_id,company,title,location,url,label,notes\nx,y,z,,,yes,mine\n")
    approved(env)
    run(env, "review", JID, "--unapprove")
    run(env, "review", JID, "--skip")
    rows = list(csv.DictReader(decisions_path(env["root"] / "data").open()))
    assert [r["label"] for r in rows] == ["yes", "no"]  # the later row is the current decision
    assert mine.read_text().endswith("x,y,z,,,yes,mine\n")  # the user's sheet is untouched
    path = decisions_path(env["root"] / "data")
    before = path.read_text()
    with session_scope(env["factory"]) as s:
        append_decision(s, path, "missing-job", "approved")  # unknown job: nothing written
    assert path.read_text() == before


def test_mark_wrong_is_counted(env: dict[str, Any]) -> None:
    run(env, "apply", "https://boards.greenhouse.io/acme/jobs/555", "--no-essays")
    assert run(env, "mark-wrong", JID, "it applied to the wrong role").exit_code == 0
    with session_scope(env["factory"]) as s:
        assert s.query(Outcome).filter_by(status="wrong_submission").count() == 1
    assert "WRONG SUBMISSIONS (you marked): 1" in run(env, "report").output


def test_report_helpers_do_not_leak_into_the_job_state_machine(env: dict[str, Any]) -> None:
    run(env, "apply", "https://boards.greenhouse.io/acme/jobs/555", "--no-essays")
    run(env, "review", JID, "--set", "q_country=India")
    with session_scope(env["factory"]) as s:
        assert s.get(Job, JID).state == "awaiting_review"  # type: ignore[union-attr]
        assert service.latest_application(s, JID) is not None

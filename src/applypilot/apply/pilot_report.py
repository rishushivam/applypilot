"""`applypilot report`: what the pilot did, from the database alone (no model, no network).

Everything comes from `events`, `llm_calls`, `applications`, `resumes`, `scores`, `outcomes`.
Two markers are written by the review commands so review time and manual fixes can be measured:
an event with `to_state = review_shown` (the first time a package is shown after it was built) and
one with `to_state = field_edited` (note `field|previous source`) for every `review --set`.
"""

from __future__ import annotations

import json
import statistics
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from applypilot.core.models import Application, Event, Job, LLMCall, Outcome, Resume, Score
from applypilot.core.states import JobState

REVIEW_SHOWN = "review_shown"
FIELD_EDITED = "field_edited"
WRONG_SUBMISSION = "wrong_submission"
_DECIDED = (JobState.APPROVED.value, JobState.SKIPPED.value)


class DayPrecision(BaseModel):
    day: str
    top: int
    approved: int
    skipped: int
    pending: int


class PilotReport(BaseModel):
    start: str
    end: str
    entered: dict[str, int]  # state -> jobs that entered it in the period
    now_in: dict[str, int]  # state -> jobs currently in it (all time)
    prepared: int  # applications that reached awaiting_review in the period
    review_minutes: list[float]
    clean_forms: int  # prepared forms approved or still waiting with no manual edit
    edited_fields: dict[str, int]
    cost_usd: float
    cost_per_prepared: float | None
    fabricated_claims: int
    duplicate_submissions: int
    wrong_submissions: int
    unconfirmed: int
    manual_reasons: dict[str, int]
    precision: list[DayPrecision]


def _iso(d: datetime) -> str:
    return d.isoformat(timespec="seconds")


def window(day: date, weekly: bool) -> tuple[datetime, datetime]:
    end = datetime(day.year, day.month, day.day, tzinfo=UTC) + timedelta(days=1)
    return end - timedelta(days=7 if weekly else 1), end


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


def build_pilot_report(
    session: Session, start: datetime, end: datetime, top_n: int = 10
) -> PilotReport:
    lo, hi = _iso(start), _iso(end)
    events = list(
        session.scalars(select(Event).where(Event.at >= lo, Event.at < hi).order_by(Event.id))
    )
    entered: Counter[str] = Counter()
    for e in events:
        if e.to_state not in (REVIEW_SHOWN, FIELD_EDITED):
            entered[e.to_state] += 1
    now_in = Counter(session.scalars(select(Job.state)))

    prepared_jobs = {e.job_id for e in events if e.to_state == JobState.AWAITING_REVIEW.value}
    edits = [e for e in events if e.to_state == FIELD_EDITED]
    edited_jobs = {e.job_id for e in edits}
    edited_fields = Counter((e.note or "").split("|")[0] for e in edits)

    # review minutes: first review_shown after the package was built, to the approve or skip
    minutes: list[float] = []
    for jid in {
        e.job_id
        for e in events
        if e.to_state in _DECIDED
        and e.from_state in (JobState.AWAITING_REVIEW.value, JobState.APPROVED.value)
    }:
        trail = list(session.scalars(select(Event).where(Event.job_id == jid).order_by(Event.id)))
        shown_at: datetime | None = None
        for e in trail:
            if e.to_state == JobState.AWAITING_REVIEW.value:
                shown_at = None  # a new package: the clock restarts
            elif e.to_state == REVIEW_SHOWN and shown_at is None:
                shown_at = _parse(e.at)
            elif e.to_state in _DECIDED and shown_at is not None and lo <= e.at < hi:
                minutes.append(round((_parse(e.at) - shown_at).total_seconds() / 60, 2))
                shown_at = None

    jobs_cost = prepared_jobs
    cost = float(
        sum(
            c.cost_usd
            for c in session.scalars(
                select(LLMCall).where(LLMCall.created_at >= lo, LLMCall.created_at < hi)
            )
        )
    )
    per = (
        sum(
            c.cost_usd
            for c in session.scalars(select(LLMCall).where(LLMCall.job_id.in_(jobs_cost)))
        )
        / len(jobs_cost)
        if jobs_cost
        else None
    )

    fabricated = 0
    for r in session.scalars(select(Resume).where(Resume.created_at >= lo, Resume.created_at < hi)):
        try:
            if not json.loads(r.provenance_json).get("check", {}).get("ok", False):
                fabricated += 1
        except ValueError:
            fabricated += 1

    attempts: Counter[str] = Counter(
        e.job_id
        for e in session.scalars(select(Event).where(Event.to_state == JobState.SUBMITTING.value))
    )
    duplicates = sum(1 for n in attempts.values() if n > 1)
    wrong = session.scalars(select(Outcome).where(Outcome.status == WRONG_SUBMISSION)).all()
    unconfirmed = entered.get(JobState.SUBMITTED_UNCONFIRMED.value, 0)

    reasons: Counter[str] = Counter()
    for jid in {e.job_id for e in events if e.to_state == JobState.MANUAL.value}:
        app = session.scalars(
            select(Application).where(Application.job_id == jid).order_by(Application.id.desc())
        ).first()
        note = next(
            (
                e.note
                for e in reversed(events)
                if e.job_id == jid and e.to_state == JobState.MANUAL.value
            ),
            "",
        )
        reasons[
            ((app.failure_reason if app and app.failure_reason else note) or "unknown")[:140]
        ] += 1

    precision: list[DayPrecision] = []
    days: dict[str, list[Score]] = defaultdict(list)
    for sc in session.scalars(
        select(Score).where(
            Score.created_at >= lo, Score.created_at < hi, Score.bucket == "shortlist"
        )
    ):
        days[sc.created_at[:10]].append(sc)
    for day in sorted(days):
        top = sorted(days[day], key=lambda s: (-s.score, -s.confidence, s.job_id))[:top_n]
        approved = skipped = 0
        for sc in top:
            seen = {
                e.to_state for e in session.scalars(select(Event).where(Event.job_id == sc.job_id))
            }
            if JobState.APPROVED.value in seen:
                approved += 1
            elif JobState.SKIPPED.value in seen:
                skipped += 1
        precision.append(
            DayPrecision(
                day=day,
                top=len(top),
                approved=approved,
                skipped=skipped,
                pending=len(top) - approved - skipped,
            )
        )

    return PilotReport(
        start=lo, end=hi, entered=dict(entered), now_in=dict(now_in), prepared=len(prepared_jobs),
        review_minutes=minutes, clean_forms=len(prepared_jobs - edited_jobs),
        edited_fields=dict(edited_fields.most_common()), cost_usd=round(cost, 5),
        cost_per_prepared=round(per, 5) if per is not None else None, fabricated_claims=fabricated,
        duplicate_submissions=duplicates, wrong_submissions=len(wrong), unconfirmed=unconfirmed,
        manual_reasons=dict(reasons.most_common()), precision=precision,
    )  # fmt: skip


def format_pilot_report(r: PilotReport) -> str:
    out = [f"Pilot report {r.start[:16]} to {r.end[:16]} (UTC)", ""]
    out.append("APPLICATIONS (entered each state in the period | in it now)")
    for state in [s.value for s in JobState]:
        a, b = r.entered.get(state, 0), r.now_in.get(state, 0)
        if a or b:
            out.append(f"  {state:22} {a:4d} | {b:4d}")
    out.append("")
    if r.review_minutes:
        m = r.review_minutes
        out.append(
            f"REVIEW TIME per application: median {statistics.median(m):.1f} min, mean "
            f"{statistics.mean(m):.1f}, max {max(m):.1f} ({len(m)} decided)"
        )
    else:
        out.append("REVIEW TIME per application: no approvals or skips in the period")
    if r.prepared:
        out.append(
            f"FILLED WITH NO MANUAL FIX: {r.clean_forms} of {r.prepared} "
            f"({100 * r.clean_forms / r.prepared:.0f}%)"
        )
    else:
        out.append("FILLED WITH NO MANUAL FIX: no forms prepared in the period")
    if r.edited_fields:
        out.append(
            "FIELDS YOU EDITED (by name): "
            + ", ".join(f"{k} x{v}" for k, v in r.edited_fields.items())
        )
    per = f"${r.cost_per_prepared:.4f}" if r.cost_per_prepared is not None else "n/a"
    out.append(f"COST: ${r.cost_usd:.4f} in the period; per prepared application {per}")
    out.append(f"FABRICATED CLAIMS SHIPPED: {r.fabricated_claims}   (must be 0)")
    out.append(
        f"DUPLICATE SUBMISSIONS: {r.duplicate_submissions}   WRONG SUBMISSIONS (you marked): "
        f"{r.wrong_submissions}   UNCONFIRMED: {r.unconfirmed}   (duplicates and wrong must be 0)"
    )
    if r.manual_reasons:
        out.append("UNSUPPORTED / MANUAL, and why:")
        out += [f"  {n:3d}  {why}" for why, n in r.manual_reasons.items()]
    if r.precision:
        out.append("SHORTLIST PRECISION (daily top 10: approved / skipped / not decided yet)")
        for p in r.precision:
            rate = (
                f"{100 * p.approved / (p.approved + p.skipped):.0f}%"
                if p.approved + p.skipped
                else "n/a"
            )
            out.append(
                f"  {p.day}: {p.approved} / {p.skipped} / {p.pending} of {p.top}   precision {rate}"
            )
    return "\n".join(out)


def weekly_summary(session: Session, now: datetime, backup_age_h: float | None = None) -> str:
    """A short text for Telegram: the week's counts, spend and the safety numbers. No private data."""
    start, end = now - timedelta(days=7), now + timedelta(minutes=1)
    r = build_pilot_report(session, start, end)
    entered = r.entered
    lines = [
        "ApplyPilot, last 7 days",
        f"prepared {r.prepared}, approved {entered.get('approved', 0)}, skipped {entered.get('skipped', 0)}, "
        f"sent {entered.get('submitted', 0)}, unconfirmed {entered.get('submitted_unconfirmed', 0)}, "
        f"manual {entered.get('manual', 0)}",
        f"model cost ${r.cost_usd:.2f}"
        + (
            f", ${r.cost_per_prepared:.3f} per prepared application"
            if r.cost_per_prepared is not None
            else ""
        ),
    ]
    if r.review_minutes:
        lines.append(
            f"median review {statistics.median(r.review_minutes):.1f} min; {r.clean_forms} of {r.prepared} forms needed no fix"
        )
    safety = [
        ("fabricated claims", r.fabricated_claims),
        ("duplicate submissions", r.duplicate_submissions),
        ("wrong submissions", r.wrong_submissions),
    ]
    bad = [f"{n} {name}" for name, n in safety if n]
    lines.append(
        "STOP RULE: " + ", ".join(bad) + ". Pause and look." if bad else "stop rules: none tripped"
    )
    if backup_age_h is None:
        lines.append("backup: none yet")
    else:
        lines.append(
            f"last backup {backup_age_h:.0f} h ago" + ("  (OLD)" if backup_age_h > 36 else "")
        )
    return "\n".join(lines)

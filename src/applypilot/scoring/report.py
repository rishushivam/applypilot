"""Daily shortlist report built from the database."""

from __future__ import annotations

import json
from datetime import date

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from applypilot.core.models import Event, Job, LLMCall, Score
from applypilot.core.states import JobState


class ReportItem(BaseModel):
    job_id: str
    score: int
    confidence: float
    company: str
    title: str
    location: str
    url: str
    reasons: list[str]
    backend: str


class ShortlistReport(BaseModel):
    day: str
    discovered: int
    filtered_out: int
    scored: int
    shortlisted: list[ReportItem]
    uncertain: list[ReportItem]
    rejected: int
    unscored: int
    cost_usd: float


def build_report(session: Session, day: date) -> ShortlistReport:
    prefix = day.isoformat()
    latest = (
        select(func.max(Score.rowid))
        .where(Score.created_at.like(f"{prefix}%"))
        .group_by(Score.job_id)
    )
    rows = session.execute(
        select(Score, Job).join(Job, Job.id == Score.job_id).where(Score.rowid.in_(latest))
    ).all()
    short: list[ReportItem] = []
    unsure: list[ReportItem] = []
    rejected = 0
    for sc, job in rows:
        item = ReportItem(
            job_id=job.id, score=sc.score, confidence=sc.confidence, company=job.company,
            title=job.title, location=job.location, url=job.apply_url or job.url,
            reasons=json.loads(sc.reasons), backend=sc.backend,
        )  # fmt: skip
        if sc.bucket == "shortlist":
            short.append(item)
        elif sc.bucket == "uncertain":
            unsure.append(item)
        else:
            rejected += 1
    key = lambda i: (-i.score, -i.confidence, i.job_id)  # noqa: E731
    discovered = session.scalar(
        select(func.count()).select_from(Job).where(Job.fetched_at.like(f"{prefix}%"))
    )
    filtered = session.scalar(
        select(func.count())
        .select_from(Event)
        .where(
            Event.from_state == JobState.NEW.value,
            Event.to_state == JobState.SKIPPED.value,
            Event.at.like(f"{prefix}%"),
        )
    )
    unscored = session.scalar(
        select(func.count()).select_from(Job).where(Job.state == JobState.NEW.value)
    )
    cost = session.scalar(
        select(func.coalesce(func.sum(LLMCall.cost_usd), 0.0)).where(
            LLMCall.created_at.like(f"{prefix}%")
        )
    )
    return ShortlistReport(
        day=prefix, discovered=discovered or 0, filtered_out=filtered or 0, scored=len(rows),
        shortlisted=sorted(short, key=key), uncertain=sorted(unsure, key=key), rejected=rejected,
        unscored=unscored or 0, cost_usd=float(cost or 0.0),
    )  # fmt: skip


def format_report(r: ShortlistReport, limit: int | None = None) -> str:
    out = [
        f"Shortlist for {r.day}",
        f"  discovered {r.discovered} | filtered out {r.filtered_out} | scored {r.scored} "
        f"(shortlisted {len(r.shortlisted)}, uncertain {len(r.uncertain)}, rejected {r.rejected})"
        f" | still unscored {r.unscored} | model cost ${r.cost_usd:.4f}",
    ]

    def section(title: str, items: list[ReportItem]) -> None:
        out.append(f"\n{title} ({len(items)})")
        for i in items[:limit]:
            where = i.location or "n/a"
            out.append(
                f"  {i.score:3d}  {i.company} - {i.title}  [{where}]  conf {i.confidence:.2f}"
            )
            out.extend(f"         {x}" for x in i.reasons)
            out.append(f"         {i.url}")

    section("SHORTLISTED", r.shortlisted)
    section("UNCERTAIN (needs your eye)", r.uncertain)
    return "\n".join(out)

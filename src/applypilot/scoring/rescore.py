"""Recompute stored scores with the CURRENT weights and rules. No model, no network.

A score is the weighted mean of per-dimension positions the model chose; the weights, the threshold and
the bucket rules are code and config. When they change, jobs the old rules sent to `skipped` can be
re-judged from the saved dimension results, and moved out when the new bucket is not `reject`.
"""

from __future__ import annotations

import json
from fractions import Fraction

from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from applypilot.core.config import ScoringConfig
from applypilot.core.models import Job, Score
from applypilot.core.states import JobState, transition
from applypilot.scoring.scorer import ScoreResult, decide_bucket, weighted_score


class Move(BaseModel):
    job_id: str
    title: str
    old_score: int
    new_score: int
    old_bucket: str
    new_bucket: str
    action: str  # shortlisted | scored | stays skipped | cannot rescore: <why>


def recompute(r: ScoreResult, cfg: ScoringConfig, threshold: int) -> tuple[int, str]:
    positions = {d.name: Fraction(d.position).limit_denominator(1000) for d in r.dimensions}
    score = weighted_score(positions, cfg.weights)
    bucket = decide_bucket(
        score,
        threshold,
        cfg.uncertain_margin,
        any(d.triggered for d in r.dealbreaker_details),
        any(d.flag == "red" for d in r.dimensions),
        any(d.unsure for d in r.dealbreaker_details),
        cfg.reject_gap,
    )
    return score, bucket


def rescore_skipped(
    session: Session, cfg: ScoringConfig, threshold: int, dry_run: bool = False
) -> list[Move]:
    """Re-judge every `skipped` job that has a stored score. A job moves out of `skipped` when its new
    bucket is shortlist (-> shortlisted) or uncertain (-> scored); a reject stays skipped."""
    out: list[Move] = []
    for job in session.scalars(
        select(Job).where(Job.state == JobState.SKIPPED.value).order_by(Job.id)
    ):
        row = session.scalars(
            select(Score).where(Score.job_id == job.id).order_by(Score.rowid.desc())
        ).first()
        if row is None:
            continue  # skipped by hand or by a filter before any score: not ours to re-judge
        try:
            old = ScoreResult.model_validate(json.loads(row.detail_json))
        except (ValueError, ValidationError):
            out.append(Move(job_id=job.id, title=job.title, old_score=row.score, new_score=row.score,
                            old_bucket=row.bucket, new_bucket=row.bucket,
                            action="cannot rescore: no saved dimension results"))  # fmt: skip
            continue
        if not old.dimensions:
            out.append(Move(job_id=job.id, title=job.title, old_score=row.score, new_score=row.score,
                            old_bucket=row.bucket, new_bucket=row.bucket,
                            action="cannot rescore: no saved dimension results"))  # fmt: skip
            continue
        score, bucket = recompute(old, cfg, threshold)
        action = "stays skipped"
        if bucket != "reject":
            action = "shortlisted" if bucket == "shortlist" else "scored"
        out.append(Move(job_id=job.id, title=job.title, old_score=row.score, new_score=score,
                        old_bucket=row.bucket, new_bucket=bucket, action=action))  # fmt: skip
        if dry_run or bucket == "reject":
            continue
        new = old.model_copy(update={"score": score, "bucket": bucket})
        session.add(
            Score(
                job_id=job.id, score=score, reasons=json.dumps(new.reasons),
                dealbreakers=json.dumps(new.dealbreakers), model=old.model, cost_usd=0.0,
                bucket=bucket, confidence=old.confidence, backend="rescore",
                detail_json=new.model_dump_json(),
            )
        )  # fmt: skip
        target = JobState.SHORTLISTED if bucket == "shortlist" else JobState.SCORED
        transition(
            session, job.id, target, "system",
            note=f"rescored with current weights: {row.score} ({row.bucket}) -> {score} ({bucket})",
        )  # fmt: skip
    return out


def format_moves(moves: list[Move], dry_run: bool) -> str:
    if not moves:
        return "No skipped jobs with a stored score."
    head = f"{'job':44} {'old':>5} -> {'new':>3}  {'bucket':>10} -> {'now':<10} result"
    lines = [("DRY RUN: nothing was changed\n" if dry_run else "") + head]
    for m in moves:
        lines.append(
            f"{m.job_id[:44]:44} {m.old_score:5d} -> {m.new_score:3d}  {m.old_bucket:>10} -> {m.new_bucket:<10} "
            f"{m.action}  ({m.title[:40]})"
        )
    moved = sum(1 for m in moves if m.action in ("shortlisted", "scored"))
    lines.append(
        f"{moved} of {len(moves)} " + ("would move" if dry_run else "moved") + " out of skipped."
    )
    return "\n".join(lines)

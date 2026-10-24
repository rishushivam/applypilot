"""Job scorer: one Score per dimension and one Noul per dealbreaker, in one decision call.

The model only picks levels and true/false. Code supplies the weighted formula, the threshold, the
uncertain bucket, the reasons text and the state transitions.
"""

from __future__ import annotations

import json
from datetime import date
from fractions import Fraction
from math import floor
from typing import Any, Literal

import structlog
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from applypilot.core.config import DecisionTask, ScoringConfig
from applypilot.core.costs import CostCapExceeded
from applypilot.core.models import Job, Score
from applypilot.core.states import JobState, transition
from applypilot.discovery.base import JobPosting
from applypilot.discovery.dedupe import posting_from_job
from applypilot.llm.decision import (
    DecidedAnswer,
    DecisionClient,
    DecisionUnavailable,
    NoulQuestion,
    Question,
    ScoreQuestion,
)
from applypilot.profile.schema import Profile
from applypilot.scoring.profile_summary import profile_summary

Bucket = Literal["shortlist", "uncertain", "reject"]
MAX_DEALBREAKERS = 10

LEVELS: dict[str, list[str]] = {
    "role_fit": [
        "No match: a different field or function than the candidate's target roles",
        "Weak match: loosely related, most of the day-to-day work differs",
        "Good match: the core work clearly overlaps the candidate's target roles and experience",
        "Excellent match: exactly the kind of role the candidate targets",
    ],
    "seniority": [
        "Poor fit: far above or far below the candidate's experience level",
        "Stretch: noticeably above or below the candidate's level",
        "Good fit: appropriate for the candidate's years of experience",
        "Ideal fit: matches the candidate's level closely",
    ],
    "skills": [
        "Almost none of the required skills are in the candidate's profile",
        "Some required skills are present but important ones are missing",
        "Most required skills are present, with minor gaps",
        "All or nearly all required skills are clearly present",
    ],
}
PROMPTS = {
    "role_fit": "How well does the job's role match the candidate's target roles?",
    "seniority": "How well does this job's seniority match the candidate's years of experience?",
    "skills": "How well do the candidate's skills cover what this job requires?",
}
LABELS = {"role_fit": "role fit", "seniority": "seniority", "skills": "skills"}


class DimensionResult(BaseModel):
    name: str
    level: int
    label: str
    position: float  # 0..1
    confidence: float
    flag: str


class DealbreakerResult(BaseModel):
    text: str
    p_true: float
    confidence: float
    flag: str
    triggered: bool
    unsure: bool


class ScoreResult(BaseModel):
    score: int
    bucket: Bucket
    reasons: list[str]
    dealbreakers: list[str]  # triggered ones
    dimensions: list[DimensionResult]
    dealbreaker_details: list[DealbreakerResult] = []
    confidence: float  # lowest confidence among the dimensions
    backend: str
    model: str
    cost_usd: float
    latency_ms: float
    fell_back: bool = False


def weighted_score(positions: dict[str, Fraction], weights: dict[str, float]) -> int:
    """Exact rational arithmetic, round half up: no binary-float drift at .5 boundaries."""
    w = {k: Fraction(str(v)) for k, v in weights.items()}
    total = sum(w.values())
    value = sum(w[k] * positions[k] for k in w) / total
    return int(floor(value * 100 + Fraction(1, 2)))


def decide_bucket(
    score: int,
    threshold: int,
    margin: int,
    triggered: bool,
    any_red_dimension: bool,
    any_unsure_dealbreaker: bool,
) -> Bucket:
    if triggered:
        return "reject"
    unsure = any_red_dimension or any_unsure_dealbreaker
    if score >= threshold:
        return "uncertain" if unsure else "shortlist"
    if score >= threshold - margin:
        return "uncertain"
    return "uncertain" if unsure else "reject"


def _job_state(p: JobPosting, max_chars: int) -> dict[str, Any]:
    desc = p.description
    if len(desc) > max_chars:
        desc = desc[:max_chars] + "\n[description truncated]"
    return {
        "title": p.title,
        "company": p.company,
        "location": p.location,
        "remote": p.remote,
        "departments": p.departments,
        "description": desc,
    }


class JobScorer:
    def __init__(
        self,
        decisions: DecisionClient,
        profile: Profile,
        cfg: ScoringConfig,
        threshold: int,
        today: date | None = None,
    ) -> None:
        self._decisions = decisions
        self._cfg = cfg
        self._threshold = threshold
        self._summary = profile_summary(profile, today or date.today())
        self._dealbreakers = profile.preferences.dealbreakers[:MAX_DEALBREAKERS]
        qs: list[Question] = [
            ScoreQuestion(id=name, prompt=PROMPTS[name], rubric=LEVELS[name]) for name in LEVELS
        ]
        qs += [
            NoulQuestion(
                id=f"dealbreaker_{i}",
                prompt="Judge only from the job posting.",
                statement=f"The job posting clearly states or implies: {text}",
            )
            for i, text in enumerate(self._dealbreakers)
        ]
        self._questions = qs

    def score(self, posting: JobPosting, job_id: str | None = None) -> ScoreResult:
        state = {
            "candidate": self._summary,  # stable first: cacheable across jobs
            "job": _job_state(posting, self._cfg.max_description_chars),
        }
        res = self._decisions.decide(DecisionTask.SCORE, state, self._questions, job_id=job_id)
        answers: dict[str, DecidedAnswer] = {a.id: a for a in res.answers}

        dims: list[DimensionResult] = []
        positions: dict[str, Fraction] = {}
        for name, levels in LEVELS.items():
            a = answers[name]
            idx = levels.index(str(a.value))
            positions[name] = Fraction(idx, len(levels) - 1)
            dims.append(
                DimensionResult(
                    name=name,
                    level=idx,
                    label=levels[idx],
                    position=float(positions[name]),
                    confidence=a.confidence,
                    flag=a.flag,
                )  # fmt: skip
            )
        score = weighted_score(positions, self._cfg.weights)

        dbs: list[DealbreakerResult] = []
        for i, text in enumerate(self._dealbreakers):
            a = answers[f"dealbreaker_{i}"]
            p_true = a.probabilities.get("true", 1.0 if a.value is True else 0.0)
            says_true = a.value is True and p_true >= self._cfg.dealbreaker_threshold
            dbs.append(
                DealbreakerResult(
                    text=text,
                    p_true=p_true,
                    confidence=a.confidence,
                    flag=a.flag,
                    triggered=says_true and a.flag != "red",
                    unsure=(says_true and a.flag == "red")
                    or (not says_true and a.flag == "red" and p_true >= 0.3),
                )  # fmt: skip
            )
        triggered = [d for d in dbs if d.triggered]
        bucket = decide_bucket(
            score,
            self._threshold,
            self._cfg.uncertain_margin,
            bool(triggered),
            any(d.flag == "red" for d in dims),
            any(d.unsure for d in dbs),
        )
        ordered = sorted(dims, key=lambda d: d.position, reverse=(bucket != "reject"))
        reasons = [f"dealbreaker: {d.text}" for d in triggered]
        reasons += [f"{LABELS[d.name]}: {d.label}" for d in ordered]
        return ScoreResult(
            score=score,
            bucket=bucket,
            reasons=reasons[:3],
            dealbreakers=[d.text for d in triggered],
            dimensions=dims,
            dealbreaker_details=dbs,
            confidence=min(d.confidence for d in dims),
            backend=res.backend,
            model=res.model,
            cost_usd=res.cost_usd,
            latency_ms=res.latency_ms,
            fell_back=res.fell_back,
        )


def record_score(session: Session, job_id: str, r: ScoreResult) -> None:
    """Persist the score and move the job: shortlist -> shortlisted, reject -> skipped."""
    session.add(
        Score(
            job_id=job_id,
            score=r.score,
            reasons=json.dumps(r.reasons),
            dealbreakers=json.dumps(r.dealbreakers),
            model=r.model,
            cost_usd=r.cost_usd,
            bucket=r.bucket,
            confidence=r.confidence,
            backend=r.backend,
            detail_json=r.model_dump_json(),
        )
    )
    note = f"score={r.score} bucket={r.bucket} backend={r.backend}"
    transition(session, job_id, JobState.SCORED, "system", note=note)
    if r.bucket == "shortlist":
        transition(session, job_id, JobState.SHORTLISTED, "system", note="score above threshold")
    elif r.bucket == "reject":
        transition(session, job_id, JobState.SKIPPED, "system", note="; ".join(r.reasons))


class BatchResult(BaseModel):
    scored: int = 0
    shortlisted: int = 0
    uncertain: int = 0
    rejected: int = 0
    failed: list[str] = []
    stopped_by_cap: bool = False
    cost_usd: float = 0.0


def score_pending(session: Session, scorer: JobScorer, limit: int | None = None) -> BatchResult:
    """Score every job still in state `new`. A failure leaves that job `new` and moves on."""
    log = structlog.get_logger()
    ids = list(session.scalars(select(Job.id).where(Job.state == JobState.NEW.value)))
    out = BatchResult()
    for job_id in ids[:limit]:
        job = session.get(Job, job_id)
        if job is None:
            continue
        try:
            r = scorer.score(posting_from_job(job), job_id)
        except DecisionUnavailable as exc:
            log.warning("score.failed", job_id=job_id, error=str(exc)[:200])
            out.failed.append(job_id)
            continue
        except CostCapExceeded as exc:
            log.warning("score.cap", error=str(exc))
            out.stopped_by_cap = True
            break
        record_score(session, job_id, r)
        session.commit()  # progress survives a later failure
        out.scored += 1
        out.cost_usd += r.cost_usd
        if r.bucket == "shortlist":
            out.shortlisted += 1
        elif r.bucket == "uncertain":
            out.uncertain += 1
        else:
            out.rejected += 1
    return out

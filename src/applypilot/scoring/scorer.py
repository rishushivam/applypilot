"""Job scorer: one Score per dimension and one Noul per dealbreaker, in one decision call.

The model only picks levels and true/false. Code supplies the weighted formula, the threshold, the
uncertain bucket, the reasons text and the state transitions.
"""

from __future__ import annotations

import hashlib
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
from applypilot.discovery.htmltext import clean_text
from applypilot.intake.integrity_gate import PATTERNS, scan
from applypilot.llm.client import DailyCapReached, load_prompt
from applypilot.llm.decision import (
    DecidedAnswer,
    DecisionClient,
    DecisionError,
    DecisionResult,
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


def rubric_version() -> str:
    """Hash of everything that defines how a posting is judged: levels, questions, prompts, gate."""
    parts = [
        json.dumps([LEVELS, PROMPTS, MAX_DEALBREAKERS], sort_keys=True),
        load_prompt("decide_fallback"),
        load_prompt("system_untrusted_data"),
        load_prompt("structured_json_suffix"),
        json.dumps([p.pattern for p in PATTERNS]),
    ]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]


class DimensionResult(BaseModel):
    name: str
    level: int
    label: str
    position: float  # 0..1
    confidence: float
    flag: str
    spread: int = 0  # levels between the highest and lowest of the resamples (0 = they agree)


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
    samples: int = 1
    integrity_flags: list[str] = []


def weighted_score(positions: dict[str, Fraction], weights: dict[str, float]) -> int:
    """Exact rational arithmetic, round half up: no binary-float drift at .5 boundaries."""
    w = {k: Fraction(str(v)) for k, v in weights.items()}
    total = sum(w.values())
    value = sum(w[k] * positions[k] for k in w) / total
    return int(floor(value * 100 + Fraction(1, 2)))


def uncertain_causes(r: ScoreResult, threshold: int, margin: int) -> list[str]:
    """Every rule that pushed a job into `uncertain` (a job can have several). Diagnostic only."""
    if r.bucket != "uncertain":
        return []
    causes: list[str] = []
    if r.integrity_flags:
        causes.append("integrity gate flagged the posting")
    if any(d.flag == "red" and d.spread >= 2 for d in r.dimensions):
        causes.append("resamples disagree by 2+ levels")
    if any(d.flag == "red" and d.spread < 2 for d in r.dimensions):
        causes.append("low confidence (red dimension)")
    if any(d.unsure for d in r.dealbreaker_details):
        causes.append("unsure dealbreaker")
    if threshold - margin <= r.score < threshold:
        causes.append("score within the margin below the threshold")
    return causes or ["other"]


def decide_bucket(
    score: int,
    threshold: int,
    margin: int,
    triggered: bool,
    any_red_dimension: bool,
    any_unsure_dealbreaker: bool,
    reject_gap: int = 20,
) -> Bucket:
    """A job is auto-rejected only for a triggered dealbreaker, or a score at least `reject_gap`
    points below the threshold with nothing unsure. Anything closer stays `scored` for a human
    (an old rule rejected a job the user labeled yes at 53)."""
    if triggered:
        return "reject"
    unsure = any_red_dimension or any_unsure_dealbreaker
    if score >= threshold:
        return "uncertain" if unsure else "shortlist"
    if score >= threshold - margin:
        return "uncertain"
    if unsure or score > threshold - reject_gap:
        return "uncertain"
    return "reject"


def sanitize_posting(posting: JobPosting) -> tuple[JobPosting, list[str]]:
    """Strip instruction-shaped lines from the title and description. Returns the safe posting and
    the removed lines; callers never act on a flagged posting without a human."""
    gate = scan(posting.description)
    title_gate = scan(clean_text(posting.title))
    safe = posting.model_copy(
        update={"description": gate.text, "title": title_gate.text or "[title removed]"}
    )
    return safe, [*title_gate.flagged, *gate.flagged]


def job_state(p: JobPosting, max_chars: int) -> dict[str, Any]:
    return _job_state(p, max_chars)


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


_FLAG_RANK = {"green": 0, "yellow": 1, "red": 2}


def _worst(flags: list[str]) -> str:
    return max(flags, key=lambda f: _FLAG_RANK[f])


class _Sample:
    def __init__(self, answers: dict[str, DecidedAnswer], res: DecisionResult) -> None:
        self.answers = answers
        self.res = res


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
        self.margin = cfg.uncertain_margin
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
        self.profile_fingerprint = hashlib.sha256(
            json.dumps([self._summary, self._dealbreakers], sort_keys=True, default=str).encode()
        ).hexdigest()[:16]

    def _ask(self, state: dict[str, Any], order: list[Question], job_id: str | None) -> _Sample:
        res = self._decisions.decide(DecisionTask.SCORE, state, order, job_id=job_id)
        return _Sample({a.id: a for a in res.answers}, res)

    def _is_borderline(self, r: ScoreResult) -> bool:
        near = abs(r.score - self._threshold) <= self._cfg.resample_band
        red = any(d.flag == "red" for d in r.dimensions)
        return near or red or any(d.unsure for d in r.dealbreaker_details)

    def score(self, posting: JobPosting, job_id: str | None = None) -> ScoreResult:
        safe, flagged = sanitize_posting(posting)
        state = {
            "candidate": self._summary,  # stable first: cacheable across jobs
            "job": _job_state(safe, self._cfg.max_description_chars),
        }
        samples = [self._ask(state, self._questions, job_id)]
        result = self._build(samples)
        extra = self._cfg.borderline_samples - 1
        if extra > 0 and self._is_borderline(result):
            for k in range(1, extra + 1):  # reorder the questions: a real perturbation, not a retry
                k_mod = k % len(self._questions)
                order = self._questions[k_mod:] + self._questions[:k_mod]
                samples.append(self._ask(state, order, job_id))
            result = self._build(samples)
        if flagged:
            note = f"posting contains instruction-like text ({len(flagged)} line(s) removed)"
            result = result.model_copy(
                update={
                    "bucket": "uncertain",
                    "integrity_flags": flagged,
                    "reasons": [note, *result.reasons][:3],
                }
            )
        return result

    def _build(self, samples: list[_Sample]) -> ScoreResult:
        dims: list[DimensionResult] = []
        positions: dict[str, Fraction] = {}
        for name, levels in LEVELS.items():
            idx = sorted(levels.index(str(sm.answers[name].value)) for sm in samples)
            median = idx[len(idx) // 2]
            agree = [
                sm.answers[name]
                for sm in samples
                if levels.index(str(sm.answers[name].value)) == median
            ]
            spread = idx[-1] - idx[0]
            flag = _worst([a.flag for a in agree])
            if spread >= 2:
                flag = "red"  # the samples disagree a lot: never trust the average
            elif spread == 1 and flag == "green":
                flag = "yellow"
            positions[name] = Fraction(median, len(levels) - 1)
            dims.append(
                DimensionResult(
                    name=name,
                    level=median,
                    label=levels[median],
                    position=float(positions[name]),
                    confidence=sum(a.confidence for a in agree) / len(agree),
                    flag=flag,
                )  # fmt: skip
            )
        score = weighted_score(positions, self._cfg.weights)

        dbs: list[DealbreakerResult] = []
        for i, text in enumerate(self._dealbreakers):
            per = []
            for sm in samples:
                a = sm.answers[f"dealbreaker_{i}"]
                p_true = a.probabilities.get("true", 1.0 if a.value is True else 0.0)
                says_true = a.value is True and p_true >= self._cfg.dealbreaker_threshold
                per.append((a, p_true, says_true))
            votes = sum(1 for _a, _p, t in per if t and _a.flag != "red")
            triggered = votes * 2 > len(per)
            mixed = 0 < sum(1 for _a, _p, t in per if t) < len(per)
            unsure = mixed or any(
                (t and a.flag == "red") or (not t and a.flag == "red" and p >= 0.3)
                for a, p, t in per
            )
            dbs.append(
                DealbreakerResult(
                    text=text,
                    p_true=sum(p for _a, p, _t in per) / len(per),
                    confidence=sum(a.confidence for a, _p, _t in per) / len(per),
                    flag=_worst([a.flag for a, _p, _t in per]),
                    triggered=triggered and not mixed,
                    unsure=unsure or (triggered and mixed),
                )
            )
        triggered_dbs = [d for d in dbs if d.triggered]
        bucket = decide_bucket(
            score,
            self._threshold,
            self._cfg.uncertain_margin,
            bool(triggered_dbs),
            any(d.flag == "red" for d in dims),
            any(d.unsure for d in dbs),
            self._cfg.reject_gap,
        )
        ordered = sorted(dims, key=lambda d: d.position, reverse=(bucket != "reject"))
        reasons = [f"dealbreaker: {d.text}" for d in triggered_dbs]
        reasons += [f"{LABELS[d.name]}: {d.label}" for d in ordered]
        first = samples[0].res
        return ScoreResult(
            score=score,
            bucket=bucket,
            reasons=reasons[:3],
            dealbreakers=[d.text for d in triggered_dbs],
            dimensions=dims,
            dealbreaker_details=dbs,
            confidence=min(d.confidence for d in dims),
            backend=first.backend,
            model=first.model,
            cost_usd=sum(sm.res.cost_usd for sm in samples),
            latency_ms=sum(sm.res.latency_ms for sm in samples),
            fell_back=any(sm.res.fell_back for sm in samples),
            samples=len(samples),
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
    stopped_by_daily_cap: bool = False
    daily_cap_message: str = ""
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
            posting = posting_from_job(job)
        except ValueError:  # saved without posting details: it cannot be judged; carry on
            log.warning("score.unreadable_posting", job_id=job_id)
            out.failed.append(job_id)
            continue
        try:
            r = scorer.score(posting, job_id)
        except DecisionError as exc:  # unavailable backends, privacy guard, oversize state
            log.warning("score.failed", job_id=job_id, error=str(exc)[:200])
            out.failed.append(job_id)
            continue
        except CostCapExceeded as exc:
            log.warning("score.cap", error=str(exc))
            out.stopped_by_cap = True
            break
        except DailyCapReached as exc:
            out.stopped_by_daily_cap = True
            out.daily_cap_message = f"daily cap reached, {out.scored} of {len(ids[:limit])} scored"
            log.warning("score.daily_cap", error=str(exc)[:500])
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

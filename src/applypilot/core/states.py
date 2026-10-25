"""Job state machine. Every state change goes through transition()."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from applypilot.core.models import Event, Job, utcnow_iso

Actor = Literal["system", "user"]
ACTORS: tuple[Actor, ...] = ("system", "user")


class JobState(StrEnum):
    NEW = "new"
    SCORED = "scored"
    SHORTLISTED = "shortlisted"
    TAILORING = "tailoring"
    TAILORED = "tailored"
    FILLING = "filling"
    AWAITING_REVIEW = "awaiting_review"
    APPROVED = "approved"
    SUBMITTING = "submitting"
    SUBMITTED = "submitted"
    SUBMITTED_UNCONFIRMED = "submitted_unconfirmed"
    MANUAL = "manual"
    NEEDS_ATTENTION = "needs_attention"
    SKIPPED = "skipped"


S = JobState
_SYS: frozenset[Actor] = frozenset({"system"})
_USER: frozenset[Actor] = frozenset({"user"})
_BOTH: frozenset[Actor] = frozenset({"system", "user"})

# (from, to) -> who may trigger it (spec section 3.3)
_EDGES: dict[tuple[JobState, JobState], frozenset[Actor]] = {
    (S.NEW, S.SCORED): _SYS,
    (S.NEW, S.SKIPPED): _SYS,
    (S.NEW, S.MANUAL): _SYS,  # amendment A4: a pasted link no filler supports
    (S.SCORED, S.SHORTLISTED): _BOTH,
    (S.SCORED, S.SKIPPED): _BOTH,
    (S.SHORTLISTED, S.TAILORING): _BOTH,
    (S.TAILORING, S.TAILORED): _SYS,
    (S.TAILORING, S.NEEDS_ATTENTION): _SYS,
    (S.TAILORED, S.FILLING): _SYS,
    (S.FILLING, S.AWAITING_REVIEW): _SYS,
    (S.FILLING, S.MANUAL): _SYS,
    (S.FILLING, S.NEEDS_ATTENTION): _SYS,
    (S.AWAITING_REVIEW, S.APPROVED): _USER,
    (S.AWAITING_REVIEW, S.SKIPPED): _USER,
    (S.AWAITING_REVIEW, S.SHORTLISTED): _USER,
    (S.APPROVED, S.SUBMITTING): _USER,
    (S.APPROVED, S.AWAITING_REVIEW): _USER,  # amendment A5: un-approve to edit or drop
    (S.APPROVED, S.SKIPPED): _USER,
    (S.SUBMITTING, S.SUBMITTED): _SYS,
    (S.SUBMITTING, S.SUBMITTED_UNCONFIRMED): _SYS,
    (S.SUBMITTING, S.NEEDS_ATTENTION): _SYS,
    (S.SUBMITTED_UNCONFIRMED, S.SUBMITTED): _USER,
    (S.SUBMITTED_UNCONFIRMED, S.NEEDS_ATTENTION): _USER,
    (S.MANUAL, S.SKIPPED): _USER,
    (S.MANUAL, S.SHORTLISTED): _USER,
    (S.NEEDS_ATTENTION, S.SHORTLISTED): _USER,
    (S.NEEDS_ATTENTION, S.SKIPPED): _USER,
    # amendment A7: a skip is recoverable (an auto-skip once dropped a job the user labeled yes)
    (S.SKIPPED, S.SCORED): _BOTH,
    (S.SKIPPED, S.SHORTLISTED): _BOTH,
}

TRANSITIONS: dict[JobState, frozenset[JobState]] = {
    s: frozenset(b for (a, b) in _EDGES if a == s) for s in JobState
}
STUCK_STATES = (S.FILLING, S.SUBMITTING)


class IllegalTransition(ValueError):
    pass


class ConcurrentTransition(RuntimeError):
    """The job changed state between read and write."""


def validate_transition(src: JobState, dst: JobState, actor: Actor) -> None:
    allowed = _EDGES.get((src, dst))
    if allowed is None:
        raise IllegalTransition(f"{src.value} -> {dst.value} is not a legal transition")
    if actor not in allowed:
        raise IllegalTransition(f"{src.value} -> {dst.value} may not be triggered by {actor!r}")


def transition(
    session: Session,
    job_id: str,
    to: JobState,
    actor: Actor,
    note: str | None = None,
    now: str | None = None,
    _loaded: Job | None = None,
) -> None:
    """Validate, apply (compare-and-swap on the old state) and log one state change."""
    job = _loaded or session.get(Job, job_id)
    if job is None:
        raise LookupError(f"unknown job {job_id}")
    try:
        src = JobState(job.state)
    except ValueError as exc:
        raise IllegalTransition(f"job {job_id} has unknown state {job.state!r}") from exc
    validate_transition(src, to, actor)
    at = now or utcnow_iso()
    result = session.execute(
        update(Job)
        .where(Job.id == job_id, Job.state == src.value)
        .values(state=to.value, updated_at=at)
    )
    if result.rowcount != 1:  # type: ignore[attr-defined]
        raise ConcurrentTransition(f"job {job_id} was no longer in {src.value}")
    session.add(Event(job_id=job_id, from_state=src.value, to_state=to.value, at=at, note=note))
    session.flush()
    session.expire(job)


def reconcile_stuck(session: Session, now: str | None = None) -> list[str]:
    """On startup: jobs left in filling/submitting go to needs_attention. Never retries a submit."""
    ids = list(
        session.scalars(select(Job.id).where(Job.state.in_([s.value for s in STUCK_STATES])))
    )
    for job_id in ids:
        transition(
            session,
            job_id,
            S.NEEDS_ATTENTION,
            "system",
            note="restart reconcile: left in-flight, not retried automatically",
            now=now,
        )
    return ids

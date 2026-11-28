"""The task queue in the `tasks` table: what the web app and the bot ask for, the worker does.

Kinds: `apply` (a link or a job id: intake, tailor, fill, build the package), `submit` (an approved
job: dry run or live, decided by the config), `discover` (the daily fetch and score). A submit is
never retried, whatever happens: a crash in the middle of one must be checked by a person.
A `handoff` opens the visible Chrome with the floating panel for an approved job (you press the site's
Submit); it is never retried either.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from applypilot.core.models import Task, utcnow_iso

Kind = Literal["apply", "submit", "discover", "handoff"]
KINDS: tuple[Kind, ...] = ("apply", "submit", "discover", "handoff")
MAX_ATTEMPTS: dict[str, int] = {"apply": 2, "submit": 1, "discover": 3, "handoff": 1}
BACKOFF_MINUTES = (1, 5, 15)
OUTPUT_KEEP = 4000


def enqueue(
    session: Session,
    kind: Kind,
    job_id: str | None = None,
    payload: str = "",
    run_after: datetime | None = None,
) -> Task:
    """Add a task unless an identical one is already pending or running (a double click)."""
    if kind not in KINDS:
        raise ValueError(f"unknown task kind {kind!r}")
    dup = session.scalars(
        select(Task).where(
            Task.kind == kind,
            Task.job_id == job_id,
            Task.payload == payload,
            Task.state.in_(("pending", "running")),
        )
    ).first()
    if dup is not None:
        return dup
    task = Task(
        kind=kind, job_id=job_id, payload=payload, state="pending",
        run_after=(run_after or datetime.now(UTC)).isoformat(timespec="seconds"),
        created_at=utcnow_iso(),
    )  # fmt: skip
    session.add(task)
    session.flush()
    return task


def claim_next(session: Session, now: datetime | None = None) -> Task | None:
    """Oldest due pending task, moved to running by compare-and-swap (never shared)."""
    due = (now or datetime.now(UTC)).isoformat(timespec="seconds")
    for task in session.scalars(
        select(Task).where(Task.state == "pending", Task.run_after <= due).order_by(Task.id)
    ).all():
        won = session.execute(
            update(Task)
            .where(Task.id == task.id, Task.state == "pending")
            .values(state="running", attempts=Task.attempts + 1, started_at=utcnow_iso())
        )
        if won.rowcount == 1:  # type: ignore[attr-defined]
            session.commit()
            session.refresh(task)
            return task
    return None


def finish(
    session: Session, task_id: int, ok: bool, output: str = "", error: str | None = None,
    retry: bool = False, now: datetime | None = None,
) -> Task:  # fmt: skip
    """Record the end. A failed task is retried (with backoff) only if its kind allows more attempts
    and the caller says the failure was transient; a submit is never retried."""
    task = session.get(Task, task_id)
    if task is None:
        raise LookupError(f"unknown task {task_id}")
    task.output = output[-OUTPUT_KEEP:]
    task.error = None if ok else (error or "failed")[:500]
    if (
        ok
        or not retry
        or task.attempts >= MAX_ATTEMPTS.get(task.kind, 1)
        or task.kind in ("submit", "handoff")
    ):
        task.state = "done" if ok else "failed"
        task.finished_at = utcnow_iso()
    else:
        wait = BACKOFF_MINUTES[min(task.attempts - 1, len(BACKOFF_MINUTES) - 1)]
        task.state = "pending"
        task.run_after = ((now or datetime.now(UTC)) + timedelta(minutes=wait)).isoformat(
            timespec="seconds"
        )
    session.commit()
    return task


def recover_interrupted(session: Session) -> list[int]:
    """At startup: tasks left `running` by a process that died are failed, never re-run (a submit
    may have clicked). The exception is discovery, which is safe to repeat and is queued again.
    The job itself is parked by the state reconcile."""
    ids: list[int] = []
    for task in session.scalars(select(Task).where(Task.state == "running")):
        if task.kind == "discover" and task.attempts < MAX_ATTEMPTS["discover"]:
            # fetching and scoring only add what is missing, so running it again is safe
            task.state, task.run_after = "pending", utcnow_iso()
            task.error = "interrupted by a restart: it will run again"
        else:
            task.state, task.finished_at = "failed", utcnow_iso()
            task.error = "interrupted: the worker stopped while this was running"
        ids.append(task.id)
    session.commit()
    return ids


def pending_count(session: Session) -> int:
    return len(list(session.scalars(select(Task.id).where(Task.state.in_(("pending", "running"))))))

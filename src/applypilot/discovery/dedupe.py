"""Store postings by stable job id, then apply the rule filter to genuinely new jobs."""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from applypilot.core.models import Job, utcnow_iso
from applypilot.core.states import JobState, transition
from applypilot.discovery.base import JobPosting
from applypilot.discovery.filters import filter_posting
from applypilot.discovery.targets import SearchCriteria


class UpsertResult(BaseModel):
    new: list[str] = []
    changed: list[str] = []
    unchanged: list[str] = []


class IngestResult(BaseModel):
    upsert: UpsertResult
    dropped: dict[str, list[str]] = {}
    duplicates: dict[str, str] = {}  # job id -> the identical copy it repeats


def _meta(p: JobPosting) -> str:
    return p.model_dump_json(exclude={"description"})


def posting_from_job(job: Job) -> JobPosting:
    return JobPosting.model_validate_json(job.meta_json).model_copy(
        update={"description": job.description}
    )


def upsert_jobs(session: Session, postings: list[JobPosting]) -> UpsertResult:
    """Dedupe by stable id (ats:board:job_id). Changed content refreshes the row, not the state."""
    result = UpsertResult()
    seen: set[str] = set()
    now = utcnow_iso()
    for p in postings:
        if p.id in seen:
            continue
        seen.add(p.id)
        job = session.get(Job, p.id)
        digest = p.content_hash
        if job is None:
            session.add(
                Job(
                    id=p.id, source="discovery", company=p.company, title=p.title,
                    location=p.location, url=p.url, apply_url=p.apply_url, ats=p.ats,
                    description=p.description, content_hash=digest, meta_json=_meta(p),
                    state=JobState.NEW.value, fetched_at=now, updated_at=now,
                )
            )  # fmt: skip
            result.new.append(p.id)
        elif job.content_hash == digest:
            if job.meta_json != _meta(p):  # posted_at, salary etc. refresh without a "change"
                job.meta_json = _meta(p)
            result.unchanged.append(p.id)
        else:
            job.company, job.title, job.location = p.company, p.title, p.location
            job.url, job.apply_url, job.description = p.url, p.apply_url, p.description
            job.content_hash, job.meta_json, job.updated_at = digest, _meta(p), now
            result.changed.append(p.id)
    session.flush()
    return result


def ingest(
    session: Session,
    postings: list[JobPosting],
    criteria: SearchCriteria,
    now: datetime | None = None,
) -> IngestResult:
    """upsert + filter. Only newly inserted jobs are filtered; progressed jobs are left alone."""
    now = now or datetime.now(UTC)
    up = upsert_jobs(session, postings)
    dropped: dict[str, list[str]] = {}
    duplicates: dict[str, str] = {}
    # new jobs, and changed jobs that nobody has scored yet, get (re)filtered. Highest id first, so
    # of two identical new copies the lowest id is the one that stays.
    for job_id in sorted({*up.new, *up.changed}, reverse=True):
        job = session.get(Job, job_id)
        if job is None or job.state != JobState.NEW.value:
            continue
        res = filter_posting(posting_from_job(job), criteria, now)
        if not res.keep:
            dropped[job_id] = res.reasons
            transition(session, job_id, JobState.SKIPPED, "system", note="; ".join(res.reasons))
            continue
        twin = live_twin(session, job)
        if twin is not None:  # the same posting under another id: scoring it twice is waste
            duplicates[job_id] = twin
            transition(session, job_id, JobState.SKIPPED, "system", note=f"duplicate of {twin}")
    return IngestResult(upsert=up, dropped=dropped, duplicates=duplicates)


def live_twin(session: Session, job: Job) -> str | None:
    """Another job with the same company, title, location and content that is still in play.

    Postings that differ in location are NOT twins here (a role open in two cities is two choices);
    the jobs page groups those instead."""
    if not job.content_hash:
        return None
    return session.scalars(
        select(Job.id)
        .where(
            Job.id != job.id,
            Job.company == job.company,
            Job.title == job.title,
            Job.location == job.location,
            Job.content_hash == job.content_hash,
            Job.state != JobState.SKIPPED.value,
        )
        .order_by(Job.id)
    ).first()


def close_missing(session: Session, ats: str, board: str, seen_ids: set[str]) -> list[str]:
    """Skip not-yet-applied jobs whose posting left the board (a closed job cannot be applied to).

    Only `new` and `scored` jobs can be skipped by the state machine; later states are handled
    when the application page is opened. Callers must only pass a complete, successful fetch.
    """
    prefix = f"{ats}:{board.lower()}:"
    open_states = [JobState.NEW.value, JobState.SCORED.value]
    rows = session.scalars(select(Job).where(Job.ats == ats, Job.state.in_(open_states))).all()
    closed = [j.id for j in rows if j.id.startswith(prefix) and j.id not in seen_ids]
    for job_id in closed:
        transition(
            session, job_id, JobState.SKIPPED, "system", note="posting no longer on the board"
        )
    return closed


def refilter_new(
    session: Session, criteria: SearchCriteria, now: datetime | None = None
) -> dict[str, list[str]]:
    """Re-apply the rule filter to every job still `new` (for example after the targets changed).

    A job that now fails is skipped through the state machine with the reasons as the note. Jobs
    that already progressed (scored, shortlisted ...) are never touched. Returns {job_id: reasons}.
    """
    now = now or datetime.now(UTC)
    dropped: dict[str, list[str]] = {}
    for job in session.scalars(select(Job).where(Job.state == JobState.NEW.value)).all():
        try:
            posting = posting_from_job(job)
        except ValueError:  # saved without posting details (an old row): leave it alone
            continue
        res = filter_posting(posting, criteria, now)
        if not res.keep:
            note = "refilter: " + "; ".join(res.reasons)
            transition(session, job.id, JobState.SKIPPED, "system", note=note)
            dropped[job.id] = res.reasons
    return dropped

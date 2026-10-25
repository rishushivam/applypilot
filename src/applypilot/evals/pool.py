"""Pools of jobs to draw a label sheet from."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from applypilot.core.models import Job, Score
from applypilot.discovery.base import JobPosting
from applypilot.discovery.dedupe import posting_from_job


def scored_pool(session: Session) -> list[JobPosting]:
    """EVERY job that has been scored, whatever its bucket or state.

    Sampling from only the shortlist would hide the jobs the scorer rejected and inflate the base
    rate, so the label sheet is drawn from the whole scored set.
    """
    ids = select(Score.job_id).distinct()
    jobs = session.scalars(select(Job).where(Job.id.in_(ids)).order_by(Job.id)).all()
    return [posting_from_job(j) for j in jobs]

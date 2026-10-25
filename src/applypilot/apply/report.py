"""Applications that wait for the user, for the shortlist view."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from applypilot.core.models import Application, Job
from applypilot.core.states import JobState

_NEXT = {
    JobState.AWAITING_REVIEW: "applypilot review {id}",
    JobState.APPROVED: "applypilot submit {id}",
    JobState.MANUAL: "apply by hand (or `applypilot apply {id} --retry`)",
    JobState.NEEDS_ATTENTION: "see `applypilot review {id}`",
    JobState.SUBMITTED_UNCONFIRMED: "check your email or the company site",
}


def in_progress_lines(session: Session) -> list[str]:
    """One line per application that needs the user: review, submit, manual, attention."""
    states = [s.value for s in _NEXT]
    jobs = list(session.scalars(select(Job).where(Job.state.in_(states)).order_by(Job.updated_at)))
    if not jobs:
        return []
    out = ["APPLICATIONS NEEDING YOU"]
    for job in jobs:
        app = session.scalars(
            select(Application).where(Application.job_id == job.id).order_by(Application.id.desc())
        ).first()
        why = f" ({app.failure_reason})" if app is not None and app.failure_reason else ""
        out.append(
            f"  {job.state:22} {job.company} - {job.title}  [{job.id}]{why}"
            f"\n      next: {_NEXT[JobState(job.state)].format(id=job.id)}"
        )
    return out

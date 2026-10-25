"""Advisory score for a pasted link: recorded, shown, never decisive.

The user chose the link, so a low score cannot skip it. The job still walks the state machine
(new -> scored -> shortlisted, the second step as the user), so history stays complete.
"""

from __future__ import annotations

import json

from sqlalchemy.orm import Session

from applypilot.core.models import Job, Score
from applypilot.core.states import JobState, transition
from applypilot.scoring.scorer import ScoreResult


def record_advisory(
    session: Session, job_id: str, result: ScoreResult | None, why_none: str = ""
) -> None:
    job = session.get(Job, job_id)
    if job is None or job.state != JobState.NEW.value:
        return
    if result is not None:
        session.add(
            Score(
                job_id=job_id, score=result.score, reasons=json.dumps(result.reasons),
                dealbreakers=json.dumps(result.dealbreakers), model=result.model,
                cost_usd=result.cost_usd, bucket=result.bucket, confidence=result.confidence,
                backend=result.backend, detail_json=result.model_dump_json(),
            )
        )  # fmt: skip
        note = f"advisory score={result.score} bucket={result.bucket} (pasted link)"
    else:
        note = f"pasted link, no score: {why_none or 'scoring skipped'}"
    transition(session, job_id, JobState.SCORED, "system", note=note)
    transition(session, job_id, JobState.SHORTLISTED, "user", note="you pasted this link")

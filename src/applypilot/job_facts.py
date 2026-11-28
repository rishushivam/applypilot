"""Facts a job posting states (years required, work arrangement, location, deadline, tools), read
by Clairic with the exact words each came from. On request only: nothing here changes a job's state,
score or filter. The spend is logged like every other model call."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from applypilot.core.config import LoadedConfig
from applypilot.core.costs import CostGuard, DbCostRecorder
from applypilot.core.db import session_scope
from applypilot.core.models import Job
from applypilot.discovery.dedupe import posting_from_job
from applypilot.llm.clairic import JOB_FIELDS, ExtractionResult, build_extractor, extract_job_facts
from applypilot.llm.types import CallRecord, Usage

LABELS = {
    "years_required": "Years of experience asked",
    "work_arrangement": "Remote, hybrid or on-site",
    "location": "Location",
    "application_deadline": "Apply by",
    "required_tools": "Required tools",
}


def rows(result: ExtractionResult) -> list[dict[str, Any]]:
    """One display row per fact, in a fixed order; a fact the posting does not state says so."""
    out: list[dict[str, Any]] = []
    for name in JOB_FIELDS:
        got = result.values[name]
        value = ", ".join(got.value) if isinstance(got.value, list) else got.value
        out.append(
            {
                "label": LABELS[name],
                "value": "" if value is None else str(value),
                "found": value is not None,
                "quote": got.quote or "",
                "confidence": None if got.confidence is None else round(got.confidence * 100),
            }
        )
    return out


def job_facts(
    loaded: LoadedConfig, factory: sessionmaker[Session], job_id: str
) -> list[dict[str, Any]]:
    """Read the facts of one tracked job. Raises ValueError when extraction is off or the job is
    unknown, and ExtractionError when the call fails."""
    client = build_extractor(loaded)
    if client is None:
        raise ValueError("extraction is off: set extraction.enabled in the config")
    with session_scope(factory) as s:
        job = s.get(Job, job_id)
        if job is None:
            raise ValueError("no such job")
        posting = posting_from_job(job)
    cfg = loaded.config
    recorder = DbCostRecorder(factory, CostGuard(cfg.daily_spend_cap_usd, cfg.per_job_token_budget))
    recorder.before(job_id)
    result = extract_job_facts(client, posting)
    recorder.record(
        CallRecord(
            job_id=job_id, purpose="extract:job_facts", model=cfg.extraction.model,
            usage=Usage(input_tokens=result.input_tokens), cost_usd=result.cost_usd,
        )
    )  # fmt: skip
    return rows(result)

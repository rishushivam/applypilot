"""Tailor one job end to end: content, provenance check, PDF, ATS check, database, state machine."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import date
from pathlib import Path

from pydantic import BaseModel
from sqlalchemy.orm import Session

from applypilot.core.config import TailorConfig
from applypilot.core.models import Job, Resume, utcnow_iso
from applypilot.core.states import JobState, transition
from applypilot.discovery.dedupe import posting_from_job
from applypilot.llm.client import LLMClient
from applypilot.llm.decision import DecisionClient
from applypilot.profile.schema import Profile
from applypilot.resume.ats_check import AtsCheck, ats_check
from applypilot.resume.document import ResumeDocument, build_document
from applypilot.resume.extras import ResumeExtras
from applypilot.resume.fit import render_fit
from applypilot.resume.render import Renderer, RenderError
from applypilot.tailor.assemble import assemble
from applypilot.tailor.models import TailoredResume
from applypilot.tailor.offline import keyword_relevance
from applypilot.tailor.provenance import CheckResult, check_resume
from applypilot.tailor.rewrite import TailorFailed, rewrite_resume
from applypilot.tailor.select import score_relevance
from applypilot.tailor.summary import choose_summary


class TailorError(RuntimeError):
    """The job cannot be tailored (wrong state, missing client, no fit, failed ATS check)."""


class TailorResult(BaseModel):
    job_id: str
    resume_id: int
    pdf_path: str
    mode: str
    pages: int
    scale: float
    dropped: list[str]
    ats: AtsCheck
    check: CheckResult
    regenerations: int
    cost_usd: float
    models: list[str]
    tailored: TailoredResume
    document: ResumeDocument
    integrity_flags: list[str] = []
    summary_variant: str | None = None  # name of the user-written summary used, if any
    summary_notes: list[str] = []  # variants that were skipped, and why


def safe_name(job_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", job_id)[:120]


def _fail(session: Session, job_id: str, note: str) -> None:
    transition(session, job_id, JobState.NEEDS_ATTENTION, "system", note=note[:500])
    session.commit()  # the failure must survive the caller's rollback


def tailor_job(
    session: Session,
    job_id: str,
    profile: Profile,
    cfg: TailorConfig,
    today: date,
    renderer: Renderer,
    out_dir: Path,
    mode: str | None = None,
    decisions: DecisionClient | None = None,
    llm: LLMClient | None = None,
    protected: Mapping[str, str] | None = None,
    offline: bool = False,
    extras: ResumeExtras | None = None,
) -> TailorResult:
    job = session.get(Job, job_id)
    if job is None:
        raise TailorError(f"unknown job {job_id}")
    mode = mode or cfg.mode
    if mode not in ("select", "rewrite"):
        raise TailorError(f"unknown mode {mode!r}")
    if mode == "select" and decisions is None and not offline:
        raise TailorError("select mode needs a decision client")
    if mode == "rewrite" and llm is None:
        raise TailorError("rewrite mode needs an LLM client")
    state = JobState(job.state)
    if state in (JobState.SCORED, JobState.NEEDS_ATTENTION):
        transition(session, job_id, JobState.SHORTLISTED, "user", note="user asked to tailor")
    elif state is not JobState.SHORTLISTED:
        raise TailorError(
            f"job is {state.value}: only scored, shortlisted or needs_attention jobs are tailored"
        )
    transition(session, job_id, JobState.TAILORING, "system", note=f"tailor mode={mode}")
    session.commit()

    posting = posting_from_job(job)
    cost = 0.0
    models: list[str] = []
    flags: list[str] = []
    summary_variant: str | None = None
    summary_notes: list[str] = []
    rejected: list[str] = []
    regenerations = 0
    try:
        if mode == "select" and (decisions is not None or offline):
            if offline or decisions is None:
                rel = keyword_relevance(profile, posting, today)
            else:
                rel = score_relevance(
                    decisions, profile, posting, today, cfg.description_chars, job_id=job_id
                )
            tailored = assemble(profile, rel.levels, cfg, today)
            check = check_resume(tailored, profile, today)
            if not check.ok:
                raise TailorFailed(
                    "selected content failed the provenance check", check.violations, 1
                )
            cost, models, flags = rel.cost_usd, [rel.model], rel.integrity_flags
            if extras is not None and extras.summaries:
                # the user's own role-specific summary, used only if it is grounded in the profile
                chosen = choose_summary(
                    extras.summaries, profile, tailored, job.title, posting.description, today
                )
                if chosen is not None:
                    tailored = tailored.model_copy(
                        update={"summary": chosen.text, "summary_source_ids": chosen.source_ids}
                    )
                    summary_variant = chosen.name
                    summary_notes = [f"skipped {n}: {why}" for n, why in chosen.skipped.items()]
        elif mode == "rewrite" and llm is not None:
            out = rewrite_resume(llm, profile, posting, today, cfg, protected or {}, job_id)
            tailored, check = out.resume, out.check
            cost, models = out.cost_usd, [out.model]
            regenerations, rejected = out.regenerations, out.rejected
        else:  # unreachable: the clients were validated above
            raise TailorError("no client for the chosen mode")
        fit = render_fit(build_document(profile, tailored, extras), renderer, cfg.max_pages)
        ats = ats_check(fit.pdf, fit.doc, cfg.max_pages)
        if not ats.ok:
            raise TailorError("ATS text check failed: " + "; ".join(ats.failures[:5]))
    except (TailorFailed, RenderError, TailorError) as exc:
        _fail(session, job_id, f"tailoring failed: {exc}")
        raise
    except BaseException as exc:  # provider limits, privacy guard, anything unexpected
        _fail(session, job_id, f"tailoring stopped: {type(exc).__name__}: {str(exc)[:200]}")
        raise

    out_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = out_dir / f"{safe_name(job_id)}.pdf"
    pdf_path.write_bytes(fit.pdf)
    row = Resume(
        job_id=job_id,
        pdf_path=str(pdf_path),
        content_json=tailored.model_dump_json(),
        provenance_json=json.dumps(
            {
                "mode": mode,
                "check": check.model_dump(),
                "regenerations": regenerations,
                "rejected": rejected,
                "models": models,
                "dropped": fit.dropped,
                "scale": fit.scale,
                "cost_usd": cost,
                "integrity_flags": flags,
            }
        ),
        ats_check=ats.model_dump_json(),
        created_at=utcnow_iso(),
    )
    session.add(row)
    session.flush()
    transition(session, job_id, JobState.TAILORED, "system", note=f"resume ok: {fit.pages} page(s)")
    return TailorResult(
        job_id=job_id, resume_id=row.id, pdf_path=str(pdf_path), mode=mode, pages=fit.pages,
        scale=fit.scale, dropped=fit.dropped, ats=ats, check=check, regenerations=regenerations,
        cost_usd=cost, models=models, tailored=tailored, document=fit.doc, integrity_flags=flags,
        summary_variant=summary_variant, summary_notes=summary_notes,
    )  # fmt: skip

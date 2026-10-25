"""Prepare an application with the agent fallback: forms no adapter knows (ATS `other` / `unknown`).

Same outcome as `prepare_application`: a review package, `awaiting_review`, never a submit. What differs:
every field is flagged yellow or red (the agent is the least trusted way to fill), the package says so,
and the apply URL stored is the page the agent ended on (so the later dry run and send replay the same
fields there). Single-page forms replay well; a multi-step flow is a documented limit.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from applypilot.agent.actions import Element, host_allowed
from applypilot.agent.loop import AgentResult, build_keys, run_agent
from applypilot.apply.browser import Blocked
from applypilot.apply.models import PlannedField, ReviewPackage, file_sha256, schema_signature
from applypilot.apply.sensitivity import classify
from applypilot.apply.service import (
    ApplyError,
    DriverFactory,
    PrepareResult,
    _apply_observation,
    _park,
    _store,
    check_not_attempted,
    safe_dir,
)
from applypilot.core.config import AgentConfig
from applypilot.core.models import Application, Job, Resume, Score
from applypilot.core.states import JobState, transition
from applypilot.discovery.base import FormField, FormOption, FormSchema
from applypilot.llm.client import LLMClient
from applypilot.profile.fixed_answers import FixedAnswers
from applypilot.profile.schema import Profile, slug


def fields_from_run(
    elements: list[Element], names: dict[str, str], res: AgentResult, resume_name: str
) -> list[PlannedField]:
    """The package fields: what the agent typed or chose is kept (yellow); the rest stays blank and red."""
    out: list[PlannedField] = []
    for el in elements:
        if el.kind in ("button", "link"):
            continue
        sensitive, _k = classify(el.label)
        name = names.get(el.ref) or f"label:{slug(el.label)}"
        ftype = {"select": "single_select", "textarea": "textarea", "file": "file"}.get(
            el.kind, "text"
        )
        if el.kind in ("checkbox", "radio"):
            continue  # ticking is never done by the agent: a person does it in review
        f = PlannedField(
            name=name, label=el.label or name, type=ftype, required=el.required,
            sensitive=sensitive, options=[FormOption(label=o, value=o) for o in el.options],
        )  # fmt: skip
        if el.ref in res.typed:
            f.value, f.source, f.flag, f.note = (
                res.typed[el.ref],
                "agent",
                "yellow",
                "typed by the agent",
            )
        elif el.ref in res.chosen:
            f.value, f.source, f.flag, f.note = (
                res.chosen[el.ref],
                "agent",
                "yellow",
                "chosen by the agent",
            )
        elif el.ref in res.uploaded:
            f.value, f.source, f.flag, f.note = resume_name, "resume", "green", "resume"
        else:
            f.note = "the agent left this blank: answer it in review"
        out.append(f)
    return out


def prepare_with_agent(
    session: Session,
    job_id: str,
    *,
    profile: Profile,
    fixed: FixedAnswers,
    today: date,
    open_driver: DriverFactory,
    shots_dir: Path,
    llm: LLMClient,
    cfg: AgentConfig,
    step_cap: int,
    halt: Callable[[], str | None] | None = None,
) -> PrepareResult:
    """tailored -> filling -> awaiting_review (or manual / needs_attention). Never submits."""
    if halt is not None and (why := halt()):
        raise ApplyError(why)
    job = session.get(Job, job_id)
    if job is None:
        raise ApplyError(f"unknown job {job_id}")
    check_not_attempted(session, job_id)
    if job.state != JobState.TAILORED.value:
        raise ApplyError(f"job is {job.state}: only a tailored job can be filled")
    resume = session.scalars(
        select(Resume).where(Resume.job_id == job_id).order_by(Resume.id.desc())
    ).first()
    resume_path = Path(resume.pdf_path) if resume is not None else None
    if resume_path is None or not resume_path.is_file():
        raise ApplyError("no resume PDF for this job: run `applypilot tailor` first")
    transition(session, job_id, JobState.FILLING, "system", note="filling with the agent fallback")
    session.commit()
    score = session.scalars(
        select(Score).where(Score.job_id == job_id).order_by(Score.rowid.desc())
    ).first()
    url = job.apply_url or job.url
    pkg = ReviewPackage(
        job_id=job_id, company=job.company, title=job.title, apply_url=url, job_url=job.url,
        score=score.score if score else None, score_bucket=score.bucket if score else None,
        resume_path=str(resume_path), resume_sha256=file_sha256(resume_path),
        warnings=["filled by the agent fallback (unknown form): review EVERY field"],
    )  # fmt: skip
    app = Application(job_id=job_id)
    session.add(app)
    session.commit()
    allowed = [urlsplit(url).hostname or "", *cfg.allowed_hosts]
    try:
        with open_driver() as driver:
            driver.open(url)
            surface: Any = driver.agent_surface(allowed)  # type: ignore[attr-defined]
            res = run_agent(
                surface, llm, build_keys(profile, fixed, today), resume_path, step_cap,
                cfg.max_input_tokens, job_id,
            )  # fmt: skip
            if res.status in ("left_domain", "error") or (
                res.status == "gave_up" and not res.typed
            ):
                raise Blocked("unexpected", f"agent: {res.status}: {res.reason or 'no progress'}")
            elements = surface.snapshot()
            pkg.apply_url = driver.final_url()
            if not host_allowed(pkg.apply_url, allowed):
                raise Blocked("blocked", "the agent ended on a host that is not allowed")
            pkg.fields = fields_from_run(elements, surface.names, res, resume_path.name)
            shot = shots_dir / safe_dir(job_id) / "filled.png"
            driver.screenshot(shot)
            pkg.screenshots = [str(shot)]
            pkg.warnings.append(
                f"agent run: {res.status}, {res.steps} step(s), ${res.cost_usd:.4f}"
            )
            if res.status != "done":
                pkg.warnings.append(f"the agent stopped early ({res.status}): {res.reason}"[:200])
        if not pkg.fields:
            raise Blocked("unexpected", "the agent found no form fields on the page")
        app.form_schema = FormSchema(
            ats=job.ats, board="", job_id=job_id, readable=True, source="browser",
            fields=[FormField(name=f.name, label=f.label, type=f.type, required=f.required) for f in pkg.fields],
        ).model_dump_json()  # fmt: skip
        pkg.schema_signature = schema_signature(FormSchema.model_validate_json(app.form_schema))
        pkg.observed = {f.name: (f.value or "") for f in pkg.fields}
        _apply_observation(pkg, pkg.observed, {}, [])
        _store(app, pkg)
        transition(
            session, job_id, JobState.AWAITING_REVIEW, "system", note="package ready (agent)"
        )
        session.commit()
        return PrepareResult(
            job_id=job_id,
            state=JobState.AWAITING_REVIEW.value,
            package_hash=app.package_hash,
            cost_usd=res.cost_usd,
        )
    except Blocked as exc:
        reason = f"{exc.kind}: {exc.reason}"
        _park(session, job_id, JobState.MANUAL, reason)
        return PrepareResult(job_id=job_id, state=JobState.MANUAL.value, reason=reason)
    except BaseException as exc:
        reason = f"{type(exc).__name__}: {str(exc)[:300]}"
        _park(session, job_id, JobState.NEEDS_ATTENTION, reason)
        if not isinstance(exc, Exception):
            raise
        return PrepareResult(job_id=job_id, state=JobState.NEEDS_ATTENTION.value, reason=reason)

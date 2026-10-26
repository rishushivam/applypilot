"""`applypilot apply <url|job id>`, `review <job id>` and `submit <job id>`.

apply   paste a link (or name a job): intake, advisory score, tailor, fill the form, build the
        review package. It stops at `awaiting_review`; it never submits.
review  print the package; --set to answer a field yourself; --approve <hash> to approve exactly
        what you saw; --skip to drop the job.
submit  fill the approved package again, verify it, and click the final control once. DRY_RUN
        (config `dry_run`, default true) stops before the click.
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import typer
from sqlalchemy.orm import Session

from applypilot.agent.service import prepare_with_agent
from applypilot.apply import safety, service
from applypilot.apply.advisory import record_advisory
from applypilot.apply.browser import FormBrowser, FormDriver
from applypilot.apply.decisions import append_decision, decisions_path
from applypilot.apply.essays import EssayDrafter, LlmEssayDrafter
from applypilot.apply.models import ReviewPackage, package_hash
from applypilot.apply.pilot_report import (
    WRONG_SUBMISSION,
    build_pilot_report,
    format_pilot_report,
    window,
)
from applypilot.cli_common import ConfigOpt, DataDirOpt, chrome_profile, load, session_factory
from applypilot.cli_pipeline import (
    _build_decisions,
    _make_scorer,
    _profile,
    _targets,
)
from applypilot.cli_tailor import _build_llm_client, _renderer, _resolve_job, protected_values
from applypilot.core.config import LoadedConfig
from applypilot.core.costs import CostGuard, DbCostRecorder
from applypilot.core.db import session_scope
from applypilot.core.models import Job, Outcome
from applypilot.core.paths import detect_chrome
from applypilot.core.states import IllegalTransition, JobState, transition
from applypilot.discovery.base import AdapterError, AtsAdapter, Http
from applypilot.discovery.dedupe import posting_from_job
from applypilot.discovery.registry import adapter_for
from applypilot.intake.link import UNSUPPORTED_REASON, IntakeError, intake_link, store_job
from applypilot.profile.fixed_answers import load_fixed_answers
from applypilot.profile.schema import Profile
from applypilot.resume.extras import load_extras
from applypilot.tailor.service import tailor_job

MANUAL_EXIT = 3
SUPPORTED_ATS = ("greenhouse", "lever", "ashby")


def _http() -> Http:
    """The link-intake client: any public host, http or https. Tests replace this function."""
    return Http(allowed_hosts=None, allow_http=True, trust_env=False)


def _adapter(ats: str = "greenhouse") -> AtsAdapter:
    """The ATS adapter for a job (tests replace this function)."""
    return adapter_for(ats)


def _driver_factory(loaded: LoadedConfig, headed: bool) -> service.DriverFactory:
    """A fresh Chrome in the dedicated profile per use. Tests replace this function."""
    chrome = loaded.config.paths.chrome_path
    profile_dir = chrome_profile(loaded)

    def open_driver() -> AbstractContextManager[FormDriver]:
        return FormBrowser(profile_dir, Path(chrome) if chrome else detect_chrome(), not headed)

    return open_driver


def _reconcile(factory: Any) -> None:
    """Jobs a stopped process left in filling/submitting (untouched for 30 minutes) are parked."""
    with session_scope(factory) as s:
        moved = service.reconcile_stale(s)
    for jid in moved:
        typer.echo(
            f"NOTE: {jid} was left running by a process that stopped; it is now needs_attention. "
            "If it was submitting, check your email or the company site before anything else.",
            err=True,
        )


def _refuse_if_paused(loaded: LoadedConfig) -> None:
    why = safety.pause_reason(loaded.data_dir)
    if why is not None:
        typer.echo(f"Refused: {why}.", err=True)
        raise typer.Exit(2)


def _agent_ok(cfg: Any, ats: str, reason: str | None) -> bool:
    """The agent fallback handles only forms on an unrecognised system, and only when it is on.
    A blocked, closed or non-page link (a different reason) is never handed to it."""
    return bool(
        cfg.agent.enabled and ats in ("other", "unknown") and reason == UNSUPPORTED_REASON.get(ats)
    )


def _is_url(target: str) -> bool:
    """Anything that looks like an address is treated as a link (and refused if it is a bad one),
    not looked up as a job id."""
    low = target.lower()
    return "://" in low or low.startswith(("www.", "javascript:", "data:", "file:", "//"))


def _print_package(job: Job, pkg: ReviewPackage, state: str, current_hash: str) -> None:
    typer.echo(f"Application package: {job.company} - {job.title}   [{job.id}]  state: {state}")
    typer.echo(f"  apply page : {pkg.apply_url}")
    score = f"{pkg.score} ({pkg.score_bucket}, advisory)" if pkg.score is not None else "none"
    typer.echo(f"  score      : {score}")
    typer.echo(f"  resume     : {pkg.resume_path}  (sha256 {pkg.resume_sha256[:12]})")
    counts = pkg.counts()
    typer.echo(
        f"  fields     : {counts['green']} green, {counts['yellow']} yellow, {counts['red']} red"
    )
    typer.echo("\nFIELDS (source, flag)")
    for f in pkg.fields:
        value = "-" if f.blank else (f.value or "")
        if f.type == "textarea" and len(value) > 70:
            value = value[:67] + "..."
        flag = f.flag.upper().ljust(6)
        need = " *" if f.required else ""
        extra = f"  <- {f.source}" + (f" ({f.note})" if f.note else "")
        typer.echo(f"  [{flag}] {f.label.strip()[:46]}{need} [{f.name}] = {value}{extra}")
    todo = pkg.blocking_reds()
    if todo or pkg.warnings:
        typer.echo("\nWARNINGS")
        if todo:
            typer.echo(
                f"  ! {len(todo)} required field(s) need your input before you can approve: "
                + ", ".join(f.name for f in todo)
            )
        for w in pkg.warnings:
            typer.echo(f"  ! {w}")
    if pkg.screenshots:
        typer.echo("\nSCREENSHOTS")
        for s in pkg.screenshots:
            typer.echo(f"  {s}")
    typer.echo(f"\nPACKAGE HASH: {current_hash}")


def apply(
    target: str = typer.Argument(..., help="A job link, or the id of a job you already have"),
    offline: bool = typer.Option(False, "--offline", help="No model for tailoring or mapping"),
    no_score: bool = typer.Option(False, "--no-score", help="Skip the advisory score"),
    no_essays: bool = typer.Option(False, "--no-essays", help="Do not draft essay answers"),
    headed: bool = typer.Option(False, "--headed", help="Show Chrome while it fills the form"),
    retry: bool = typer.Option(False, "--retry", help="Re-fill a job that ended as manual"),
    config: Path = ConfigOpt,
    data_dir: Path | None = DataDirOpt,
) -> None:
    """Prepare an application for review. Never submits."""
    loaded = load(config, data_dir)
    _refuse_if_paused(loaded)
    cfg = loaded.config
    factory = session_factory(loaded)
    _reconcile(factory)
    warnings: list[str] = []
    with session_scope(factory) as s:
        if _is_url(target):
            try:
                result = intake_link(target, _http())
            except IntakeError as exc:
                typer.echo(f"Refused: {exc}", err=True)
                raise typer.Exit(2) from exc
            job = store_job(s, result)
            s.commit()  # the job row survives even when this command then exits non-zero
            jid = job.id
            typer.echo(f"JOB_ID={jid}")
            warnings += [
                f"posting text: removed instruction-like line: {x}" for x in result.integrity_flags
            ]
            warnings += result.hidden_flags
            typer.echo(
                f"Link: {result.final_url}\n  ATS: {result.ats}   job: {job.company} - {job.title}"
            )
            if not result.supported and not _agent_ok(cfg, result.ats, result.reason):
                if job.state == JobState.NEW.value:
                    transition(s, jid, JobState.MANUAL, "system", note=(result.reason or "")[:500])
                s.commit()
                typer.echo(f"MANUAL: {result.reason}. Nothing was filled; apply by hand.", err=True)
                raise typer.Exit(MANUAL_EXIT)
        else:
            jid = _resolve_job(s, target)
    profile = _profile(loaded, factory, use_draft=False)
    today = date.today()
    protected = protected_values(loaded, profile, today)
    recorder = DbCostRecorder(factory, CostGuard(cfg.daily_spend_cap_usd, cfg.per_job_token_budget))

    with session_scope(factory) as s:
        row = s.get(Job, jid)
        assert row is not None  # noqa: S101 - resolved just above
        state = JobState(row.state)
        job_ats = row.ats
        try:
            service.check_not_attempted(s, jid)
        except service.AlreadyAttempted as exc:
            typer.echo(f"Refused: {exc}", err=True)
            raise typer.Exit(2) from exc
        if state in (JobState.AWAITING_REVIEW, JobState.APPROVED):
            typer.echo(f"Already prepared (state {state.value}). Run: applypilot review {jid}")
            return
        if state is JobState.MANUAL:
            if not retry:
                typer.echo(
                    "This job ended as manual earlier. Run again with --retry to fill it.", err=True
                )
                raise typer.Exit(MANUAL_EXIT)
            transition(s, jid, JobState.SHORTLISTED, "user", note="retry after manual")
            state = JobState.SHORTLISTED
        use_agent = row.ats not in SUPPORTED_ATS and _agent_ok(
            cfg, row.ats, UNSUPPORTED_REASON.get(row.ats)
        )
        if row.ats not in SUPPORTED_ATS and not use_agent:
            if state is JobState.NEW:
                transition(s, jid, JobState.MANUAL, "system", note=f"no filler for {row.ats}")
            s.commit()
            typer.echo(f"MANUAL: no filler for {row.ats}; apply by hand.", err=True)
            raise typer.Exit(MANUAL_EXIT)
        if state is JobState.NEW:
            _advisory(loaded, factory, s, row, profile, no_score or offline)
            state = JobState.SHORTLISTED

    if state is not JobState.TAILORED:
        _tailor(loaded, factory, profile, jid, today, protected, recorder, offline)

    decisions = None if offline else _build_decisions(loaded, recorder, protected, None)
    drafter: EssayDrafter | None = (
        None
        if offline or no_essays
        else LlmEssayDrafter(_build_llm_client(loaded, recorder), protected)
    )
    fixed = load_fixed_answers(loaded.data_dir / "fixed_answers.yaml")
    extras = load_extras(loaded.data_dir / "resume_extras.yaml")
    with session_scope(factory) as s:
        try:
            if use_agent:  # an unknown form: the agent fallback (config agent.enabled)
                res = prepare_with_agent(
                    s, jid, profile=profile, fixed=fixed, today=today,
                    open_driver=_driver_factory(loaded, headed),
                    shots_dir=loaded.data_dir / "applications",
                    llm=_build_llm_client(loaded, recorder), cfg=cfg.agent,
                    step_cap=cfg.agent_step_cap, halt=lambda: safety.pause_reason(loaded.data_dir),
                )  # fmt: skip
            else:
                res = service.prepare_application(
                    s, jid, profile=profile, fixed=fixed, today=today, adapter=_adapter(job_ats),
                    open_driver=_driver_factory(loaded, headed),
                    shots_dir=loaded.data_dir / "applications", decisions=decisions, drafter=drafter,
                    warnings=warnings, halt=lambda: safety.pause_reason(loaded.data_dir),
                    extra_links=[(lk.label, lk.url) for lk in extras.links],
                )  # fmt: skip
        except service.ApplyError as exc:
            typer.echo(f"Cannot fill: {exc}", err=True)
            raise typer.Exit(1) from exc
        done = s.get(Job, jid)
        assert done is not None  # noqa: S101
        if res.state == JobState.AWAITING_REVIEW.value:
            app = service.latest_application(s, jid)
            assert app is not None  # noqa: S101
            pkg = service.load_package(app)
            _print_package(done, pkg, res.state, res.package_hash)
            typer.echo(
                f"\nNext: applypilot review {jid}   (then --approve {res.package_hash[:12]})"
            )
            return
    typer.echo(f"Stopped as {res.state}: {res.reason}", err=True)
    typer.echo("Drafts were kept. See `applypilot review` or fill the form by hand.", err=True)
    raise typer.Exit(MANUAL_EXIT if res.state == JobState.MANUAL.value else 1)


def _advisory(
    loaded: LoadedConfig, factory: object, s: Session, job: Job, profile: Profile, skip: bool
) -> None:
    """The score of a pasted link is shown and recorded, never used to skip it."""
    if skip:
        record_advisory(s, job.id, None, "skipped")
        return
    try:
        scorer = _make_scorer(
            loaded, factory, profile, _targets(loaded, required=False).search, None, True
        )
        result = scorer.score(posting_from_job(job), job.id)
    except Exception as exc:  # noqa: BLE001 - the score is advisory; any failure only skips it
        typer.echo(f"  (no score: {type(exc).__name__}: {str(exc)[:120]})", err=True)
        record_advisory(s, job.id, None, type(exc).__name__)
        return
    record_advisory(s, job.id, result)
    typer.echo(
        f"  advisory score {result.score} ({result.bucket}): " + "; ".join(result.reasons[:2])
    )


def _tailor(
    loaded: LoadedConfig, factory: Any, profile: Profile, jid: str, today: date,
    protected: dict[str, str], recorder: DbCostRecorder, offline: bool,
) -> None:  # fmt: skip
    cfg = loaded.config
    decisions = None if offline else _build_decisions(loaded, recorder, protected, None)
    renderer = _renderer(loaded)
    failure: Exception | None = None
    result = None
    try:
        try:
            with session_scope(factory) as s:
                result = tailor_job(
                    s, jid, profile, cfg.tailor, today, renderer,
                    loaded.data_dir / "resumes", "select", decisions, None, protected,
                    offline=offline, extras=load_extras(loaded.data_dir / "resume_extras.yaml"),
                )  # fmt: skip
        except Exception as exc:  # noqa: BLE001 - tailor_job records its own failures first
            failure = exc
    finally:
        close = getattr(renderer, "__exit__", None)
        if close is not None:
            close(None, None, None)
    if failure is not None or result is None:  # outside the session scope: Exit must not roll back
        with session_scope(factory) as s:
            row = s.get(Job, jid)
            state = row.state if row is not None else "unknown"
        typer.echo(f"Tailoring failed (job is now {state}): {failure}", err=True)
        raise typer.Exit(1) from failure
    typer.echo(f"  resume: {result.pdf_path} ({result.pages} page(s))")


def review(
    job_id: str = typer.Argument(..., help="Job id (or a unique part of it)"),
    approve: str = typer.Option(None, "--approve", help="Approve the package with this hash"),
    set_: list[str] = typer.Option([], "--set", help="name=value: answer a field yourself"),
    skip: bool = typer.Option(False, "--skip", help="Drop this job"),
    unapprove: bool = typer.Option(False, "--unapprove", help="Withdraw an approval to edit"),
    config: Path = ConfigOpt,
    data_dir: Path | None = DataDirOpt,
) -> None:
    """Show the review package; answer fields, approve or skip."""
    loaded = load(config, data_dir)
    factory = session_factory(loaded)
    _reconcile(factory)
    with session_scope(factory) as s:
        jid = _resolve_job(s, job_id)
        job = s.get(Job, jid)
        assert job is not None  # noqa: S101
        try:
            if unapprove:
                service.unapprove(s, jid)
                typer.echo(f"Approval withdrawn for {jid}: it is awaiting review again.")
                return
            for item in set_:
                name, sep, value = item.partition("=")
                if not sep or not name.strip():
                    raise typer.BadParameter(f"--set needs name=value (got {item!r})")
                service.set_answer(s, jid, name.strip(), value.strip())
            if skip:
                transition(s, jid, JobState.SKIPPED, "user", note="skipped at review")
                append_decision(s, decisions_path(loaded.data_dir), jid, "skipped")
                typer.echo(f"Skipped {jid}.")
                return
            if approve:
                h = service.approve(s, jid, approve)
                append_decision(s, decisions_path(loaded.data_dir), jid, "approved")
                typer.echo(f"Approved {jid} (hash {h[:12]}). To send it: applypilot submit {jid}")
                return
        except (service.ApplyError, IllegalTransition) as exc:
            note = " Nothing was changed." if set_ else ""
            typer.echo(f"Refused: {exc}.{note}".replace("..", "."), err=True)
            raise typer.Exit(2) from exc
        app = service.latest_application(s, jid)
        if app is None:
            typer.echo("No application package yet. Run `applypilot apply` first.", err=True)
            raise typer.Exit(1)
        pkg = service.load_package(app)
        h = package_hash(pkg)
        service.mark_review_shown(s, jid)
        _print_package(job, pkg, job.state, h)
        if app.failure_reason:
            typer.echo(f"\nEnded because: {app.failure_reason}")
        if job.state == JobState.AWAITING_REVIEW.value:
            typer.echo(f"\nTo approve exactly this: applypilot review {jid} --approve {h[:12]}")


def submit(
    job_id: str = typer.Argument(..., help="Job id (or a unique part of it)"),
    yes: bool = typer.Option(False, "--yes", help="Really send it (needed when dry_run is off)"),
    headed: bool = typer.Option(False, "--headed"),
    config: Path = ConfigOpt,
    data_dir: Path | None = DataDirOpt,
) -> None:
    """Send an approved application (or rehearse it while dry_run is on)."""
    loaded = load(config, data_dir)
    cfg = loaded.config
    factory = session_factory(loaded)
    _refuse_if_paused(loaded)
    if not cfg.dry_run and not yes:
        typer.echo("dry_run is off: add --yes to really send this application.", err=True)
        raise typer.Exit(2)
    if not cfg.dry_run and not safety.live_confirmed(loaded.data_dir):
        typer.echo(
            "dry_run is off but you have not confirmed live sending yet. Run "
            "`applypilot confirm-live` once (you type a sentence), then try again.",
            err=True,
        )
        raise typer.Exit(2)
    _reconcile(factory)
    with session_scope(factory) as s:
        jid = _resolve_job(s, job_id)
        try:
            res = service.submit(
                s, jid, open_driver=_driver_factory(loaded, headed),
                shots_dir=loaded.data_dir / "applications", dry_run=cfg.dry_run,
                daily_cap=cfg.daily_apply_cap, today=date.today(),
                halt=lambda: safety.pause_reason(loaded.data_dir),
            )  # fmt: skip
        except service.SubmitRefused as exc:
            typer.echo(f"Refused: {exc}", err=True)
            raise typer.Exit(2) from exc
        except (AdapterError, service.ApplyError) as exc:
            typer.echo(f"Failed: {exc}", err=True)
            raise typer.Exit(1) from exc
    typer.echo(f"{res.detail}\n  state: {res.state}\n  evidence: {res.screenshot}")
    if res.state in (JobState.NEEDS_ATTENTION.value, JobState.SUBMITTED_UNCONFIRMED.value):
        raise typer.Exit(1)


def handoff(
    job_id: str = typer.Argument(..., help="Job id (or a unique part of it)"),
    no_terminal: bool = typer.Option(
        False, "--no-terminal", help="Take the answer from the panel only (the web app starts it)"
    ),
    config: Path = ConfigOpt,
    data_dir: Path | None = DataDirOpt,
) -> None:
    """Fill an APPROVED application on screen, then YOU solve the captcha and press Submit."""
    import threading

    loaded = load(config, data_dir)
    cfg = loaded.config
    factory = session_factory(loaded)
    _refuse_if_paused(loaded)
    if not safety.live_confirmed(loaded.data_dir):
        typer.echo("Run `applypilot confirm-live` once first (you type a sentence).", err=True)
        raise typer.Exit(2)

    def make_draft(jid: str) -> Any:
        """The "Ask AI" button: a draft for one open text question from your profile facts (Groq or the
        provider in config.yaml). Built on first use; protected questions never reach it."""
        state: dict[str, Any] = {}

        def draft(field: Any, instruction: str) -> str:
            from applypilot.apply.essays import LlmEssayDrafter

            if not state:
                profile = _profile(loaded, factory, use_draft=False)
                today = date.today()
                recorder = DbCostRecorder(
                    factory, CostGuard(cfg.daily_spend_cap_usd, cfg.per_job_token_budget)
                )
                state["profile"], state["today"] = profile, today
                state["drafter"] = LlmEssayDrafter(
                    _build_llm_client(loaded, recorder), protected_values(loaded, profile, today)
                )
                with session_scope(factory) as s2:
                    job_row = s2.get(Job, jid)
                    assert job_row is not None  # noqa: S101 - the job exists: it is approved
                    state["posting"] = posting_from_job(job_row)
            res = state["drafter"].draft(
                field.label, state["profile"], state["posting"], state["today"], jid,
                instruction=instruction,
            )  # fmt: skip
            if res.text is None:
                raise ValueError(f"no draft passed the checks: {res.reason}")
            return str(res.text)

        return draft

    def ask(driver: Any, differences: list[str], pkg: ReviewPackage) -> str:
        from applypilot.apply.handoff_ui import HandoffPanel, install

        if differences:
            typer.echo(f"NOTE: the form differs from the approved package for: {differences}")
        panel = HandoffPanel(
            driver, pkg.fields, make_draft(pkg.job_id), pkg.company, pkg.title,
            uploads_dir=loaded.data_dir / "uploads" / "handoff",
        )  # fmt: skip
        page = getattr(driver, "page", None)
        if page is not None:
            install(panel, page)
        typer.echo(
            "\nChrome is open with the form filled and a panel at the bottom right. Answer the open\n"
            "questions there, solve any captcha yourself and press the SITE'S Submit. I never click\n"
            "it. When you are done press a button on the panel (or press Enter here)."
        )
        done = threading.Event()

        def wait_for_enter() -> None:
            input()
            done.set()

        if not no_terminal:
            threading.Thread(target=wait_for_enter, daemon=True).start()
        ticks = 0
        start_url = page.url if page is not None else ""
        while panel.result is None and not done.is_set():
            if page is None:
                done.wait(0.3)
                continue
            try:
                page.wait_for_timeout(200)
                panel.pump()
                ticks += 1
                if ticks % 8 == 0 and page.url != start_url and driver.looks_confirmed():
                    page.evaluate("window.__apSuggest && window.__apSuggest()")
            except Exception:  # noqa: BLE001 - the window was closed
                break
        if panel.result is not None:
            return panel.result
        if no_terminal:  # the window was closed without an answer: nothing is recorded
            return "no"
        reply = typer.prompt(
            "Did the site show a confirmation that it was sent? [yes / no / unsure]",
            default="unsure",
        )
        return reply.strip().lower() if reply.strip().lower() in ("yes", "no") else "unsure"

    _reconcile(factory)
    with session_scope(factory) as s:
        jid = _resolve_job(s, job_id)
        try:
            res = service.handoff(
                s, jid, open_driver=_driver_factory(loaded, True),
                shots_dir=loaded.data_dir / "applications", daily_cap=cfg.daily_apply_cap,
                today=date.today(), ask=ask, halt=lambda: safety.pause_reason(loaded.data_dir),
            )  # fmt: skip
        except service.SubmitRefused as exc:
            typer.echo(f"Refused: {exc}", err=True)
            raise typer.Exit(2) from exc
    typer.echo(f"{res.detail}\n  state: {res.state}")


def report(
    weekly: bool = typer.Option(False, "--week", help="The last 7 days instead of one day"),
    day: str = typer.Option(
        None, "--date", help="YYYY-MM-DD, the last day covered (default today, UTC)"
    ),
    config: Path = ConfigOpt,
    data_dir: Path | None = DataDirOpt,
) -> None:
    """Pilot report: states, review time, manual fixes, cost, safety counts, shortlist precision."""
    loaded = load(config, data_dir)
    try:
        d = date.fromisoformat(day) if day else datetime.now(UTC).date()
    except ValueError as exc:
        raise typer.BadParameter(f"--date must be YYYY-MM-DD, got {day!r}") from exc
    start, end = window(d, weekly)
    with session_scope(session_factory(loaded)) as s:
        typer.echo(format_pilot_report(build_pilot_report(s, start, end)))


def mark_wrong(
    job_id: str = typer.Argument(..., help="Job id (or a unique part of it)"),
    note: str = typer.Argument(..., help="What was wrong with the submission"),
    config: Path = ConfigOpt,
    data_dir: Path | None = DataDirOpt,
) -> None:
    """Record that a submitted application was wrong (counted by `report`; must stay 0)."""
    loaded = load(config, data_dir)
    with session_scope(session_factory(loaded)) as s:
        jid = _resolve_job(s, job_id)
        s.add(Outcome(job_id=jid, status=WRONG_SUBMISSION, notes=note[:500]))
    typer.echo(f"Recorded: {jid} was a wrong submission.")

"""Prepare, review, approve and submit one application.

The safety rules (spec section 9) live here, in code:
- Nothing is submitted unless the job is `approved` AND the approval hash equals the hash of the
  stored package AND the resume file on disk still has the approved bytes AND the form, re-filled
  from that package, shows exactly the approved answers.
- DRY_RUN (config `dry_run`, default true) fills and verifies but never clicks the final control.
- The state moves to `submitting` and is committed BEFORE the click. A crash after that leaves the
  job in `submitting`; restart reconcile sends it to `needs_attention` and it is never retried
  automatically, so one approval can never produce two submissions.
- A captcha, login wall, block or unparseable form ends the job as `manual` (drafts kept).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import structlog
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from applypilot.apply import action_cache, memory
from applypilot.apply.browser import Blocked, FormDriver, SubmitReport
from applypilot.apply.essays import EssayDrafter, EssayResult
from applypilot.apply.mapper import Mapper, match_option, norm, place_words, split_multi
from applypilot.apply.models import (
    PlannedField,
    ReviewPackage,
    file_sha256,
    package_hash,
    schema_signature,
)
from applypilot.core.models import Application, Event, Job, Resume, Score, utcnow_iso
from applypilot.core.states import JobState, transition
from applypilot.discovery.base import AtsAdapter, FormSchema, JobRef
from applypilot.discovery.dedupe import posting_from_job
from applypilot.llm.decision import DecisionClient
from applypilot.profile.fixed_answers import FixedAnswers
from applypilot.profile.schema import Profile

CONF_IN_FLIGHT = "in_flight"
log = structlog.get_logger()
DriverFactory = Callable[[], AbstractContextManager[FormDriver]]


class ApplyError(RuntimeError):
    """The job is not in a state or shape that this step can handle."""


class SubmitRefused(ApplyError):
    """A safety rule refused the submit. Nothing was clicked."""


class AlreadyAttempted(ApplyError):
    """A submit was attempted before and its outcome is unknown or confirmed: no second attempt."""


def safe_dir(job_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", job_id)[:120]


def latest_application(session: Session, job_id: str) -> Application | None:
    return session.scalars(
        select(Application).where(Application.job_id == job_id).order_by(Application.id.desc())
    ).first()


def load_package(app: Application) -> ReviewPackage:
    return ReviewPackage.model_validate_json(app.answers_json)


def _store(app: Application, pkg: ReviewPackage) -> None:
    app.answers_json = pkg.model_dump_json()
    app.package_hash = package_hash(pkg)
    app.screenshots = json.dumps(pkg.screenshots)


def check_not_attempted(session: Session, job_id: str) -> None:
    """A job whose submit was attempted (confirmed or not) is never filled and sent again here."""
    for app in session.scalars(select(Application).where(Application.job_id == job_id)):
        if app.confirmation == CONF_IN_FLIGHT or (app.confirmation or "").startswith(
            ("unconfirmed", "submitted")
        ):
            raise AlreadyAttempted(
                "a submit was attempted for this job before and its outcome is "
                f"{app.confirmation!r}. Check your email or the company site before applying again."
            )


class PrepareResult(BaseModel):
    job_id: str
    state: str
    package_hash: str = ""
    reason: str | None = None
    cost_usd: float = 0.0


def job_ref(job: Job) -> JobRef:
    p = posting_from_job(job)
    return JobRef(ats=p.ats, board=p.board, job_id=p.job_id)


def prepare_application(
    session: Session,
    job_id: str,
    *,
    profile: Profile,
    fixed: FixedAnswers,
    today: date,
    adapter: AtsAdapter,
    open_driver: DriverFactory,
    shots_dir: Path,
    decisions: DecisionClient | None = None,
    drafter: EssayDrafter | None = None,
    warnings: list[str] | None = None,
    halt: Callable[[], str | None] | None = None,
    extra_links: Sequence[tuple[str, str]] = (),
) -> PrepareResult:
    """tailored -> filling -> awaiting_review (or manual, or needs_attention). Never submits.
    `halt` returns a reason while the emergency stop is on; nothing is touched then."""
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
    transition(session, job_id, JobState.FILLING, "system", note="filling the application form")
    session.commit()

    posting = posting_from_job(job)
    score = session.scalars(
        select(Score).where(Score.job_id == job_id).order_by(Score.rowid.desc())
    ).first()
    pkg = ReviewPackage(
        job_id=job_id, company=job.company, title=job.title, apply_url=job.apply_url or job.url,
        job_url=job.url, score=score.score if score else None,
        score_bucket=score.bucket if score else None, resume_path=str(resume_path),
        resume_sha256=file_sha256(resume_path), warnings=list(warnings or []),
    )  # fmt: skip
    app = Application(job_id=job_id)
    session.add(app)
    box = {"cost": 0.0}

    def plan(schema: FormSchema) -> None:
        """Map every field, store the drafts (kept even if the browser step is blocked)."""
        if not [f for f in schema.fields if f.type != "hidden"]:
            raise Blocked("unexpected", "the form has no questions we can read")
        app.form_schema = schema.model_dump_json()
        # Commit before any model call: the cost recorder writes through its own connection, and
        # an open write transaction here (the autoflush of this row) would make it time out with
        # "database is locked" (found in the first live run).
        session.commit()
        mapper = Mapper(
            profile, fixed, today, posting, resume_path, session, decisions, drafter, job_id,
            extra_links,
        )  # fmt: skip
        pkg.fields = mapper.map(schema)
        pkg.schema_signature = schema_signature(schema)
        box["cost"] = mapper.cost_usd
        pkg.warnings += mapper.warnings
        _store(app, pkg)
        session.flush()
        session.commit()
        stuck = [
            f.label.strip()
            for f in pkg.fields
            if f.required and f.blank and f.type in ("file", "unknown")
        ]
        if stuck:  # nothing the user can type fixes these: hand the form back, drafts kept
            raise Blocked(
                "unexpected",
                "the form requires something this tool cannot supply (a file upload or an "
                "unsupported control): " + ", ".join(stuck[:4]),
            )

    try:
        schema = adapter.get_form_schema(job_ref(job))
        browser_read = not schema.readable and job.ats in BROWSER_READ_ATS
        if not schema.readable and not browser_read:
            raise Blocked("unexpected", schema.note or "the form questions cannot be read")
        if not browser_read:
            plan(schema)
        with open_driver() as driver:
            driver.open(pkg.apply_url)
            if browser_read:  # Lever, Ashby: no public question API, read the live page
                schema = _read_or_cached(session, driver, job, pkg)
                plan(schema)
            report = driver.fill(pkg.fields, resume_path)
            shot = shots_dir / safe_dir(job_id) / "filled.png"
            driver.screenshot(shot)
        pkg.screenshots = [str(shot)]
        pkg.observed = report.observed
        for u in report.unplanned:  # required on the page but not in the form API
            shown = u.get("shown", "").strip()
            if (
                shown
            ):  # the page filled it itself (the phone box sets the country): record, read back
                pkg.fields.append(
                    PlannedField(
                        name=u["name"], label=u["label"], type="text", required=True, value=shown,
                        source="page", flag="yellow",
                        note="the page filled this itself; it is read back, not typed",
                    )
                )  # fmt: skip
            else:  # nothing there: you answer it
                pkg.fields.append(
                    PlannedField(
                        name=u["name"], label=u["label"], type="text", required=True,
                        note="on the page but not in the form's API: set it with `review --set`",
                    )
                )  # fmt: skip
        _apply_observation(pkg, report.observed, report.failed, report.missing)
        _store(app, pkg)
        transition(session, job_id, JobState.AWAITING_REVIEW, "system", note="package ready")
        session.commit()
        return PrepareResult(
            job_id=job_id, state=JobState.AWAITING_REVIEW.value, package_hash=app.package_hash,
            cost_usd=box["cost"],
        )  # fmt: skip
    except Blocked as exc:
        reason = f"{exc.kind}: {exc.reason}"
        _park(session, job_id, JobState.MANUAL, reason)
        return PrepareResult(
            job_id=job_id, state=JobState.MANUAL.value, reason=reason, cost_usd=box["cost"]
        )
    except BaseException as exc:  # a decision failure, a crash, Ctrl-C: nothing is guessed
        reason = f"{type(exc).__name__}: {str(exc)[:300]}"
        _park(session, job_id, JobState.NEEDS_ATTENTION, reason)
        if not isinstance(exc, Exception):
            raise
        return PrepareResult(
            job_id=job_id, state=JobState.NEEDS_ATTENTION.value, reason=reason, cost_usd=box["cost"]
        )


BROWSER_READ_ATS = ("lever", "ashby")


def _read_or_cached(
    session: Session, driver: FormDriver, job: Job, pkg: ReviewPackage
) -> FormSchema:
    """The page's form: from the cache when its shape is known, else read from the page and cached.
    A form that differs from the one last filled for this job is flagged for full review."""
    p = posting_from_job(job)
    fp = driver.form_fingerprint()
    cached = action_cache.get(session, job.ats, fp)
    if cached is not None:
        schema = cached.model_copy(update={"board": p.board, "job_id": p.job_id})
    else:
        schema = driver.read_form_schema(job.ats, p.board, p.job_id)
        action_cache.put(session, job.ats, fp, schema)
    before = latest_application(session, job.id)
    if before is not None and before.form_schema not in ("", "{}"):
        try:
            old = FormSchema.model_validate_json(before.form_schema)
            if schema_signature(old) != schema_signature(schema):
                pkg.warnings.append(
                    "the form changed since it was last filled for this job: review every field"
                )
        except ValueError:
            pass
    return schema


def _park(session: Session, job_id: str, to: JobState, reason: str) -> None:
    """End a failed prepare in `to`, with the reason on the application. The session is rolled back
    first: whatever broke it (a database error, an interrupt) must not stop the state change."""
    session.rollback()
    app = latest_application(session, job_id)
    if app is None:
        app = Application(job_id=job_id)
        session.add(app)
    app.failure_reason = reason
    transition(session, job_id, to, "system", note=reason[:500])
    session.commit()


def reconcile_stale(
    session: Session, max_age_minutes: int = 30, now: datetime | None = None
) -> list[str]:
    """Jobs left in `filling` or `submitting` by a process that died go to needs_attention.

    Only jobs untouched for `max_age_minutes` are moved, so a command running in another terminal
    is never cut off. Nothing is retried: a `submitting` job has an in-flight mark and stays blocked
    until the user has checked the company's site."""
    cutoff = ((now or datetime.now(UTC)) - timedelta(minutes=max_age_minutes)).isoformat(
        timespec="seconds"
    )
    stuck = (JobState.FILLING.value, JobState.SUBMITTING.value)
    moved: list[str] = []
    for job in session.scalars(select(Job).where(Job.state.in_(stuck), Job.updated_at < cutoff)):
        transition(
            session, job.id, JobState.NEEDS_ATTENTION, "system",
            note=f"left in {job.state} by a stopped process; not retried automatically",
        )  # fmt: skip
        moved.append(job.id)
    session.commit()
    return moved


def _apply_observation(
    pkg: ReviewPackage, observed: dict[str, str], failed: dict[str, str], missing: list[str]
) -> None:
    """Fields the page did not take, or shows differently, turn red so nobody approves them. A field
    we planned to leave blank that the page fills in by itself (a default, autofill, a pre-ticked
    box) is marked `prefilled`: it would be sent as it is, so it blocks approval until the user
    sets that field explicitly."""
    for f in pkg.fields:
        if f.blank:
            shown = observed.get(f.name, "")
            if f.name not in failed and norm(shown):
                f.prefilled, f.flag = True, "red"
                f.note = (
                    f"the page pre-fills this field ({shown[:60]!r}); set it yourself to accept"
                )
            continue
        if f.name in failed:
            f.flag, f.note = "red", f"could not fill it: {failed[f.name]}"
        elif f.name in missing:
            f.flag, f.note = "red", "this field is not on the page"
        elif f.name in observed and not values_match(observed[f.name], f):
            f.flag, f.note = "red", "the page shows a different value than planned"


LOCATION_FIELDS = ("location", "candidate-location", "_systemfield_location")


def values_match(observed: str, f: PlannedField) -> bool:
    intended = f.value or ""
    if (
        f.name in LOCATION_FIELDS
    ):  # an autocomplete expands "Gurugram" to "Gurugram, Haryana, India"
        want, got = place_words(intended), place_words(observed)
        return bool(want) and got[:1] == want[:1] and set(want) <= set(got)
    if f.type == "file":
        return norm(Path(observed).name) == norm(Path(intended).name)
    if f.type == "multi_select":
        return {norm(v) for v in split_multi(observed)} == {norm(v) for v in split_multi(intended)}
    a, b = norm(observed), norm(intended)
    if f.type == "textarea":
        return a == b
    # exact, ignoring case, punctuation and spacing ("+91 99999 11111" vs "+919999911111"); never
    # a substring test: "No" must not match "No, but I will need sponsorship later"
    return a.replace(" ", "") == b.replace(" ", "")


# ---- review ------------------------------------------------------------------------------------


def set_answer(session: Session, job_id: str, name: str, value: str) -> ReviewPackage:
    """The user's own answer for one field. It replaces whatever was planned and changes the hash,
    so an earlier approval (there can be none while awaiting_review) can never cover it."""
    job = session.get(Job, job_id)
    app = latest_application(session, job_id)
    if job is None or app is None or job.state != JobState.AWAITING_REVIEW.value:
        raise ApplyError("answers can only be edited while the job is awaiting review")
    pkg = load_package(app)
    field = next((f for f in pkg.fields if f.name == name), None)
    if field is None:
        raise ApplyError(f"no field named {name!r}: " + ", ".join(f.name for f in pkg.fields))
    if field.type in ("single_select", "multi_select"):
        wanted = split_multi(value) if field.type == "multi_select" else [value]
        labels: list[str] = []
        for w in wanted:
            opt = match_option(w, field.options)  # exact, yes/no, or one unambiguous match
            if opt is None:
                raise ApplyError(
                    f"{w!r} is not an option of {name!r}: "
                    + ", ".join(o.label for o in field.options)
                )
            labels.append(opt.label)
        if not labels:
            raise ApplyError("give at least one option")
        value = "; ".join(labels)
    if field.type == "file":
        raise ApplyError("file fields are set by the resume, not by hand")
    previous = field.source
    field.value, field.source, field.flag, field.note = value, "user", "green", "entered by you"
    field.prefilled = False
    session.add(  # a manual fix, for the pilot report
        Event(
            job_id=job_id, from_state=job.state, to_state="field_edited", note=f"{name}|{previous}"
        )
    )
    app.approved_hash = None
    _store(app, pkg)
    session.flush()
    return pkg


UPLOAD_EXTENSIONS = (".pdf", ".doc", ".docx", ".txt", ".rtf", ".png", ".jpg", ".jpeg")
MAX_UPLOAD_BYTES = 5_000_000


def clean_upload_name(filename: str) -> str:
    """A safe file name from whatever the browser sent: no folders, no odd characters."""
    base = Path(filename.replace("\\", "/")).name
    base = re.sub(r"[^A-Za-z0-9._ -]", "_", base).strip(" .") or "attachment"
    return base[:80]


def check_upload(filename: str, data: bytes) -> str:
    """The cleaned file name, or an ApplyError saying what is wrong with the file."""
    name = clean_upload_name(filename)
    if not name.lower().endswith(UPLOAD_EXTENSIONS):
        raise ApplyError("allowed files: " + ", ".join(UPLOAD_EXTENSIONS))
    if not data:
        raise ApplyError("the file is empty")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ApplyError(f"the file is larger than {MAX_UPLOAD_BYTES // 1_000_000} MB")
    return name


def store_upload(uploads_dir: Path, job_id: str, filename: str, data: bytes) -> tuple[Path, str]:
    """Write an attached file (owner-only) and return its path and sha256."""
    name = check_upload(filename, data)
    digest = hashlib.sha256(data).hexdigest()
    folder = uploads_dir / safe_dir(job_id) / digest[:10]  # the page sees the plain file name
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    dest = folder / name
    dest.write_bytes(data)
    dest.chmod(0o600)
    return dest, digest


def set_upload(
    session: Session, job_id: str, name: str, filename: str, data: bytes, uploads_dir: Path
) -> ReviewPackage:
    """Attach YOUR file to one optional file field (cover letter, portfolio, certificates). The
    resume stays the tailored one. The file's bytes are bound by the approval hash."""
    job = session.get(Job, job_id)
    app = latest_application(session, job_id)
    if job is None or app is None or job.state != JobState.AWAITING_REVIEW.value:
        raise ApplyError("files can only be attached while the job is awaiting review")
    pkg = load_package(app)
    field = next((f for f in pkg.fields if f.name == name), None)
    if field is None or field.type != "file":
        raise ApplyError(f"{name!r} is not a file field of this form")
    if field.source == "resume":
        raise ApplyError("the resume is the tailored one and is attached for you")
    path, digest = store_upload(uploads_dir, job_id, filename, data)
    previous = field.source
    field.value, field.source, field.flag = path.name, "user", "green"
    field.note, field.upload, field.upload_sha256 = "attached by you", str(path), digest
    session.add(
        Event(
            job_id=job_id, from_state=job.state, to_state="field_edited", note=f"{name}|{previous}"
        )
    )
    app.approved_hash = None
    _store(app, pkg)
    session.flush()
    return pkg


def pin_uploads(fields: list[PlannedField], dest_dir: Path) -> list[PlannedField]:
    """Private copies of the files you attached, checked against the approved bytes. The form then
    receives exactly what was approved, even if the original file changed since."""
    out: list[PlannedField] = []
    for f in fields:
        if not f.upload:
            out.append(f)
            continue
        src = Path(f.upload)
        if not src.is_file() or file_sha256(src) != f.upload_sha256:
            raise SubmitRefused(f"the file attached to {f.label.strip()!r} changed or is missing")
        folder = dest_dir / (f.upload_sha256 or "")[:8]  # the page sees the plain file name
        folder.mkdir(parents=True, exist_ok=True)
        folder.chmod(0o700)
        dest = folder / (f.value or src.name)
        dest.write_bytes(src.read_bytes())
        dest.chmod(0o600)
        out.append(f.model_copy(update={"upload": str(dest)}))
    return out


def approve(session: Session, job_id: str, shown_hash: str) -> str:
    """awaiting_review -> approved, bound to the hash the user saw. Refuses on any mismatch."""
    job = session.get(Job, job_id)
    app = latest_application(session, job_id)
    if job is None or app is None:
        raise ApplyError("no application package for this job")
    if job.state != JobState.AWAITING_REVIEW.value:
        raise ApplyError(f"job is {job.state}: only a job awaiting review can be approved")
    pkg = load_package(app)
    current = package_hash(pkg)
    if current != app.package_hash:
        raise ApplyError(
            "the stored package does not match its hash: it was changed outside review"
        )
    given = (shown_hash or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{8,64}", given) or not current.startswith(given):
        raise ApplyError("the hash you gave is not the hash of the current package")
    resume = Path(pkg.resume_path)
    if not resume.is_file() or file_sha256(resume) != pkg.resume_sha256:
        raise ApplyError("the resume file changed or is missing since the package was built")
    todo = pkg.blocking_reds()
    if todo:
        raise ApplyError(
            "required fields are blank or red: "
            + ", ".join(f"{f.label} [{f.name}]" for f in todo)
            + ". Fix them with `review --set name=value`."
        )
    app.approved_hash = current
    transition(session, job_id, JobState.APPROVED, "user", note=f"approved hash {current[:12]}")
    memory.remember(session, pkg.fields)
    session.flush()
    return current


def mark_review_shown(session: Session, job_id: str) -> None:
    """Record that the package was shown (once per built package): the start of review time."""
    job = session.get(Job, job_id)
    if job is None or job.state != JobState.AWAITING_REVIEW.value:
        return
    latest = session.scalars(
        select(Event)
        .where(
            Event.job_id == job_id,
            Event.to_state.in_([JobState.AWAITING_REVIEW.value, "review_shown"]),
        )
        .order_by(Event.id.desc())
    ).first()
    if latest is not None and latest.to_state == "review_shown":
        return
    session.add(
        Event(job_id=job_id, from_state=job.state, to_state="review_shown", note="package shown")
    )


def unapprove(session: Session, job_id: str) -> None:
    """approved -> awaiting_review: the approval is cleared, so answers can be edited again and a
    new hash must be approved. Only before a submit has started."""
    job = session.get(Job, job_id)
    app = latest_application(session, job_id)
    if job is None or app is None or job.state != JobState.APPROVED.value:
        raise ApplyError("only an approved job can be un-approved")
    app.approved_hash = None
    transition(session, job_id, JobState.AWAITING_REVIEW, "user", note="approval withdrawn")
    session.flush()


# ---- submit ------------------------------------------------------------------------------------


class SubmitResult(BaseModel):
    job_id: str
    state: str
    dry_run: bool = False
    detail: str = ""
    screenshot: str = ""
    final_url: str = ""


def applied_today(session: Session, today: date) -> int:
    # `today` is the user's local date: the day starts at local midnight, compared in UTC
    start = (
        datetime(today.year, today.month, today.day).astimezone(UTC).isoformat(timespec="seconds")
    )
    # every attempt counts (each one clicked or was about to), whatever its outcome
    return int(
        session.scalar(
            select(func.count())
            .select_from(Event)
            .where(Event.to_state == JobState.SUBMITTING.value, Event.at >= start)
        )
        or 0
    )


def _gate(session: Session, job_id: str) -> tuple[Job, Application, ReviewPackage]:
    """Every check that must pass before a form is even opened for submitting."""
    job = session.get(Job, job_id)
    app = latest_application(session, job_id)
    if job is None or app is None:
        raise SubmitRefused("no application package for this job")
    if job.state != JobState.APPROVED.value:
        raise SubmitRefused(f"job is {job.state}: only an approved job can be submitted")
    pkg = load_package(app)
    current = package_hash(pkg)
    if not app.approved_hash or app.approved_hash != current or app.package_hash != current:
        raise SubmitRefused("the approval does not match the current package: review it again")
    resume = Path(pkg.resume_path)
    if not resume.is_file() or file_sha256(resume) != pkg.resume_sha256:
        raise SubmitRefused("the resume file changed or is missing since approval")
    if pkg.blocking_reds():
        raise SubmitRefused("a required field is blank or red")
    return job, app, pkg


def _verify(
    pkg: ReviewPackage, report_observed: dict[str, str], failed: dict[str, str]
) -> list[str]:
    """Names of the fields whose page value differs from the approved package."""
    bad: list[str] = []
    for f in pkg.fields:
        if (
            f.flag == "red"
            and not f.required
            and f.name not in report_observed
            and f.name not in failed
        ):
            continue  # an optional field the page does not have (the API lists more than it shows)
        if f.blank:  # planned blank must stay blank: nothing may be sent that was not approved
            if norm(report_observed.get(f.name, "")):
                bad.append(f.name)
            continue
        if (
            f.name in failed
            or f.name not in report_observed
            or not values_match(report_observed[f.name], f)
        ):
            bad.append(f.name)
    return bad


def _pin_resume(pkg: ReviewPackage, dest_dir: Path) -> Path:
    """A private copy of the resume with the approved bytes: the file the form receives is exactly
    the file that was hashed, even if the original is swapped a moment later."""
    src = Path(pkg.resume_path)
    data = src.read_bytes()
    if hashlib.sha256(data).hexdigest() != pkg.resume_sha256:
        raise SubmitRefused("the resume file changed or is missing since approval")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    dest.write_bytes(data)
    dest.chmod(0o600)
    return dest


def ai_draft(
    session: Session,
    job_id: str,
    field_name: str,
    instruction: str,
    drafter: Any,
    profile: Profile,
    today: date,
) -> EssayResult:
    """A model draft for ONE open text question, on request. Nothing is saved: the draft is shown to
    you, and only your own "use this" goes through `set_answer`. Sensitive fields are never sent."""
    job = session.get(Job, job_id)
    app = latest_application(session, job_id)
    if job is None or app is None:
        raise ApplyError("no application package for this job")
    if job.state != JobState.AWAITING_REVIEW.value:
        raise ApplyError("drafts can only be asked for while the job is awaiting review")
    field = next((f for f in load_package(app).fields if f.name == field_name), None)
    if field is None:
        raise ApplyError(f"no field {field_name!r} in this package")
    if field.sensitive:
        raise ApplyError("this question holds a protected value: it is never sent to a model")
    if field.type not in ("text", "textarea"):
        raise ApplyError("AI drafts are for free-text questions; pick options by hand")
    return drafter.draft(  # type: ignore[no-any-return]
        field.label, profile, posting_from_job(job), today, job_id, instruction=instruction
    )


def handoff(
    session: Session,
    job_id: str,
    *,
    open_driver: DriverFactory,
    shots_dir: Path,
    daily_cap: int,
    today: date,
    ask: Callable[[Any, list[str], ReviewPackage], str],
    halt: Callable[[], str | None] | None = None,
) -> SubmitResult:
    """For sites that put a captcha in front of the final click. The approved package is filled on
    screen and the page is left to YOU: solve the captcha and press the site's own Submit yourself.
    `ask(driver, differences, package)` blocks until you are done and returns "yes" (the site
    confirmed), "unsure" or "no". The program never clicks submit and never touches a captcha
    here; it only records what you tell it."""
    if halt is not None and (why := halt()):
        raise SubmitRefused(why)
    job = session.get(Job, job_id)
    app = latest_application(session, job_id)
    if job is None or app is None:
        raise SubmitRefused("no application package for this job")
    was_unconfirmed = job.state == JobState.SUBMITTED_UNCONFIRMED.value
    if was_unconfirmed:  # an earlier click may or may not have gone through
        pkg = load_package(app)
        if not Path(pkg.resume_path).is_file():
            raise SubmitRefused("the resume file is missing")
    else:
        job, app, pkg = _gate(session, job_id)
        if applied_today(session, today) >= daily_cap:
            raise SubmitRefused(f"daily application cap reached ({daily_cap}); nothing was opened")
    resume = _pin_resume(pkg, shots_dir / safe_dir(job_id) / "upload")
    fields = pin_uploads(pkg.fields, shots_dir / safe_dir(job_id) / "upload_files")
    shot = shots_dir / safe_dir(job_id) / "handoff.png"
    with open_driver() as driver:
        driver.open(pkg.apply_url)
        report = driver.fill(fields, resume)
        bad = _verify(pkg, report.observed, report.failed)
        answer = ask(driver, bad, pkg)
        with contextlib.suppress(Exception):  # the window may already be closed
            driver.screenshot(shot)
    if answer == "no":
        return SubmitResult(
            job_id=job_id, state=job.state, detail="nothing recorded: you did not send it",
            screenshot=str(shot),
        )  # fmt: skip
    if was_unconfirmed:
        if answer == "yes":
            app.confirmation = "submitted by hand: you confirmed it"
            app.submitted_at = utcnow_iso()
            transition(session, job_id, JobState.SUBMITTED, "user", note="sent by hand, confirmed")
        session.commit()
        return SubmitResult(
            job_id=job_id, state=job.state, detail="recorded", screenshot=str(shot)
        )  # fmt: skip
    app.confirmation = CONF_IN_FLIGHT
    transition(session, job_id, JobState.SUBMITTING, "user", note="handoff: you press submit")
    session.commit()
    if answer == "yes":
        app.confirmation = "submitted by hand: you confirmed it"
        app.submitted_at = utcnow_iso()
        transition(session, job_id, JobState.SUBMITTED, "system", note="sent by hand, confirmed")
    else:
        app.confirmation = "unconfirmed: handed off, you were not sure"
        transition(
            session, job_id, JobState.SUBMITTED_UNCONFIRMED, "system", note="handoff, not sure"
        )
    app.screenshots = _append_shots(app.screenshots, [str(shot)])
    session.commit()
    return SubmitResult(
        job_id=job_id, state=job.state, detail=app.confirmation, screenshot=str(shot)
    )


def submit(
    session: Session,
    job_id: str,
    *,
    open_driver: DriverFactory,
    shots_dir: Path,
    dry_run: bool,
    daily_cap: int,
    today: date,
    halt: Callable[[], str | None] | None = None,
) -> SubmitResult:
    """Fill the approved package into the live form, check it, and (unless dry run) click once.
    `halt` returns a reason while the emergency stop is on; then nothing is opened or clicked."""
    if halt is not None and (why := halt()):
        raise SubmitRefused(why)
    job, app, pkg = _gate(session, job_id)
    if not dry_run and applied_today(session, today) >= daily_cap:
        raise SubmitRefused(f"daily application cap reached ({daily_cap}); nothing was sent")
    resume = _pin_resume(pkg, shots_dir / safe_dir(job_id) / "upload")
    fields = pin_uploads(pkg.fields, shots_dir / safe_dir(job_id) / "upload_files")
    if dry_run:
        with open_driver() as driver:
            driver.open(pkg.apply_url)
            report = driver.fill(fields, resume)
            shot = shots_dir / safe_dir(job_id) / "dry_run.png"
            driver.screenshot(shot)
        bad = _verify(pkg, report.observed, report.failed)
        bad += [f"{u['name']} (new required field)" for u in report.unplanned]
        detail = (
            "DRY RUN: the form matches the approved package; the final control was NOT clicked"
            if not bad
            else "DRY RUN: the form differs from the approved package for: " + ", ".join(bad)
        )
        return SubmitResult(
            job_id=job_id, state=job.state, dry_run=True, detail=detail, screenshot=str(shot)
        )

    app.confirmation = CONF_IN_FLIGHT  # marks the attempt before anything can go wrong
    transition(
        session,
        job_id,
        JobState.SUBMITTING,
        "user",
        note=f"submit approved {(app.approved_hash or '')[:12]}",
    )
    session.commit()  # durable BEFORE the click: a crash from here on is never retried
    shot_path = shots_dir / safe_dir(job_id) / "submitted.png"
    clicked = False
    try:
        with open_driver() as driver:
            driver.open(pkg.apply_url)
            report = driver.fill(fields, resume)
            bad = _verify(pkg, report.observed, report.failed)
            bad += [
                f"{u['name']} (new required field)"
                for u in report.unplanned
                if u["name"] not in {f.name for f in pkg.fields}
            ]
            if bad:
                raise Blocked(
                    "unexpected", "the form differs from the approved package: " + ", ".join(bad)
                )
            driver.screenshot(shots_dir / safe_dir(job_id) / "before_submit.png")
            clicked = True
            outcome: SubmitReport = driver.click_submit()
            driver.screenshot(shot_path)
    except Blocked as exc:
        app.confirmation = None if not clicked else "unconfirmed: blocked after the click"
        app.failure_reason = f"{exc.kind}: {exc.reason}"
        transition(
            session, job_id, JobState.NEEDS_ATTENTION, "system", note=app.failure_reason[:500]
        )
        session.commit()
        return SubmitResult(
            job_id=job_id, state=JobState.NEEDS_ATTENTION.value, detail=app.failure_reason
        )
    except BaseException as exc:
        reason = f"{type(exc).__name__}: {str(exc)[:300]}"
        app.confirmation = "unconfirmed: error after the click" if clicked else None
        app.failure_reason = reason
        transition(session, job_id, JobState.NEEDS_ATTENTION, "system", note=reason[:500])
        session.commit()
        if not isinstance(exc, Exception):  # Ctrl-C: recorded above, then let it propagate
            raise
        return SubmitResult(job_id=job_id, state=JobState.NEEDS_ATTENTION.value, detail=reason)
    app.screenshots = _append_shots(app.screenshots, [str(shot_path)])
    if outcome.confirmed:
        app.submitted_at = utcnow_iso()
        app.confirmation = f"submitted: {outcome.detail}"
        transition(session, job_id, JobState.SUBMITTED, "system", note=outcome.detail)
    else:
        app.confirmation = f"unconfirmed: {outcome.detail}"
        transition(session, job_id, JobState.SUBMITTED_UNCONFIRMED, "system", note=outcome.detail)
    session.commit()
    return SubmitResult(
        job_id=job_id, state=job_state(session, job_id), detail=outcome.detail,
        screenshot=str(shot_path), final_url=outcome.final_url,
    )  # fmt: skip


def job_state(session: Session, job_id: str) -> str:
    job = session.get(Job, job_id)
    return job.state if job is not None else ""


def _append_shots(current: str, extra: list[str]) -> str:
    return json.dumps([*json.loads(current or "[]"), *extra])


def iter_awaiting(session: Session) -> Iterator[Job]:
    yield from session.scalars(
        select(Job).where(Job.state.in_([JobState.AWAITING_REVIEW.value, JobState.APPROVED.value]))
    )

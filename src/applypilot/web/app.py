"""The web app (spec 7.10): dashboard, links, jobs, review, answer, approve, skip, manual list,
settings, costs and healthz. Single user, password login, signed cookie sessions, CSRF on every POST,
Host allow-list, security headers. HTML is server-rendered (Jinja, autoescaped) and works on a phone.

Nothing here talks to a company site or a model. Long work (filling a form, submitting) is a task in
the queue for the worker; the pages only read the database and change review state.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from applypilot.apply import safety, service
from applypilot.apply.decisions import append_decision, decisions_path
from applypilot.apply.essays import EssayResult
from applypilot.core.config import Config
from applypilot.core.models import Event, Job, LLMCall, Score, Task
from applypilot.core.states import ConcurrentTransition, IllegalTransition, JobState, transition
from applypilot.discovery.base import AdapterError, Http, Resolver, _system_resolver
from applypilot.discovery.dedupe import posting_from_job
from applypilot.discovery.probe import BoardProbe, probe_company
from applypilot.discovery.registry import FILLABLE
from applypilot.discovery.targets import SearchCriteria, TargetsError, load_targets
from applypilot.intake.link import IntakeError, check_link
from applypilot.llm.clairic import ExtractionError
from applypilot.profile.parser import load_latest_profile
from applypilot.scoring.explain import Explanation, explain_job
from applypilot.web import heartbeat as hb
from applypilot.web.discovery_pages import Helpers as DiscoveryHelpers
from applypilot.web.discovery_pages import ago, duration
from applypilot.web.discovery_pages import register as register_discovery
from applypilot.web.extension_api import PREFIX as EXT_PREFIX
from applypilot.web.extension_api import load_token, register
from applypilot.web.jobs_query import SORTS, VIEWS, JobRow, JobsFilter, jobs_page
from applypilot.web.security import (
    LoginLimiter,
    Sessions,
    csrf_ok,
    host_allowed,
    verify_password,
)
from applypilot.web.security import (
    Session as WebSession,
)
from applypilot.worker import tasks

HERE = Path(__file__).resolve().parent
COOKIE = "ap_session"
SAFE_FILE = re.compile(r"^[A-Za-z0-9_.-]{1,80}\.(png|jpg|jpeg)$")
ATTENTION = (
    JobState.MANUAL.value,
    JobState.NEEDS_ATTENTION.value,
    JobState.SUBMITTED_UNCONFIRMED.value,
)
JOBS_PAGE = 300  # the jobs table shows the best this many; the page says when more match
MAX_BODY = 200_000
MAX_UPLOAD_REQUEST = 6_500_000  # a file up to 5 MB plus the form around it


@dataclass
class WebDeps:
    factory: sessionmaker[Session]
    data_dir: Path
    config: Config
    password_hash: str
    session_secret: str
    allowed_hosts: list[str]
    live_confirmed: Callable[[], bool] = field(default=lambda: False)
    clock: Callable[[], float] = time.time
    resolver: Resolver = _system_resolver  # how link hosts are resolved (tests inject one)
    # (session, job id, field name, your instruction) -> a model draft for one open text question
    ai_draft: Callable[[Session, str, str, str], EssayResult] | None = None
    job_facts: Callable[[str], list[dict[str, Any]]] | None = None  # None: extraction is off
    # (query, search) -> readable boards for a company name or link; None: ask the real job boards
    probe: Callable[[str, SearchCriteria], list[BoardProbe]] | None = None
    ext: Any = None  # the extension's hooks (web/extension_api.ExtHooks); None: routes answer 503


def _csp() -> str:
    return (
        "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    )


def create_app(deps: WebDeps) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)  # no public API docs
    cfg = deps.config
    sessions = Sessions(deps.session_secret, cfg.web.session_hours, deps.clock)
    limiter = LoginLimiter(cfg.web.login_max_failures, cfg.web.login_window_minutes * 60)
    env = Environment(
        loader=FileSystemLoader(str(HERE / "templates")),
        autoescape=select_autoescape(["html"]),
    )
    env.filters["ago"] = ago
    env.globals["fillable"] = FILLABLE  # ATS whose form Fill this can read and fill
    env.filters["took"] = lambda t: duration(t.started_at, t.finished_at)

    def render(request: Request, name: str, status: int = 200, **ctx: Any) -> HTMLResponse:
        sess: WebSession | None = getattr(request.state, "session", None)
        html = env.get_template(name).render(
            csrf=sess.csrf if sess else "",
            paused=safety.pause_reason(deps.data_dir),
            path=request.url.path,
            **ctx,
        )
        return HTMLResponse(html, status_code=status)

    # ---- middleware: Host check, session, security headers ----------------------------------
    @app.middleware("http")
    async def guard(request: Request, call_next: Callable[[Request], Any]) -> Response:
        if not host_allowed(request.headers.get("host"), deps.allowed_hosts):
            return PlainResponse("unknown host", 400)
        request.state.session = sessions.read(request.cookies.get(COOKIE))
        is_ext = request.url.path.startswith(EXT_PREFIX)  # bearer token, not the cookie: no CSRF
        public = (
            request.url.path in PUBLIC_PATHS or request.url.path.startswith("/static/") or is_ext
        )
        if request.method == "POST" and not is_ext:
            limit = MAX_UPLOAD_REQUEST if request.url.path.endswith("/upload") else MAX_BODY
            if int(request.headers.get("content-length") or 0) > limit:
                return PlainResponse("too large", 413)
            origin = request.headers.get("origin")
            if origin == "null":
                # Chrome sends `Origin: null` on a same-origin POST when the page's referrer policy
                # is strict; only the browser can set Sec-Fetch-Site, so trust it for this one case
                if request.headers.get("sec-fetch-site") not in ("same-origin", "none"):
                    return PlainResponse("bad origin", 403)
            elif origin and not host_allowed(
                origin.split("://", 1)[-1].split("/")[0], deps.allowed_hosts
            ):
                return PlainResponse("bad origin", 403)
        if not public and request.state.session is None:
            if request.method == "GET":
                return RedirectResponse(f"/login?next={quote(request.url.path)}", 303)
            return PlainResponse("login required", 401)
        response: Response = await call_next(request)
        response.headers["Content-Security-Policy"] = _csp()
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = (
            "same-origin"  # never leaks a URL off this host, yet keeps Origin
        )
        response.headers["X-Frame-Options"] = "DENY"
        if request.url.path not in ("/healthz",) and not request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    async def form(request: Request) -> dict[str, str]:
        """A urlencoded POST body, checked for the CSRF token of the current session."""
        data = {
            # several ticked boxes arrive as repeated `value`; answers keep the "a; b" format
            k: "; ".join(v) if k == "value" else v[0]
            for k, v in parse_qs((await request.body()).decode("utf-8", "replace")).items()
        }
        sess: WebSession | None = request.state.session
        if sess is None or not csrf_ok(
            sess, data.get("csrf") or request.headers.get("x-csrf-token")
        ):
            raise Forbidden
        return data

    class Forbidden(Exception):
        pass

    @app.exception_handler(Forbidden)
    async def _forbidden(_r: Request, _e: Forbidden) -> Response:
        return PlainResponse("bad or missing CSRF token", 403)

    def db() -> Session:
        return deps.factory()

    def flash_redirect(to: str, msg: str, ok: bool = True) -> RedirectResponse:
        base, _, anchor = to.partition("#")  # the message goes in the query, before any #anchor
        tail = f"#{anchor}" if anchor else ""
        return RedirectResponse(f"{base}?{'ok' if ok else 'err'}={quote(msg[:200])}{tail}", 303)

    def notice(request: Request) -> dict[str, Any]:
        q = request.query_params
        return {"ok": q.get("ok", ""), "err": q.get("err", "")}

    register(app, load_token(deps.data_dir), deps.ext)
    register_discovery(
        app, deps, DiscoveryHelpers(render, form, db, flash_redirect, notice),
        deps.probe or probe_company,
    )  # fmt: skip

    # ---- public ------------------------------------------------------------------------------
    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        beat = hb.read(deps.data_dir)
        age = hb.age_seconds(beat, deps.clock())
        ok = age is not None and age < cfg.alerts.worker_stale_seconds
        return JSONResponse(
            {"ok": True, "worker_alive": ok, "worker_age_s": None if age is None else int(age)}
        )

    @app.get("/login")
    async def login_page(request: Request) -> Response:
        return render(request, "login.html", error="", nxt=request.query_params.get("next", "/"))

    @app.post("/login")
    async def login(request: Request) -> Response:
        client = request.client.host if request.client else "unknown"
        data = {
            k: v[0] for k, v in parse_qs((await request.body()).decode("utf-8", "replace")).items()
        }
        if limiter.blocked(client):
            return render(
                request, "login.html", 429, error="Too many attempts. Wait and try again.", nxt="/"
            )
        if not verify_password(data.get("password", ""), deps.password_hash):
            limiter.fail(client)
            return render(request, "login.html", 401, error="Wrong password.", nxt="/")
        limiter.success(client)
        cookie, _sess = sessions.create()
        nxt = data.get("next", "/")
        resp = RedirectResponse(
            nxt if nxt.startswith("/") and not nxt.startswith("//") else "/", 303
        )
        resp.set_cookie(
            COOKIE,
            cookie,
            max_age=cfg.web.session_hours * 3600,
            httponly=True,
            samesite="strict",
            secure=cfg.web.effective_secure_cookies(),
            path="/",
        )
        return resp

    @app.post("/logout")
    async def logout(request: Request) -> Response:
        await form(request)
        resp = RedirectResponse("/login", 303)
        resp.delete_cookie(COOKIE, path="/")
        return resp

    @app.get("/manifest.webmanifest")
    async def manifest() -> Response:
        body = {
            "name": "ApplyPilot",
            "short_name": "ApplyPilot",
            "start_url": "/",
            "display": "standalone",
            "background_color": "#0f1b2d",
            "theme_color": "#0f1b2d",
            "icons": [
                {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
                {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"},
            ],
        }
        return Response(json.dumps(body), media_type="application/manifest+json")

    @app.get("/sw.js")
    async def service_worker() -> Response:
        return FileResponse(HERE / "static" / "sw.js", media_type="text/javascript")

    @app.get("/static/{name}")
    async def static_file(name: str) -> Response:
        path = HERE / "static" / name
        if "/" in name or ".." in name or not path.is_file():
            return PlainResponse("not found", 404)
        return FileResponse(path)

    # ---- dashboard ---------------------------------------------------------------------------
    @app.get("/")
    async def dashboard(request: Request) -> Response:
        with db() as s:
            counts = dict(s.execute(select(Job.state, func.count()).group_by(Job.state)).all())
            waiting = list(
                s.scalars(
                    select(Job)
                    .where(Job.state == JobState.AWAITING_REVIEW.value)
                    .order_by(Job.updated_at.desc())
                )
            )
            approved = list(s.scalars(select(Job).where(Job.state == JobState.APPROVED.value)))
            attention = list(s.scalars(select(Job).where(Job.state.in_(ATTENTION))))
            spent = spend_today(s, deps.clock())
            pending = tasks.pending_count(s)
            last_discovery = last_task_end(s, "discover")
            running = [
                {"kind": t.kind, "state": t.state, "job": t.job_id or t.payload[:60]}
                for t in s.scalars(
                    select(Task).where(Task.state.in_(("pending", "running"))).order_by(Task.id)
                )
            ]
            recent = [
                {"kind": t.kind, "state": t.state, "job": t.job_id or t.payload[:60],
                 "error": (t.error or "")[:220], "at": t.finished_at or t.created_at}
                for t in s.scalars(
                    select(Task).where(Task.state.in_(("failed", "done"))).order_by(Task.id.desc()).limit(8)
                )
            ]  # fmt: skip
        beat = hb.read(deps.data_dir)
        return render(
            request,
            "dashboard.html",
            counts=counts,
            waiting=waiting,
            approved=approved,
            attention=attention,
            spent=spent,
            cap=cfg.daily_spend_cap_usd,
            pending=pending,
            running=running,
            recent=recent,
            worker_age=hb.age_seconds(beat, deps.clock()),
            last_discovery=last_discovery,
            dry_run=cfg.dry_run,
            apply_cap=cfg.daily_apply_cap,
            **notice(request),
        )

    @app.post("/discover")
    async def discover_now(request: Request) -> Response:
        await form(request)
        with db() as s:
            tasks.enqueue(s, "discover")
            s.commit()
        return flash_redirect("/", "Queued: finding and scoring jobs. Watch 'Running now'.")

    # ---- links -------------------------------------------------------------------------------
    @app.get("/links")
    async def links_page(request: Request) -> Response:
        with db() as s:
            recent = list(
                s.scalars(
                    select(Task).where(Task.kind == "apply").order_by(Task.id.desc()).limit(10)
                )
            )
        return render(request, "links.html", recent=recent, **notice(request))

    @app.post("/links")
    async def add_link(request: Request) -> Response:
        data = await form(request)
        try:
            url = check_link(data.get("url", ""))
            # the same address rule the worker applies: no private, loopback or link-local host
            Http(
                allowed_hosts=None, allow_http=True, resolver=deps.resolver, trust_env=False
            ).check_url(url)
        except (IntakeError, AdapterError) as exc:
            return flash_redirect("/links", f"Refused: {exc}", ok=False)
        if safety.pause_reason(deps.data_dir):
            return flash_redirect("/links", "Paused: resume first.", ok=False)
        with db() as s:
            tasks.enqueue(s, "apply", payload=url)
            s.commit()
        return flash_redirect("/links", "Queued. It appears under Review when the form is filled.")

    # ---- jobs --------------------------------------------------------------------------------
    def search_context(s: Session) -> tuple[SearchCriteria, list[str]]:
        """Your search preferences and profile skills, for explaining matches (empty if unset)."""
        try:
            search = load_targets(deps.data_dir / cfg.paths.targets_file).search
        except (FileNotFoundError, TargetsError):
            search = SearchCriteria()
        profile = load_latest_profile(s)
        return search, [k.name for k in profile.skills] if profile else []

    def why_for(row: JobRow, search: SearchCriteria, skills: list[str]) -> Explanation | None:
        try:
            posting = posting_from_job(row.job)
        except ValueError:  # a job saved without posting details has nothing to explain
            return None
        return explain_job(posting, search, skills, row.detail_json, row.skip_reason or None)

    def _int(text: str | None, default: int = 0) -> int:
        try:
            return max(int(text or default), 0)
        except ValueError:
            return default

    @app.get("/jobs")
    async def jobs(request: Request) -> Response:
        q = request.query_params
        f = JobsFilter(
            view=q.get("view", "matches") if q.get("view", "matches") in VIEWS else "matches",
            state=q.get("state", ""), text=q.get("q", "").strip()[:80],
            company=q.get("company", "")[:120], source=q.get("source", "")[:30],
            min_score=min(_int(q.get("min")), 100), sort=q.get("sort", "score"),
            page=_int(q.get("page"), 1) or 1,
        )  # fmt: skip
        with db() as s:
            page = jobs_page(s, f)
            search, skills = search_context(s)
            items = [(r, why_for(r, search, skills)) for r in page.rows]
            states = sorted({r[0] for r in s.execute(select(Job.state).distinct()).all()})
        return render(
            request, "jobs.html", items=items, page=page, f=f, views=VIEWS, sorts=SORTS,
            states=states, **notice(request),
        )  # fmt: skip

    @app.post("/jobs/{job_id:path}/apply")
    async def fill_job(request: Request, job_id: str) -> Response:
        await form(request)
        with db() as s:
            job = s.get(Job, job_id)
            if job is None:
                return flash_redirect("/jobs", "No such job.", ok=False)
            if job.state not in (
                JobState.SCORED.value, JobState.SHORTLISTED.value, JobState.TAILORED.value,
            ):  # fmt: skip
                return flash_redirect("/jobs", f"A {job.state} job cannot be filled.", ok=False)
            if why := safety.pause_reason(deps.data_dir):
                return flash_redirect("/jobs", why, ok=False)
            tasks.enqueue(s, "apply", job_id=job_id)
            s.commit()
        return flash_redirect(
            "/jobs", "Queued: tailoring your resume and filling the form. It appears under Review."
        )

    def job_page(
        request: Request, job_id: str, facts: list[dict[str, Any]] | None = None, status: int = 200
    ) -> Response:
        with db() as s:
            job = s.get(Job, job_id)
            if job is None:
                return PlainResponse("no such job", 404)
            events = list(
                s.scalars(
                    select(Event)
                    .where(
                        Event.job_id == job_id,
                        Event.to_state.notin_(["review_shown", "field_edited"]),
                    )
                    .order_by(Event.id.desc())
                    .limit(30)
                )
            )
            app_row = service.latest_application(s, job_id)
            scored = s.execute(
                select(Score.score, Score.bucket, Score.detail_json)
                .where(Score.job_id == job_id)
                .order_by(Score.rowid.desc())
                .limit(1)
            ).first()
            skip = next((e.note or "" for e in events if e.to_state == "skipped"), "")
            search, skills = search_context(s)
            row = JobRow(
                job=job, score=scored.score if scored else None,
                bucket=scored.bucket if scored else "",
                detail_json=scored.detail_json if scored else None, skip_reason=skip,
            )  # fmt: skip
            why = why_for(row, search, skills)
            posting = None
            with contextlib.suppress(ValueError):
                posting = posting_from_job(job)
        return render(
            request,
            "job.html",
            status=status,
            job=job,
            events=events,
            failure=app_row.failure_reason if app_row else None,
            facts=facts,
            facts_ok=deps.job_facts is not None,
            why=why,
            score=row.score,
            bucket=row.bucket,
            posting=posting,
            **notice(request),
        )

    @app.get("/jobs/{job_id:path}")
    async def job_detail(request: Request, job_id: str) -> Response:
        return job_page(request, job_id)

    @app.post("/jobs/{job_id:path}/facts")
    async def read_job_facts(request: Request, job_id: str) -> Response:
        await form(request)
        if deps.job_facts is None:
            return flash_redirect(
                f"/jobs/{quote(job_id, safe=':')}", "Reading facts is off in the config", ok=False
            )
        read = deps.job_facts
        try:
            # off the event loop: it is a network call
            facts = await asyncio.to_thread(read, job_id)
        except (ValueError, ExtractionError) as exc:
            return flash_redirect(f"/jobs/{quote(job_id, safe=':')}", str(exc), ok=False)
        except Exception:  # noqa: BLE001 - a failed call is shown, never a stack trace
            return flash_redirect(
                f"/jobs/{quote(job_id, safe=':')}",
                "Could not read the posting; see the log",
                ok=False,
            )
        return job_page(request, job_id, facts)

    # ---- review ------------------------------------------------------------------------------
    @app.get("/review/{job_id:path}")
    async def review(request: Request, job_id: str) -> Response:
        return review_page(request, job_id, None)

    def review_page(request: Request, job_id: str, draft: dict[str, str] | None) -> Response:
        with db() as s:
            job = s.get(Job, job_id)
            app_row = service.latest_application(s, job_id) if job else None
            if job is None or app_row is None:
                return PlainResponse("no package for this job", 404)
            pkg = service.load_package(app_row)
            from applypilot.apply.models import package_hash

            h = package_hash(pkg)
            service.mark_review_shown(s, job_id)
            s.commit()
            shots = [Path(p).name for p in pkg.screenshots] + [
                Path(p).name
                for p in json.loads(app_row.screenshots or "[]")
                if Path(p).name not in {Path(q).name for q in pkg.screenshots}
            ]
            todo = [f.name for f in pkg.blocking_reds()]
            last = s.scalars(
                select(Task).where(Task.job_id == job_id).order_by(Task.id.desc()).limit(1)
            ).first()
            task_problem = (
                f"The last {last.kind} attempt failed: {(last.error or '')[:240]}"
                if last is not None and last.state == "failed"
                else ""
            )
            can_submit = job.state == JobState.APPROVED.value
        return render(
            request,
            "review.html",
            job=job,
            pkg=pkg,
            hash=h,
            shots=shots,
            todo=todo,
            can_submit=can_submit,
            live=not cfg.dry_run,
            live_ok=deps.live_confirmed(),
            ai_ok=deps.ai_draft is not None,
            draft=draft,
            failure=app_row.failure_reason,
            task_problem=task_problem,
            **notice(request),
        )

    @app.get("/shots/{job_id:path}/{name}")
    async def shot(job_id: str, name: str) -> Response:
        if not SAFE_FILE.match(name) or job_id.strip("/").startswith("."):
            return PlainResponse("not found", 404)
        folder = deps.data_dir / "applications" / service.safe_dir(job_id)
        path = (folder / name).resolve()
        if folder.resolve() not in path.parents or not path.is_file():
            return PlainResponse("not found", 404)
        return FileResponse(path)

    def review_action(request_job: str, fn: Callable[[Session], str]) -> RedirectResponse:
        to = f"/review/{quote(request_job, safe=':')}"
        try:
            with db() as s:
                msg = fn(s)
                s.commit()
        except (service.ApplyError, IllegalTransition) as exc:
            return flash_redirect(to, str(exc), ok=False)
        return flash_redirect(to, msg)

    @app.post("/review/{job_id:path}/answer")
    async def answer(request: Request, job_id: str) -> Response:
        data = await form(request)

        def go(s: Session) -> str:
            service.set_answer(s, job_id, data.get("field", ""), data.get("value", ""))
            return "Saved."

        return review_action(job_id, go)

    @app.post("/review/{job_id:path}/upload")
    async def upload(request: Request, job_id: str) -> Response:
        from email import message_from_bytes

        raw = await request.body()
        head = f"Content-Type: {request.headers.get('content-type', '')}\r\n\r\n".encode()
        parts: Any = message_from_bytes(head + raw).get_payload() or []
        fields: dict[str, str] = {}
        filename, content = "", b""
        for part in parts if isinstance(parts, list) else []:
            name = part.get_param("name", header="content-disposition")
            if part.get_filename():
                filename, content = str(part.get_filename()), part.get_payload(decode=True) or b""
            elif name:
                fields[str(name)] = (part.get_payload(decode=True) or b"").decode(
                    "utf-8", "replace"
                )
        sess: WebSession | None = request.state.session
        if sess is None or not csrf_ok(sess, fields.get("csrf")):
            raise Forbidden

        def go(s: Session) -> str:
            service.set_upload(
                s, job_id, fields.get("field", ""), filename, content, deps.data_dir / "uploads"
            )
            return "File attached."

        return review_action(job_id, go)

    @app.post("/review/{job_id:path}/ai")
    async def ai(request: Request, job_id: str) -> Response:
        data = await form(request)
        to = f"/review/{quote(job_id, safe=':')}"
        if deps.ai_draft is None:
            return flash_redirect(to, "AI drafts are not available here", ok=False)
        name = data.get("field", "")
        draft = deps.ai_draft

        def work() -> tuple[Any, str]:
            with db() as s:
                res = draft(s, job_id, name, data.get("instruction", "")[:600])
                s.commit()
                app_row = service.latest_application(s, job_id)
                fields = service.load_package(app_row).fields if app_row else []
                return res, next((f.label for f in fields if f.name == name), name)

        try:
            # off the event loop: a model call takes seconds and must not freeze the whole app
            res, label = await asyncio.to_thread(work)
        except service.ApplyError as exc:
            return flash_redirect(to, str(exc), ok=False)
        except Exception as exc:  # noqa: BLE001 - a model or network failure is shown, not raised
            return flash_redirect(to, f"The model could not draft this: {str(exc)[:150]}", ok=False)
        if res.text is None:
            return flash_redirect(to, f"No draft passed the checks: {res.reason}", ok=False)
        return review_page(
            request, job_id, {"field": name, "label": label.strip(), "text": res.text}
        )

    @app.post("/review/{job_id:path}/approve")
    async def approve(request: Request, job_id: str) -> Response:
        data = await form(request)

        def go(s: Session) -> str:
            h = service.approve(s, job_id, data.get("hash", ""))
            append_decision(s, decisions_path(deps.data_dir), job_id, "approved")
            return f"Approved (hash {h[:12]})."

        return review_action(job_id, go)

    @app.post("/review/{job_id:path}/unapprove")
    async def unapprove(request: Request, job_id: str) -> Response:
        await form(request)

        def go(s: Session) -> str:
            service.unapprove(s, job_id)
            return "Approval withdrawn."

        return review_action(job_id, go)

    @app.post("/review/{job_id:path}/skip")
    async def skip(request: Request, job_id: str) -> Response:
        await form(request)

        def go(s: Session) -> str:
            transition(s, job_id, JobState.SKIPPED, "user", note="skipped in the web app")
            append_decision(s, decisions_path(deps.data_dir), job_id, "skipped")
            return "Skipped."

        return review_action(job_id, go)

    @app.post("/review/{job_id:path}/submit")
    async def submit(request: Request, job_id: str) -> Response:
        data = await form(request)

        def go(s: Session) -> str:
            job = s.get(Job, job_id)
            if job is None or job.state != JobState.APPROVED.value:
                raise service.ApplyError("only an approved job can be submitted")
            if why := safety.pause_reason(deps.data_dir):
                raise service.ApplyError(why)
            live = not cfg.dry_run
            if live and not deps.live_confirmed():
                raise service.ApplyError(
                    "live sending is not confirmed: run `applypilot confirm-live` once"
                )
            if live and data.get("confirm") != "yes":
                raise service.ApplyError(
                    "tick the box to confirm that this really sends the application"
                )
            if live and (used := service.applied_today(s, date.today())) >= cfg.daily_apply_cap:
                raise service.ApplyError(
                    f"daily cap reached: {used} of {cfg.daily_apply_cap} attempts used today. "
                    "Raise daily_apply_cap in config.yaml and restart the app to continue."
                )
            tasks.enqueue(s, "submit", job_id=job_id, payload="live" if live else "dry")
            return "Queued: a dry run." if not live else "Queued: the worker will send it."

        return review_action(job_id, go)

    @app.post("/review/{job_id:path}/handoff")
    async def handoff_job(request: Request, job_id: str) -> Response:
        await form(request)

        def go(s: Session) -> str:
            job = s.get(Job, job_id)
            ok_states = (JobState.APPROVED.value, JobState.SUBMITTED_UNCONFIRMED.value)
            if job is None or job.state not in ok_states:
                raise service.ApplyError("only an approved job can be opened on the company page")
            if why := safety.pause_reason(deps.data_dir):
                raise service.ApplyError(why)
            if not deps.live_confirmed():
                raise service.ApplyError(
                    "run `applypilot confirm-live` once first (you type a sentence)"
                )
            used = service.applied_today(s, date.today())
            if used >= cfg.daily_apply_cap:
                raise service.ApplyError(
                    f"daily cap reached: {used} of {cfg.daily_apply_cap} attempts used today. "
                    "Raise daily_apply_cap in config.yaml and restart the app to continue."
                )
            tasks.enqueue(s, "handoff", job_id=job_id)
            return (
                "Opening Chrome on your Mac: the form is filled and a panel appears at the bottom "
                "right of the company page. You press the site's own Submit."
            )

        return review_action(job_id, go)

    # ---- manual list -------------------------------------------------------------------------
    @app.get("/manual")
    async def manual(request: Request) -> Response:
        with db() as s:
            rows = []
            for job in s.scalars(
                select(Job).where(Job.state.in_(ATTENTION)).order_by(Job.updated_at.desc())
            ):
                a = service.latest_application(s, job.id)
                last = s.scalars(
                    select(Event)
                    .where(Event.job_id == job.id, Event.to_state == job.state)
                    .order_by(Event.id.desc())
                ).first()
                rows.append(
                    (
                        job,
                        (
                            a.failure_reason
                            if a and a.failure_reason
                            else (last.note if last else "")
                        )
                        or "",
                    )
                )
            skipped = list(
                s.scalars(
                    select(Job)
                    .where(Job.state == JobState.SKIPPED.value)
                    .order_by(Job.updated_at.desc())
                    .limit(50)
                )
            )
        return render(request, "manual.html", rows=rows, skipped=skipped, **notice(request))

    @app.post("/jobs/{job_id:path}/unskip")
    async def unskip(request: Request, job_id: str) -> Response:
        await form(request)
        try:
            with db() as s:
                transition(s, job_id, JobState.SHORTLISTED, "user", note="unskipped in the web app")
                s.commit()
        except IllegalTransition as exc:
            return flash_redirect("/manual", str(exc), ok=False)
        return flash_redirect("/manual", "Unskipped: it is shortlisted again.")

    @app.post("/manual/{job_id:path}/retry")
    async def retry(request: Request, job_id: str) -> Response:
        await form(request)
        with db() as s:
            job = s.get(Job, job_id)
            if job is None or job.state not in (
                JobState.MANUAL.value,
                JobState.NEEDS_ATTENTION.value,
            ):
                return flash_redirect(
                    "/manual", "Only manual or needs-attention jobs can be retried.", ok=False
                )
            try:
                service.check_not_attempted(s, job_id)
            except service.AlreadyAttempted as exc:
                return flash_redirect("/manual", str(exc), ok=False)
            tasks.enqueue(s, "apply", job_id=job_id, payload="retry")
            s.commit()
        return flash_redirect("/manual", "Queued a retry.")

    def settle(job_id: str, to: JobState, note: str, done: str) -> Response:
        """The user's answer to "did the site accept it?" for a submit that was not confirmed."""
        try:
            with db() as s:
                job = s.get(Job, job_id)
                if job is None or job.state != JobState.SUBMITTED_UNCONFIRMED.value:
                    return flash_redirect(
                        "/manual", "That application is not waiting for this.", ok=False
                    )
                transition(s, job_id, to, "user", note=note)
                s.commit()
        except (IllegalTransition, ConcurrentTransition) as exc:
            return flash_redirect("/manual", str(exc), ok=False)
        return flash_redirect("/manual", done)

    @app.post("/manual/{job_id:path}/sent")
    async def manual_sent(request: Request, job_id: str) -> Response:
        await form(request)
        return settle(
            job_id, JobState.SUBMITTED, "you confirmed the site accepted it", "Marked as sent."
        )

    @app.post("/manual/{job_id:path}/not-sent")
    async def manual_not_sent(request: Request, job_id: str) -> Response:
        await form(request)
        return settle(
            job_id, JobState.NEEDS_ATTENTION, "you said it was not sent",
            "Marked as not sent: retry it or skip it from here.",
        )  # fmt: skip

    @app.post("/manual/{job_id:path}/skip")
    async def manual_skip(request: Request, job_id: str) -> Response:
        await form(request)
        try:
            with db() as s:
                transition(s, job_id, JobState.SKIPPED, "user", note="skipped from the manual list")
                s.commit()
        except IllegalTransition as exc:
            return flash_redirect("/manual", str(exc), ok=False)
        return flash_redirect("/manual", "Skipped.")

    # ---- settings, costs ---------------------------------------------------------------------
    @app.get("/settings")
    async def settings(request: Request) -> Response:
        return render(
            request,
            "settings.html",
            cfg=cfg,
            live_ok=deps.live_confirmed(),
            pause=safety.pause_reason(deps.data_dir),
            **notice(request),
        )

    @app.post("/settings/pause")
    async def pause(request: Request) -> Response:
        data = await form(request)
        if data.get("action") == "resume":
            safety.resume(deps.data_dir)
            return flash_redirect("/settings", "Resumed.")
        safety.pause(deps.data_dir, data.get("reason", "paused from the web app"))
        return flash_redirect("/settings", "Paused: nothing will be filled or sent.")

    @app.get("/costs")
    async def costs(request: Request) -> Response:
        with db() as s:
            today = spend_today(s, deps.clock())
            rows = s.execute(
                select(
                    func.substr(LLMCall.created_at, 1, 10), func.count(), func.sum(LLMCall.cost_usd)
                )
                .group_by(func.substr(LLMCall.created_at, 1, 10))
                .order_by(func.substr(LLMCall.created_at, 1, 10).desc())
                .limit(14)
            ).all()
            by_purpose = s.execute(
                select(LLMCall.purpose, func.count(), func.sum(LLMCall.cost_usd))
                .group_by(LLMCall.purpose)
                .order_by(func.sum(LLMCall.cost_usd).desc())
                .limit(12)
            ).all()
        return render(
            request,
            "costs.html",
            today=today,
            cap=cfg.daily_spend_cap_usd,
            days=rows,
            purposes=by_purpose,
        )

    return app


PUBLIC_PATHS = {"/login", "/healthz", "/manifest.webmanifest", "/sw.js"}


def PlainResponse(text: str, status: int) -> Response:  # noqa: N802
    return Response(text, status_code=status, media_type="text/plain")


def spend_today(s: Session, now_ts: float) -> float:
    day = datetime.fromtimestamp(now_ts, UTC).date().isoformat()
    return float(
        s.scalar(
            select(func.coalesce(func.sum(LLMCall.cost_usd), 0.0)).where(LLMCall.created_at >= day)
        )
        or 0.0
    )


def last_task_end(s: Session, kind: str) -> str | None:
    t = s.scalars(
        select(Task).where(Task.kind == kind, Task.state == "done").order_by(Task.id.desc())
    ).first()
    return t.finished_at if t else None

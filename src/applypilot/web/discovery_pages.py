"""The Discovery page: what to look for, which companies, run it, and see how it went.

It edits the same data/targets.yaml the CLI reads (through `discovery.store`, which validates, writes
atomically and keeps a backup), so there is one source of truth and every run uses the latest save."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from applypilot.core.models import BoardStatus, Job, Task
from applypilot.discovery.catalog import load_catalog, suggest
from applypilot.discovery.dedupe import refilter_new
from applypilot.discovery.probe import BoardProbe
from applypilot.discovery.store import save_targets
from applypilot.discovery.targets import (
    SENIORITY_LEVELS,
    Company,
    SearchCriteria,
    Targets,
    TargetsError,
    load_targets,
)
from applypilot.worker import tasks

MAX_QUERY = 200
LIST_FIELDS = (
    "roles", "locations", "tech_stack", "include_keywords", "excluded_title_keywords",
    "excluded_keywords", "excluded_companies", "dealbreakers",
)  # fmt: skip
Probe = Callable[[str, SearchCriteria], list[BoardProbe]]


@dataclass
class Helpers:
    """What the page borrows from the app: rendering, the CSRF-checked form, a session, redirects."""

    render: Callable[..., HTMLResponse]
    form: Callable[[Request], Awaitable[dict[str, str]]]
    db: Callable[[], Session]
    flash: Callable[..., RedirectResponse]
    notice: Callable[[Request], dict[str, Any]]


def ago(iso: str | None, now: datetime | None = None) -> str:
    """ "5 min ago", "3 h ago", "2 d ago"; "never" for nothing."""
    if not iso:
        return "never"
    try:
        then = datetime.fromisoformat(iso)
    except ValueError:
        return iso
    then = then if then.tzinfo else then.replace(tzinfo=UTC)
    secs = max(int(((now or datetime.now(UTC)) - then).total_seconds()), 0)
    if secs < 90:
        return "just now"
    if secs < 5400:
        return f"{round(secs / 60)} min ago"
    if secs < 172_800:
        return f"{round(secs / 3600)} h ago"
    return f"{secs // 86_400} d ago"


def duration(start: str | None, end: str | None) -> str:
    if not (start and end):
        return ""
    try:
        secs = int((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds())
    except ValueError:
        return ""
    return f"{secs}s" if secs < 120 else f"{round(secs / 60)} min"


def split_list(text: str) -> list[str]:
    """A form box holds one item per line or a comma-separated list."""
    return [p.strip() for p in re.split(r"[\n,]+", text) if p.strip()]


def _int_or_none(text: str, label: str) -> int | None:
    text = text.strip().replace(",", "").replace("_", "")
    if not text:
        return None
    if not text.isdigit():
        raise ValueError(f"{label} must be a whole number")
    return int(text)


def preferences_from_form(data: dict[str, str], many: dict[str, list[str]]) -> SearchCriteria:
    """The search preferences a form posted, validated. ValueError carries a one-line message."""
    fields: dict[str, Any] = {k: split_list(data.get(k, "")) for k in LIST_FIELDS}
    fields["seniority"] = [v for v in many.get("seniority", []) if v in SENIORITY_LEVELS]
    fields["work_modes"] = many.get("work_modes", [])
    fields["min_salary"] = _int_or_none(data.get("min_salary", ""), "Minimum salary")
    fields["max_posting_age_days"] = _int_or_none(
        data.get("max_posting_age_days", ""), "Posting age"
    )
    currency = data.get("salary_currency", "").strip().upper()
    if currency and not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("Currency must be a 3-letter code such as INR or USD")
    fields["salary_currency"] = currency or None
    if fields["min_salary"] is not None and not currency:
        raise ValueError("Say which currency the minimum salary is in")
    try:
        return SearchCriteria(**fields)
    except ValidationError as exc:
        first = exc.errors()[0]
        raise ValueError(f"{'.'.join(str(p) for p in first['loc'])}: {first['msg']}") from exc


def register(app: FastAPI, deps: Any, h: Helpers, probe: Probe) -> None:
    path = deps.data_dir / deps.config.paths.targets_file

    def load() -> tuple[Targets, str]:
        """The targets, and a problem message when the file exists but cannot be used."""
        try:
            return load_targets(path), ""
        except FileNotFoundError:
            return Targets(), ""
        except TargetsError as exc:
            return Targets(), str(exc)

    def writable() -> Targets:
        """The targets to modify. An unusable file is refused: it would be replaced silently."""
        targets, problem = load()
        if problem:
            raise ValueError(
                f"targets.yaml cannot be used ({problem}). Fix the file, or use Replace to start over."
            )
        return targets

    def save(targets: Targets) -> None:
        save_targets(path, targets)

    # ---- the page ----------------------------------------------------------------------------
    def view(request: Request, probes: list[BoardProbe] | None = None, query: str = "") -> Response:
        targets, problem = load()
        with h.db() as s:
            statuses = {b.key: b for b in s.scalars(select(BoardStatus))}
            live: dict[tuple[str, str], int] = {}
            for jid in s.scalars(select(Job.id).where(Job.state != "skipped")):
                ats, _, rest = jid.partition(":")
                live[(ats, rest.partition(":")[0].lower())] = (
                    live.get((ats, rest.partition(":")[0].lower()), 0) + 1
                )
            runs = list(
                s.scalars(
                    select(Task).where(Task.kind == "discover").order_by(Task.id.desc()).limit(8)
                )
            )
            pending = [t for t in runs if t.state in ("pending", "running")]
            running = next((t for t in pending if t.state == "running"), None)
            enabled = [c for c in targets.companies if c.enabled]
            progress = None
            if running is not None:
                scoped = (
                    running.payload.removeprefix("only:")
                    if running.payload.startswith("only:")
                    else ""
                )
                wanted = [c for c in enabled if not scoped or c.key == scoped]
                done = sum(
                    1 for c in wanted
                    if (st := statuses.get(c.key)) and (st.last_run_at or "") >= (running.started_at or "~")
                )  # fmt: skip
                progress = {"done": done, "total": len(wanted)}
            rows = [_company_row(c, statuses.get(c.key), live) for c in targets.companies]
            history = [
                {
                    "state": t.state, "scope": _scope(t.payload, targets), "created": ago(t.created_at),
                    "took": duration(t.started_at, t.finished_at), "error": t.error or "",
                    "attempts": t.attempts, "output": (t.output or "")[-700:],
                }
                for t in runs
            ]  # fmt: skip
        have = {c.key for c in targets.companies}
        return h.render(
            request, "discovery.html",
            search=targets.search, rows=rows, problem=problem, history=history,
            queued=bool(pending), progress=progress, enabled=len(enabled),
            probes=probes, query=query, have=have,
            suggestions=suggest(load_catalog(), targets, 12),
            seniority_levels=SENIORITY_LEVELS, empty=not targets.companies,
            **h.notice(request),
        )  # fmt: skip

    @app.get("/discovery")
    async def discovery(request: Request) -> Response:
        return view(request)

    # ---- preferences -------------------------------------------------------------------------
    @app.post("/discovery/preferences")
    async def save_preferences(request: Request) -> Response:
        data = await h.form(request)
        many = {
            k: v for k, v in parse_qs((await request.body()).decode("utf-8", "replace")).items()
        }
        try:
            criteria = preferences_from_form(data, many)
            targets = writable()
            targets.search = criteria
            save(targets)
        except (ValueError, TargetsError) as exc:
            return h.flash("/discovery#preferences", str(exc), ok=False)
        msg = "Saved. Every discovery run from now on uses these preferences."
        if data.get("recheck"):
            with h.db() as s:
                dropped = refilter_new(s, criteria)
                s.commit()
            msg += f" {len(dropped)} job(s) waiting to be scored no longer fit and were skipped."
        return h.flash("/discovery#preferences", msg)

    # ---- companies ---------------------------------------------------------------------------
    @app.post("/discovery/company/probe")
    async def probe_company_route(request: Request) -> Response:
        data = await h.form(request)
        query = " ".join(data.get("query", "").split())[:MAX_QUERY]
        if not query:
            return h.flash(
                "/discovery#add", "Type a company name or paste a careers link", ok=False
            )
        targets, _problem = load()
        try:
            found = await asyncio.to_thread(probe, query, targets.search)
        except Exception:  # noqa: BLE001 - a network failure is a message, not a stack trace
            return h.flash("/discovery#add", "Could not reach the job boards. Try again.", ok=False)
        return view(request, probes=found, query=query)

    @app.post("/discovery/company/add")
    async def add_company(request: Request) -> Response:
        data = await h.form(request)
        try:
            company = Company(
                name=data.get("name", "").strip(), ats=data.get("ats", ""),
                board=data.get("board", "").strip(), region=data.get("region", "global") or "global",
                industry=data.get("industry", "").strip(), location=data.get("location", "").strip(),
            )  # fmt: skip
            targets = writable()
            if company.key in {c.key for c in targets.companies}:
                raise ValueError(f"{company.name} is already in your list")
            targets.companies.append(company)
            save(targets)
        except ValidationError as exc:
            first = exc.errors()[0]
            where = first["loc"][0] if first["loc"] else "board"
            msg = str(first["msg"]).removeprefix("Value error, ")
            return h.flash("/discovery#companies", f"{where}: {msg}", ok=False)
        except (ValueError, TargetsError) as exc:
            return h.flash("/discovery#companies", str(exc), ok=False)
        return h.flash(
            "/discovery#companies", f"Added {company.name}. Run discovery to fetch its jobs."
        )

    def edit(key: str, change: Callable[[Targets, Company], str]) -> RedirectResponse:
        try:
            targets = writable()
            company = next((c for c in targets.companies if c.key == key), None)
            if company is None:
                raise ValueError("That company is not in your list any more")
            msg = change(targets, company)
            save(targets)
        except (ValueError, TargetsError) as exc:
            return h.flash("/discovery#companies", str(exc), ok=False)
        return h.flash("/discovery#companies", msg)

    @app.post("/discovery/company/toggle")
    async def toggle_company(request: Request) -> Response:
        data = await h.form(request)

        def flip(_t: Targets, c: Company) -> str:
            c.enabled = not c.enabled
            return f"{c.name} is now {'on' if c.enabled else 'paused'}."

        return edit(data.get("key", ""), flip)

    @app.post("/discovery/company/remove")
    async def remove_company(request: Request) -> Response:
        data = await h.form(request)

        def drop(t: Targets, c: Company) -> str:
            t.companies.remove(c)
            return f"Removed {c.name}. Jobs already found stay in your list."

        return edit(data.get("key", ""), drop)

    # ---- running -----------------------------------------------------------------------------
    @app.post("/discovery/run")
    async def run_now(request: Request) -> Response:
        data = await h.form(request)
        targets, problem = load()
        if problem:
            return h.flash("/discovery", f"targets.yaml cannot be used ({problem})", ok=False)
        only = data.get("only", "").strip()
        enabled = [c for c in targets.companies if c.enabled]
        if not enabled:
            return h.flash(
                "/discovery#companies", "Add or switch on at least one company first", ok=False
            )
        if only and only not in {c.key for c in enabled}:
            return h.flash("/discovery#companies", "That company is not switched on", ok=False)
        with h.db() as s:
            existing = s.scalars(
                select(Task).where(Task.kind == "discover", Task.state.in_(("pending", "running")))
            ).first()
            if existing is not None:
                return h.flash("/discovery", "A discovery run is already queued or running")
            tasks.enqueue(s, "discover", payload=f"only:{only}" if only else "")
            s.commit()
        what = next((c.name for c in enabled if c.key == only), "") if only else "all companies"
        return h.flash(
            "/discovery", f"Queued: looking for jobs at {what}, then scoring what is new."
        )


def _company_row(
    c: Company, st: BoardStatus | None, live: dict[tuple[str, str], int]
) -> dict[str, Any]:
    if not c.enabled:
        state, detail = "off", "Skipped in every run until resumed"
    elif st is None or st.last_run_at is None:
        state, detail = "never", "Included in the next run"
    elif st.last_error:
        state = "failing"
        detail = (
            f"{st.failures} failed run{'s' if st.failures != 1 else ''} in a row: {st.last_error}"
        )
    else:
        state, detail = "ok", ""
    return {
        "company": c, "state": state, "detail": detail,
        "last_run": ago(st.last_run_at if st else None),
        "last_ok": ago(st.last_ok_at if st else None),
        "fetched": st.fetched if st else 0, "new": st.new_jobs if st else 0,
        "filtered": st.filtered_out if st else 0, "duplicates": st.duplicates if st else 0,
        "live_jobs": live.get((c.ats, c.board.lower()), 0),
    }  # fmt: skip


def _scope(payload: str, targets: Targets) -> str:
    if not payload.startswith("only:"):
        return "all companies"
    key = payload.removeprefix("only:")
    return next((c.name for c in targets.companies if c.key == key), key)

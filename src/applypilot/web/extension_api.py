"""The browser extension's API: it scans a job form in YOUR Chrome and asks here what to fill.

Auth is a bearer token kept in data/extension_token (not the login cookie: the extension is not a
web page). The routes only read your profile and answer; nothing is submitted, nothing is stored
except an answer you correct and ask us to remember."""

from __future__ import annotations

import asyncio
import hmac
import os
import secrets
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import structlog
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, ValidationError

log = structlog.get_logger()
TOKEN_FILE = "extension_token"  # noqa: S105 - a file name, not a secret
PREFIX = "/ext/"
MAX_FIELDS = 120
FieldKind = Literal["text", "textarea", "single_select", "multi_select", "boolean"]

# how sure we are, by the flag the mapper gave: below 80 the extension asks you to check it
CONFIDENCE = {"green": 95, "yellow": 65, "red": 0}
REVIEW_BELOW = 80


def load_token(data_dir: Path) -> str:
    """The extension token, made on first use. The file is owner-only and written atomically, so a
    reader never sees it half-written; an empty file (a crash, a stray `touch`) is replaced."""
    path = data_dir / TOKEN_FILE
    if path.is_file():
        existing = path.read_text().strip()
        if existing:
            return existing
    data_dir.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    tmp = path.with_name(f"{TOKEN_FILE}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(token)
    try:
        if path.is_file() and not path.read_text().strip():
            os.replace(tmp, path)  # replace a broken (empty) file
        else:
            os.link(tmp, path)  # create only if absent: a concurrent creator wins cleanly
    except FileExistsError:
        return path.read_text().strip() or token
    finally:
        tmp.unlink(missing_ok=True)
    return token


class ScannedOption(BaseModel):
    label: str = Field(max_length=300)
    value: str = Field(default="", max_length=300)


class ScannedField(BaseModel):
    id: str = Field(max_length=120)
    label: str = Field(max_length=500)
    type: FieldKind
    required: bool = False
    options: list[ScannedOption] = Field(default_factory=list, max_length=300)
    section: str = Field(default="", max_length=200)  # nearest heading: "Work Experience 2"
    section_n: int = Field(default=0, ge=0, le=50)  # how many same-named headings came before
    current: str = Field(default="", max_length=2000)  # what the page already shows in it
    input_type: str = Field(default="", max_length=40)
    placeholder: str = Field(default="", max_length=120)


class PageInfo(BaseModel):
    url: str = Field(max_length=2000)
    title: str = Field(default="", max_length=300)
    company: str = Field(default="", max_length=200)


class PlanRequest(PageInfo):
    fields: list[ScannedField] = Field(max_length=MAX_FIELDS)


class AiRequest(PageInfo):
    question: str = Field(max_length=500)
    instruction: str = Field(default="", max_length=600)
    description: str = Field(default="", max_length=6000)  # the job text visible on the page


class LearnRequest(PageInfo):
    label: str = Field(max_length=500)
    type: FieldKind
    value: str = Field(max_length=2000)
    options: list[ScannedOption] = Field(default_factory=list, max_length=300)


class HarvestItem(BaseModel):
    label: str = Field(max_length=500)
    type: FieldKind
    value: str = Field(max_length=2000)
    options: list[ScannedOption] = Field(default_factory=list, max_length=300)


class HarvestRequest(PageInfo):
    """Answers you typed yourself on the page, for questions we had nothing for."""

    items: list[HarvestItem] = Field(max_length=MAX_FIELDS)


class ExtHooks:
    """What the app provides; tests and `run` plug these in."""

    def __init__(
        self,
        plan: Callable[[PlanRequest], list[dict[str, Any]]],
        ai: Callable[[AiRequest], dict[str, Any]],
        learn: Callable[[LearnRequest], int],
        harvest: Callable[[HarvestRequest], dict[str, int]] | None = None,
        applied: Callable[[PageInfo], dict[str, Any]] | None = None,
    ) -> None:
        self.plan, self.ai, self.learn = plan, ai, learn
        self.harvest = harvest or (lambda req: {"stored": 0, "skipped": len(req.items)})
        self.applied = applied or (lambda req: {"id": "", "state": "", "created": False})


def _bad(status: int, message: str) -> JSONResponse:
    return JSONResponse({"ok": False, "error": message}, status_code=status)


def register(app: FastAPI, token: str, hooks: ExtHooks | None) -> None:
    def authorized(request: Request) -> bool:
        sent = request.headers.get("authorization", "")
        if not token or not sent.startswith("Bearer "):
            return False
        # bytes, so a non-ASCII header is a plain "no" instead of an error
        return hmac.compare_digest(sent[7:].strip().encode(), token.encode())

    async def handle(
        request: Request,
        model: type[BaseModel],
        work: Callable[[Any], dict[str, Any]],
        unreadable: str,
    ) -> Response:
        """Check the token, read the request, run `work` OFF the event loop (a model call can take
        seconds and must not freeze the web app), and answer. A refusal we wrote (ValueError) is
        shown as it is; anything unexpected is logged and answered generically."""
        if not authorized(request):
            return _bad(401, "bad token")
        if hooks is None:
            return _bad(503, "the app has no profile loaded yet")
        try:
            req = model.model_validate_json(await request.body())
        except ValidationError:
            return _bad(422, unreadable)
        try:
            return JSONResponse({"ok": True, **await asyncio.to_thread(work, req)})
        except ValueError as exc:
            return _bad(422, str(exc)[:200])
        except Exception:
            log.exception("ext.failed", path=request.url.path)
            return _bad(500, "something went wrong in ApplyPilot; see its log")

    @app.get("/ext/ping")
    async def ping(request: Request) -> Response:
        if not authorized(request):
            return _bad(401, "bad token")
        return JSONResponse({"ok": True, "ready": hooks is not None})

    @app.post("/ext/plan")
    async def plan(request: Request) -> Response:
        return await handle(
            request, PlanRequest, lambda r: {"fields": hooks.plan(r)} if hooks else {},
            "the scanned form was not understood",
        )  # fmt: skip

    @app.post("/ext/ai")
    async def ai(request: Request) -> Response:
        return await handle(
            request, AiRequest, lambda r: hooks.ai(r) if hooks else {},
            "the question was not understood",
        )  # fmt: skip

    @app.post("/ext/learn")
    async def learn(request: Request) -> Response:
        return await handle(
            request, LearnRequest, lambda r: {"stored": hooks.learn(r)} if hooks else {},
            "the answer was not understood",
        )  # fmt: skip

    @app.post("/ext/harvest")
    async def harvest(request: Request) -> Response:
        return await handle(
            request, HarvestRequest, lambda r: hooks.harvest(r) if hooks else {},
            "the answers were not understood",
        )  # fmt: skip

    @app.post("/ext/applied")
    async def applied(request: Request) -> Response:
        return await handle(
            request, PageInfo, lambda r: hooks.applied(r) if hooks else {},
            "the page was not understood",
        )  # fmt: skip

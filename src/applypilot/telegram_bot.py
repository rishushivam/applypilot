"""Telegram: the review package on your phone, with Approve and Skip buttons.

Long polling, no webhook, so nothing is exposed. It answers ONLY the allow-listed chat id; every other
chat is ignored and logged (a hash of the id, never the text). The logic is plain functions over the
database so it is tested without Telegram; `build_application` is the thin python-telegram-bot glue.
Buttons carry `a:<application id>:<hash prefix>` and `s:<application id>`: an approval is bound to the
hash that was in the message, so a package that changed since cannot be approved from an old message.
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from applypilot.apply import safety, service
from applypilot.apply.decisions import append_decision, decisions_path
from applypilot.apply.models import package_hash
from applypilot.core.models import Application, Job
from applypilot.core.states import IllegalTransition, JobState, transition
from applypilot.worker import tasks

log = structlog.get_logger()
MAX_TEXT = 3800
HELP = "/pending  packages waiting for you\n/status  what is going on\n/pause  emergency stop\n/resume  lift it"


def chat_allowed(chat_id: object, allowed: str) -> bool:
    """Constant-time comparison of the sender's chat id with the one configured."""
    return bool(allowed) and hmac.compare_digest(str(chat_id), str(allowed).strip())


def log_reject(chat_id: object) -> None:
    log.warning("telegram.reject", chat=hashlib.sha256(str(chat_id).encode()).hexdigest()[:8])


@dataclass
class ReviewMessage:
    text: str
    photo: Path | None
    application_id: int
    hash12: str
    approvable: bool


def build_review_message(
    session: Session, job_id: str, data_dir: Path, web_port: int = 8787
) -> ReviewMessage | None:
    job = session.get(Job, job_id)
    app = service.latest_application(session, job_id) if job else None
    if job is None or app is None:
        return None
    pkg = service.load_package(app)
    h = package_hash(pkg)
    c = pkg.counts()
    todo = pkg.blocking_reds()
    lines = [
        f"{job.company}: {job.title}",
        f"score {pkg.score} ({pkg.score_bucket})" if pkg.score is not None else "no score",
        f"{c['green']} green, {c['yellow']} yellow, {c['red']} red   hash {h[:12]}",
    ]
    if todo:
        lines.append(f"\nNEEDS YOUR INPUT before it can be approved ({len(todo)}):")
        lines += [f"  - {f.label.strip()[:60]}" for f in todo[:8]]
    yellow = [f for f in pkg.fields if f.flag == "yellow" and not f.blank]
    if yellow:
        lines.append("\nCheck these (yellow):")
        lines += [f"  - {f.label.strip()[:45]}: {(f.value or '')[:60]}" for f in yellow[:8]]
    for w in pkg.warnings[:3]:
        lines.append(f"! {w[:150]}")
    lines.append(f"\n{pkg.apply_url}")
    # the web app is local to the Mac: say where to edit, never a link the phone cannot open
    lines.append(f"To edit: open http://localhost:{web_port}/review/{job_id} on the Mac.")
    shots = [Path(p) for p in pkg.screenshots if Path(p).is_file()]
    return ReviewMessage(
        "\n".join(lines)[:MAX_TEXT], shots[0] if shots else None, app.id, h[:12], not todo
    )


def buttons(msg: ReviewMessage) -> list[tuple[str, str]]:
    out = []
    if msg.approvable:
        out.append(("Approve", f"a:{msg.application_id}:{msg.hash12}"))
    out.append(("Skip", f"s:{msg.application_id}"))
    return out


def handle_callback(factory: sessionmaker[Session], data_dir: Path, data: str) -> str:
    """The reply to a button press. Never raises: a refusal is an answer."""
    parts = data.split(":")
    try:
        with factory() as s:
            app = (
                s.get(Application, int(parts[1])) if len(parts) > 1 and parts[1].isdigit() else None
            )
            if app is None:
                return "That package no longer exists."
            latest = service.latest_application(s, app.job_id)
            if latest is None or latest.id != app.id:
                return "That message is out of date: a newer package exists. Open /pending."
            if parts[0] == "a" and len(parts) == 3:
                h = service.approve(s, app.job_id, parts[2])
                append_decision(s, decisions_path(data_dir), app.job_id, "approved")
                s.commit()
                return f"Approved (hash {h[:12]}). Send it from the web app when you are ready."
            if parts[0] == "s":
                transition(s, app.job_id, JobState.SKIPPED, "user", note="skipped in Telegram")
                append_decision(s, decisions_path(data_dir), app.job_id, "skipped")
                s.commit()
                return "Skipped."
    except (service.ApplyError, IllegalTransition) as exc:
        return f"Not done: {exc}"
    return "I did not understand that button."


def handle_command(
    factory: sessionmaker[Session], data_dir: Path, text: str
) -> tuple[str, list[str]]:
    """(reply, job ids whose packages should be sent) for a typed command."""
    cmd = text.strip().split()[0].lower().split("@")[0] if text.strip() else ""
    if cmd in ("/start", "/help"):
        return HELP, []
    if cmd == "/pause":
        safety.pause(data_dir, "paused from Telegram")
        return "Paused. Nothing will be filled or sent until /resume.", []
    if cmd == "/resume":
        return ("Resumed." if safety.resume(data_dir) else "It was not paused."), []
    with factory() as s:
        if cmd == "/pending":
            ids = [
                j.id
                for j in s.scalars(select(Job).where(Job.state == JobState.AWAITING_REVIEW.value))
            ]
            return (f"{len(ids)} waiting." if ids else "Nothing is waiting for review."), ids[:5]
        if cmd == "/status":
            waiting = len(
                list(s.scalars(select(Job.id).where(Job.state == JobState.AWAITING_REVIEW.value)))
            )
            pending = tasks.pending_count(s)
            stop = safety.pause_reason(data_dir)
            return f"{waiting} waiting for review, {pending} task(s) queued." + (
                f"\nPAUSED: {stop}" if stop else ""
            ), []
    return "I do not know that. " + HELP, []


def build_application(
    token: str,
    allowed_chat: str,
    factory: sessionmaker[Session],
    data_dir: Path,
    send_package: Callable[[Any, str], Any],
) -> Any:
    """python-telegram-bot application: command and button handlers behind the allow-list."""
    from telegram import Update
    from telegram.ext import Application as TgApp
    from telegram.ext import CallbackQueryHandler, ContextTypes, MessageHandler, filters

    async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat = update.effective_chat
        if chat is None or not chat_allowed(chat.id, allowed_chat):
            log_reject(chat.id if chat else "none")
            return  # no reply to strangers
        text = (update.message.text or "") if update.message else ""
        reply, ids = handle_command(factory, data_dir, text)
        await context.bot.send_message(chat.id, reply)
        for jid in ids:
            await send_package(context.bot, jid)

    async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        chat = update.effective_chat
        if q is None or chat is None or not chat_allowed(chat.id, allowed_chat):
            log_reject(chat.id if chat else "none")
            return
        reply = handle_callback(factory, data_dir, q.data or "")
        await q.answer(reply[:190])
        await context.bot.send_message(chat.id, reply)

    app = TgApp.builder().token(token).build()
    app.add_handler(MessageHandler(filters.ALL, on_message))
    app.add_handler(CallbackQueryHandler(on_button))
    return app


class TelegramRuntime:
    """What `applypilot run` starts: long polling, plus sending packages and alerts to your chat."""

    def __init__(
        self,
        token: str,
        chat_id: str,
        factory: sessionmaker[Session],
        data_dir: Path,
        web_port: int = 8787,
    ) -> None:
        self._port = web_port
        self._token, self._chat = token, chat_id
        self._factory, self._dir = factory, data_dir
        self._app: Any = None

    async def send_text(self, text: str) -> None:
        if self._app is not None:
            await self._app.bot.send_message(int(self._chat), text[:MAX_TEXT])

    async def _send_package(self, bot: Any, job_id: str) -> None:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        with self._factory() as s:
            msg = build_review_message(s, job_id, self._dir, self._port)
        if msg is None:
            return
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton(t, callback_data=d) for t, d in buttons(msg)]]
        )
        if msg.photo is not None:
            with msg.photo.open("rb") as fh:
                await bot.send_photo(int(self._chat), fh, caption=msg.text[:1000])
            await bot.send_message(int(self._chat), msg.text, reply_markup=markup)
        else:
            await bot.send_message(int(self._chat), msg.text, reply_markup=markup)

    async def send_review(self, job_id: str) -> None:
        if self._app is not None:
            await self._send_package(self._app.bot, job_id)

    async def serve(self, stop: Any) -> None:
        self._app = build_application(
            self._token, self._chat, self._factory, self._dir, self._send_package
        )
        async with self._app:
            await self._app.start()
            await self._app.updater.start_polling(drop_pending_updates=True)
            log.info("telegram.started")
            await stop.wait()
            await self._app.updater.stop()
            await self._app.stop()

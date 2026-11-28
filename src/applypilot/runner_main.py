"""`applypilot run`: the web app, the worker, the daily scheduler, the Telegram bot and the alert
watchdog in one process. One instance at a time (a lock file). Startup parks anything a previous
process left running (restart reconcile) and never retries a submit."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import shutil
import signal
import subprocess  # noqa: S404
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

import structlog
import uvicorn
from sqlalchemy.orm import Session, sessionmaker

from applypilot.apply import safety
from applypilot.apply.essays import EssayResult
from applypilot.apply.pilot_report import weekly_summary
from applypilot.backup import latest_backup_age_hours, run_backup
from applypilot.core.config import LoadedConfig
from applypilot.core.db import session_scope
from applypilot.core.states import reconcile_stuck
from applypilot.extension_service import ExtensionService
from applypilot.web.app import WebDeps, create_app
from applypilot.web.security import SecurityError, resolve_binds
from applypilot.worker import tasks
from applypilot.worker.alerts import Watchdog
from applypilot.worker.runner import Worker, subprocess_runner

log = structlog.get_logger()
LOCK_FILE = "run.lock"
BACKUP_HOUR = 3  # local time: the nightly backup runs after 03:00
SUMMARY_HOUR = 20  # Sunday evening: the weekly summary to Telegram
TAILSCALE_PATHS = ("/Applications/Tailscale.app/Contents/MacOS/Tailscale",)


class AlreadyRunning(RuntimeError):
    pass


def acquire_lock(data_dir: Path) -> IO[str]:
    """An exclusive lock for the life of the process; a second `run` refuses to start."""
    data_dir.mkdir(parents=True, exist_ok=True)
    fh = (data_dir / LOCK_FILE).open("a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        fh.close()
        raise AlreadyRunning(
            "another `applypilot run` is already running for this data folder"
        ) from exc
    return fh


def tailscale_ip() -> str | None:
    """This Mac's Tailscale IPv4 address, or None if Tailscale is not installed or not connected."""
    exe = shutil.which("tailscale") or next((p for p in TAILSCALE_PATHS if Path(p).exists()), None)
    if exe is None:
        return None
    try:
        out = subprocess.run(  # noqa: S603
            [exe, "ip", "-4"], capture_output=True, text=True, timeout=5, check=False
        )  # noqa: S603
    except (OSError, subprocess.SubprocessError):
        return None
    first = out.stdout.strip().splitlines()[:1]
    return first[0].strip() if out.returncode == 0 and first else None


def allowed_hosts(binds: list[str], extra: list[str]) -> list[str]:
    return ["localhost", "127.0.0.1", "::1", *binds, *extra]


def startup_reconcile(factory: sessionmaker[Session]) -> tuple[list[str], list[int]]:
    """Park jobs a dead process left in filling/submitting, fail tasks it left running."""
    with session_scope(factory) as s:
        jobs = reconcile_stuck(s)
    with session_scope(factory) as s:
        task_ids = tasks.recover_interrupted(s)
    return jobs, task_ids


class Services:
    """Everything `run` starts. Built separately from `serve` so tests can build pieces."""

    def __init__(
        self, loaded: LoadedConfig, factory: sessionmaker[Session], config_path: Path
    ) -> None:
        self.loaded, self.factory, self.config_path = loaded, factory, config_path
        self.cfg = loaded.config
        self.data_dir = loaded.data_dir
        self.stop = asyncio.Event()
        self.notifier: Any = None  # set by the Telegram part; None means log only
        self.pending_alerts: list[str] = []

    async def notify(self, text: str) -> None:
        log.info("notify", text=text[:200])
        if self.notifier is not None:
            await self.notifier(text)

    def web_deps(self) -> WebDeps:
        pw = self.loaded.secrets.require("WEB_PASSWORD_HASH").get_secret_value()
        secret = self.loaded.secrets.require("SESSION_SECRET").get_secret_value()
        binds = resolve_binds(self.cfg.web.bind, tailscale_ip)
        self.binds = binds
        return WebDeps(
            factory=self.factory,
            data_dir=self.data_dir,
            config=self.cfg,
            password_hash=pw,
            session_secret=secret,
            allowed_hosts=allowed_hosts(binds, self.cfg.web.allowed_hosts),
            live_confirmed=lambda: safety.live_confirmed(self.data_dir),
            ai_draft=self.ai_draft,
            ext=ExtensionService(self.loaded, self.factory).hooks(),
            job_facts=self.job_facts if self.cfg.extraction.enabled else None,
        )

    def ai_draft(
        self, session: Session, job_id: str, field_name: str, instruction: str
    ) -> EssayResult:
        """One model draft for one open text question, on request from the review page (Groq or whichever
        provider config.yaml names). The same privacy and provenance checks as the essay tier apply."""
        from datetime import date

        from applypilot.apply import service
        from applypilot.apply.essays import LlmEssayDrafter
        from applypilot.cli_pipeline import _profile
        from applypilot.cli_tailor import _build_llm_client, protected_values
        from applypilot.core.costs import CostGuard, DbCostRecorder

        today = date.today()
        profile = _profile(self.loaded, self.factory, use_draft=False)
        recorder = DbCostRecorder(
            self.factory, CostGuard(self.cfg.daily_spend_cap_usd, self.cfg.per_job_token_budget)
        )
        drafter = LlmEssayDrafter(
            _build_llm_client(self.loaded, recorder), protected_values(self.loaded, profile, today)
        )
        return service.ai_draft(session, job_id, field_name, instruction, drafter, profile, today)

    def job_facts(self, job_id: str) -> list[dict[str, Any]]:
        from applypilot.job_facts import job_facts

        return job_facts(self.loaded, self.factory, job_id)

    async def serve_web(self) -> None:
        deps = self.web_deps()
        app = create_app(deps)
        servers = [
            uvicorn.Server(
                uvicorn.Config(
                    app, host=h, port=self.cfg.web.port, log_level="warning", access_log=False
                )
            )
            for h in self.binds
        ]
        tasks_ = [asyncio.create_task(srv.serve()) for srv in servers]
        await self.stop.wait()
        for srv in servers:
            srv.should_exit = True
        await asyncio.gather(*tasks_, return_exceptions=True)

    async def serve_worker(self, review_hook: Any) -> None:
        worker = Worker(
            self.factory,
            self.data_dir,
            subprocess_runner(self.config_path, self.data_dir),
            self.cfg.dry_run,
            review_hook,
            self.notify,
        )
        await worker.run_forever(self.stop)

    def nightly_backup(self) -> None:
        """Back up the database, resumes and data files; a failure is an alert, never a crash."""
        try:
            result = run_backup(self.data_dir)
            log.info("backup", made=result.made, removed=len(result.removed))
        except Exception as exc:  # noqa: BLE001 - the scheduler must keep running
            log.error("backup.failed", error=type(exc).__name__)
            self.pending_alerts.append(f"ALERT: the nightly backup failed ({type(exc).__name__}).")

    def summary_text(self) -> str:
        with session_scope(self.factory) as s:
            return weekly_summary(s, datetime.now(UTC), latest_backup_age_hours(self.data_dir))

    async def serve_schedule(self) -> None:
        """Queue discovery once a day at `discovery_time` (local time), and check the alerts."""
        dog = Watchdog(self.factory, self.data_dir, self.cfg.alerts, time.time)
        hh, mm = (int(x) for x in self.cfg.discovery_time.split(":"))
        last_day = last_backup = last_summary = ""
        while not self.stop.is_set():
            now = time.localtime()
            today = time.strftime("%Y-%m-%d", now)
            if now.tm_hour >= BACKUP_HOUR and last_backup != today:
                last_backup = today
                await asyncio.to_thread(self.nightly_backup)
            if now.tm_wday == 6 and now.tm_hour >= SUMMARY_HOUR and last_summary != today:
                last_summary = today
                await self.notify(self.summary_text())
            if (now.tm_hour, now.tm_min) >= (hh, mm) and last_day != today:
                last_day = today
                with session_scope(self.factory) as s:
                    tasks.enqueue(s, "discover", payload=today)
            for msg in [*dog.evaluate(), *self.pending_alerts]:
                await self.notify(msg)
            self.pending_alerts.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.stop.wait(), 60)


async def serve(services: Services, telegram: Any | None = None) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(
            NotImplementedError, RuntimeError, ValueError
        ):  # not the main thread
            loop.add_signal_handler(sig, services.stop.set)
    review_hook = telegram.send_review if telegram is not None else None
    jobs = [
        services.serve_web(),
        services.serve_worker(review_hook),
        services.serve_schedule(),
    ]
    if telegram is not None:
        jobs.append(telegram.serve(services.stop))
        services.notifier = telegram.send_text
    await asyncio.gather(*jobs)


__all__ = [
    "AlreadyRunning",
    "SecurityError",
    "Services",
    "acquire_lock",
    "serve",
    "startup_reconcile",
    "tailscale_ip",
]

"""The worker: takes tasks from the queue and runs them as `applypilot` commands in a child process.

Running the real CLI keeps one code path for everything (the safety checks live there), isolates a
crashing browser from the app, and makes "kill the worker mid-task" safe: the child is the only thing
that can touch a company site, and the database records the attempt before the click.
A submit is never retried; an unsupported or refused link is a finished task, not a failure to retry.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import structlog
from sqlalchemy.orm import Session, sessionmaker

from applypilot.apply import safety
from applypilot.core.models import Job, Task
from applypilot.core.states import JobState
from applypilot.web import heartbeat
from applypilot.worker import tasks

TIMEOUT_S = {"apply": 900.0, "submit": 600.0, "discover": 3600.0, "handoff": 3600.0}
POLL_S = 2.0
BEAT_S = 10.0
_JOB_ID = re.compile(r"^JOB_ID=(\S+)\s*$", re.MULTILINE)
log = structlog.get_logger()


@dataclass
class RunResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False


Runner = Callable[[Sequence[str], float], Awaitable[RunResult]]
Hook = Callable[[str], Awaitable[None]]


def subprocess_runner(config_path: Path, data_dir: Path) -> Runner:
    """Run `python -m applypilot <args> --config <config> --data-dir <dir>` with a timeout."""

    async def run(args: Sequence[str], timeout: float) -> RunResult:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "applypilot", *args,
            "--config", str(config_path), "--data-dir", str(data_dir),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )  # fmt: skip
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            return RunResult(-1, "", "timed out", timed_out=True)
        return RunResult(
            proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")
        )

    return run


class Worker:
    def __init__(
        self,
        factory: sessionmaker[Session],
        data_dir: Path,
        runner: Runner,
        dry_run: bool,
        on_review_ready: Hook | None = None,
        on_event: Hook | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._factory = factory
        self._data_dir = data_dir
        self._run = runner
        self._dry_run = dry_run
        self._review = on_review_ready
        self._event = on_event
        self._clock = clock

    # ---- one task ----------------------------------------------------------------------------
    def _args(self, task: Task) -> list[str] | None:
        if task.kind == "apply":
            target = task.job_id or task.payload
            return [
                "apply",
                target,
                *(["--retry"] if task.job_id and task.payload == "retry" else []),
            ]
        if task.kind == "submit" and task.job_id:
            # the web button said "live" only if the config is live; the CLI re-checks everything
            return [
                "submit",
                task.job_id,
                *(["--yes"] if task.payload == "live" and not self._dry_run else []),
            ]
        if task.kind == "discover":
            # a scoped run names one board (ats:board:region); anything else is the full run
            key = task.payload.removeprefix("only:") if task.payload.startswith("only:") else ""
            return ["daily", "--only", key] if _BOARD_KEY.fullmatch(key) else ["daily"]
        if (
            task.kind == "handoff" and task.job_id
        ):  # a visible Chrome; the panel ends it, not a terminal
            return ["handoff", task.job_id, "--no-terminal"]
        return None

    async def execute(self, task_id: int) -> None:
        with self._factory() as s:
            task = s.get(Task, task_id)
            assert task is not None  # noqa: S101
            kind, job_id = task.kind, task.job_id
            args = self._args(task)
        if args is None:
            self._finish(task_id, False, "", "unknown task")
            return
        if kind in ("apply", "submit", "handoff") and (why := safety.pause_reason(self._data_dir)):
            self._finish(task_id, False, "", f"not run: {why}")
            return
        res = await self._run(args, TIMEOUT_S[kind])
        out = (res.stdout + ("\n" + res.stderr if res.stderr else "")).strip()
        m = _JOB_ID.search(res.stdout)
        found = m.group(1) if m else job_id
        if found and found != job_id:
            with self._factory() as s:
                t = s.get(Task, task_id)
                if t is not None:
                    t.job_id = found
                    s.commit()
        if res.timed_out:
            self._finish(task_id, False, out, "timed out", retry=kind not in ("submit", "handoff"))
            await self._say(f"{kind} timed out for {found or 'a link'}")
        elif res.returncode == 0:
            self._finish(task_id, True, out)
            await self._after_ok(kind, found)
        elif res.returncode == 3:  # a handled outcome: ended as manual, with a reason
            self._finish(task_id, True, out, error=None)
            await self._say(f"Manual: {found}\n{_last_line(res.stderr or res.stdout)}")
        else:
            why = describe_exit(res.returncode, res.stderr or res.stdout)
            # a discovery run only adds what is missing, so trying again is safe; the rest never are
            again = self._finish(task_id, False, out, why, retry=kind == "discover")
            if kind == "discover":
                await self._say(f"Discovery failed: {why}" + (" (retrying)" if again else ""))
            else:
                await self._say(
                    f"{kind} failed for {found}: {_last_line(res.stderr or res.stdout)}"
                )

    def _finish(
        self, task_id: int, ok: bool, out: str, error: str | None = None, retry: bool = False
    ) -> bool:
        """Record the end. True when the task was queued to run again."""
        with self._factory() as s:
            return tasks.finish(s, task_id, ok, out, error, retry).state == "pending"

    async def _after_ok(self, kind: str, job_id: str | None) -> None:
        if not job_id:
            return
        with self._factory() as s:
            job = s.get(Job, job_id)
            state = job.state if job else ""
        if kind == "apply" and state == JobState.AWAITING_REVIEW.value and self._review:
            await self._review(job_id)
        elif kind in ("submit", "handoff"):
            await self._say(f"{kind.capitalize()} finished for {job_id}: now {state}")

    async def _say(self, text: str) -> None:
        if self._event:
            with contextlib.suppress(Exception):
                await self._event(text)

    # ---- the loop ----------------------------------------------------------------------------
    async def run_forever(self, stop: asyncio.Event) -> None:
        beat = asyncio.create_task(self._beat(stop))
        try:
            while not stop.is_set():
                with self._factory() as s:
                    task = tasks.claim_next(s)
                    tid = task.id if task else None
                if tid is None:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop.wait(), POLL_S)
                    continue
                try:
                    await self.execute(tid)
                except Exception as exc:  # noqa: BLE001 - one bad task never stops the worker
                    log.error("worker.task_error", task=tid, error=type(exc).__name__)
                    self._finish(tid, False, "", f"{type(exc).__name__}: {str(exc)[:200]}")
        finally:
            beat.cancel()

    async def _beat(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            heartbeat.write(self._data_dir, self._clock())
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), BEAT_S)


_BOARD_KEY = re.compile(r"[A-Za-z0-9._-]+:[A-Za-z0-9._-]+:(global|eu)")
_INTERRUPTED = (130, 143, -2, -15)  # Ctrl-C, SIGTERM (an app restart stops its children)


def _last_line(text: str) -> str:
    """The last line that says something: not a job id marker, not a startup NOTE."""
    lines = [
        ln.strip()
        for ln in text.strip().splitlines()
        if ln.strip() and not ln.startswith(("JOB_ID=", "NOTE:"))
    ]
    return (lines[-1] if lines else "")[:200]


def describe_exit(returncode: int, text: str) -> str:
    """Why a command ended, in words. An interrupt is named as one instead of quoting whatever the
    program happened to print last."""
    if returncode in _INTERRUPTED:
        return f"exit {returncode}: stopped while running (the app was stopped or restarted)"
    return f"exit {returncode}: {_last_line(text) or 'no message; see the task output'}"

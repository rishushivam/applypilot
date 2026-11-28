import asyncio
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from helpers_apply import make_factory

from applypilot.apply.safety import pause
from applypilot.core.config import AlertConfig
from applypilot.core.db import session_scope
from applypilot.core.models import Job, Task
from applypilot.web import heartbeat
from applypilot.worker import tasks
from applypilot.worker.alerts import Watchdog
from applypilot.worker.runner import RunResult, Worker


class FakeRunner:
    def __init__(self, *results: RunResult) -> None:
        self.results = list(results)
        self.calls: list[tuple[list[str], float]] = []

    async def __call__(self, args: Sequence[str], timeout: float) -> RunResult:
        self.calls.append((list(args), timeout))
        return self.results.pop(0) if self.results else RunResult(0, "")


@pytest.fixture
def ctx(tmp_path: Path) -> dict[str, Any]:
    factory = make_factory(tmp_path)
    (tmp_path / "data").mkdir()
    return {"factory": factory, "dir": tmp_path / "data", "events": [], "reviews": []}


def worker(ctx: dict[str, Any], runner: FakeRunner, dry_run: bool = True) -> Worker:
    async def event(text: str) -> None:
        ctx["events"].append(text)

    async def review(job_id: str) -> None:
        ctx["reviews"].append(job_id)

    return Worker(ctx["factory"], ctx["dir"], runner, dry_run, review, event, clock=lambda: 1000.0)


def add_job(
    ctx: dict[str, Any], jid: str = "greenhouse:acme:1", state: str = "awaiting_review"
) -> None:
    with session_scope(ctx["factory"]) as s:
        s.add(Job(id=jid, source="manual_link", company="Acme", title="Eng", state=state))


def queue(ctx: dict[str, Any], kind: str, **kw: Any) -> int:
    with session_scope(ctx["factory"]) as s:
        t = tasks.enqueue(s, kind, **kw)  # type: ignore[arg-type]
        s.commit()
        tid = t.id
    with session_scope(ctx["factory"]) as s:
        tasks.claim_next(s)
    return tid


def row(ctx: dict[str, Any], tid: int) -> Task:
    with session_scope(ctx["factory"]) as s:
        return s.get(Task, tid)  # type: ignore[return-value]


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_an_apply_task_runs_the_cli_records_the_job_and_sends_the_package_to_review(
    ctx: dict[str, Any],
) -> None:
    add_job(ctx)
    r = FakeRunner(RunResult(0, "Link: x\nJOB_ID=greenhouse:acme:1\nApplication package: ..."))
    tid = queue(ctx, "apply", payload="https://boards.greenhouse.io/acme/jobs/1")
    run(worker(ctx, r).execute(tid))
    assert (
        r.calls[0][0] == ["apply", "https://boards.greenhouse.io/acme/jobs/1"]
        and r.calls[0][1] == 900.0
    )
    t = row(ctx, tid)
    assert t.state == "done" and t.job_id == "greenhouse:acme:1" and "JOB_ID=" in t.output
    assert ctx["reviews"] == ["greenhouse:acme:1"]


def test_a_manual_outcome_is_a_finished_task_with_a_message(ctx: dict[str, Any]) -> None:
    add_job(ctx, state="manual")
    r = FakeRunner(
        RunResult(
            3,
            "JOB_ID=greenhouse:acme:1\n",
            "MANUAL: Lever forms are read in the browser from Phase 5",
        )
    )
    tid = queue(ctx, "apply", payload="https://jobs.lever.co/acme/1")
    run(worker(ctx, r).execute(tid))
    assert row(ctx, tid).state == "done" and ctx["reviews"] == []
    assert any("Manual" in e and "Lever" in e for e in ctx["events"])


def test_a_refused_or_failed_apply_is_failed_and_not_retried(ctx: dict[str, Any]) -> None:
    r = FakeRunner(RunResult(2, "", "Refused: only http and https links are accepted"))
    tid = queue(ctx, "apply", payload="ftp://x")
    run(worker(ctx, r).execute(tid))
    t = row(ctx, tid)
    assert t.state == "failed" and "Refused" in (t.error or "") and t.attempts == 1


def test_a_timeout_retries_an_apply_but_never_a_submit(ctx: dict[str, Any]) -> None:
    add_job(ctx, state="approved")
    r = FakeRunner(
        RunResult(-1, "", "timed out", timed_out=True),
        RunResult(-1, "", "timed out", timed_out=True),
    )
    a = queue(ctx, "apply", payload="https://boards.greenhouse.io/acme/jobs/1")
    run(worker(ctx, r).execute(a))
    assert row(ctx, a).state == "pending"  # will run again after the backoff
    s = queue(ctx, "submit", job_id="greenhouse:acme:1", payload="dry")
    run(worker(ctx, r).execute(s))
    assert row(ctx, s).state == "failed" and "timed out" in (row(ctx, s).error or "")


def test_submit_passes_yes_only_for_a_live_task_on_a_live_config(ctx: dict[str, Any]) -> None:
    add_job(ctx, state="approved")
    cases = [
        ("dry", True, False),
        ("live", True, False),
        ("live", False, True),
        ("dry", False, False),
    ]
    for payload, dry_run, yes in cases:
        r = FakeRunner(RunResult(0, ""))
        with session_scope(ctx["factory"]) as s:
            s.query(Task).delete()
        tid = queue(ctx, "submit", job_id="greenhouse:acme:1", payload=payload)
        run(worker(ctx, r, dry_run=dry_run).execute(tid))
        args = r.calls[0][0]
        assert args[:2] == ["submit", "greenhouse:acme:1"] and (("--yes" in args) is yes), (
            payload,
            dry_run,
        )


def test_pause_stops_apply_and_submit_tasks_without_running_anything(ctx: dict[str, Any]) -> None:
    pause(ctx["dir"], "testing")
    r = FakeRunner()
    for kind, kw in (
        ("apply", {"payload": "https://x.example/job"}),
        ("submit", {"job_id": "j", "payload": "live"}),
    ):
        tid = queue(ctx, kind, **kw)
        run(worker(ctx, r).execute(tid))
        t = row(ctx, tid)
        assert t.state == "failed" and "emergency stop" in (t.error or "")
    assert r.calls == []
    tid = queue(ctx, "discover")  # discovery reads public boards: allowed while paused
    run(worker(ctx, FakeRunner(RunResult(0, ""))).execute(tid))
    assert row(ctx, tid).state == "done"


def test_a_failed_discovery_is_retried_and_raises_an_alert_only_message_each_time(
    ctx: dict[str, Any],
) -> None:
    r = FakeRunner(RunResult(1, "", "Board errors: 3"))
    tid = queue(ctx, "discover")
    run(worker(ctx, r).execute(tid))
    # discovery only adds what is missing, so it is queued to run again, and the alert says so
    assert row(ctx, tid).state == "pending"
    assert any("Discovery failed" in e and "retrying" in e for e in ctx["events"])


def test_the_last_discovery_attempt_fails_for_good(ctx: dict[str, Any]) -> None:
    tid = queue(ctx, "discover")
    with ctx["factory"]() as s:
        t = s.get(Task, tid)
        t.attempts = 3
        s.commit()
    run(worker(ctx, FakeRunner(RunResult(1, "", "Board errors: 3"))).execute(tid))
    t2 = row(ctx, tid)
    assert t2.state == "failed" and "Board errors: 3" in (t2.error or "")
    assert not any("retrying" in e for e in ctx["events"])


def test_an_interrupted_run_is_named_as_one_not_blamed_on_the_last_line_printed(
    ctx: dict[str, Any],
) -> None:
    noisy = "NOTE: these fixed answers also appear in your profile facts"
    tid = queue(ctx, "discover")
    with ctx["factory"]() as s:
        t = s.get(Task, tid)
        t.attempts = 3
        s.commit()
    run(worker(ctx, FakeRunner(RunResult(130, "", noisy))).execute(tid))
    err = row(ctx, tid).error or ""
    assert "stopped while running" in err and "NOTE" not in err


def test_failure_text_skips_startup_notes_and_says_when_there_is_nothing_else() -> None:
    from applypilot.worker.runner import describe_exit

    assert describe_exit(1, "boom\nNOTE: a startup line\n") == "exit 1: boom"
    assert "no message" in describe_exit(2, "NOTE: only noise")
    assert "stopped while running" in describe_exit(143, "")


def test_a_scoped_run_passes_only_a_well_formed_board_key(ctx: dict[str, Any]) -> None:
    w = worker(ctx, FakeRunner(RunResult(0, "")))
    for payload, expected in (
        ("only:greenhouse:stripe:global", ["daily", "--only", "greenhouse:stripe:global"]),
        ("2026-10-29", ["daily"]),  # the scheduler's date payload: the full run
        ("", ["daily"]),
        ("only:--config=/etc/passwd", ["daily"]),  # never an option smuggled in as a board
        ("only:greenhouse:a b:global", ["daily"]),
    ):
        tid = queue(ctx, "discover", payload=payload)
        with ctx["factory"]() as s:
            task = s.get(Task, tid)
            assert w._args(task) == expected, payload


def test_the_loop_runs_queued_tasks_survives_a_crash_and_writes_a_heartbeat(
    ctx: dict[str, Any],
) -> None:
    add_job(ctx)

    class Boom:
        n = 0

        async def __call__(self, args: Sequence[str], timeout: float) -> RunResult:
            Boom.n += 1
            if Boom.n == 1:
                raise RuntimeError("runner exploded")
            return RunResult(0, "JOB_ID=greenhouse:acme:1\n")

    with session_scope(ctx["factory"]) as s:
        tasks.enqueue(s, "apply", payload="a")
        tasks.enqueue(s, "apply", payload="b")
        s.commit()

    async def go() -> None:
        stop = asyncio.Event()
        w = worker(ctx, Boom())  # type: ignore[arg-type]
        t = asyncio.create_task(w.run_forever(stop))
        for _ in range(100):
            await asyncio.sleep(0.05)
            with session_scope(ctx["factory"]) as s:
                done = s.query(Task).filter(Task.state.in_(("done", "failed"))).count()
            if done == 2:
                break
        stop.set()
        await t

    run(go())
    with session_scope(ctx["factory"]) as s:
        states = sorted(t.state for t in s.query(Task))
    assert states == ["done", "failed"]  # the crash failed one task and the next still ran
    assert heartbeat.read(ctx["dir"]) is not None


def test_heartbeat_roundtrip_and_age(tmp_path: Path) -> None:
    assert heartbeat.read(tmp_path) is None and heartbeat.age_seconds(None, 5) is None
    heartbeat.write(tmp_path, 100.0, note="x")
    beat = heartbeat.read(tmp_path)
    assert (
        beat is not None
        and heartbeat.age_seconds(beat, 130.5) == 30.5
        and heartbeat.age_seconds(beat, 50) == 0.0
    )
    (tmp_path / heartbeat.FILE).write_text("not json")
    assert heartbeat.read(tmp_path) is None
    (tmp_path / heartbeat.FILE).write_text('{"ts": "soon"}')
    assert heartbeat.read(tmp_path) is None


def test_watchdog_alerts_once_when_the_worker_goes_quiet_and_once_when_it_recovers(
    ctx: dict[str, Any],
) -> None:
    now = [1000.0]
    dog = Watchdog(
        ctx["factory"],
        ctx["dir"],
        AlertConfig(worker_stale_seconds=60, discovery_max_age_hours=24),
        lambda: now[0],
    )
    from datetime import UTC, datetime

    with session_scope(ctx["factory"]) as s:  # a recent successful discovery
        t = tasks.enqueue(s, "discover")
        tasks.claim_next(s)
        s.commit()
        done = tasks.finish(s, t.id, True)
        done.finished_at = datetime.fromtimestamp(1000.0, UTC).isoformat(timespec="seconds")
        s.commit()
    first = dog.evaluate()
    assert len(first) == 1 and "no heartbeat" in first[0]
    assert dog.evaluate() == []  # no repeat while it stays down
    heartbeat.write(ctx["dir"], 1000.0)
    assert dog.evaluate() == ["Recovered: worker."]
    now[0] = 1200.0
    assert "silent for 200 seconds" in dog.evaluate()[0]
    now[0] = 1000.0 + 25 * 3600
    heartbeat.write(ctx["dir"], now[0])
    msgs = dog.evaluate()
    assert any("Recovered: worker" in m for m in msgs) and any(
        "No discovery has succeeded" in m for m in msgs
    )


def test_the_real_runner_runs_the_cli_in_a_child_process_and_enforces_the_timeout(
    tmp_path: Path,
) -> None:
    import shutil as sh

    from applypilot.worker.runner import subprocess_runner

    root = Path(__file__).resolve().parents[2]
    sh.copy(root / "config.groq.example.yaml", tmp_path / "config.yaml")
    (tmp_path / "data").mkdir()
    r = subprocess_runner(tmp_path / "config.yaml", tmp_path / "data")
    ok = run(r(["pause", "--reason", "from the runner test"], 120.0))
    assert ok.returncode == 0 and "Paused" in ok.stdout and not ok.timed_out
    assert (tmp_path / "data" / "PAUSED").exists()  # the child really ran, with the data dir given
    late = run(r(["resume"], 0.001))
    assert late.timed_out and late.returncode == -1


def test_a_handoff_task_opens_the_panel_without_a_terminal_and_is_never_retried(
    ctx: dict[str, Any],
) -> None:
    add_job(ctx, state="approved")
    r = FakeRunner(RunResult(0, ""))
    tid = queue(ctx, "handoff", job_id="greenhouse:acme:1")
    run(worker(ctx, r).execute(tid))
    assert r.calls[0][0] == ["handoff", "greenhouse:acme:1", "--no-terminal"]
    assert row(ctx, tid).state == "done"
    slow = FakeRunner(RunResult(-9, "", timed_out=True))
    with session_scope(ctx["factory"]) as s:
        s.query(Task).delete()
    tid2 = queue(ctx, "handoff", job_id="greenhouse:acme:1")
    run(worker(ctx, slow).execute(tid2))
    assert row(ctx, tid2).state == "failed"  # a half-finished handoff is checked by a person

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from helpers_apply import make_factory

from applypilot.core.db import session_scope
from applypilot.core.models import Task
from applypilot.worker import tasks


@pytest.fixture
def factory(tmp_path: Path):  # type: ignore[no-untyped-def]
    return make_factory(tmp_path)


def test_enqueue_dedupes_a_double_click_but_not_a_later_repeat(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        a = tasks.enqueue(s, "apply", payload="https://x.example/job")
        b = tasks.enqueue(s, "apply", payload="https://x.example/job")
        c = tasks.enqueue(s, "apply", payload="https://x.example/other")
        assert a.id == b.id != c.id
        with pytest.raises(ValueError):
            tasks.enqueue(s, "format-disk")  # type: ignore[arg-type]
    with session_scope(factory) as s:
        t = tasks.claim_next(s)
        assert t is not None and t.state == "running" and t.attempts == 1
        tasks.finish(s, t.id, ok=True)
        again = tasks.enqueue(s, "apply", payload="https://x.example/job")
        assert again.id != a.id  # the first one is done: a new request is a new task


def test_claim_takes_the_oldest_due_task_once_and_skips_future_ones(factory) -> None:  # type: ignore[no-untyped-def]
    now = datetime(2026, 10, 25, 12, tzinfo=UTC)
    with session_scope(factory) as s:
        later = tasks.enqueue(s, "discover", payload="later", run_after=now + timedelta(hours=1))
        first = tasks.enqueue(s, "apply", payload="a", run_after=now)
        tasks.enqueue(s, "apply", payload="b", run_after=now)
        got = tasks.claim_next(s, now)
        assert got is not None and got.id == first.id
        assert tasks.claim_next(s, now).payload == "b"  # type: ignore[union-attr]
        assert tasks.claim_next(s, now) is None  # the future task is not due
        assert tasks.claim_next(s, now + timedelta(hours=2)).id == later.id  # type: ignore[union-attr]


def test_a_transient_failure_is_retried_with_backoff_up_to_the_kind_limit(factory) -> None:  # type: ignore[no-untyped-def]
    now = datetime(2026, 10, 25, 12, tzinfo=UTC)
    with session_scope(factory) as s:
        t = tasks.enqueue(s, "apply", payload="a", run_after=now)
        claimed = tasks.claim_next(s, now)
        assert claimed is not None
        r = tasks.finish(s, t.id, ok=False, error="network", retry=True, now=now)
        assert r.state == "pending" and r.run_after == (now + timedelta(minutes=1)).isoformat(
            timespec="seconds"
        )
        assert tasks.claim_next(s, now) is None  # not due yet
        tasks.claim_next(s, now + timedelta(minutes=2))
        r = tasks.finish(s, t.id, ok=False, error="network", retry=True, now=now)
        assert (
            r.state == "failed" and r.attempts == 2 and r.finished_at
        )  # apply allows two attempts


def test_a_submit_is_never_retried_and_a_refusal_is_not_retried(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        t = tasks.enqueue(s, "submit", job_id="j")
        tasks.claim_next(s)
        assert tasks.finish(s, t.id, ok=False, error="boom", retry=True).state == "failed"
        u = tasks.enqueue(s, "apply", payload="x")
        tasks.claim_next(s)
        assert tasks.finish(s, u.id, ok=False, error="refused", retry=False).state == "failed"


def test_output_is_trimmed_and_interrupted_tasks_are_failed_not_rerun(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        t = tasks.enqueue(s, "apply", payload="x")
        tasks.claim_next(s)
        assert tasks.recover_interrupted(s) == [t.id]
        row = s.get(Task, t.id)
        assert row.state == "failed" and "interrupted" in (row.error or "")  # type: ignore[union-attr]
        assert tasks.claim_next(s) is None and tasks.pending_count(s) == 0
        long = tasks.enqueue(s, "apply", payload="y")
        tasks.claim_next(s)
        done = tasks.finish(s, long.id, ok=True, output="x" * 9000)
        assert len(done.output) == tasks.OUTPUT_KEEP and done.error is None


def test_a_discovery_run_cut_off_by_a_restart_runs_again_but_a_submit_never_does(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        disc = tasks.enqueue(s, "discover", payload="2026-10-29")
        sub = tasks.enqueue(s, "submit", job_id="j", payload="live")
        tasks.claim_next(s)
        tasks.claim_next(s)
        assert sorted(tasks.recover_interrupted(s)) == sorted([disc.id, sub.id])
        d, u = s.get(Task, disc.id), s.get(Task, sub.id)
        assert d.state == "pending" and "run again" in (d.error or "")  # type: ignore[union-attr]
        assert u.state == "failed" and "interrupted" in (u.error or "")  # type: ignore[union-attr]
        again = tasks.claim_next(s)  # the discovery is picked up again; the submit is not
        assert again is not None and again.id == disc.id and tasks.claim_next(s) is None


def test_discovery_stops_coming_back_after_its_last_attempt(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        t = tasks.enqueue(s, "discover")
        for _ in range(tasks.MAX_ATTEMPTS["discover"]):
            t.state, t.attempts = "running", t.attempts + 1
            tasks.recover_interrupted(s)
        assert s.get(Task, t.id).state == "failed"  # type: ignore[union-attr]

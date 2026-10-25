from itertools import product
from pathlib import Path

import pytest
from sqlalchemy import select

from applypilot.core.db import make_engine, make_session_factory, session_scope, sqlite_url, upgrade
from applypilot.core.models import Event, Job
from applypilot.core.states import (
    ACTORS,
    TRANSITIONS,
    ConcurrentTransition,
    IllegalTransition,
    JobState,
    reconcile_stuck,
    transition,
    validate_transition,
)

S = JobState

LEGAL = {  # spec section 3.3, written out independently of the implementation
    (S.NEW, S.SCORED), (S.NEW, S.SKIPPED),
    (S.SCORED, S.SHORTLISTED), (S.SCORED, S.SKIPPED),
    (S.SHORTLISTED, S.TAILORING),
    (S.TAILORING, S.TAILORED), (S.TAILORING, S.NEEDS_ATTENTION),
    (S.TAILORED, S.FILLING),
    (S.FILLING, S.AWAITING_REVIEW), (S.FILLING, S.MANUAL), (S.FILLING, S.NEEDS_ATTENTION),
    (S.AWAITING_REVIEW, S.APPROVED), (S.AWAITING_REVIEW, S.SKIPPED),
    (S.AWAITING_REVIEW, S.SHORTLISTED),
    (S.APPROVED, S.SUBMITTING), (S.APPROVED, S.AWAITING_REVIEW), (S.APPROVED, S.SKIPPED),
    (S.SUBMITTING, S.SUBMITTED), (S.SUBMITTING, S.SUBMITTED_UNCONFIRMED),
    (S.SUBMITTING, S.NEEDS_ATTENTION),
    (S.SUBMITTED_UNCONFIRMED, S.SUBMITTED), (S.SUBMITTED_UNCONFIRMED, S.NEEDS_ATTENTION),
    (S.NEW, S.MANUAL),
    (S.MANUAL, S.SKIPPED), (S.MANUAL, S.SHORTLISTED),
    (S.NEEDS_ATTENTION, S.SHORTLISTED), (S.NEEDS_ATTENTION, S.SKIPPED),
    (S.SKIPPED, S.SCORED), (S.SKIPPED, S.SHORTLISTED),
}  # fmt: skip


@pytest.fixture
def factory(tmp_path: Path):  # type: ignore[no-untyped-def]
    url = sqlite_url(tmp_path / "s.sqlite")
    upgrade(url)
    return make_session_factory(make_engine(url))


def _job(factory, state: JobState, jid: str = "j1") -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        s.add(Job(id=jid, source="manual_link", state=state.value))


def test_transition_table_matches_spec_exactly() -> None:
    assert {(a, b) for a, targets in TRANSITIONS.items() for b in targets} == LEGAL


def test_every_illegal_pair_raises_for_every_actor() -> None:
    for a, b in product(JobState, JobState):
        if (a, b) in LEGAL:
            continue
        for actor in ACTORS:
            with pytest.raises(IllegalTransition):
                validate_transition(a, b, actor)


def test_every_legal_edge_has_at_least_one_actor() -> None:
    for a, b in LEGAL:
        assert any(_ok(a, b, actor) for actor in ACTORS), (a, b)


def _ok(a: JobState, b: JobState, actor: str) -> bool:
    try:
        validate_transition(a, b, actor)  # type: ignore[arg-type]
    except IllegalTransition:
        return False
    return True


def test_user_only_edges_reject_system() -> None:
    assert not _ok(S.AWAITING_REVIEW, S.APPROVED, "system")
    assert not _ok(S.APPROVED, S.SUBMITTING, "system")
    assert _ok(S.AWAITING_REVIEW, S.APPROVED, "user")
    assert not _ok(S.APPROVED, S.AWAITING_REVIEW, "system")
    assert not _ok(S.APPROVED, S.SKIPPED, "system")


def test_system_only_edges_reject_user() -> None:
    assert not _ok(S.TAILORING, S.TAILORED, "user")
    assert not _ok(S.SUBMITTING, S.SUBMITTED, "user")


def test_terminal_states_have_no_exits() -> None:
    assert TRANSITIONS[S.SKIPPED] == frozenset({S.SCORED, S.SHORTLISTED})  # recoverable
    assert TRANSITIONS[S.SUBMITTED] == frozenset()


def test_unknown_actor_rejected() -> None:
    with pytest.raises(IllegalTransition):
        validate_transition(S.NEW, S.SCORED, "robot")  # type: ignore[arg-type]


def test_transition_updates_job_and_logs_event(factory) -> None:  # type: ignore[no-untyped-def]
    _job(factory, S.NEW)
    with session_scope(factory) as s:
        transition(s, "j1", S.SCORED, "system", note="score=80", now="2026-10-24T10:00:00+00:00")
    with session_scope(factory) as s:
        job = s.get(Job, "j1")
        assert job is not None
        assert job.state == "scored" and job.updated_at == "2026-10-24T10:00:00+00:00"
        (ev,) = s.scalars(select(Event)).all()
        assert (ev.from_state, ev.to_state, ev.note, ev.at) == (
            "new", "scored", "score=80", "2026-10-24T10:00:00+00:00",
        )  # fmt: skip


def test_illegal_transition_changes_nothing(factory) -> None:  # type: ignore[no-untyped-def]
    _job(factory, S.NEW)
    with session_scope(factory) as s, pytest.raises(IllegalTransition):
        transition(s, "j1", S.SUBMITTED, "system")
    with session_scope(factory) as s:
        job = s.get(Job, "j1")
        assert job is not None and job.state == "new"
        assert s.scalars(select(Event)).all() == []


def test_unknown_job_raises(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s, pytest.raises(LookupError):
        transition(s, "ghost", S.SCORED, "system")


def test_unknown_stored_state_raises(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        s.add(Job(id="bad", source="x", state="weird"))
    with session_scope(factory) as s, pytest.raises(IllegalTransition):
        transition(s, "bad", S.SCORED, "system")


def test_stale_state_detected(factory) -> None:  # type: ignore[no-untyped-def]
    """A concurrent writer moved the job after we read it: compare-and-swap must fail."""
    _job(factory, S.NEW)
    with session_scope(factory) as s:
        job = s.get(Job, "j1")
        assert job is not None
        # simulate another process winning the race between our read and write
        other = factory()
        other.query(Job).filter_by(id="j1").update({"state": "skipped"})
        other.commit()
        other.close()
        with pytest.raises(ConcurrentTransition):
            transition(s, "j1", S.SCORED, "system", _loaded=job)


def test_reconcile_moves_stuck_jobs_never_retries(factory) -> None:  # type: ignore[no-untyped-def]
    for jid, st in [
        ("f", S.FILLING),
        ("u", S.SUBMITTING),
        ("a", S.AWAITING_REVIEW),
        ("t", S.TAILORING),
    ]:
        _job(factory, st, jid)
    with session_scope(factory) as s:
        moved = reconcile_stuck(s)
    assert sorted(moved) == ["f", "u"]
    with session_scope(factory) as s:
        states = {j.id: j.state for j in s.scalars(select(Job)).all()}
        assert states == {
            "f": "needs_attention",
            "u": "needs_attention",
            "a": "awaiting_review",
            "t": "tailoring",
        }
        notes = [e.note for e in s.scalars(select(Event)).all()]
        assert all("restart" in (n or "") for n in notes)


def test_a_skipped_job_can_be_recovered_by_the_user_and_by_the_system() -> None:
    for actor in ("user", "system"):
        assert _ok(S.SKIPPED, S.SCORED, actor)
        assert _ok(S.SKIPPED, S.SHORTLISTED, actor)
    assert not _ok(S.SKIPPED, S.TAILORING, "user") and not _ok(S.SKIPPED, S.APPROVED, "user")

"""A discovery run: only the wanted boards, a record of every board, exact repeats skipped before
they cost any scoring, and a failing board never stops the rest."""

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from applypilot.core.db import make_engine, make_session_factory, session_scope, sqlite_url, upgrade
from applypilot.core.models import BoardStatus, Event, Job
from applypilot.discovery.base import AdapterError, JobPosting
from applypilot.discovery.dedupe import ingest
from applypilot.discovery.pipeline import matches_only, run_discovery
from applypilot.discovery.targets import Company, SearchCriteria, Targets


def post(board: str = "acme", i: int = 1, **over: Any) -> JobPosting:
    base: dict[str, Any] = {
        "id": f"greenhouse:{board}:{i}", "ats": "greenhouse", "board": board, "job_id": str(i),
        "company": board.title(), "title": "Backend Engineer", "location": "Bengaluru, India",
        "description": "Build payment services in Python.",
    }  # fmt: skip
    base.update(over)
    return JobPosting(**base)


class Fake:
    def __init__(self, data: dict[str, list[JobPosting] | str]) -> None:
        self.data = data
        self.calls: list[str] = []

    def factory(self, company: Company) -> Any:
        outer = self

        class A:
            def list_jobs(self, board: str, name: str) -> list[JobPosting]:
                outer.calls.append(board)
                got = outer.data[board]
                if isinstance(got, str):
                    raise AdapterError(got)
                return got

        return A()


@pytest.fixture
def factory(tmp_path: Path):  # type: ignore[no-untyped-def]
    url = sqlite_url(tmp_path / "d.sqlite")
    upgrade(url)
    return make_session_factory(make_engine(url))


def targets(*names: str, **search: Any) -> Targets:
    return Targets(
        companies=[Company(name=n.title(), ats="greenhouse", board=n) for n in names],
        search=SearchCriteria(**search),
    )


def test_only_the_named_boards_run_and_disabled_ones_never_do(factory) -> None:  # type: ignore[no-untyped-def]
    fake = Fake({"acme": [post("acme")], "beta": [post("beta")], "gamma": [post("gamma")]})
    t = targets("acme", "beta", "gamma")
    t.companies[2].enabled = False
    with session_scope(factory) as s:
        run_discovery(s, t, fake.factory, only={"beta"})
        assert fake.calls == ["beta"]
        fake.calls.clear()
        rep = run_discovery(s, t, fake.factory)  # everything enabled
    assert sorted(fake.calls) == ["acme", "beta"] and [b.board for b in rep.boards] == [
        "acme",
        "beta",
    ]


def test_only_matches_by_key_or_company_name_case_insensitively() -> None:
    c = Company(name="Stripe", ats="greenhouse", board="stripe")
    assert matches_only(c, {"greenhouse:stripe:global"}) and matches_only(c, {"STRIPE"})
    assert not matches_only(c, {"lever:stripe:global"}) and not matches_only(c, {"strip"})


def test_every_board_outcome_is_recorded_and_a_failure_keeps_the_last_good_numbers(factory) -> None:  # type: ignore[no-untyped-def]
    fake = Fake({"acme": [post("acme", 1), post("acme", 2)], "beta": "HTTP 500"})
    seen: list[str] = []
    with session_scope(factory) as s:
        rep = run_discovery(
            s, targets("acme", "beta"), fake.factory, on_board=lambda b: seen.append(b.board)
        )
        assert seen == ["acme", "beta"] and [b.error for b in rep.boards] == [None, "HTTP 500"]
        ok = s.get(BoardStatus, "greenhouse:acme:global")
        bad = s.get(BoardStatus, "greenhouse:beta:global")
        assert ok is not None and ok.fetched == 2 and ok.new_jobs == 2 and ok.failures == 0
        assert ok.last_ok_at is not None and ok.last_error is None
        assert (
            bad is not None
            and bad.last_error == "HTTP 500"
            and bad.failures == 1
            and bad.last_ok_at is None
        )
        fake.data["acme"] = (
            "timeout"  # now acme fails: its last good counts stay, the failure is noted
        )
        run_discovery(s, targets("acme", "beta"), fake.factory)
        again = s.get(BoardStatus, "greenhouse:acme:global")
        assert (
            again is not None
            and again.fetched == 2
            and again.last_error == "timeout"
            and again.failures == 1
        )
        assert s.get(BoardStatus, "greenhouse:beta:global").failures == 2  # type: ignore[union-attr]
        fake.data["beta"] = [post("beta")]  # recovery resets the streak
        run_discovery(s, targets("acme", "beta"), fake.factory)
        healed = s.get(BoardStatus, "greenhouse:beta:global")
        assert healed is not None and healed.failures == 0 and healed.last_error is None


def test_a_second_run_creates_no_duplicate_records_and_one_status_row_per_board(factory) -> None:  # type: ignore[no-untyped-def]
    fake = Fake({"acme": [post("acme", 1), post("acme", 2)]})
    for _ in range(3):
        with session_scope(factory) as s:
            run_discovery(s, targets("acme"), fake.factory)
    with session_scope(factory) as s:
        assert len(s.scalars(select(Job)).all()) == 2
        assert len(s.scalars(select(BoardStatus)).all()) == 1
        assert s.get(BoardStatus, "greenhouse:acme:global").new_jobs == 0  # type: ignore[union-attr]


def test_exact_repeats_are_skipped_before_scoring_and_the_lowest_id_stays(factory) -> None:  # type: ignore[no-untyped-def]
    repeats = [
        post("acme", i, location="United States", description="same text") for i in (3, 1, 2)
    ]
    with session_scope(factory) as s:
        out = ingest(s, repeats, SearchCriteria())
        states = {j.id: j.state for j in s.scalars(select(Job)).all()}
        assert states == {
            "greenhouse:acme:1": "new",
            "greenhouse:acme:2": "skipped",
            "greenhouse:acme:3": "skipped",
        }
        assert set(out.duplicates) == {"greenhouse:acme:2", "greenhouse:acme:3"}
        note = s.scalars(
            select(Event.note).where(
                Event.job_id == "greenhouse:acme:3", Event.to_state == "skipped"
            )
        ).one()
        assert (note or "").startswith("duplicate of ")
    with session_scope(
        factory
    ) as s:  # a later run that lists the same postings again changes nothing
        again = ingest(s, repeats, SearchCriteria())
        assert again.duplicates == {} and again.upsert.new == []


def test_the_same_role_in_two_cities_is_two_choices_not_a_repeat(factory) -> None:  # type: ignore[no-untyped-def]
    pair = [post("acme", 1, location="Pune, India"), post("acme", 2, location="Gurugram, India")]
    with session_scope(factory) as s:
        out = ingest(s, pair, SearchCriteria())
        assert out.duplicates == {} and {j.state for j in s.scalars(select(Job)).all()} == {"new"}


def test_a_filtered_job_is_not_also_called_a_duplicate(factory) -> None:  # type: ignore[no-untyped-def]
    pair = [post("acme", i, title="Account Executive") for i in (1, 2)]
    with session_scope(factory) as s:
        out = ingest(s, pair, SearchCriteria(roles=["backend engineer"]))
        assert len(out.dropped) == 2 and out.duplicates == {}

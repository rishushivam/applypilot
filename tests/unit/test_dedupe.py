from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from applypilot.core.db import make_engine, make_session_factory, session_scope, sqlite_url, upgrade
from applypilot.core.models import Event, Job
from applypilot.discovery.base import JobPosting
from applypilot.discovery.dedupe import close_missing, ingest, posting_from_job, upsert_jobs
from applypilot.discovery.targets import SearchCriteria


def post(i: int = 1, **over: Any) -> JobPosting:
    base: dict[str, Any] = {
        "id": f"lever:acme:{i}", "ats": "lever", "board": "acme", "job_id": str(i),
        "company": "Acme", "title": "Backend Engineer", "location": "India",
        "description": "desc", "posted_at": "2026-10-20T00:00:00Z", "remote": True,
        "salary_max": 100, "salary_currency": "USD",
    }  # fmt: skip
    base.update(over)
    return JobPosting(**base)


@pytest.fixture
def factory(tmp_path: Path):  # type: ignore[no-untyped-def]
    url = sqlite_url(tmp_path / "d.sqlite")
    upgrade(url)
    return make_session_factory(make_engine(url))


def test_new_jobs_inserted_with_state_new(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        r = upsert_jobs(s, [post(1), post(2)])
        assert (
            sorted(r.new) == ["lever:acme:1", "lever:acme:2"] and not r.changed and not r.unchanged
        )
        job = s.get(Job, "lever:acme:1")
        assert job is not None and job.state == "new" and job.source == "discovery"
        assert job.content_hash == post(1).content_hash and job.ats == "lever"


def test_same_content_is_unchanged_and_not_duplicated(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        upsert_jobs(s, [post(1)])
    with session_scope(factory) as s:
        r = upsert_jobs(s, [post(1)])
        assert r.unchanged == ["lever:acme:1"] and not r.new and not r.changed
        assert len(s.scalars(select(Job)).all()) == 1


def test_changed_content_updates_row_but_keeps_state(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        upsert_jobs(s, [post(1)])
        s.get(Job, "lever:acme:1").state = "scored"  # type: ignore[union-attr]
    with session_scope(factory) as s:
        r = upsert_jobs(s, [post(1, description="new text")])
        assert r.changed == ["lever:acme:1"]
        job = s.get(Job, "lever:acme:1")
        assert job is not None and job.description == "new text" and job.state == "scored"


def test_duplicates_within_one_batch_are_collapsed(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        r = upsert_jobs(s, [post(1), post(1), post(2)])
        assert sorted(r.new) == ["lever:acme:1", "lever:acme:2"]
        assert len(s.scalars(select(Job)).all()) == 2


def test_same_job_id_on_different_boards_is_not_a_duplicate(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        r = upsert_jobs(s, [post(1), post(1, id="lever:other:1", board="other")])
        assert len(r.new) == 2


def test_meta_round_trips_through_the_row(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        upsert_jobs(s, [post(1)])
        again = posting_from_job(s.get(Job, "lever:acme:1"))  # type: ignore[arg-type]
        assert again == post(1)


def test_ingest_skips_filtered_new_jobs_with_logged_reason(factory) -> None:  # type: ignore[no-untyped-def]
    c = SearchCriteria(excluded_companies=["Acme"])
    with session_scope(factory) as s:
        r = ingest(s, [post(1), post(2, company="Fine Co", id="lever:fine:2", board="fine")], c)
        assert r.dropped == {"lever:acme:1": ["excluded company: Acme"]}
        assert s.get(Job, "lever:acme:1").state == "skipped"  # type: ignore[union-attr]
        assert s.get(Job, "lever:fine:2").state == "new"  # type: ignore[union-attr]
        (ev,) = s.scalars(select(Event)).all()
        assert (ev.from_state, ev.to_state) == ("new", "skipped") and "excluded company" in (
            ev.note or ""
        )


def test_ingest_never_refilters_jobs_already_progressed(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        ingest(s, [post(1)], SearchCriteria())
        s.get(Job, "lever:acme:1").state = "shortlisted"  # type: ignore[union-attr]
    with session_scope(factory) as s:
        r = ingest(
            s, [post(1, description="changed")], SearchCriteria(excluded_keywords=["changed"])
        )
        assert r.dropped == {} and s.get(Job, "lever:acme:1").state == "shortlisted"  # type: ignore[union-attr]


def test_ingest_is_idempotent(factory) -> None:  # type: ignore[no-untyped-def]
    c = SearchCriteria(excluded_companies=["Acme"])
    with session_scope(factory) as s:
        ingest(s, [post(1)], c)
    with session_scope(factory) as s:
        r = ingest(s, [post(1)], c)
        assert r.upsert.unchanged == ["lever:acme:1"] and r.dropped == {}
        assert len(s.scalars(select(Event)).all()) == 1


# ---- review/QA findings (step 2 gate) -----------------------------------------------------------


def _state(s: Any, job_id: str, state: str) -> None:
    s.get(Job, job_id).state = state


def test_changed_unscored_job_is_refiltered_but_progressed_ones_are_not(factory) -> None:  # type: ignore[no-untyped-def]
    c = SearchCriteria(excluded_keywords=["clearance"])
    with session_scope(factory) as s:
        ingest(s, [post(1), post(2)], c)
        _state(s, "lever:acme:2", "scored")
    with session_scope(factory) as s:
        r = ingest(
            s,
            [
                post(1, description="needs clearance now"),
                post(2, description="needs clearance now"),
            ],
            c,
        )
        assert set(r.upsert.changed) == {"lever:acme:1", "lever:acme:2"}
        assert list(r.dropped) == ["lever:acme:1"]  # unscored: dropped
        assert s.get(Job, "lever:acme:2").state == "scored"  # type: ignore[union-attr]


def test_close_missing_skips_only_open_jobs_of_that_board(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        upsert_jobs(
            s,
            [post(i) for i in range(1, 6)]
            + [
                post(9, id="lever:acme2:9", board="acme2"),
                post(7, id="greenhouse:acme:7", ats="greenhouse"),
            ],
        )
        for jid, st in [
            ("lever:acme:2", "scored"),
            ("lever:acme:3", "shortlisted"),
            ("lever:acme:4", "skipped"),
        ]:
            _state(s, jid, st)
        closed = close_missing(s, "lever", "acme", {"lever:acme:1"})
        assert sorted(closed) == [
            "lever:acme:2",
            "lever:acme:5",
        ]  # new and scored only; 3 and 4 untouched
        assert s.get(Job, "lever:acme:1").state == "new"  # type: ignore[union-attr]
        assert s.get(Job, "lever:acme:3").state == "shortlisted"  # type: ignore[union-attr]
        assert s.get(Job, "lever:acme2:9").state == "new"  # type: ignore[union-attr]  # other board
        assert s.get(Job, "greenhouse:acme:7").state == "new"  # type: ignore[union-attr]  # other ATS
        notes = [e.note for e in s.scalars(select(Event)).all()]
        assert notes.count("posting no longer on the board") == 2


def test_close_missing_is_case_insensitive_on_board_and_idempotent(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        upsert_jobs(s, [post(1, id="ashby:ashby:u1", ats="ashby", board="Ashby")])
        assert close_missing(s, "ashby", "Ashby", set()) == ["ashby:ashby:u1"]
        assert close_missing(s, "ashby", "Ashby", set()) == []


def test_metadata_refreshes_without_counting_as_a_content_change(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        upsert_jobs(s, [post(1, posted_at="2020-01-01T00:00:00Z")])
    with session_scope(factory) as s:
        r = upsert_jobs(s, [post(1, posted_at="2026-10-20T00:00:00Z")])
        assert r.unchanged == ["lever:acme:1"] and not r.changed
        assert posting_from_job(s.get(Job, "lever:acme:1")).posted_at == "2026-10-20T00:00:00Z"  # type: ignore[arg-type]

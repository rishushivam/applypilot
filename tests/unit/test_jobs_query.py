"""The jobs list: views, filters, sorting, pagination, and one row per role."""

from pathlib import Path
from typing import Any

import pytest

from applypilot.core.db import make_engine, make_session_factory, session_scope, sqlite_url, upgrade
from applypilot.core.models import Event, Job, Score
from applypilot.web.jobs_query import PAGE, VIEWS, JobsFilter, jobs_page, view_counts


@pytest.fixture
def factory(tmp_path: Path):  # type: ignore[no-untyped-def]
    url = sqlite_url(tmp_path / "d.sqlite")
    upgrade(url)
    return make_session_factory(make_engine(url))


def add(s: Any, jid: str, state: str = "scored", score: int | None = None, **over: Any) -> None:
    fields: dict[str, Any] = {
        "company": "Acme", "title": "Backend Engineer", "location": "Pune", "ats": "greenhouse",
        "content_hash": jid, "fetched_at": "2026-10-20T00:00:00+00:00",
        "updated_at": "2026-10-20T00:00:00+00:00",
    }  # fmt: skip
    fields.update(over)
    s.add(Job(id=jid, source="discovery", state=state, **fields))
    if score is not None:
        s.add(
            Score(
                job_id=jid,
                score=score,
                reasons="[]",
                dealbreakers="[]",
                model="m",
                cost_usd=0.0,
                bucket="shortlist",
                detail_json="{}",
            )
        )


def ids(page: Any) -> list[str]:
    return [r.job.id for r in page.rows]


def test_the_default_view_shows_actionable_matches_not_the_skipped_pile(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        add(s, "a", "scored", 80)
        add(s, "b", "shortlisted", 90, company="Beta")
        add(s, "c", "skipped", None, company="Gamma")
        add(s, "d", "new", None, company="Delta")
        add(s, "e", "submitted", 70, company="Eps")
        page = jobs_page(s, JobsFilter())
        assert ids(page) == ["b", "a"] and page.total == 2  # best score first
        assert page.counts["matches"] == 2 and page.counts["pending"] == 1
        assert page.counts["skipped"] == 1 and page.counts["all"] == 5 and page.counts["done"] == 1
        assert ids(jobs_page(s, JobsFilter(view="pending"))) == ["d"]
        assert ids(jobs_page(s, JobsFilter(view="all", sort="company"))) == [
            "a",
            "b",
            "d",
            "e",
            "c",
        ]
        assert ids(jobs_page(s, JobsFilter(state="skipped"))) == ["c"]  # an exact state wins


def test_every_view_name_covers_real_states_and_all_states_are_reachable() -> None:
    from applypilot.core.states import JobState

    covered = {st for _n, states in VIEWS.values() if states for st in states}
    assert covered == {s.value for s in JobState}, "a job state that no view can show"


def test_text_company_source_and_score_filters_combine_and_wildcards_are_plain(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        add(s, "a", score=80, title="Backend Engineer (100% remote)")
        add(s, "b", score=60, company="Beta", ats="lever")
        add(s, "c", score=90, company="Beta", title="Platform Engineer")
        assert ids(jobs_page(s, JobsFilter(text="100%"))) == ["a"]
        assert ids(jobs_page(s, JobsFilter(text="_"))) == []  # "_" is not "any character"
        assert ids(jobs_page(s, JobsFilter(company="Beta"))) == ["c", "b"]
        assert ids(jobs_page(s, JobsFilter(source="lever"))) == ["b"]
        assert ids(jobs_page(s, JobsFilter(min_score=75))) == ["c", "a"]
        assert ids(jobs_page(s, JobsFilter(company="Beta", min_score=75, text="platform"))) == ["c"]
        page = jobs_page(s, JobsFilter())
        assert page.companies == ["Acme", "Beta"] and page.sources == ["greenhouse", "lever"]


def test_sorting_by_newest_and_company(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        add(s, "old", score=95, company="Zed", fetched_at="2026-10-01T00:00:00+00:00")
        add(s, "new", score=50, company="Amy", fetched_at="2026-10-28T00:00:00+00:00")
        assert ids(jobs_page(s, JobsFilter(sort="newest"))) == ["new", "old"]
        assert ids(jobs_page(s, JobsFilter(sort="company"))) == ["new", "old"]
        assert ids(jobs_page(s, JobsFilter(sort="score"))) == ["old", "new"]
        assert ids(jobs_page(s, JobsFilter(sort="nonsense"))) == ["old", "new"]  # falls back


def test_pagination_has_no_hidden_cap_and_clamps_the_page(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        for i in range(PAGE + 7):
            add(s, f"j{i:03}", score=i, company=f"Co{i:03}")
        p1 = jobs_page(s, JobsFilter())
        assert p1.total == PAGE + 7 and p1.pages == 2 and len(p1.rows) == PAGE and p1.page == 1
        p2 = jobs_page(s, JobsFilter(page=2))
        assert len(p2.rows) == 7 and not set(ids(p1)) & set(ids(p2))
        assert (
            jobs_page(s, JobsFilter(page=99)).page == 2
            and jobs_page(s, JobsFilter(page=-3)).page == 1
        )
        assert (
            jobs_page(s, JobsFilter(text="no such")).pages == 1
        )  # an empty list is one empty page


def test_the_same_role_in_several_cities_is_one_row_that_says_where_else(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        for jid, city, score in (
            ("p", "Pune", 70),
            ("g", "Gurugram", 85),
            ("b", "Bengaluru", None),
        ):
            add(s, jid, score=score, location=city, content_hash="same")
        add(s, "x", score=60, title="Platform Engineer", content_hash="other")
        page = jobs_page(s, JobsFilter())
        assert (
            ids(page) == ["g", "p"][:0] + ["g", "x"] and page.total == 2
        )  # the best-scored copy leads
        top = page.rows[0]
        assert top.group_size == 3 and sorted(top.other_locations) == ["Bengaluru", "Pune"]
        assert page.rows[1].group_size == 1 and page.rows[1].other_locations == []
        assert page.counts["matches"] == 4  # the counts are of jobs, not of rows


def test_unhashed_jobs_never_collapse_and_twins_in_other_states_do_not_leak_in(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        add(s, "a", score=70, content_hash="", location="Pune")
        add(s, "b", score=70, content_hash="", location="Pune")
        add(s, "t1", score=80, content_hash="h", location="Pune")
        add(s, "t2", "skipped", None, content_hash="h", location="Delhi")
        page = jobs_page(s, JobsFilter())
        assert sorted(ids(page)) == ["a", "b", "t1"]
        t1 = next(r for r in page.rows if r.job.id == "t1")
        assert (
            t1.group_size == 1 and t1.other_locations == []
        )  # the skipped twin is not in this view


def test_skipped_jobs_carry_the_reason_they_were_skipped(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        add(s, "s1", "skipped")
        s.add(
            Event(
                job_id="s1",
                from_state="new",
                to_state="skipped",
                note="seniority staff not in ['senior']",
            )
        )
        s.add(Event(job_id="s1", from_state="skipped", to_state="scored", note="unskipped"))
        s.add(Event(job_id="s1", from_state="scored", to_state="skipped", note="duplicate of x"))
        page = jobs_page(s, JobsFilter(view="skipped"))
        assert page.rows[0].skip_reason == "duplicate of x"  # the latest reason


def test_the_latest_score_is_the_one_shown(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        add(s, "a", score=40)
        s.add(
            Score(
                job_id="a",
                score=88,
                reasons="[]",
                dealbreakers="[]",
                model="m",
                cost_usd=0.0,
                bucket="shortlist",
                detail_json='{"x": 1}',
            )
        )
        s.flush()
        row = jobs_page(s, JobsFilter()).rows[0]
        assert row.score == 88 and row.detail_json == '{"x": 1}'
        assert view_counts(s)["matches"] == 1

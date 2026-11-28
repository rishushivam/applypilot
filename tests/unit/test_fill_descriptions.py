"""Boards that list jobs without their text: fetch it only where it is cheap and worth it."""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from applypilot.core.db import make_engine, make_session_factory, sqlite_url, upgrade
from applypilot.core.models import Job
from applypilot.discovery.base import AdapterError, Http, JobPosting
from applypilot.discovery.common import ListAdapter
from applypilot.discovery.pipeline import fill_descriptions
from applypilot.discovery.targets import SearchCriteria


@pytest.fixture
def db_session(tmp_path: Path) -> Iterator[Session]:
    url = sqlite_url(tmp_path / "d.sqlite")
    upgrade(url)
    with make_session_factory(make_engine(url))() as s:
        yield s


NOW = datetime(2026, 10, 29, tzinfo=UTC)
SEARCH = SearchCriteria(roles=["backend engineer"])


def posting(n: int, title: str = "Backend Engineer", desc: str = "") -> JobPosting:
    return JobPosting(
        id=f"fake:acme:{n}", ats="fake", board="acme", job_id=str(n), company="Acme",
        title=title, location="Pune", description=desc,
    )  # fmt: skip


class WithDetail(ListAdapter):
    ats = "fake"

    def __init__(self, fail: set[str] | None = None) -> None:
        super().__init__(Http())
        self.asked: list[str] = []
        self.fail = fail or set()

    def get_job(self, ref):  # type: ignore[no-untyped-def]
        self.asked.append(ref.job_id)
        if ref.job_id in self.fail:
            raise AdapterError("boom")
        return posting(int(ref.job_id), desc=f"full text {ref.job_id}")


class NoDetail(ListAdapter):  # the default get_job re-lists the whole board: never used here
    ats = "fake"


def test_only_new_postings_that_pass_the_filter_are_fetched(db_session: Session) -> None:
    ad = WithDetail()
    posts = [posting(1), posting(2, "Account Executive"), posting(3, desc="has text")]
    out = fill_descriptions(db_session, ad, posts, SEARCH, NOW)
    assert ad.asked == ["1"]  # 2 fails the title filter, 3 already has text
    assert [p.description for p in out] == ["full text 1", "", "has text"]


def test_text_already_stored_is_reused_not_fetched_again(db_session: Session) -> None:
    db_session.add(
        Job(id="fake:acme:1", source="discovery", company="Acme", title="Backend Engineer",
            url="", apply_url="", ats="fake", state="new", content_hash="x",
            description="stored text", meta_json="{}")
    )  # fmt: skip
    db_session.flush()
    ad = WithDetail()
    out = fill_descriptions(db_session, ad, [posting(1)], SEARCH, NOW)
    assert ad.asked == [] and out[0].description == "stored text"


def test_a_failed_fetch_leaves_that_posting_and_carries_on(db_session: Session) -> None:
    ad = WithDetail(fail={"1"})
    out = fill_descriptions(db_session, ad, [posting(1), posting(2)], SEARCH, NOW)
    assert [p.description for p in out] == ["", "full text 2"]


def test_the_cap_bounds_the_requests_per_board(db_session: Session) -> None:
    ad = WithDetail()
    fill_descriptions(db_session, ad, [posting(i) for i in range(1, 8)], SEARCH, NOW, cap=3)
    assert ad.asked == ["1", "2", "3"]


def test_an_adapter_without_its_own_detail_call_is_left_alone(db_session: Session) -> None:
    posts = [posting(1)]
    assert fill_descriptions(db_session, NoDetail(Http()), posts, SEARCH, NOW) == posts


class DifferentDetail(WithDetail):
    """The detail page words the location differently from the list (as real boards do)."""

    def get_job(self, ref):  # type: ignore[no-untyped-def]
        got = super().get_job(ref)  # type: ignore[no-untyped-call]
        return got.model_copy(
            update={
                "location": "Pune, Maharashtra, India",
                "posted_at": "2026-10-01T00:00:00+00:00",
            }
        )


def test_only_the_text_and_date_come_from_the_detail_never_the_hashed_fields(
    db_session: Session,
) -> None:
    out = fill_descriptions(db_session, DifferentDetail(), [posting(1)], SEARCH, NOW)
    assert out[0].location == "Pune"  # the list's wording stays, so the content hash is stable
    assert out[0].description == "full text 1" and out[0].posted_at == "2026-10-01T00:00:00+00:00"


def test_a_second_run_over_the_same_board_changes_nothing(tmp_path: Path) -> None:
    from applypilot.core.db import session_scope
    from applypilot.discovery.pipeline import run_discovery
    from applypilot.discovery.targets import Company, Targets

    url = sqlite_url(tmp_path / "d.sqlite")
    upgrade(url)
    factory = make_session_factory(make_engine(url))
    ad = DifferentDetail()
    ad.list_jobs = lambda board, company=None: [posting(1), posting(2)]  # type: ignore[method-assign]
    targets = Targets(companies=[Company(name="Acme", ats="workable", board="acme")], search=SEARCH)
    with session_scope(factory) as s:
        first = run_discovery(s, targets, lambda _c: ad, NOW)
    with session_scope(factory) as s:
        second = run_discovery(s, targets, lambda _c: ad, NOW)
    assert (first.boards[0].new, second.boards[0].new, second.boards[0].changed) == (2, 0, 0)
    assert ad.asked == ["1", "2"]  # the text was fetched once, not again on the second run

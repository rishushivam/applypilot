"""Adding a company by name or link, and suggestions from the shipped catalog."""

from pathlib import Path
from typing import Any

from applypilot.discovery.base import AdapterError, JobPosting
from applypilot.discovery.catalog import (
    CATALOG_PATH,
    CatalogEntry,
    load_catalog,
    suggest,
)
from applypilot.discovery.probe import BOARDS, probe_board, probe_company, slug_candidates
from applypilot.discovery.targets import Company, SearchCriteria, Targets


def post(
    board: str, i: int, title: str = "Backend Engineer", loc: str = "Bengaluru, India"
) -> JobPosting:
    return JobPosting(
        id=f"greenhouse:{board}:{i}", ats="greenhouse", board=board, job_id=str(i),
        company=board.title(), title=title, location=loc, description="Python services.",
    )  # fmt: skip


class Boards:
    """Fake job boards: {(ats, board, region): postings}. Anything else is a 404."""

    def __init__(self, data: dict[tuple[str, str, str], list[JobPosting]]) -> None:
        self.data = data
        self.asked: list[tuple[str, str, str]] = []

    def __call__(self, ats: str, region: str) -> Any:
        outer = self

        class A:
            def list_jobs(self, board: str, name: str | None = None) -> list[JobPosting]:
                outer.asked.append((ats, board, region))
                if (ats, board, region) not in outer.data:
                    raise AdapterError("404")
                return outer.data[(ats, board, region)]

        return A()


def test_board_name_guesses_cover_the_usual_spellings_and_stay_safe() -> None:
    assert slug_candidates("Pine Labs") == ["pine"]  # "labs" counts as a company suffix
    got = slug_candidates("Urban Company, Inc.")
    assert got[:3] == ["urbancompany", "urban-company", "urban"] and len(got) <= 4
    assert slug_candidates("Stripe") == ["stripe"]
    assert slug_candidates("   ") == [] and slug_candidates("!!!") == []
    assert all("/" not in s and ".." not in s for s in slug_candidates("../etc/passwd"))


def test_a_name_finds_the_board_counts_matches_and_lists_titles() -> None:
    boards = Boards(
        {
            ("lever", "acme", "global"): [
                post("acme", 1),
                post("acme", 2, "Account Executive", "Austin, US"),
            ]
        }
    )
    found = probe_company("Acme", SearchCriteria(roles=["backend engineer"]), boards)
    assert len(found) == 1
    b = found[0]
    assert (b.ats, b.board, b.open_jobs, b.matching, b.titles) == (
        "lever",
        "acme",
        2,
        1,
        ["Backend Engineer"],
    )
    assert b.as_company() == Company(name="Acme", ats="lever", board="acme")
    from applypilot.discovery.registry import GUESSABLE

    assert {a[0] for a in boards.asked} == set(GUESSABLE)  # tried every ATS with a guessable board


def test_a_company_on_two_boards_lists_the_better_fit_first() -> None:
    boards = Boards(
        {
            ("greenhouse", "acme", "global"): [post("acme", 1, "Account Executive")],
            ("ashby", "acme", "global"): [post("acme", 2), post("acme", 3)],
        }
    )
    found = probe_company("acme", SearchCriteria(roles=["backend engineer"]), boards)
    assert [b.ats for b in found] == ["ashby", "greenhouse"]


def test_an_unknown_company_or_an_empty_board_finds_nothing() -> None:
    boards = Boards({("greenhouse", "ghost", "global"): []})
    assert probe_company("Nobody", SearchCriteria(), boards) == []
    assert probe_company("ghost", SearchCriteria(), boards) == []  # lists no jobs: not worth adding
    assert probe_company("   ", SearchCriteria(), boards) == []
    assert probe_board("x", "greenhouse", "../../etc", "global", SearchCriteria(), boards) is None


def test_a_pasted_job_link_checks_exactly_that_board() -> None:
    boards = Boards(
        {
            ("greenhouse", "stripe", "global"): [post("stripe", 1)],
            ("lever", "stripe", "global"): [post("stripe", 9)],
        }
    )
    found = probe_company("https://boards.greenhouse.io/stripe/jobs/123", SearchCriteria(), boards)
    assert [(b.ats, b.board) for b in found] == [("greenhouse", "stripe")]
    assert boards.asked == [("greenhouse", "stripe", "global")]  # no guessing when the link says it
    assert probe_company("https://example.com/careers/1", SearchCriteria(), boards) == []


def test_every_ats_we_try_is_one_the_app_can_read() -> None:
    from applypilot.discovery.registry import ADAPTERS, GUESSABLE

    tried = {a for a, _r in BOARDS}
    assert tried == set(GUESSABLE) and tried <= set(ADAPTERS)
    # Workday and Oracle need a tenant and site that no company name gives: link only
    assert "workday" not in tried and "oracle" not in tried


# ---- suggestions -------------------------------------------------------------------------------


def entry(name: str, industry: str, india: bool = False, hq: str = "Remote") -> CatalogEntry:
    return CatalogEntry(
        name=name,
        ats="greenhouse",
        board=name.lower(),
        industry=industry,
        hq=hq,
        india=india,
        verified="2026-10-29",
    )


CATALOG = [
    entry("Plain", "Productivity"),
    entry("PayCo", "Fintech", india=True, hq="Bengaluru"),
    entry("DataCo", "Data"),
    entry("RemoteDev", "Developer tools", hq="Remote"),
]


def test_suggestions_are_ranked_by_the_users_preferences_with_readable_reasons() -> None:
    t = Targets(search=SearchCriteria(roles=["payments engineer"], locations=["Gurugram"]))
    ranked = suggest(CATALOG, t)
    assert ranked[0].entry.name == "PayCo" and ranked[0].why == [
        "hires in India",
        "Fintech fits 'payments'",
    ]
    assert [s.entry.name for s in ranked[1:]] == [
        "Plain",
        "DataCo",
        "RemoteDev",
    ]  # unscored: catalog order


def test_remote_preference_and_industry_words_move_matches_up() -> None:
    t = Targets(search=SearchCriteria(roles=["platform engineer"], work_modes=["remote"]))
    ranked = suggest(CATALOG, t)
    assert ranked[0].entry.name == "RemoteDev" and set(ranked[0].why) == {
        "remote-first",
        "Developer tools fits 'platform'",
    }


def test_companies_already_added_or_excluded_are_never_suggested() -> None:
    t = Targets(
        companies=[
            Company(name="PayCo", ats="greenhouse", board="payco"),
            Company(name="Dataco", ats="lever", board="x"),
        ],
        search=SearchCriteria(excluded_companies=["plain"]),
    )
    assert [s.entry.name for s in suggest(CATALOG, t)] == ["RemoteDev"]
    assert len(suggest(CATALOG * 5, Targets(), limit=3)) == 3


def test_the_shipped_catalog_is_valid_unique_and_checked() -> None:
    entries = load_catalog(CATALOG_PATH)
    assert len(entries) >= 25
    assert len({e.key for e in entries}) == len(entries), "duplicate boards in the catalog"
    assert all(
        e.ats in {"greenhouse", "lever", "ashby"} and e.verified and e.industry for e in entries
    )
    assert Path(CATALOG_PATH).exists()


def test_a_huge_board_is_checked_on_a_first_sample_but_reports_its_real_size() -> None:
    from applypilot.discovery.common import ListAdapter
    from applypilot.discovery.probe import SAMPLE

    class Big(ListAdapter):
        ats = "workday"

        def list_jobs(self, board: str, company: str | None = None):  # type: ignore[no-untyped-def]
            self.seen_cap = self.max_jobs
            self.last_total = 1900
            return [post("big", i) for i in range(1, 4)]

    big = Big()
    found = probe_board(
        "Big", "workday", "big.wd1.Site", "global", SearchCriteria(), lambda a, r: big
    )
    assert found is not None and big.seen_cap == SAMPLE
    assert (found.open_jobs, found.checked) == (1900, 3)

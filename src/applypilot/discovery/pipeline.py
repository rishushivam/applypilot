"""Daily discovery: fetch each target board, dedupe, filter. One bad board never stops the rest."""

from __future__ import annotations

import time
from collections.abc import Callable, Collection
from datetime import UTC, datetime

import structlog
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from applypilot.core.models import BoardStatus, Job
from applypilot.discovery.base import AdapterError, AtsAdapter, JobPosting
from applypilot.discovery.common import ListAdapter
from applypilot.discovery.dedupe import IngestResult, close_missing, ingest
from applypilot.discovery.filters import filter_posting
from applypilot.discovery.registry import adapter_for
from applypilot.discovery.targets import Company, SearchCriteria, Targets

AdapterFactory = Callable[[Company], AtsAdapter]


def default_factory(company: Company) -> AtsAdapter:
    return adapter_for(company.ats, company.region)


class BoardResult(BaseModel):
    company: str
    ats: str
    board: str
    fetched: int = 0
    new: int = 0
    changed: int = 0
    filtered_out: int = 0
    duplicates: int = 0
    closed: int = 0
    duration_ms: int = 0
    error: str | None = None


class DiscoveryReport(BaseModel):
    boards: list[BoardResult]

    @property
    def new(self) -> int:
        return sum(b.new for b in self.boards)

    @property
    def filtered_out(self) -> int:
        return sum(b.filtered_out for b in self.boards)

    @property
    def duplicates(self) -> int:
        return sum(b.duplicates for b in self.boards)

    @property
    def closed(self) -> int:
        return sum(b.closed for b in self.boards)

    @property
    def errors(self) -> list[BoardResult]:
        return [b for b in self.boards if b.error]


MAX_DETAILS = 100  # descriptions fetched one by one per board per run


def fill_descriptions(
    session: Session,
    adapter: AtsAdapter,
    postings: list[JobPosting],
    search: SearchCriteria,
    now: datetime,
    cap: int = MAX_DETAILS,
) -> list[JobPosting]:
    """Some boards list jobs without the text (Workable, SmartRecruiters, BambooHR, Rippling...).
    Scoring needs it, so: keep the text already stored for a job we know, and fetch the rest one
    request each, but only for postings that pass the rule filter and only up to `cap` per board.
    A failed fetch leaves that posting without text (retried next run); it never fails the board."""
    if not isinstance(adapter, ListAdapter) or not adapter.has_detail_call:
        return postings
    empty = [p for p in postings if not p.description]
    if not empty:
        return postings
    known: dict[str, str] = {}
    ids = [p.id for p in empty]
    empty_ids = set(ids)
    for i in range(0, len(ids), 500):
        known.update(
            session.execute(
                select(Job.id, Job.description).where(
                    Job.id.in_(ids[i : i + 500]), Job.description != ""
                )
            ).all()
        )
    out: list[JobPosting] = []
    fetched = 0
    for p in postings:
        if p.id not in empty_ids:
            out.append(p)
        elif p.id in known:
            out.append(p.model_copy(update={"description": known[p.id]}))
        elif fetched < cap and filter_posting(p, search, now).keep:
            fetched += 1
            try:
                got = adapter.detail(p)
                # only the text and the date: the title, place and company stay as the list words
                # them, because they are part of the content hash and must not change between runs
                keep = {"description": got.description}
                if got.posted_at and not p.posted_at:
                    keep["posted_at"] = got.posted_at
                out.append(p.model_copy(update=keep))
            except AdapterError as exc:
                structlog.get_logger().warning(
                    "discovery.detail_failed", job=p.id, error=str(exc)[:120]
                )
                out.append(p)
        else:
            out.append(p)
    return out


def matches_only(company: Company, only: Collection[str]) -> bool:
    """A board is wanted when `only` names its key (ats:board:region) or its company name."""
    wanted = {o.lower() for o in only}
    return company.key in wanted or company.name.lower() in wanted


def record_board(session: Session, company: Company, res: BoardResult, now: str) -> None:
    """Remember what this run did with the board (a failed run keeps the last good numbers)."""
    row = session.get(BoardStatus, company.key)
    if row is None:
        row = BoardStatus(key=company.key, company=company.name, ats=company.ats)
        row.board, row.region = company.board, company.region
        session.add(row)
        row.fetched = row.new_jobs = row.filtered_out = row.duplicates = 0
        row.closed = row.failures = row.duration_ms = 0
    row.company, row.last_run_at, row.duration_ms = company.name, now, res.duration_ms
    if res.error:
        row.last_error, row.failures = res.error, (row.failures or 0) + 1
        return
    row.last_ok_at, row.last_error, row.failures = now, None, 0
    row.fetched, row.new_jobs, row.filtered_out = res.fetched, res.new, res.filtered_out
    row.duplicates, row.closed = res.duplicates, res.closed


def run_discovery(
    session: Session,
    targets: Targets,
    factory: AdapterFactory = default_factory,
    now: datetime | None = None,
    only: Collection[str] | None = None,
    on_board: Callable[[BoardResult], None] | None = None,
) -> DiscoveryReport:
    """Fetch the enabled boards (just `only` when given), store, dedupe, filter, and record each
    board's outcome. One bad board never stops the rest; `on_board` hears about each as it ends."""
    log = structlog.get_logger()
    now = now or datetime.now(UTC)
    stamp = now.isoformat(timespec="seconds")
    results: list[BoardResult] = []
    for company in targets.companies:
        if not company.enabled or (only and not matches_only(company, only)):
            continue
        res = BoardResult(company=company.name, ats=company.ats, board=company.board)
        started = time.monotonic()
        try:
            adapter = factory(company)
            postings: list[JobPosting] = adapter.list_jobs(company.board, company.name)
            postings = fill_descriptions(session, adapter, postings, targets.search, now)
        except AdapterError as exc:
            res.error = str(exc)[:200]
            res.duration_ms = int((time.monotonic() - started) * 1000)
            log.warning("discovery.board_failed", company=company.name, error=res.error)
            record_board(session, company, res, stamp)
            session.commit()
            results.append(res)
            if on_board:
                on_board(res)
            continue
        out: IngestResult = ingest(session, postings, targets.search, now)
        if postings:  # an empty answer is more likely a glitch than a board that closed everything
            res.closed = len(
                close_missing(session, company.ats, company.board, {p.id for p in postings})
            )
        else:
            log.warning("discovery.empty_board", company=company.name)
        res.fetched = len(postings)
        res.new = len(out.upsert.new)
        res.changed = len(out.upsert.changed)
        res.filtered_out = len(out.dropped)
        res.duplicates = len(out.duplicates)
        res.duration_ms = int((time.monotonic() - started) * 1000)
        record_board(session, company, res, stamp)
        session.commit()  # keep what we have even if a later board fails
        results.append(res)
        if on_board:
            on_board(res)
    return DiscoveryReport(boards=results)

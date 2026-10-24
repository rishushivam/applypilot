"""Daily discovery: fetch each target board, dedupe, filter. One bad board never stops the rest."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

import structlog
from pydantic import BaseModel
from sqlalchemy.orm import Session

from applypilot.discovery.base import AdapterError, AtsAdapter, JobPosting
from applypilot.discovery.dedupe import IngestResult, close_missing, ingest
from applypilot.discovery.registry import adapter_for
from applypilot.discovery.targets import Company, Targets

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
    closed: int = 0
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
    def closed(self) -> int:
        return sum(b.closed for b in self.boards)

    @property
    def errors(self) -> list[BoardResult]:
        return [b for b in self.boards if b.error]


def run_discovery(
    session: Session,
    targets: Targets,
    factory: AdapterFactory = default_factory,
    now: datetime | None = None,
) -> DiscoveryReport:
    log = structlog.get_logger()
    now = now or datetime.now(UTC)
    results: list[BoardResult] = []
    for company in targets.companies:
        res = BoardResult(company=company.name, ats=company.ats, board=company.board)
        try:
            postings: list[JobPosting] = factory(company).list_jobs(company.board, company.name)
        except AdapterError as exc:
            res.error = str(exc)[:200]
            log.warning("discovery.board_failed", company=company.name, error=res.error)
            results.append(res)
            continue
        out: IngestResult = ingest(session, postings, targets.search, now)
        if postings:  # an empty answer is more likely a glitch than a board that closed everything
            res.closed = len(
                close_missing(session, company.ats, company.board, {p.id for p in postings})
            )
        else:
            log.warning("discovery.empty_board", company=company.name)
        session.commit()  # keep what we have even if a later board fails
        res.fetched = len(postings)
        res.new = len(out.upsert.new)
        res.changed = len(out.upsert.changed)
        res.filtered_out = len(out.dropped)
        results.append(res)
    return DiscoveryReport(boards=results)

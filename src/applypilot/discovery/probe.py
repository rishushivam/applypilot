"""Find out whether a company hires through a board we can read, and how many of its jobs fit.

Given a name ("Stripe") or a link someone pasted (a job or board URL on Greenhouse, Lever or Ashby),
ask the public job-board APIs: does this board exist, how many postings are open, how many pass the
current search preferences. Read-only, no keys. This is what makes adding a company a one-step job
instead of a hunt for the right board name."""

from __future__ import annotations

import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from pydantic import BaseModel

from applypilot.discovery.base import AdapterError, AtsAdapter, UnsupportedUrl
from applypilot.discovery.common import ListAdapter
from applypilot.discovery.filters import filter_posting
from applypilot.discovery.registry import GUESSABLE, adapter_for, detect_adapter
from applypilot.discovery.targets import Company, SearchCriteria

BOARD_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
# every platform whose company board is a plain name you can guess, plus the EU Lever host; Workday
# and Oracle need a tenant and site, so they are added from a pasted job link only
BOARDS = tuple((ats, "global") for ats in GUESSABLE) + (("lever", "eu"),)
_LEGAL = re.compile(r"\b(inc|llc|ltd|limited|corp|corporation|gmbh|plc|co|technologies|labs)\b\.?")
MAX_SLUGS = 4
SAMPLE = 100  # a huge board (Workday, Oracle) is checked on its first 100 jobs, not all 2000
PARALLEL = 6
AdapterFor = Callable[[str, str], AtsAdapter]


class BoardProbe(BaseModel):
    name: str
    ats: str
    board: str
    region: str = "global"
    open_jobs: int
    matching: int  # postings that pass the current preferences
    titles: list[str] = []  # a few matching titles, so you can see what it would find
    checked: int = 0  # postings looked at; less than open_jobs on a huge board (a sample)

    def as_company(self) -> Company:
        return Company(
            name=self.name,
            ats=self.ats,
            board=self.board,
            region=self.region,
        )


def slug_candidates(query: str) -> list[str]:
    """Board names a company is likely to use: joined, hyphenated, first word."""
    words = re.findall(r"[a-z0-9]+", _LEGAL.sub(" ", query.lower()))
    if not words:
        return []
    out: list[str] = []
    for slug in ("".join(words), "-".join(words), words[0], "".join(words[:2])):
        if BOARD_OK.match(slug) and slug not in out:
            out.append(slug)
    return out[:MAX_SLUGS]


def probe_board(
    name: str,
    ats: str,
    board: str,
    region: str,
    criteria: SearchCriteria,
    factory: AdapterFor = adapter_for,
    now: datetime | None = None,
) -> BoardProbe | None:
    """The board's state, or None when it does not exist (or lists nothing)."""
    if not BOARD_OK.match(board):
        return None
    adapter = factory(ats, region)
    if isinstance(adapter, ListAdapter):
        adapter.max_jobs = SAMPLE
    try:
        postings = adapter.list_jobs(board, name)
    except AdapterError:
        return None
    if not postings:
        return None
    when = now or datetime.now(UTC)
    kept = [p for p in postings if filter_posting(p, criteria, when).keep]
    listed = getattr(adapter, "last_total", None)
    return BoardProbe(
        name=name, ats=ats, board=board, region=region,
        open_jobs=max(len(postings), listed or 0), checked=len(postings),
        matching=len(kept), titles=[p.title for p in kept[:5]],
    )  # fmt: skip


def probe_company(
    query: str,
    criteria: SearchCriteria,
    factory: AdapterFor = adapter_for,
    now: datetime | None = None,
) -> list[BoardProbe]:
    """Every readable board for a company name or a pasted link, best match first.

    A link names its board exactly, so only that one is checked. A name is tried as a few likely
    board names on each supported ATS."""
    query = query.strip()
    if not query:
        return []
    if query.lower().startswith(("http://", "https://")):
        try:
            _adapter, ref = detect_adapter(query)
        except (UnsupportedUrl, AdapterError):
            return []
        found = probe_board(ref.board, ref.ats, ref.board, ref.region, criteria, factory, now)
        return [found] if found else []
    tries: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for slug in slug_candidates(query):
        for ats, region in BOARDS:
            key = (ats, slug.lower(), region)
            if key not in seen:
                seen.add(key)
                tries.append((ats, slug, region))
    # a few requests at a time: ~70 guesses, each a small public read, would be slow one by one
    with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
        hits = pool.map(
            lambda t: probe_board(query, t[0], t[1], t[2], criteria, factory, now), tries
        )
        results = [h for h in hits if h]
    return sorted(results, key=lambda r: (-r.matching, -r.open_jobs))

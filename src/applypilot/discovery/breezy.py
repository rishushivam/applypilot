"""Breezy HR public job list: GET https://{slug}.breezy.hr/json (no key).

The list carries no description and Breezy has no per-job JSON endpoint, so `description` is left
empty (the text lives only on the job page; we do not scrape one page per job). Application forms
are not readable through an API, so jobs are applied to on the company page."""

from __future__ import annotations

import html
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from applypilot.discovery.base import (
    AdapterError,
    JobPosting,
    JobRef,
    UnsupportedUrl,
    make_job_id,
    parse_items,
    validate_board,
)
from applypilot.discovery.common import ListAdapter
from applypilot.discovery.htmltext import html_to_text
from applypilot.discovery.jsonld import job_posting_ld

_HOST = re.compile(r"^(?P<slug>[a-z0-9][a-z0-9-]*)\.breezy\.hr$")
_PATH = re.compile(r"^/p/(?P<id>[0-9a-fA-F]{6,})(?:[-/]|$)")


def iso_utc(value: Any) -> str | None:
    """ISO 8601 date/time string -> UTC with seconds, else None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return dt.isoformat(timespec="seconds")


def _text(raw: Any) -> str:
    """The page's description as plain text, whether its HTML is real or escaped inside the JSON."""
    s = str(raw)
    return html_to_text(s if "<" in s else html.unescape(s))


class BreezyAdapter(ListAdapter):
    ats = "breezy"

    def matches(self, url: str) -> bool:
        host = (urlparse(url).hostname or "").lower()
        return _HOST.match(host) is not None and host != "www.breezy.hr"

    def parse_url(self, url: str) -> JobRef:
        u = urlparse(url)
        host = _HOST.match((u.hostname or "").lower())
        m = _PATH.match(u.path)
        if host is None or m is None or host["slug"] == "www":
            raise UnsupportedUrl(f"not a Breezy job URL: {url}")
        return JobRef(ats=self.ats, board=host["slug"], job_id=m["id"].lower())

    @staticmethod
    def _remote(loc: dict[str, Any]) -> bool | None:
        detail = str((loc.get("remote_details") or {}).get("value") or "").lower()
        if detail in ("hybrid", "onsite", "on-site"):
            return False
        if detail == "remote" or loc.get("is_remote") is True:
            return True
        return None

    def _posting(self, board: str, j: dict[str, Any], company: str | None) -> JobPosting:
        job_id = str(j["id"])
        loc = j.get("location") or {}
        names = [x.get("name") for x in (j.get("locations") or [loc]) if isinstance(x, dict)]
        url = j.get("url") or f"https://{board}.breezy.hr/p/{job_id}"
        dept = j.get("department")
        return JobPosting(
            id=make_job_id(self.ats, board, job_id),
            ats=self.ats,
            board=board,
            job_id=job_id,
            company=company or (j.get("company") or {}).get("name") or board,
            title=(j["name"] or "").strip(),
            location="; ".join(dict.fromkeys(n for n in names if n)),
            remote=self._remote(loc),
            url=url,
            apply_url=url,
            description="",
            posted_at=iso_utc(j.get("published_date")),
            departments=[dept] if isinstance(dept, str) and dept else [],
        )

    def list_jobs(self, board: str, company: str | None = None) -> list[JobPosting]:
        validate_board(board)
        data = self._http.get_json(f"https://{board}.breezy.hr/json")
        if not isinstance(data, list):
            raise AdapterError(f"unexpected Breezy list shape for {board}")
        return parse_items(
            data, lambda j: self._posting(board, j, company) if j.get("id") else None, board
        )

    def get_job(self, ref: JobRef) -> JobPosting:
        """The list has no text; the job page carries it in a schema.org JobPosting. One request."""
        validate_board(ref.board)
        if not re.fullmatch(r"[0-9a-f]{6,32}", ref.job_id):
            raise AdapterError(f"invalid Breezy job id {ref.job_id!r}")
        page = self._http.get_text(
            f"https://{ref.board}.breezy.hr/p/{ref.job_id}", accept="text/html,*/*;q=0.5"
        )
        ld = job_posting_ld(page)
        if ld is None or not ld.get("description"):
            raise AdapterError(f"Breezy job {ref.job_id} not found on {ref.board} (closed?)")
        listed = next((j for j in self.list_jobs(ref.board) if j.job_id == ref.job_id), None)
        if listed is None:
            raise AdapterError(f"Breezy job {ref.job_id} not found on {ref.board} (closed?)")
        return listed.model_copy(update={"description": _text(ld["description"])})

    def detail(self, posting: JobPosting) -> JobPosting:
        """Same page, but built from the posting we already hold: no second list call."""
        validate_board(posting.board)
        if not re.fullmatch(r"[0-9a-f]{6,32}", posting.job_id):
            raise AdapterError(f"invalid Breezy job id {posting.job_id!r}")
        page = self._http.get_text(
            f"https://{posting.board}.breezy.hr/p/{posting.job_id}", accept="text/html,*/*;q=0.5"
        )
        ld = job_posting_ld(page)
        if ld is None or not ld.get("description"):
            raise AdapterError(f"Breezy job {posting.job_id} has no readable description")
        return posting.model_copy(update={"description": _text(ld["description"])})

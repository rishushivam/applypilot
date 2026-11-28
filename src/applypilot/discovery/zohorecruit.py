"""Zoho Recruit careers page: `https://{org}.zohorecruit.{com|in|eu}/jobs/Careers`.

Board encoding: `{org}` for the .com host, `{org}.in` / `{org}.eu` for the others (the region
suffix after the org). The page carries every open job (with full description) as an HTML-escaped
JSON array in `<input type="hidden" id="jobs" value="...">`; it is read as data, no script runs.
The page does not paginate (a 266-job org arrived in one response), so there is no paging to cap.
`get_job` finds the job in the list."""

from __future__ import annotations

import html
import json
import re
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
from applypilot.discovery.htmltext import clean_text, html_to_text
from applypilot.discovery.jsonld import iso_date

_HOST = re.compile(r"^(?P<org>[a-z0-9][a-z0-9-]*)\.zohorecruit\.(?P<tld>com|in|eu)$")
_PATH = re.compile(r"^/jobs/Careers/(?P<id>\d+)")
_BOARD = re.compile(r"^(?P<org>[A-Za-z0-9][A-Za-z0-9-]*?)(?:\.(?P<tld>in|eu))?$")
_INPUT = re.compile(r"<input\b[^>]*>", re.I)


def split_board(board: str) -> tuple[str, str]:
    """'thanal.in' -> ('thanal', 'in'); 'acme' -> ('acme', 'com')."""
    m = _BOARD.match(validate_board(board))
    if m is None:
        raise AdapterError(f"invalid Zoho Recruit board {board!r} (use org, org.in or org.eu)")
    return m["org"], m["tld"] or "com"


def _jobs_json(page: str) -> list[Any]:
    for m in _INPUT.finditer(page):
        tag = m[0]
        if not re.search(r"""\bid=["']jobs["']""", tag):
            continue
        v = re.search(r'\bvalue="([^"]*)"', tag)
        if v is None:
            continue
        try:
            data = json.loads(html.unescape(v[1]))
        except ValueError as e:
            raise AdapterError("Zoho Recruit jobs list is not valid JSON") from e
        if isinstance(data, list):
            return data
    raise AdapterError("no jobs list found on the Zoho Recruit page")


def _s(v: Any) -> str:
    return v.strip() if isinstance(v, str) else ""


class ZohoRecruitAdapter(ListAdapter):
    ats = "zohorecruit"

    def matches(self, url: str) -> bool:
        return _HOST.match((urlparse(url).hostname or "").lower()) is not None

    def parse_url(self, url: str) -> JobRef:
        u = urlparse(url)
        h, m = _HOST.match((u.hostname or "").lower()), _PATH.match(u.path)
        if h is None or m is None:
            raise UnsupportedUrl(f"not a Zoho Recruit job URL: {url}")
        board = h["org"] if h["tld"] == "com" else f"{h['org']}.{h['tld']}"
        return JobRef(ats=self.ats, board=board, job_id=m["id"])

    def _posting(self, board: str, j: dict[str, Any], company: str | None) -> JobPosting | None:
        org, tld = split_board(board)
        jid = str(j.get("id") or j.get("Id") or j.get("ID") or "").strip()
        title = _s(j.get("Posting_Title")) or _s(j.get("Job_Opening_Name"))
        if not jid or not title:
            return None
        if j.get("Publish") is False or str(j.get("Publish")).lower() == "false":
            return None
        loc = ", ".join(_s(j.get(k)) for k in ("City", "State", "Country") if _s(j.get(k)))
        url = f"https://{org}.zohorecruit.{tld}/jobs/Careers/{jid}"
        remote = j.get("Remote_Job")
        return JobPosting(
            id=make_job_id(self.ats, board, jid),
            ats=self.ats,
            board=board,
            job_id=jid,
            company=company or _s(j.get("Company_Name")) or board,
            title=clean_text(title),
            location=loc,
            remote=True if remote is True or str(remote).lower() == "true" else None,
            url=url,
            apply_url=url,
            description=html_to_text(_s(j.get("Job_Description"))),
            posted_at=iso_date(j.get("Date_Opened")),
            departments=[_s(j["Industry"])] if _s(j.get("Industry")) else [],
        )

    def list_jobs(self, board: str, company: str | None = None) -> list[JobPosting]:
        org, tld = split_board(board)
        page = self._http.get_text(
            f"https://{org}.zohorecruit.{tld}/jobs/Careers", accept="text/html,*/*;q=0.5"
        )
        data = _jobs_json(page)
        return parse_items(
            data, lambda j: self._posting(board, j, company) if isinstance(j, dict) else None, board
        )

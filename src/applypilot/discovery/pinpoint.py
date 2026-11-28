"""Pinpoint public job list: GET https://{slug}.pinpointhq.com/postings.json (no key).

Only companies on a `*.pinpointhq.com` host are supported. Some companies use a custom careers
domain (for example careers.parentpaygroup.com); those cannot be recognised by host. The list has
no posting date, so `posted_at` is None. Application forms are applied to on the company page."""

from __future__ import annotations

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

_HOST = re.compile(r"^(?P<slug>[a-z0-9][a-z0-9-]*)\.pinpointhq\.com$")
_PATH = re.compile(
    r"^/(?:[a-z]{2}(?:-[A-Za-z]{2,4})?/)?postings/"
    r"(?P<id>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)
_PIECES = (
    ("", "description"),
    ("key_responsibilities_header", "key_responsibilities"),
    ("skills_knowledge_expertise_header", "skills_knowledge_expertise"),
    ("benefits_header", "benefits"),
)


class PinpointAdapter(ListAdapter):
    ats = "pinpoint"

    def matches(self, url: str) -> bool:
        host = (urlparse(url).hostname or "").lower()
        m = _HOST.match(host)
        return m is not None and m["slug"] != "www"

    def parse_url(self, url: str) -> JobRef:
        u = urlparse(url)
        host = _HOST.match((u.hostname or "").lower())
        m = _PATH.match(u.path)
        if host is None or m is None or host["slug"] == "www":
            raise UnsupportedUrl(f"not a Pinpoint posting URL: {url}")
        return JobRef(ats=self.ats, board=host["slug"], job_id=m["id"].lower())

    @staticmethod
    def _text(j: dict[str, Any]) -> str:
        parts: list[str] = []
        for header_key, key in _PIECES:
            body = html_to_text(j.get(key) or "")
            if not body:
                continue
            header = clean_text(str(j.get(header_key) or "")) if header_key else ""
            parts.append(f"{header}\n{body}".strip())
        return "\n\n".join(parts)

    def _posting(self, board: str, j: dict[str, Any], company: str | None) -> JobPosting:
        url = j.get("url") or ""
        m = _PATH.match(urlparse(url).path)
        job_id = m["id"].lower() if m else str(j["id"])
        loc = j.get("location") or {}
        wp = str(j.get("workplace_type") or "").lower()
        yearly = j.get("compensation_frequency") == "year"
        lo, hi = j.get("compensation_minimum"), j.get("compensation_maximum")
        dept = ((j.get("job") or {}).get("department") or {}).get("name")
        return JobPosting(
            id=make_job_id(self.ats, board, job_id),
            ats=self.ats,
            board=board,
            job_id=job_id,
            company=company or board,
            title=(j["title"] or "").strip(),
            location=str(loc.get("name") or loc.get("city") or ""),
            remote=True if wp == "remote" else (False if wp in ("onsite", "hybrid") else None),
            url=url,
            apply_url=url,
            description=self._text(j),
            posted_at=None,
            departments=[dept] if dept else [],
            salary_min=int(lo) if yearly and lo else None,
            salary_max=int(hi) if yearly and hi else None,
            salary_currency=j.get("compensation_currency") if yearly and (lo or hi) else None,
        )

    def list_jobs(self, board: str, company: str | None = None) -> list[JobPosting]:
        validate_board(board)
        data = self._http.get_json(f"https://{board}.pinpointhq.com/postings.json")
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise AdapterError(f"unexpected Pinpoint list shape for {board}")
        return parse_items(
            items, lambda j: self._posting(board, j, company) if j.get("id") else None, board
        )

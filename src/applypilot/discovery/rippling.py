"""Rippling ATS public board API: `GET https://api.rippling.com/platform/api/ats/v1/board/{slug}/jobs`.

The list has no description (one request per job would be needed), so `list_jobs` leaves it empty
and keeps the department and work location. `get_job` reads the per-job endpoint, which has the
description (`company` + `role` HTML), the posting date and the work locations."""

from __future__ import annotations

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

API = "https://api.rippling.com/platform/api/ats/v1/board"
_PATH = re.compile(r"^/(?P<slug>[^/]+)/jobs/(?P<id>[0-9a-fA-F-]{36})/?")


def _iso(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def _remote(locations: list[str]) -> bool | None:
    return True if any(re.search(r"\bremote\b", x, re.I) for x in locations) else None


class RipplingAdapter(ListAdapter):
    ats = "rippling"

    def matches(self, url: str) -> bool:
        u = urlparse(url)
        return (u.hostname or "").lower() == "ats.rippling.com" and _PATH.match(u.path) is not None

    def parse_url(self, url: str) -> JobRef:
        u = urlparse(url)
        m = _PATH.match(u.path)
        if (u.hostname or "").lower() != "ats.rippling.com" or m is None:
            raise UnsupportedUrl(f"not a Rippling job URL: {url}")
        return JobRef(ats=self.ats, board=m["slug"], job_id=m["id"].lower())

    def _posting(
        self,
        board: str,
        j: dict[str, Any],
        company: str | None,
        locations: list[str],
        dept: str | None,
        description: str = "",
        posted_at: str | None = None,
    ) -> JobPosting | None:
        uuid = j.get("uuid")
        if not uuid:
            return None
        url = j.get("url") or f"https://ats.rippling.com/{board}/jobs/{uuid}"
        return JobPosting(
            id=make_job_id(self.ats, board, str(uuid)),
            ats=self.ats,
            board=board,
            job_id=str(uuid),
            company=company or j.get("companyName") or board,
            title=(j.get("name") or "").strip(),
            location="; ".join(locations),
            remote=_remote(locations),
            url=url,
            apply_url=url,
            description=description,
            posted_at=posted_at,
            departments=[dept] if dept else [],
        )

    def list_jobs(self, board: str, company: str | None = None) -> list[JobPosting]:
        validate_board(board)
        data = self._http.get_json(f"{API}/{board}/jobs")
        if not isinstance(data, list):
            raise AdapterError(f"unexpected Rippling list shape for {board}")

        def build(j: dict[str, Any]) -> JobPosting | None:
            wl = (j.get("workLocation") or {}).get("label")
            dept = (j.get("department") or {}).get("label")
            return self._posting(board, j, company, [wl] if wl else [], dept)

        return parse_items(data, build, board)

    def get_job(self, ref: JobRef) -> JobPosting:
        validate_board(ref.board)
        d = self._http.get_json(f"{API}/{ref.board}/jobs/{ref.job_id}")
        if not isinstance(d, dict) or not d.get("uuid"):
            raise AdapterError(f"unexpected Rippling job shape for {ref.job_id}")
        desc = d.get("description")
        parts = (
            [html_to_text(desc.get(k) or "") for k in ("company", "role")]
            if isinstance(desc, dict)
            else [html_to_text(desc or "")]
            if isinstance(desc, str)
            else []
        )
        locs = [x for x in d.get("workLocations") or [] if isinstance(x, str)]
        dept = (d.get("department") or {}).get("base_department") or (
            d.get("department") or {}
        ).get("name")
        job = self._posting(
            ref.board,
            d,
            None,
            locs,
            dept,
            "\n\n".join(p for p in parts if p),
            _iso(d.get("createdOn")),
        )
        if job is None:  # pragma: no cover - uuid checked above
            raise AdapterError(f"unexpected Rippling job shape for {ref.job_id}")
        return job

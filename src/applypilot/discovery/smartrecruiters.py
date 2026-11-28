"""SmartRecruiters public Posting API (no key).

The list has no descriptions and one detail call per posting is too many, so `list_jobs` leaves the
description empty and `get_job` fetches the detail (`jobAd.sections`). Job URLs:
`https://jobs.smartrecruiters.com/{companyId}/{postingId}-{slug}`."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from applypilot.discovery.base import (
    AdapterError,
    Http,
    JobPosting,
    JobRef,
    UnsupportedUrl,
    make_job_id,
    parse_items,
    validate_board,
)
from applypilot.discovery.common import ListAdapter
from applypilot.discovery.htmltext import html_to_text

API = "https://api.smartrecruiters.com/v1/companies"
HOST = "jobs.smartrecruiters.com"
_PATH = re.compile(r"^/(?P<board>[A-Za-z0-9][A-Za-z0-9._-]*)/(?P<id>\d+)(?:-[^/]*)?/?$")
PAGE = 100
MAX_PAGES = 50
_SECTIONS = ("companyDescription", "jobDescription", "qualifications", "additionalInformation")


def _iso(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="seconds")


class SmartRecruitersAdapter(ListAdapter):
    ats = "smartrecruiters"

    def __init__(self, http: Http | None = None) -> None:
        super().__init__(http)

    def matches(self, url: str) -> bool:
        return (urlparse(url).hostname or "").lower() == HOST

    def parse_url(self, url: str) -> JobRef:
        u = urlparse(url)
        m = _PATH.match(u.path)
        if (u.hostname or "").lower() != HOST or m is None:
            raise UnsupportedUrl(f"not a SmartRecruiters posting URL: {url}")
        return JobRef(ats=self.ats, board=m["board"], job_id=m["id"])

    def _posting(self, board: str, j: dict[str, Any], company: str | None) -> JobPosting | None:
        pid = j.get("id")
        if not pid or not isinstance(pid, str):
            return None
        loc = j.get("location") or {}
        place = loc.get("fullLocation") or ", ".join(
            str(p) for p in (loc.get("city"), loc.get("region"), loc.get("country")) if p
        )
        if loc.get("remote") is True:
            remote: bool | None = True
        elif loc.get("hybrid") is True:
            remote = False
        else:
            remote = None
        name = (j.get("company") or {}).get("name")
        page = j.get("postingUrl") or f"https://{HOST}/{board}/{pid}"
        dept = (j.get("department") or {}).get("label")
        sections = ((j.get("jobAd") or {}).get("sections")) or {}
        desc = "\n\n".join(
            html_to_text(str(s["text"]))
            for k in _SECTIONS
            if isinstance(s := sections.get(k), dict) and s.get("text")
        )
        return JobPosting(
            id=make_job_id(self.ats, board, pid),
            ats=self.ats,
            board=board,
            job_id=pid,
            company=company or name or board,
            title=(j.get("name") or "").strip(),
            location=place,
            remote=remote,
            url=page,
            apply_url=j.get("applyUrl") or page,
            description=desc,
            posted_at=_iso(j.get("releasedDate")),
            departments=[dept] if dept else [],
        )

    def list_jobs(self, board: str, company: str | None = None) -> list[JobPosting]:
        validate_board(board)
        out: list[JobPosting] = []
        for page in range(MAX_PAGES):
            data = self._http.get_json(
                f"{API}/{board}/postings", {"limit": PAGE, "offset": page * PAGE}
            )
            if not isinstance(data, dict) or not isinstance(data.get("content"), list):
                raise AdapterError(f"unexpected SmartRecruiters list shape for {board}")
            items = data["content"]
            out += parse_items(items, lambda j: self._posting(board, j, company), board)
            total = data.get("totalFound")
            if not items or (isinstance(total, int) and (page + 1) * PAGE >= total):
                break
        return out

    def get_job(self, ref: JobRef) -> JobPosting:
        validate_board(ref.board)
        validate_board(ref.job_id)
        data = self._http.get_json(f"{API}/{ref.board}/postings/{ref.job_id}")
        job = self._posting(ref.board, data, None) if isinstance(data, dict) else None
        if job is None:
            raise AdapterError(f"unexpected SmartRecruiters posting shape for {ref.job_id}")
        return job

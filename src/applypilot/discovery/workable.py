"""Workable public job list (POST search endpoint, no key).

The list has no descriptions. The per-job detail (`/api/v2/accounts/{slug}/jobs/{shortcode}`) has
them, but fetching one per job is too many calls, so `list_jobs` leaves the description empty and
`get_job` fetches the detail. Job URLs: `https://apply.workable.com/{slug}/j/{SHORTCODE}/`. The
short form `https://apply.workable.com/j/{SHORTCODE}` carries no company slug, which the API
needs, so it raises UnsupportedUrl."""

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

HOST = "apply.workable.com"
API = f"https://{HOST}/api"
_PATH = re.compile(r"^/(?P<slug>[A-Za-z0-9][A-Za-z0-9._-]*)/j/(?P<code>[A-Za-z0-9]+)/?")
MAX_PAGES = 50
_EMPTY = {"query": "", "location": [], "department": [], "worktype": [], "remote": []}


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


class WorkableAdapter(ListAdapter):
    ats = "workable"

    def __init__(self, http: Http | None = None) -> None:
        super().__init__(http)

    def matches(self, url: str) -> bool:
        return (urlparse(url).hostname or "").lower() == HOST

    def parse_url(self, url: str) -> JobRef:
        u = urlparse(url)
        m = _PATH.match(u.path)
        if (u.hostname or "").lower() != HOST or m is None:
            raise UnsupportedUrl(f"not a Workable job URL with a company slug: {url}")
        return JobRef(ats=self.ats, board=m["slug"], job_id=m["code"].upper())

    def _posting(self, board: str, j: dict[str, Any], company: str | None) -> JobPosting | None:
        code = j.get("shortcode")
        if not code or not isinstance(code, str):
            return None
        loc = j.get("location") or {}
        place = ", ".join(
            str(p) for p in (loc.get("city"), loc.get("region"), loc.get("country")) if p
        )
        wp = str(j.get("workplace") or "").lower()
        if wp == "remote" or j.get("remote") is True:
            remote: bool | None = True
        elif wp in ("hybrid", "on_site", "onsite", "on-site"):
            remote = False
        else:
            remote = None
        page = f"https://{HOST}/{board}/j/{code}/"
        dept = j.get("department") or []
        desc = "\n\n".join(
            html_to_text(j[k]) for k in ("description", "requirements", "benefits") if j.get(k)
        )
        return JobPosting(
            id=make_job_id(self.ats, board, code),
            ats=self.ats,
            board=board,
            job_id=code,
            company=company or board,
            title=(j.get("title") or "").strip(),
            location=place,
            remote=remote,
            url=page,
            apply_url=f"{page}apply/",
            description=desc,
            posted_at=_iso(j.get("published")),
            departments=[str(d) for d in dept if d] if isinstance(dept, list) else [],
        )

    def list_jobs(self, board: str, company: str | None = None) -> list[JobPosting]:
        validate_board(board)
        out: list[JobPosting] = []
        body: dict[str, Any] = dict(_EMPTY)
        for _ in range(MAX_PAGES):
            data = self._http.post_json(f"{API}/v3/accounts/{board}/jobs", body)
            if not isinstance(data, dict) or not isinstance(data.get("results"), list):
                raise AdapterError(f"unexpected Workable list shape for {board}")
            out += parse_items(data["results"], lambda j: self._posting(board, j, company), board)
            token = data.get("nextPage")
            if not token:
                break
            body = {**_EMPTY, "token": token}
        return out

    def get_job(self, ref: JobRef) -> JobPosting:
        validate_board(ref.board)
        data = self._http.get_json(f"{API}/v2/accounts/{ref.board}/jobs/{ref.job_id}")
        if not isinstance(data, dict) or not data.get("shortcode"):
            raise AdapterError(f"unexpected Workable job shape for {ref.job_id}")
        job = self._posting(ref.board, data, None)
        if job is None:
            raise AdapterError(f"unexpected Workable job shape for {ref.job_id}")
        return job

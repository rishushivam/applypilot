"""Manatal career pages (`www.careers-page.com/{company}`): public paginated JSON, no key.

The list has the HTML description and the location but no posting date, remote flag or pay, so
`posted_at`/`salary_*` stay None and `remote` is only set when the title or location says remote."""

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
from applypilot.discovery.htmltext import html_to_text

HOSTS = frozenset({"www.careers-page.com", "careers-page.com"})
API_HOST = "www.careers-page.com"
_PATH = re.compile(r"^/(?P<slug>[^/]+)/job/(?P<hash>[A-Za-z0-9]+)/?$")
MAX_PAGES = 50


class ManatalAdapter(ListAdapter):
    ats = "manatal"

    def matches(self, url: str) -> bool:
        u = urlparse(url)
        return (u.hostname or "").lower() in HOSTS and _PATH.match(u.path) is not None

    def parse_url(self, url: str) -> JobRef:
        u = urlparse(url)
        m = _PATH.match(u.path)
        if (u.hostname or "").lower() not in HOSTS or m is None:
            raise UnsupportedUrl(f"not a Manatal job URL: {url}")
        return JobRef(ats=self.ats, board=m["slug"], job_id=m["hash"].upper())

    def _same_host(self, url: str) -> bool:
        u = urlparse(url)
        return u.scheme == "https" and (u.hostname or "").lower() == API_HOST

    def list_jobs(self, board: str, company: str | None = None) -> list[JobPosting]:
        validate_board(board)

        def build(j: dict[str, Any]) -> JobPosting | None:
            h = j.get("hash")
            if not h:
                return None
            loc = j.get("location_display") or ", ".join(
                x for x in (j.get("city"), j.get("state"), j.get("country")) if x
            )
            title = (j.get("position_name") or "").strip()
            remote = True if re.search(r"\bremote\b", f"{title} {loc}", re.I) else None
            url = f"https://{API_HOST}/{board}/job/{h}"
            return JobPosting(
                id=make_job_id(self.ats, board, str(h)),
                ats=self.ats,
                board=board,
                job_id=str(h),
                company=company or board,
                title=title,
                location=loc,
                remote=remote,
                url=url,
                apply_url=url,
                description=html_to_text(j.get("description") or ""),
                posted_at=None,
            )

        out: list[JobPosting] = []
        url: str = f"https://{API_HOST}/api/v1.0/c/{board}/jobs/"
        for _ in range(MAX_PAGES):
            data = self._http.get_json(url)
            if not isinstance(data, dict) or not isinstance(data.get("results"), list):
                raise AdapterError(f"unexpected Manatal list shape for {board}")
            out += parse_items(data["results"], build, board)
            nxt = data.get("next")
            if not isinstance(nxt, str) or not nxt or not self._same_host(nxt):
                break
            url = nxt
        return out

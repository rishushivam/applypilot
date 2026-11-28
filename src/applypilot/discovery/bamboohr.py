"""BambooHR public careers list: GET https://{slug}.bamboohr.com/careers/list (no key).

The list has no description. `list_jobs` leaves it empty (one extra call per job would be too
many); `get_job` fetches https://{slug}.bamboohr.com/careers/{id}/detail for the full text.
Application forms are applied to on the company page."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qs, urlparse

from applypilot.discovery.base import (
    AdapterError,
    JobPosting,
    JobRef,
    UnsupportedUrl,
    make_job_id,
    parse_items,
    validate_board,
)
from applypilot.discovery.breezy import iso_utc
from applypilot.discovery.common import ListAdapter
from applypilot.discovery.htmltext import html_to_text

_HOST = re.compile(r"^(?P<slug>[a-z0-9][a-z0-9-]*)\.bamboohr\.com$")
_PATH = re.compile(r"^/careers/(?P<id>\d+)(?:/detail)?/?$")


class BambooHrAdapter(ListAdapter):
    ats = "bamboohr"

    def matches(self, url: str) -> bool:
        host = (urlparse(url).hostname or "").lower()
        m = _HOST.match(host)
        return m is not None and m["slug"] != "www"

    def parse_url(self, url: str) -> JobRef:
        u = urlparse(url)
        host = _HOST.match((u.hostname or "").lower())
        if host is None or host["slug"] == "www":
            raise UnsupportedUrl(f"not a BambooHR job URL: {url}")
        m = _PATH.match(u.path)
        job_id = m["id"] if m else None
        if job_id is None and u.path.rstrip("/") == "/jobs/view.php":
            ids = parse_qs(u.query).get("id") or []
            job_id = ids[0] if ids and ids[0].isdigit() else None
        if job_id is None:
            raise UnsupportedUrl(f"not a BambooHR job URL: {url}")
        return JobRef(ats=self.ats, board=host["slug"], job_id=job_id)

    @staticmethod
    def _location(loc: dict[str, Any], country: Any = None) -> str:
        parts = [loc.get("city"), loc.get("state"), country]
        return ", ".join(str(p) for p in parts if p)

    @staticmethod
    def _remote(j: dict[str, Any]) -> bool | None:
        lt = str(j.get("locationType") or "")
        if j.get("isRemote") is True or lt == "1":
            return True
        return False if lt == "2" else None

    def _posting(
        self, board: str, j: dict[str, Any], company: str | None, description: str = ""
    ) -> JobPosting:
        job_id = str(j["id"])
        url = f"https://{board}.bamboohr.com/careers/{job_id}"
        dept = j.get("departmentLabel")
        return JobPosting(
            id=make_job_id(self.ats, board, job_id),
            ats=self.ats,
            board=board,
            job_id=job_id,
            company=company or board,
            title=(j["jobOpeningName"] or "").strip(),
            location=self._location(j.get("location") or {}, j.get("addressCountry")),
            remote=self._remote(j),
            url=url,
            apply_url=url,
            description=description,
            posted_at=iso_utc(j.get("datePosted")),
            departments=[dept] if dept else [],
        )

    def list_jobs(self, board: str, company: str | None = None) -> list[JobPosting]:
        validate_board(board)
        data = self._http.get_json(f"https://{board}.bamboohr.com/careers/list")
        items = data.get("result") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise AdapterError(f"unexpected BambooHR list shape for {board}")
        return parse_items(
            items,
            lambda j: self._posting(board, j, company) if j.get("id") is not None else None,
            board,
        )

    def get_job(self, ref: JobRef) -> JobPosting:
        validate_board(ref.board)
        if not ref.job_id.isdigit():
            raise AdapterError(f"invalid BambooHR job id {ref.job_id!r}")
        data = self._http.get_json(f"https://{ref.board}.bamboohr.com/careers/{ref.job_id}/detail")
        job = (
            ((data or {}).get("result") or {}).get("jobOpening") if isinstance(data, dict) else None
        )
        if not isinstance(job, dict) or not job.get("jobOpeningName"):
            raise AdapterError(f"unexpected BambooHR detail shape for {ref.job_id}")
        loc = job.get("location") or {}
        posting = self._posting(
            ref.board,
            {**job, "id": ref.job_id, "addressCountry": loc.get("addressCountry")},
            None,
            html_to_text(job.get("description") or ""),
        )
        return posting

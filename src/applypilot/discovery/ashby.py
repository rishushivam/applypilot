"""Ashby public job-posting API (GET). It lists postings only: no public question schema and no
public apply endpoint for third parties, so forms are read in the browser (Phase 5)."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

from applypilot.discovery.base import (
    AdapterError,
    FormSchema,
    Http,
    JobPosting,
    JobRef,
    UnsupportedUrl,
    make_job_id,
    parse_items,
    validate_board,
)
from applypilot.discovery.htmltext import clean_text, html_to_text

API = "https://api.ashbyhq.com/posting-api/job-board"
HOST = "jobs.ashbyhq.com"
_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_PATH = re.compile(rf"^/(?P<board>[^/]+)/(?P<id>{_UUID})")


def _uuid_from_url(url: str) -> str | None:
    m = re.search(_UUID, url or "")
    return m.group(0).lower() if m else None


def _salary(comp: Any) -> tuple[int | None, int | None, str | None]:
    """Yearly base-salary range, only when the posting lists one as an annual amount."""
    for tier in (comp or {}).get("compensationTiers") or []:
        for c in tier.get("components") or []:
            if (
                c.get("compensationType") == "Salary"
                and str(c.get("interval", "")).upper() == "1 YEAR"
                and (c.get("minValue") or c.get("maxValue"))
            ):
                lo, hi = c.get("minValue"), c.get("maxValue")
                return (
                    int(lo) if lo else None,
                    int(hi) if hi else None,
                    c.get("currencyCode"),
                )
    return None, None, None


class AshbyAdapter:
    ats = "ashby"

    def __init__(self, http: Http | None = None) -> None:
        self._http = http or Http()

    def matches(self, url: str) -> bool:
        return (urlparse(url).hostname or "").lower() == HOST

    def parse_url(self, url: str) -> JobRef:
        u = urlparse(url)
        m = _PATH.match(u.path)
        if not self.matches(url) or m is None:
            raise UnsupportedUrl(f"not an Ashby posting URL: {url}")
        return JobRef(ats=self.ats, board=m["board"], job_id=m["id"].lower())

    def _posting(self, board: str, j: dict[str, Any], company: str | None) -> JobPosting | None:
        job_id = str(j.get("id") or _uuid_from_url(j.get("jobUrl", "")) or "").lower()
        if not job_id:
            return None
        locs = [j.get("location") or ""]
        locs += [s.get("location", "") for s in j.get("secondaryLocations") or []]
        lo, hi, cur = _salary(j.get("compensation"))
        desc = j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml") or "")
        return JobPosting(
            id=make_job_id(self.ats, board, job_id),
            ats=self.ats,
            board=board,
            job_id=job_id,
            company=company or board,
            title=(j.get("title") or "").strip(),
            location="; ".join(x for x in locs if x),
            remote=j["isRemote"] if isinstance(j.get("isRemote"), bool) else None,
            url=j.get("jobUrl") or "",
            apply_url=j.get("applyUrl") or j.get("jobUrl") or "",
            description=clean_text(desc),
            posted_at=j.get("publishedAt"),
            departments=[x for x in (j.get("department"), j.get("team")) if x],
            salary_min=lo,
            salary_max=hi,
            salary_currency=cur,
        )

    def list_jobs(self, board: str, company: str | None = None) -> list[JobPosting]:
        validate_board(board)
        data = self._http.get_json(f"{API}/{board}", {"includeCompensation": "true"})
        if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
            raise AdapterError(f"unexpected Ashby list shape for board {board}")
        return parse_items(
            data["jobs"],
            lambda j: self._posting(board, j, company) if j.get("isListed", True) else None,
            board,
        )

    def get_job(self, ref: JobRef) -> JobPosting:
        for p in self.list_jobs(ref.board):  # no single-posting endpoint
            if p.job_id == ref.job_id:
                return p
        raise AdapterError(f"Ashby job {ref.job_id} not found on board {ref.board}")

    def get_form_schema(self, ref: JobRef) -> FormSchema:
        return FormSchema(
            ats=self.ats,
            board=ref.board,
            job_id=ref.job_id,
            readable=False,
            note="Ashby has no public question schema or apply endpoint; read form in browser",
        )

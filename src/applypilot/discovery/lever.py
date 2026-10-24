"""Lever Postings API (public GET). Application questions are not exposed publicly and the apply
POST needs the employer's API key, so forms are read in the browser (Phase 5)."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any, Literal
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

BASES = {"global": "https://api.lever.co/v0/postings", "eu": "https://api.eu.lever.co/v0/postings"}
HOSTS = {"jobs.lever.co": "global", "jobs.eu.lever.co": "eu"}
_PATH = re.compile(r"^/(?P<site>[^/]+)/(?P<id>[0-9a-fA-F-]{36})")
PAGE = 100
MAX_PAGES = 50


class LeverAdapter:
    ats = "lever"

    def __init__(
        self, http: Http | None = None, region: Literal["global", "eu"] = "global"
    ) -> None:
        self._http = http or Http()
        self._region = region

    def matches(self, url: str) -> bool:
        return (urlparse(url).hostname or "").lower() in HOSTS

    def parse_url(self, url: str) -> JobRef:
        u = urlparse(url)
        host = (u.hostname or "").lower()
        m = _PATH.match(u.path)
        if host not in HOSTS or m is None:
            raise UnsupportedUrl(f"not a Lever posting URL: {url}")
        return JobRef(
            ats=self.ats,
            board=m["site"],
            job_id=m["id"].lower(),
            region=HOSTS[host],
        )

    def _posting(self, board: str, j: dict[str, Any], company: str | None) -> JobPosting:
        cats = j.get("categories") or {}
        locs = cats.get("allLocations") or ([cats["location"]] if cats.get("location") else [])
        wp = (j.get("workplaceType") or "").lower()
        desc = j.get("descriptionPlain") or html_to_text(j.get("description") or "")
        parts = [clean_text(desc)]
        for lst in j.get("lists") or []:
            parts.append(f"{lst.get('text', '')}\n{html_to_text(lst.get('content') or '')}".strip())
        if j.get("additionalPlain"):
            parts.append(clean_text(j["additionalPlain"]))
        sal = j.get("salaryRange") or {}
        yearly = "year" in str(sal.get("interval", "")).lower()
        created = j.get("createdAt")
        return JobPosting(
            id=make_job_id(self.ats, board, j["id"]),
            ats=self.ats,
            board=board,
            job_id=j["id"],
            company=company or board,
            title=(j.get("text") or "").strip(),
            location="; ".join(locs),
            remote=True
            if wp == "remote"
            else (False if wp in ("on-site", "onsite", "hybrid") else None),
            url=j.get("hostedUrl") or "",
            apply_url=j.get("applyUrl") or j.get("hostedUrl") or "",
            description="\n\n".join(p for p in parts if p),
            posted_at=(
                datetime.fromtimestamp(created / 1000, UTC).isoformat(timespec="seconds")
                if isinstance(created, int | float)
                else None
            ),
            departments=[x for x in (cats.get("department"), cats.get("team")) if x],
            salary_min=int(sal["min"]) if yearly and sal.get("min") else None,
            salary_max=int(sal["max"]) if yearly and sal.get("max") else None,
            salary_currency=sal.get("currency") if yearly else None,
        )

    def list_jobs(self, board: str, company: str | None = None) -> list[JobPosting]:
        validate_board(board)
        out: list[JobPosting] = []
        for page in range(MAX_PAGES):
            data = self._http.get_json(
                f"{BASES[self._region]}/{board}",
                {"mode": "json", "skip": page * PAGE, "limit": PAGE},
            )
            if not isinstance(data, list):
                raise AdapterError(f"unexpected Lever list shape for site {board}")
            out += parse_items(
                data, lambda j: self._posting(board, j, company) if j.get("id") else None, board
            )
            if len(data) < PAGE:
                break
        return out

    def get_job(self, ref: JobRef) -> JobPosting:
        validate_board(ref.board)
        base = BASES[ref.region]
        data = self._http.get_json(f"{base}/{ref.board}/{ref.job_id}")
        if not isinstance(data, dict) or "id" not in data:
            raise AdapterError(f"unexpected Lever posting shape for {ref.job_id}")
        return self._posting(ref.board, data, None)

    def get_form_schema(self, ref: JobRef) -> FormSchema:
        return FormSchema(
            ats=self.ats,
            board=ref.board,
            job_id=ref.job_id,
            readable=False,
            note="Lever does not expose application questions publicly; read form in browser",
        )

"""Recruitee public offers API (`https://{slug}.recruitee.com/api/offers/`, no key).

Board = the subdomain slug. The job id is the offer slug (it is what the public URL
`https://{slug}.recruitee.com/o/{offer-slug}` carries)."""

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

SUFFIX = ".recruitee.com"
_NOT_BOARDS = {"www", "api", "app", "careers"}
_PATH = re.compile(r"^/o/(?P<slug>[^/]+)/?")


def _slug(host: str | None) -> str | None:
    h = (host or "").lower()
    if not h.endswith(SUFFIX):
        return None
    sub = h[: -len(SUFFIX)]
    return sub if sub and "." not in sub and sub not in _NOT_BOARDS else None


def _iso(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.removesuffix(" UTC").replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def _whole(v: Any) -> int | None:
    try:
        n = int(float(v))
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


class RecruiteeAdapter(ListAdapter):
    ats = "recruitee"

    def __init__(self, http: Http | None = None) -> None:
        super().__init__(http)

    def matches(self, url: str) -> bool:
        return _slug(urlparse(url).hostname) is not None

    def parse_url(self, url: str) -> JobRef:
        u = urlparse(url)
        board = _slug(u.hostname)
        m = _PATH.match(u.path)
        if board is None or m is None:
            raise UnsupportedUrl(f"not a Recruitee job URL: {url}")
        return JobRef(ats=self.ats, board=board, job_id=m["slug"])

    def _posting(self, board: str, j: dict[str, Any], company: str | None) -> JobPosting | None:
        slug = j.get("slug")
        if not slug or not isinstance(slug, str):
            return None
        place = j.get("location") or ", ".join(
            str(p) for p in (j.get("city"), j.get("country")) if p
        )
        if j.get("remote") is True:
            remote: bool | None = True
        elif j.get("hybrid") is True or j.get("on_site") is True:
            remote = False
        else:
            remote = None
        page = j.get("careers_url") or f"https://{board}{SUFFIX}/o/{slug}"
        sal = j.get("salary") or {}
        yearly = str(sal.get("period", "")).lower() in ("year", "annual", "yearly")
        smin, smax = (_whole(sal.get("min")), _whole(sal.get("max"))) if yearly else (None, None)
        desc = "\n\n".join(html_to_text(j[k]) for k in ("description", "requirements") if j.get(k))
        dept = j.get("department")
        return JobPosting(
            id=make_job_id(self.ats, board, slug),
            ats=self.ats,
            board=board,
            job_id=slug,
            company=company or j.get("company_name") or board,
            title=(j.get("title") or "").strip(),
            location=place,
            remote=remote,
            url=page,
            apply_url=j.get("careers_apply_url") or page,
            description=desc,
            posted_at=_iso(j.get("published_at") or j.get("created_at")),
            departments=[dept] if isinstance(dept, str) and dept else [],
            salary_min=smin,
            salary_max=smax,
            salary_currency=sal.get("currency") if (smin or smax) else None,
        )

    def list_jobs(self, board: str, company: str | None = None) -> list[JobPosting]:
        validate_board(board)
        data = self._http.get_json(f"https://{board}{SUFFIX}/api/offers/")
        if not isinstance(data, dict) or not isinstance(data.get("offers"), list):
            raise AdapterError(f"unexpected Recruitee list shape for {board}")
        return parse_items(data["offers"], lambda j: self._posting(board, j, company), board)

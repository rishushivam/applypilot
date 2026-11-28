"""Workday career sites (the public search endpoint the site's own front end uses).

Board encoding: ``{tenant}.{wdN}.{site}`` (e.g. ``nvidia.wd5.NVIDIAExternalCareerSite``), split on
the first two dots because the site name may itself contain dots.

The list call is ``POST /wday/cxs/{tenant}/{site}/jobs``; the server caps ``limit`` at 20 (a larger
value is a 400), so pages are 20 and paging stops at ``total`` or MAX_PAGES. The list has no
description: ``get_job`` fetches ``/wday/cxs/{tenant}/{site}/job/{slug}`` (the location segment of
the path is ignored by the server, so ``job_id`` is the last path segment ``{title-slug}_{reqId}``).

Dates: the list only has relative text. "Posted Today", "Posted Yesterday" and "Posted N Days Ago"
become that calendar day (UTC, 00:00:00, approximate to a day); "Posted 30+ Days Ago" and anything
else stays None. Nothing is invented."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, unquote, urlparse

import structlog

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
from applypilot.discovery.htmltext import clean_text, html_to_text

PAGE = 20  # server maximum
MAX_PAGES = 100  # 2000 jobs per run
_TENANT = re.compile(r"^[a-z0-9-]+$")
_WD = re.compile(r"^wd\d+$")
_SITE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_SLUG = re.compile(r"^[^/?#\s]{1,300}$")
_HOST = re.compile(r"^(?P<tenant>[a-z0-9-]+)\.(?P<wd>wd\d+)\.myworkdayjobs\.com$")
_LOCALE = re.compile(r"^[a-z]{2}(-[A-Za-z]{2,4})?$")
_AGO = re.compile(r"^posted\s+(\d{1,2})\s+days?\s+ago$", re.IGNORECASE)

log = structlog.get_logger()


def parse_board(board: str) -> tuple[str, str, str]:
    validate_board(board)
    parts = board.split(".", 2)
    if len(parts) != 3:
        raise AdapterError(f"invalid workday board {board!r}: expected tenant.wdN.site")
    tenant, wd, site = parts
    tenant = tenant.lower()
    if not _TENANT.match(tenant) or not _WD.match(wd.lower()) or not _SITE.match(site):
        raise AdapterError(f"invalid workday board {board!r}")
    return tenant, wd.lower(), site


def _host(tenant: str, wd: str) -> str:
    return f"https://{tenant}.{wd}.myworkdayjobs.com"


def relative_date(text: Any, now: datetime | None = None) -> str | None:
    if not isinstance(text, str):
        return None
    t = text.strip().lower()
    days: int | None = None
    if t == "posted today":
        days = 0
    elif t == "posted yesterday":
        days = 1
    elif m := _AGO.match(t):
        days = int(m[1])
    if days is None:
        return None
    day = (
        (now or datetime.now(UTC))
        .astimezone(UTC)
        .replace(hour=0, minute=0, second=0, microsecond=0)
    )
    return (day - timedelta(days=days)).isoformat(timespec="seconds")


def _slug(external_path: str) -> str:
    last = external_path.rstrip("/").rsplit("/", 1)[-1]
    if not _SLUG.match(last) or "/job/" not in "/" + external_path.lstrip("/"):
        raise ValueError(f"bad externalPath {external_path!r}")
    return last


class WorkdayAdapter(ListAdapter):
    ats = "workday"

    def __init__(self, http: Http | None = None) -> None:
        super().__init__(http)

    def matches(self, url: str) -> bool:
        return (urlparse(url).hostname or "").lower().endswith(".myworkdayjobs.com")

    def parse_url(self, url: str) -> JobRef:
        u = urlparse(url)
        m = _HOST.match((u.hostname or "").lower())
        segs = [unquote(s) for s in u.path.split("/") if s]
        if m and segs and _LOCALE.match(segs[0]) and len(segs) > 1:
            segs = segs[1:]
        if m is None or len(segs) < 3 or segs[1] != "job" or not _SITE.match(segs[0]):
            raise UnsupportedUrl(f"not a Workday job URL: {url}")
        slug = segs[-1]
        if not _SLUG.match(slug):
            raise UnsupportedUrl(f"not a Workday job URL: {url}")
        return JobRef(ats=self.ats, board=f"{m['tenant']}.{m['wd']}.{segs[0]}", job_id=slug)

    def _posting(
        self,
        board: str,
        company: str | None,
        title: str,
        slug: str,
        page_path: str,
        location: str,
        posted_at: str | None,
        description: str = "",
        remote: bool | None = None,
    ) -> JobPosting:
        tenant, wd, site = parse_board(board)
        url = f"{_host(tenant, wd)}/{site}{quote(page_path, safe='/%-_.~')}"
        return JobPosting(
            id=make_job_id(self.ats, board, slug),
            ats=self.ats,
            board=board,
            job_id=slug,
            company=company or tenant,
            title=title.strip(),
            location=location,
            remote=remote,
            url=url,
            apply_url=url,
            description=description,
            posted_at=posted_at,
        )

    def _from_list(self, board: str, company: str | None, j: dict[str, Any]) -> JobPosting | None:
        path = j["externalPath"]
        title = j["title"]
        if not isinstance(path, str) or not isinstance(title, str) or not title.strip():
            raise ValueError("bad item")
        return self._posting(
            board,
            company,
            title,
            _slug(path),
            path,
            str(j.get("locationsText") or ""),
            relative_date(j.get("postedOn")),
        )

    def _page(self, board: str, text: str, offset: int) -> dict[str, Any]:
        tenant, wd, site = parse_board(board)
        data = self._http.post_json(
            f"{_host(tenant, wd)}/wday/cxs/{tenant}/{site}/jobs",
            {"limit": PAGE, "offset": offset, "searchText": text, "appliedFacets": {}},
        )
        if not isinstance(data, dict) or not isinstance(data.get("jobPostings"), list):
            raise AdapterError(f"unexpected Workday list shape for {board}")
        return data

    def search(self, board: str, text: str, company: str | None = None) -> list[JobPosting]:
        """Same as list_jobs but filtered by Workday's own search text."""
        return self._read(board, company, text)

    def list_jobs(self, board: str, company: str | None = None) -> list[JobPosting]:
        return self._read(board, company, "")

    def _read(self, board: str, company: str | None, text: str) -> list[JobPosting]:
        parse_board(board)
        out: list[JobPosting] = []
        seen = 0
        limit_total = 0
        pages = MAX_PAGES if self.max_jobs is None else max(1, -(-self.max_jobs // PAGE))
        for page in range(pages):
            data = self._page(board, text, page * PAGE)
            items = data["jobPostings"]
            out += parse_items(items, lambda j: self._from_list(board, company, j), board)
            seen += len(items)
            total = data.get("total")
            # Workday reports total only on the first page (0 afterwards on some tenants)
            if page == 0 and isinstance(total, int):
                limit_total = total
            if not items or len(items) < PAGE or seen >= limit_total:
                break
        else:
            if self.max_jobs is None:
                log.warning("workday.page_cap", board=board, jobs=seen)
        self.last_total = limit_total or seen
        return out

    def get_job(self, ref: JobRef) -> JobPosting:
        tenant, wd, site = parse_board(ref.board)
        if not _SLUG.match(ref.job_id):
            raise AdapterError(f"invalid workday job id {ref.job_id!r}")
        slug = quote(ref.job_id, safe="-_.~%")
        data = self._http.get_json(f"{_host(tenant, wd)}/wday/cxs/{tenant}/{site}/job/{slug}")
        info = data.get("jobPostingInfo") if isinstance(data, dict) else None
        if not isinstance(info, dict) or not isinstance(info.get("title"), str):
            raise AdapterError(f"unexpected Workday job shape for {ref.job_id}")
        locs = [str(info["location"])] if info.get("location") else []
        locs += [str(x) for x in info.get("additionalLocations") or [] if isinstance(x, str)]
        remote_type = str(info.get("remoteType") or "").lower()
        return self._posting(
            ref.board,
            None,
            info["title"],
            ref.job_id,
            f"/job/{ref.job_id}",
            "; ".join(locs),
            relative_date(info.get("postedOn")),
            clean_text(html_to_text(info.get("jobDescription") or "")),
            True if remote_type == "remote" else None,
        )

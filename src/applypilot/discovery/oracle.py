"""Oracle Cloud HCM / Recruiting candidate-experience sites (the site's own REST search).

Board encoding: ``{host}.{dc}.{site}`` (e.g. ``hcbt.em2.CX``) meaning host
``hcbt.fa.em2.oraclecloud.com`` and site number ``CX`` (also ``CX_1``, ``CX_1001``).

List: ``GET /hcmRestApi/resources/latest/recruitingCEJobRequisitions?finder=findReqs;siteNumber=..,
limit=..,offset=..`` (the server caps limit at 200). Some boards are huge (11k+ jobs), so one run
reads at most MAX_JOBS (2000) postings, sequentially, and logs when it stopped early.
Detail (full description): ``GET .../recruitingCEJobRequisitionDetails/{Id}``. Dates: the list gives
a plain day (``2026-10-27``), kept as that day at 00:00:00 UTC."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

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

PAGE = 200  # server maximum (500 is silently cut to 200)
MAX_JOBS = 2000
_HOST_PART = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_DC = re.compile(r"^[a-z]{2,4}\d{0,3}$")
_SITE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_]*$")
_ID = re.compile(r"^[0-9A-Za-z_-]{1,40}$")
_URL_HOST = re.compile(r"^(?P<host>[a-z0-9-]+)\.fa\.(?P<dc>[a-z0-9]+)\.oraclecloud\.com$")
_PATH = re.compile(
    r"^/hcmUI/CandidateExperience/[^/]+/sites/(?P<site>[A-Za-z0-9_]+)/job/(?P<id>[^/]+)"
)

log = structlog.get_logger()


def parse_board(board: str) -> tuple[str, str, str]:
    validate_board(board)
    parts = board.split(".", 2)
    if len(parts) != 3:
        raise AdapterError(f"invalid oracle board {board!r}: expected host.dc.site")
    host, dc, site = parts[0].lower(), parts[1].lower(), parts[2]
    if not _HOST_PART.match(host) or not _DC.match(dc) or not _SITE.match(site):
        raise AdapterError(f"invalid oracle board {board!r}")
    return host, dc, site


def _base(host: str, dc: str) -> str:
    fqdn = f"{host}.fa.{dc}.oraclecloud.com"
    if not fqdn.endswith(".oraclecloud.com"):  # defensive: parts are already validated
        raise AdapterError(f"invalid oracle host {fqdn!r}")
    return f"https://{fqdn}"


def _iso(day: Any) -> str | None:
    if not isinstance(day, str):
        return None
    try:
        d = datetime.fromisoformat(day.strip())
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=UTC)
    return d.astimezone(UTC).isoformat(timespec="seconds")


def _remote(code: Any, label: Any) -> bool | None:
    v = f"{code or ''} {label or ''}".lower()
    if "remote" in v:
        return True
    if "on_site" in v or "on-site" in v or "hybrid" in v:
        return False
    return None


class OracleAdapter(ListAdapter):
    ats = "oracle"

    def __init__(self, http: Http | None = None) -> None:
        super().__init__(http)

    def matches(self, url: str) -> bool:
        return (urlparse(url).hostname or "").lower().endswith(".oraclecloud.com")

    def parse_url(self, url: str) -> JobRef:
        u = urlparse(url)
        h = _URL_HOST.match((u.hostname or "").lower())
        m = _PATH.match(u.path)
        if h is None or m is None or not _ID.match(m["id"]):
            raise UnsupportedUrl(f"not an Oracle Recruiting job URL: {url}")
        return JobRef(ats=self.ats, board=f"{h['host']}.{h['dc']}.{m['site']}", job_id=m["id"])

    def _posting(
        self, board: str, company: str | None, j: dict[str, Any], description: str = ""
    ) -> JobPosting:
        host, dc, site = parse_board(board)
        jid = str(j["Id"])
        title = j["Title"]
        if not _ID.match(jid) or not isinstance(title, str) or not title.strip():
            raise ValueError("bad item")
        url = f"{_base(host, dc)}/hcmUI/CandidateExperience/en/sites/{site}/job/{jid}"
        loc = j.get("PrimaryLocation") or j.get("PrimaryLocationCountry") or ""
        depts = [str(j[k]) for k in ("Department", "Organization", "JobFamily") if j.get(k)]
        return JobPosting(
            id=make_job_id(self.ats, board, jid),
            ats=self.ats,
            board=board,
            job_id=jid,
            company=company or host,
            title=title.strip(),
            location=str(loc),
            remote=_remote(j.get("WorkplaceTypeCode"), j.get("WorkplaceType")),
            url=url,
            apply_url=url,
            description=description,
            posted_at=_iso(j.get("PostedDate") or j.get("ExternalPostedStartDate")),
            departments=depts[:1],
        )

    def list_jobs(self, board: str, company: str | None = None) -> list[JobPosting]:
        host, dc, site = parse_board(board)
        url = f"{_base(host, dc)}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
        out: list[JobPosting] = []
        offset = 0
        total = MAX_JOBS
        cap = MAX_JOBS if self.max_jobs is None else min(MAX_JOBS, self.max_jobs)
        while offset < min(total, cap):
            data = self._http.get_json(
                url,
                {
                    "onlyData": "true",
                    "expand": "requisitionList",
                    "finder": f"findReqs;siteNumber={site},limit={PAGE},offset={offset}",
                },
            )
            items = data.get("items") if isinstance(data, dict) else None
            if not isinstance(items, list) or not items or not isinstance(items[0], dict):
                raise AdapterError(f"unexpected Oracle list shape for {board}")
            reqs = items[0].get("requisitionList")
            if not isinstance(reqs, list):
                raise AdapterError(f"unexpected Oracle list shape for {board}")
            t = items[0].get("TotalJobsCount")
            if isinstance(t, int):
                total = t
            out += parse_items(
                reqs,
                lambda j: self._posting(
                    board, company, j, clean_text(j.get("ShortDescriptionStr") or "")
                ),
                board,
            )
            offset += PAGE
            if len(reqs) < PAGE:
                break
        self.last_total = total
        if total > MAX_JOBS and self.max_jobs is None:
            log.warning("oracle.job_cap", board=board, read=len(out), total=total)
        return out

    def get_job(self, ref: JobRef) -> JobPosting:
        host, dc, _site = parse_board(ref.board)
        if not _ID.match(ref.job_id):
            raise AdapterError(f"invalid oracle job id {ref.job_id!r}")
        data = self._http.get_json(
            f"{_base(host, dc)}/hcmRestApi/resources/latest"
            f"/recruitingCEJobRequisitionDetails/{ref.job_id}",
            {"onlyData": "true"},
        )
        if not isinstance(data, dict) or "Id" not in data:
            raise AdapterError(f"unexpected Oracle job shape for {ref.job_id}")
        parts = [
            clean_text(html_to_text(data.get(k) or ""))
            for k in (
                "ExternalDescriptionStr",
                "ExternalResponsibilitiesStr",
                "ExternalQualificationsStr",
            )
        ]
        j = {**data, "PostedDate": data.get("ExternalPostedStartDate")}
        return self._posting(ref.board, None, j, "\n\n".join(p for p in parts if p))

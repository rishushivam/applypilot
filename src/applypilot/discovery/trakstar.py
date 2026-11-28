"""Trakstar Hire careers site: list `https://{slug}.hire.trakstar.com/jobs`, job page
`https://{slug}.hire.trakstar.com/jobs/{id}`. Board = the subdomain.

The list is server-rendered cards (title, city/state/country, company, employment type) on one page
(no paging seen); `list_jobs` leaves the description empty and `get_job` reads the job page's
schema.org JSON-LD (an HTML-escaped description, data only, never executed)."""

from __future__ import annotations

import html
import re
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
from applypilot.discovery.htmltext import clean_text, html_to_text
from applypilot.discovery.jsonld import iso_date, job_posting_ld, ld_location

_HOST = re.compile(r"^(?P<slug>[a-z0-9][a-z0-9-]*)\.hire\.trakstar\.com$")
_PATH = re.compile(r"^/jobs/(?P<id>[A-Za-z0-9]+)/?$")
_CARD = re.compile(r"""data-href=["']/jobs/(?P<id>[A-Za-z0-9]+)/?["']""")
_TITLE = re.compile(r"js-job-list-opening-name[^>]*>(.*?)</h3>", re.S)
_LOC = re.compile(r"js-job-list-opening-loc[^>]*>(.*?)</div>", re.S)
_META = re.compile(r"js-job-list-opening-meta[^>]*>(.*?)</div>", re.S)
_COMPANY = re.compile(r"""<div class="rb-text-4">\s*([^<]+?)\s*</div>""")


def _plain(fragment: str) -> str:
    return clean_text(html_to_text(fragment))


class TrakstarAdapter(ListAdapter):
    ats = "trakstar"

    def matches(self, url: str) -> bool:
        return _HOST.match((urlparse(url).hostname or "").lower()) is not None

    def parse_url(self, url: str) -> JobRef:
        u = urlparse(url)
        h, m = _HOST.match((u.hostname or "").lower()), _PATH.match(u.path)
        if h is None or m is None:
            raise UnsupportedUrl(f"not a Trakstar job URL: {url}")
        return JobRef(ats=self.ats, board=h["slug"], job_id=m["id"])

    def _job_url(self, board: str, job_id: str) -> str:
        return f"https://{board}.hire.trakstar.com/jobs/{job_id}"

    def list_jobs(self, board: str, company: str | None = None) -> list[JobPosting]:
        validate_board(board)
        page = self._http.get_text(
            f"https://{board}.hire.trakstar.com/jobs", accept="text/html,*/*;q=0.5"
        )
        marks = list(_CARD.finditer(page))
        if not marks and "hire.trakstar" not in page and "rb-" not in page:
            raise AdapterError(f"unexpected Trakstar list page for {board}")
        chunks = [
            (m["id"], page[m.end() : marks[i + 1].start() if i + 1 < len(marks) else len(page)])
            for i, m in enumerate(marks)
        ]
        seen: set[str] = set()

        def build(c: tuple[str, str]) -> JobPosting | None:
            jid, body = c
            t = _TITLE.search(body)
            title = _plain(t[1]) if t else ""
            if not title or jid in seen:
                return None
            seen.add(jid)
            loc = _LOC.search(body)
            meta = _META.search(body)
            comp = _COMPANY.search(body)
            url = self._job_url(board, jid)
            return JobPosting(
                id=make_job_id(self.ats, board, jid),
                ats=self.ats,
                board=board,
                job_id=jid,
                company=company or (html.unescape(comp[1]).strip() if comp else board),
                title=title,
                location=re.sub(r"\s*,\s*", ", ", _plain(loc[1])) if loc else "",
                url=url,
                apply_url=url,
                departments=[],
                remote=True if meta and "remote" in meta[1].lower() else None,
            )

        return parse_items(chunks, build, board)

    def get_job(self, ref: JobRef) -> JobPosting:
        validate_board(ref.board)
        if not re.fullmatch(r"[A-Za-z0-9]+", ref.job_id):
            raise AdapterError(f"invalid Trakstar job id {ref.job_id!r}")
        url = self._job_url(ref.board, ref.job_id)
        page = self._http.get_text(url, accept="text/html,*/*;q=0.5")
        ld = job_posting_ld(page)
        if ld is None or not str(ld.get("title") or "").strip():
            raise AdapterError(f"Trakstar job {ref.job_id} not found on {ref.board}")
        org = ld.get("hiringOrganization")
        name = org.get("name") if isinstance(org, dict) else None
        desc = str(ld.get("description") or "")
        loc = ld_location(ld)
        return JobPosting(
            id=make_job_id(self.ats, ref.board, ref.job_id),
            ats=self.ats,
            board=ref.board,
            job_id=ref.job_id,
            company=str(name or ref.board).strip(),
            title=clean_text(str(ld["title"])),
            location=loc,
            remote=True if str(ld.get("jobLocationType", "")).upper() == "TELECOMMUTE" else None,
            url=url,
            apply_url=url,
            description=html_to_text(desc, unescape_first="<" not in desc),
            posted_at=iso_date(ld.get("datePosted")),
        )

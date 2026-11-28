"""Jobvite hosted careers site: list `https://jobs.jobvite.com/{companyId}/jobs`, job page
`https://jobs.jobvite.com/{companyId}/job/{jobId}`. Board = the companyId.

The list is server-rendered markup (department headings, one row per job with a location cell);
`list_jobs` leaves the description empty and `get_job` reads the job page's schema.org JSON-LD
(data only, never executed), falling back to the visible description block."""

from __future__ import annotations

import html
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
from applypilot.discovery.htmltext import clean_text, html_to_text
from applypilot.discovery.jsonld import iso_date, job_posting_ld, ld_location

HOST = "jobs.jobvite.com"
_PATH = re.compile(r"^/(?P<co>[A-Za-z0-9][A-Za-z0-9._-]*)/job/(?P<id>[A-Za-z0-9]+)")
_TOKEN = re.compile(
    r"""<h3[^>]*>(?P<dept>.*?)</h3>"""
    r"""|<a\s[^>]*href=["']/(?P<co>[A-Za-z0-9._-]+)/job/(?P<id>[A-Za-z0-9]+)/?["'][^>]*>(?P<title>.*?)</a>"""
    r"""|class=["']jv-job-list-location["'][^>]*>(?P<loc>.*?)</td>""",
    re.S | re.I,
)
_DESC = re.compile(
    r"""<div[^>]*class=["'][^"']*jv-job-detail-description[^"']*["'][^>]*>(.*?)"""
    r"""(?:<div[^>]*class=["'][^"']*jv-job-detail-bottom|<footer|</article>)""",
    re.S | re.I,
)


def _plain(fragment: str) -> str:
    return clean_text(html_to_text(fragment))


class JobviteAdapter(ListAdapter):
    ats = "jobvite"

    def matches(self, url: str) -> bool:
        return (urlparse(url).hostname or "").lower() == HOST

    def parse_url(self, url: str) -> JobRef:
        u = urlparse(url)
        m = _PATH.match(u.path)
        if (u.hostname or "").lower() != HOST or m is None:
            raise UnsupportedUrl(f"not a Jobvite job URL: {url}")
        return JobRef(ats=self.ats, board=m["co"], job_id=m["id"])

    def _job_url(self, board: str, job_id: str) -> str:
        return f"https://{HOST}/{board}/job/{job_id}"

    def list_jobs(self, board: str, company: str | None = None) -> list[JobPosting]:
        validate_board(board)
        page = self._http.get_text(f"https://{HOST}/{board}/jobs", accept="text/html,*/*;q=0.5")
        rows: list[dict[str, Any]] = []
        dept = ""
        for m in _TOKEN.finditer(page):
            if m["dept"] is not None:
                dept = _plain(m["dept"])
            elif m["id"] is not None:
                if m["co"].lower() == board.lower():
                    rows.append({"id": m["id"], "title": _plain(m["title"]), "dept": dept})
            elif rows and "loc" not in rows[-1]:
                rows[-1]["loc"] = _plain(m["loc"])
        if not rows and "jv-" not in page:
            raise AdapterError(f"unexpected Jobvite list page for {board}")

        def build(r: dict[str, Any]) -> JobPosting | None:
            if not r["title"]:
                return None
            url = self._job_url(board, r["id"])
            return JobPosting(
                id=make_job_id(self.ats, board, r["id"]),
                ats=self.ats,
                board=board,
                job_id=r["id"],
                company=company or board,
                title=r["title"],
                location=re.sub(r"\s*\n\s*", " ", r.get("loc", "")),
                url=url,
                apply_url=f"{url}/apply",
                departments=[r["dept"]] if r["dept"] else [],
            )

        return parse_items(rows, build, board)

    def get_job(self, ref: JobRef) -> JobPosting:
        validate_board(ref.board)
        if not re.fullmatch(r"[A-Za-z0-9]+", ref.job_id):
            raise AdapterError(f"invalid Jobvite job id {ref.job_id!r}")
        page = self._http.get_text(
            self._job_url(ref.board, ref.job_id), accept="text/html,*/*;q=0.5"
        )
        ld = job_posting_ld(page)
        desc_html = ""
        if ld is not None:
            desc_html = str(ld.get("description") or "")
            if "<" not in desc_html:
                desc_html = html.unescape(desc_html)
        if not desc_html and (m := _DESC.search(page)):
            desc_html = m[1]
        title = str((ld or {}).get("title") or "").strip()
        if not title:
            t = re.search(r"<title>(.*?)</title>", page, re.S | re.I)
            title = html.unescape(t[1]).split(" - ", 1)[-1].strip() if t else ""
        if not title:
            raise AdapterError(f"Jobvite job {ref.job_id} not found on {ref.board}")
        # company name: list pages give none; JSON-LD hiringOrganization is a plain string here
        org = (ld or {}).get("hiringOrganization")
        company = org if isinstance(org, str) else (org or {}).get("name")
        url = self._job_url(ref.board, ref.job_id)
        ind = str((ld or {}).get("industry") or "").strip()
        return JobPosting(
            id=make_job_id(self.ats, ref.board, ref.job_id),
            ats=self.ats,
            board=ref.board,
            job_id=ref.job_id,
            company=str(company or ref.board).strip(),
            title=clean_text(title),
            location=ld_location(ld or {}),
            url=url,
            apply_url=f"{url}/apply",
            description=html_to_text(desc_html),
            posted_at=iso_date((ld or {}).get("datePosted")),
            departments=[ind] if ind else [],
        )

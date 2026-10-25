"""Link intake: turn a pasted URL into a job, or into a clear reason why it cannot be one.

A pasted link is untrusted in every way: the address, the page, its text. The rules:
- http and https only, no credentials in the URL, no localhost, private or link-local address
  (checked after DNS resolution, on every redirect hop, by the same client the ATS adapters use).
- The fetch has a timeout, a byte cap and a redirect cap. A block, a login wall or a missing page is
  reported, never worked around.
- The page text goes through the integrity gate; text hidden from a person (display:none, hidden
  attributes) is never used and, if it holds instructions, is reported.
- The ATS is detected from the URL and from links embedded in the page. Only a Greenhouse job whose
  board and job id can be found is supported (Phase 3); everything else becomes a `manual` job with
  the reason.
The score of a pasted link is advisory: the user chose it, so it never decides anything.
"""

from __future__ import annotations

import hashlib
import html
import re
from collections.abc import Callable
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit, urlunsplit

from pydantic import BaseModel
from sqlalchemy.orm import Session

from applypilot.core.models import Job, utcnow_iso
from applypilot.core.states import JobState
from applypilot.discovery.ashby import AshbyAdapter
from applypilot.discovery.base import (
    AdapterError,
    AtsAdapter,
    Http,
    JobPosting,
    JobRef,
    UnsupportedUrl,
    make_job_id,
)
from applypilot.discovery.greenhouse import GreenhouseAdapter
from applypilot.discovery.htmltext import clean_text, split_visible_hidden
from applypilot.discovery.lever import LeverAdapter
from applypilot.intake.integrity_gate import scan

Ats = Literal["greenhouse", "lever", "ashby", "workday", "other", "unknown"]
_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".localdomain", ".home.arpa")
MAX_URL_CHARS = 2048
MAX_DESCRIPTION_CHARS = 30_000


class IntakeError(RuntimeError):
    """The link itself is unusable (not http(s), private address, cannot be fetched)."""


class IntakeResult(BaseModel):
    url: str
    final_url: str
    ats: Ats
    supported: bool
    reason: str | None = None  # why it is manual, when it is
    ref: JobRef | None = None
    posting: JobPosting
    integrity_flags: list[str] = []  # instruction-like lines removed from the visible text
    hidden_flags: list[str] = []  # instruction-like text found hidden on the page


_WORKDAY = re.compile(r"(^|\.)(myworkdayjobs|myworkdaysite)\.com$|(^|\.)wd\d+\.myworkday", re.I)
_OTHER_HOSTS = (
    "icims.com", "smartrecruiters.com", "taleo.net", "bamboohr.com", "workable.com",
    "jobvite.com", "successfactors", "recruitee.com", "teamtailor.com", "breezy.hr",
    "dayforcehcm.com", "ultipro.com", "paylocity.com", "rippling.com", "pinpointhq.com",
    "jazzhr.com", "applytojob.com", "oraclecloud.com", "peopleadmin.com", "hirebridge.com",
)  # fmt: skip
_GH_HOST = re.compile(r"(^|\.)greenhouse\.io$", re.I)
_GH_LINK = re.compile(
    r"https?://(?:job-)?boards(?:\.eu)?\.greenhouse\.io/(?P<board>[A-Za-z0-9][A-Za-z0-9._-]*)/jobs/(?P<id>\d+)",
    re.I,
)
_GH_EMBED = re.compile(
    r"https?://(?:job-)?boards(?:\.eu)?\.greenhouse\.io/embed/job_app\?[^\"'\s<>]*", re.I
)
_GH_FOR = re.compile(r"[?&;]for=(?P<board>[A-Za-z0-9][A-Za-z0-9._-]*)", re.I)
_GH_BOARD_WORD = re.compile(
    r"(?:job-)?boards(?:\.eu)?\.greenhouse\.io/(?P<board>[A-Za-z0-9][A-Za-z0-9._-]*)", re.I
)
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_META = re.compile(r"<meta\s[^>]*>", re.I)
_ATTR = re.compile(r"""([a-zA-Z:_-]+)\s*=\s*("([^"]*)"|'([^']*)')""")
_NOT_FOUND = re.compile(
    r"no longer (accepting|available)|position (has been|is) (filled|closed)|job (not found|has "
    r"expired|is closed)|this (job|position|posting) (is|has been) (closed|removed|filled)",
    re.I,
)


def check_link(url: str) -> str:
    """Normalise a pasted link. Raises IntakeError for anything that is not a plain web URL."""
    url = url.strip()
    if not url or len(url) > MAX_URL_CHARS or any(c in url for c in "\r\n\t "):
        raise IntakeError("not a usable URL (empty, too long, or contains spaces)")
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https"):
        raise IntakeError(f"only http and https links are accepted (got {parts.scheme or 'none'})")
    if not parts.hostname:
        raise IntakeError("the URL has no host")
    if parts.username or parts.password:
        raise IntakeError("links with a username or password in them are refused")
    host = parts.hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith(_LOCAL_SUFFIXES):
        raise IntakeError(f"blocked: {host} is a local name, not a public site")
    return urlunsplit((parts.scheme.lower(), parts.netloc, parts.path, parts.query, ""))


def detect_ats(url: str, markup: str = "") -> Ats:
    """From the host first, then from what the page embeds (a company page can embed Greenhouse)."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if _GH_HOST.search(host) or "gh_jid" in parse_qs(parts.query):
        return "greenhouse"
    if host == "jobs.lever.co" or host.endswith(".lever.co"):
        return "lever"
    if host.endswith("ashbyhq.com"):
        return "ashby"
    if _WORKDAY.search(host):
        return "workday"
    if any(h in host for h in _OTHER_HOSTS):
        return "other"
    if markup:
        if _GH_LINK.search(markup) or _GH_EMBED.search(markup):
            return "greenhouse"
        low = markup.lower()
        if "jobs.lever.co/" in low:
            return "lever"
        if "jobs.ashbyhq.com/" in low:
            return "ashby"
        if "myworkdayjobs.com" in low:
            return "workday"
    return "unknown"


def greenhouse_ref_from_page(markup: str) -> tuple[str, str] | None:
    """(board, job id) of an embedded Greenhouse application, if the page names both."""
    if (m := _GH_LINK.search(markup)) is not None:
        return m["board"], m["id"]
    embed = _GH_EMBED.search(markup)
    if embed is not None:
        q = parse_qs(urlsplit(html.unescape(embed.group(0))).query)
        if q.get("for") and q.get("token"):
            return q["for"][0], q["token"][0]
    return None


def greenhouse_board_from_page(markup: str) -> str | None:
    """Board name only, for company pages that carry `gh_jid` but not the job link."""
    if (m := _GH_FOR.search(markup)) is not None:
        return m["board"]
    boards = {m["board"] for m in _GH_BOARD_WORD.finditer(markup) if m["board"].lower() != "embed"}
    return next(iter(boards)) if len(boards) == 1 else None


def _meta(markup: str, key: str) -> str:
    for tag in _META.findall(markup):
        attrs = {m[1].lower(): (m[3] or m[4]) for m in _ATTR.finditer(tag)}
        if key in (attrs.get("property", "").lower(), attrs.get("name", "").lower()):
            return clean_text(html.unescape(attrs.get("content", ""))).replace("\n", " ")
    return ""


def page_title(markup: str) -> str:
    og = _meta(markup, "og:title")
    if og:
        return og
    m = _TITLE.search(markup)
    return clean_text(html.unescape(m.group(1))).replace("\n", " ") if m else ""


def _company_guess(url: str, markup: str) -> str:
    site = _meta(markup, "og:site_name")
    if site:
        return site
    host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    labels = host.split(".")
    return labels[-2] if len(labels) >= 2 else host


def link_job_id(final_url: str) -> str:
    return "link:" + hashlib.sha256(final_url.encode()).hexdigest()[:16]


def _manual(
    url: str, final: str, ats: Ats, reason: str, posting: JobPosting, **kw: Any
) -> IntakeResult:
    return IntakeResult(
        url=url, final_url=final, ats=ats, supported=False, reason=reason, posting=posting, **kw
    )


def _page_posting(final: str, ats: Ats, visible: str, markup: str) -> JobPosting:
    jid = link_job_id(final)
    return JobPosting(
        id=jid,
        ats=ats,
        board=(urlsplit(final).hostname or "").lower(),
        job_id=jid.removeprefix("link:"),
        company=_company_guess(final, markup),
        title=page_title(markup) or "(untitled page)",
        url=final,
        apply_url=final,
        description=visible[:MAX_DESCRIPTION_CHARS],
    )


UNSUPPORTED_REASON: dict[str, str] = {
    "lever": "this Lever job is embedded in a company page: paste its jobs.lever.co link instead",
    "ashby": "this Ashby job is embedded in a company page: paste its ashbyhq.com link instead",
    "workday": "Workday needs an account and a multi-page flow; apply by hand",
    "other": "this applicant system has no filler; apply by hand",
    "unknown": "could not recognise the application system on this page; apply by hand",
}


def intake_link(
    raw_url: str,
    http: Http | None = None,
    greenhouse: Callable[[Http], AtsAdapter] = GreenhouseAdapter,
) -> IntakeResult:
    """Fetch and classify one pasted link. Raises IntakeError only for a link that must not be
    fetched at all; an unsupported or blocked page is a result with `supported=False`."""
    url = check_link(raw_url)
    client = http or Http(allowed_hosts=None, allow_http=True, trust_env=False)
    try:
        client.check_url(url)
    except AdapterError as exc:
        raise IntakeError(str(exc)) from exc
    gh = greenhouse(client)

    # 1. a Greenhouse board link: the public API has everything, no page fetch needed
    if gh.matches(url):
        return _greenhouse_result(url, url, gh, "", client)
    # a Lever or Ashby posting link: the public API gives the job; the form is read in the browser
    for other in (LeverAdapter(client), AshbyAdapter(client)):
        if other.matches(url):
            return _greenhouse_result(url, url, other, "", client, ats=other.ats)  # type: ignore[arg-type]

    # 2. any other page: fetch it safely and look at what it is
    try:
        page = client.get_page(url)
    except AdapterError as exc:
        raise IntakeError(str(exc)) from exc
    final = check_link(page.url)
    visible, hidden = split_visible_hidden(page.text)
    gate = scan(visible)
    hidden_flags = [f"hidden on page: {x}" for x in scan(hidden).flagged] if hidden else []
    ats = detect_ats(final, page.text)
    posting = _page_posting(final, ats, gate.text, page.text)
    flags = {"integrity_flags": gate.flagged, "hidden_flags": hidden_flags}
    if page.status in (401, 403, 429, 451) or page.status >= 500:
        return _manual(
            url, final, ats, f"the site refused or blocked the request (HTTP {page.status})",
            posting, **flags,
        )  # fmt: skip
    if page.status in (404, 410) or (page.status >= 400):
        return _manual(
            url, final, ats, f"posting not found or closed (HTTP {page.status})", posting, **flags
        )
    if "html" not in page.content_type.lower() and "<html" not in page.text[:2000].lower():
        return _manual(url, final, ats, "the link is not a web page", posting, **flags)
    if _NOT_FOUND.search(visible):
        return _manual(url, final, ats, "the page says the job is closed", posting, **flags)

    if ats == "greenhouse":
        ref = greenhouse_ref_from_page(page.text)
        if ref is None and (jid := parse_qs(urlsplit(final).query).get("gh_jid")):
            board = greenhouse_board_from_page(page.text)
            if board is not None and jid[0].isdigit():
                ref = (board, jid[0])
        if ref is None:
            return _manual(
                url, final, ats, "Greenhouse job, but the board and job id are not on the page",
                posting, **flags,
            )  # fmt: skip
        board, job_id = ref
        gh_url = f"https://boards.greenhouse.io/{board}/jobs/{job_id}"
        result = _greenhouse_result(url, gh_url, gh, page.text, client)
        return result.model_copy(
            update={
                "final_url": final,
                "integrity_flags": [*result.integrity_flags, *gate.flagged],
                "hidden_flags": hidden_flags,
            }
        )
    return _manual(url, final, ats, UNSUPPORTED_REASON[ats], posting, **flags)


def _greenhouse_result(
    url: str, gh_url: str, gh: AtsAdapter, page_markup: str, client: Http, ats: Ats = "greenhouse"
) -> IntakeResult:
    try:
        ref = gh.parse_url(gh_url)
    except UnsupportedUrl as exc:
        posting = _page_posting(gh_url, ats, "", page_markup)
        return _manual(url, gh_url, ats, str(exc), posting)
    try:
        posting = gh.get_job(ref)
    except AdapterError as exc:
        fallback = _page_posting(gh_url, ats, "", page_markup)
        return _manual(
            url, gh_url, ats, f"cannot read the {ats.capitalize()} posting: {exc}", fallback,
            ref=ref,
        )  # fmt: skip
    gate = scan(posting.description)
    posting = posting.model_copy(
        update={
            "description": gate.text[:MAX_DESCRIPTION_CHARS],
            "id": make_job_id(ats, ref.board, ref.job_id),
        }
    )
    return IntakeResult(
        url=url, final_url=gh_url, ats=ats, supported=True, ref=ref, posting=posting,
        integrity_flags=gate.flagged,
    )  # fmt: skip


def store_job(session: Session, result: IntakeResult) -> Job:
    """The job row for an intake result. A job discovery already found is reused as it is."""
    posting = result.posting
    existing = session.get(Job, posting.id)
    if existing is not None:
        return existing
    now = utcnow_iso()
    job = Job(
        id=posting.id, source="manual_link", company=posting.company, title=posting.title,
        location=posting.location, url=posting.url or result.final_url,
        apply_url=posting.apply_url or result.final_url, ats=result.ats,
        description=posting.description, content_hash=posting.content_hash,
        meta_json=posting.model_dump_json(exclude={"description"}),
        state=JobState.NEW.value, fetched_at=now, updated_at=now,
    )  # fmt: skip
    session.add(job)
    session.flush()
    return job

"""Teamtailor public RSS feed: `https://{slug}.teamtailor.com/jobs.rss`.

Board = the subdomain. Companies that serve their careers site on their own domain cannot be
matched by host (only `*.teamtailor.com` links are recognised); add them by board name instead.
The feed has no per-job endpoint, so `get_job` finds the job in the list. XML from the network is
untrusted: a document with a DOCTYPE or ENTITY declaration is refused before parsing, which closes
entity-expansion ("billion laughs") attacks."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import UTC
from email.utils import parsedate_to_datetime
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

_HOST = re.compile(r"^(?P<slug>[a-z0-9][a-z0-9-]*)\.teamtailor\.com$")
_PATH = re.compile(r"^/(?:[a-z]{2}(?:-[A-Za-z]{2})?/)?jobs/(?P<id>\d+)(?:-|/|$)")
_ID = re.compile(r"/jobs/(\d+)(?:-|/|$)")
TT = "{https://teamtailor.com/locations}"
_UNSAFE = re.compile(rb"<!\s*(DOCTYPE|ENTITY)", re.I)


def _text(item: ET.Element, tag: str) -> str:
    el = item.find(tag)
    return (el.text or "").strip() if el is not None else ""


class TeamtailorAdapter(ListAdapter):
    ats = "teamtailor"

    def matches(self, url: str) -> bool:
        host = (urlparse(url).hostname or "").lower()
        return _HOST.match(host) is not None and host != "www.teamtailor.com"

    def parse_url(self, url: str) -> JobRef:
        u = urlparse(url)
        host = (u.hostname or "").lower()
        h, m = _HOST.match(host), _PATH.match(u.path)
        if h is None or m is None or h["slug"] == "www":
            raise UnsupportedUrl(f"not a Teamtailor job URL: {url}")
        return JobRef(ats=self.ats, board=h["slug"], job_id=m["id"])

    def _posting(self, board: str, item: ET.Element, company: str | None) -> JobPosting | None:
        link = _text(item, "link")
        m = _ID.search(urlparse(link).path)
        title = _text(item, "title")
        if m is None or not title:
            return None  # not a job entry
        locs: list[str] = []
        for loc in item.iter(f"{TT}location"):
            bits = [(loc.findtext(f"{TT}{k}") or "").strip() for k in ("name", "city", "country")]
            name = ", ".join(dict.fromkeys(b for b in bits if b))
            if name:
                locs.append(name)
        status = _text(item, "remoteStatus").lower()
        posted: str | None = None
        if _text(item, "pubDate"):
            try:
                d = parsedate_to_datetime(_text(item, "pubDate"))
                posted = d.astimezone(UTC).isoformat(timespec="seconds")
            except (TypeError, ValueError):
                posted = None
        dept = _text(item, f"{TT}department")
        return JobPosting(
            id=make_job_id(self.ats, board, m[1]),
            ats=self.ats,
            board=board,
            job_id=m[1],
            company=company or board,
            title=clean_text(title),
            location="; ".join(locs),
            remote=True if status in ("fully", "remote", "full") else None,
            url=link,
            apply_url=link,
            description=html_to_text(_text(item, "description")),
            posted_at=posted,
            departments=[dept] if dept else [],
        )

    def list_jobs(self, board: str, company: str | None = None) -> list[JobPosting]:
        validate_board(board)
        body = self._http.get_text(
            f"https://{board}.teamtailor.com/jobs.rss", accept="application/rss+xml,text/xml,*/*"
        )
        if _UNSAFE.search(body.encode("utf-8", errors="replace")):
            raise AdapterError(f"Teamtailor feed for {board} has a DOCTYPE/ENTITY: refused")
        try:
            root = ET.fromstring(body)  # noqa: S314  (DOCTYPE/ENTITY refused above)
        except ET.ParseError as e:
            raise AdapterError(f"Teamtailor feed for {board} is not valid XML") from e
        if root.tag != "rss":
            raise AdapterError(f"unexpected Teamtailor feed shape for {board}")
        items: list[Any] = list(root.iter("item"))
        return parse_items(items, lambda i: self._posting(board, i, company), board)

"""Freshteam public job widget: `GET https://{company}.freshteam.com/hire/widgets/jobs.json`.

The list carries the full HTML description, a branch id (resolved against the `branches` list that
comes with it), a role id (department) and a `remote` flag. It lists no pay."""

from __future__ import annotations

import re
from datetime import UTC, datetime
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
from applypilot.discovery.htmltext import html_to_text

_HOST = re.compile(r"^(?P<slug>[a-z0-9][a-z0-9-]*)\.freshteam\.com$")
_PATH = re.compile(r"^/jobs/(?P<id>[A-Za-z0-9_-]+)(?:/|$)")


def _iso(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="seconds")


class FreshteamAdapter(ListAdapter):
    ats = "freshteam"

    def matches(self, url: str) -> bool:
        return _HOST.match((urlparse(url).hostname or "").lower()) is not None

    def parse_url(self, url: str) -> JobRef:
        u = urlparse(url)
        h = _HOST.match((u.hostname or "").lower())
        m = _PATH.match(u.path)
        if h is None or m is None:
            raise UnsupportedUrl(f"not a Freshteam job URL: {url}")
        return JobRef(ats=self.ats, board=h["slug"], job_id=m["id"])

    def list_jobs(self, board: str, company: str | None = None) -> list[JobPosting]:
        validate_board(board)
        data = self._http.get_json(f"https://{board}.freshteam.com/hire/widgets/jobs.json")
        if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
            raise AdapterError(f"unexpected Freshteam list shape for {board}")
        branches = {
            b["id"]: b for b in data.get("branches") or [] if isinstance(b, dict) and "id" in b
        }
        roles = {
            r["id"]: r for r in data.get("job_roles") or [] if isinstance(r, dict) and "id" in r
        }

        def build(j: dict[str, Any]) -> JobPosting | None:
            code = j.get("unique_id")
            if not code or j.get("deleted"):
                return None
            br = branches.get(j.get("branch_id")) or {}
            loc = br.get("location") or ", ".join(
                x for x in (br.get("city"), br.get("state"), br.get("country_code")) if x
            )
            remote_loc = (j.get("preferred_remote_job_locations") or "").strip()
            if j.get("remote") and remote_loc and remote_loc not in loc:
                loc = "; ".join(x for x in (loc, remote_loc) if x)
            url = j.get("url") or f"https://{board}.freshteam.com/jobs/{code}"
            role = (roles.get(j.get("job_role_id")) or {}).get("name")
            return JobPosting(
                id=make_job_id(self.ats, board, str(code)),
                ats=self.ats,
                board=board,
                job_id=str(code),
                company=company or board,
                title=(j.get("title") or "").strip(),
                location=loc,
                remote=True if j.get("remote") is True else None,
                url=url,
                apply_url=url,
                description=html_to_text(j.get("description") or ""),
                posted_at=_iso(j.get("created_at")),
                departments=[role] if role else [],
            )

        return parse_items(data["jobs"], build, board)

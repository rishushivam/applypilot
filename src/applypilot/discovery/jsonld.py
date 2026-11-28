"""Read a schema.org JobPosting out of a page's `<script type="application/ld+json">` block.

Data only: the script is parsed as JSON, never executed. Used by the adapters whose list pages carry
no description (Jobvite, Trakstar)."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any

_LD = re.compile(
    r"<script[^>]+type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", re.S | re.I
)


def job_posting_ld(page: str) -> dict[str, Any] | None:
    """The first JobPosting object in the page, or None."""
    for m in _LD.finditer(page):
        try:
            data = json.loads(m[1], strict=False)
        except ValueError:
            continue
        for item in data if isinstance(data, list) else [data]:
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                return item
    return None


def ld_location(ld: dict[str, Any]) -> str:
    """'City, Region, Country' (several places joined by '; ') from jobLocation."""
    places = ld.get("jobLocation") or []
    out: list[str] = []
    for p in places if isinstance(places, list) else [places]:
        addr = p.get("address") if isinstance(p, dict) else None
        if isinstance(addr, dict):
            bits = [
                str(addr.get(k)).strip()
                for k in ("addressLocality", "addressRegion", "addressCountry")
                if isinstance(addr.get(k), str) and str(addr.get(k)).strip()
            ]
            if bits:
                out.append(", ".join(bits))
    return "; ".join(out)


def iso_date(value: Any) -> str | None:
    """'2026-10-09' (or a longer ISO string) to 'YYYY-MM-DDT00:00:00+00:00'; None if unusable."""
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        d = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=UTC)
    return d.astimezone(UTC).isoformat(timespec="seconds")

"""Rule filter: pure code, no LLM. Removes most listings before any model call."""

from __future__ import annotations

import re
from datetime import UTC, datetime

from pydantic import BaseModel

from applypilot.discovery.base import JobPosting
from applypilot.discovery.targets import SearchCriteria

# first match wins; a title with none of these words is "mid"
_LEVELS: list[tuple[str, re.Pattern[str]]] = [
    ("intern", re.compile(r"\b(intern|internship|trainee|apprentice)\b")),
    ("executive", re.compile(r"\b(chief|cto|ceo|cfo|coo|vp|vice president|president|head of)\b")),
    ("director", re.compile(r"\bdirector\b")),
    (
        "junior",
        re.compile(r"\b(junior|jr|associate|entry[- ]level|new grad|graduate|early career)\b"),
    ),
    ("manager", re.compile(r"\b(manager|mgr)\b")),
    ("lead", re.compile(r"\b(lead|team lead|tech lead)\b")),
    ("staff", re.compile(r"\b(staff|principal|distinguished)\b")),
    ("senior", re.compile(r"\b(senior|sr)\b")),
]
_COMPANY_SUFFIX = re.compile(r"\b(inc|llc|ltd|limited|corp|corporation|gmbh|plc|co)\b")


class FilterResult(BaseModel):
    keep: bool
    reasons: list[str] = []


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9+#]+", text.lower())


def _norm_company(name: str) -> str:
    return " ".join(_tokens(_COMPANY_SUFFIX.sub(" ", name.lower())))


def seniority_of(title: str) -> str:
    t = " ".join(_tokens(title))
    for level, pat in _LEVELS:
        if pat.search(t):
            return level
    return "mid"


def has_word(text: str, word: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(word.lower())}(?![a-z0-9])", text) is not None


def work_modes_of(p: JobPosting) -> set[str] | None:
    """The work modes a posting is compatible with, or None when it does not say. Boards differ:
    some say only "remote or not", so "not remote" can still be hybrid or on-site."""
    loc = p.location.lower()
    if re.search(r"\bhybrid\b", loc):
        return {"hybrid"}
    if p.remote is True or re.search(r"\bremote\b", loc):
        return {"remote"}
    if re.search(r"on[- ]?site|in[- ]office", loc):
        return {"onsite"}
    if p.remote is False:
        return {"hybrid", "onsite"}
    return None


def _role_matches(title: str, role: str) -> bool:
    t_tokens, r_tokens = _tokens(title), _tokens(role)
    if not r_tokens:
        return False
    joined = " " + " ".join(t_tokens) + " "
    return f" {' '.join(r_tokens)} " in joined or all(tok in t_tokens for tok in r_tokens)


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def filter_posting(p: JobPosting, c: SearchCriteria, now: datetime) -> FilterResult:
    reasons: list[str] = []

    if c.excluded_companies:
        banned = {_norm_company(x) for x in c.excluded_companies}
        if _norm_company(p.company) in banned:
            reasons.append(f"excluded company: {p.company}")

    if c.excluded_keywords:
        text = f"{p.title}\n{p.description}".lower()
        for kw in c.excluded_keywords:
            if has_word(text, kw):
                reasons.append(f"excluded keyword: {kw}")

    if c.excluded_title_keywords:
        title = p.title.lower()
        for kw in c.excluded_title_keywords:
            if has_word(title, kw):
                reasons.append(f"excluded title keyword: {kw}")

    if c.include_keywords:
        text = f"{p.title}\n{p.description}".lower()
        if not any(has_word(text, kw) for kw in c.include_keywords):
            reasons.append("mentions none of the wanted keywords")

    if c.roles and not any(_role_matches(p.title, r) for r in c.roles):
        reasons.append(f"title does not match target roles: {p.title}")

    if c.seniority:
        level = seniority_of(p.title)
        if level not in c.seniority:
            reasons.append(f"seniority {level} not in {c.seniority}")

    if c.locations and (p.location.strip() or p.remote is not None):
        loc = p.location.lower()
        wanted = [x.lower() for x in c.locations]
        ok = any(w in loc for w in wanted if w != "remote")
        if "remote" in wanted and (p.remote is True or "remote" in loc):
            ok = True
        if not ok:
            reasons.append(f"location not wanted: {p.location or 'unknown'}")

    if c.work_modes:
        modes = work_modes_of(p)
        if modes is not None and not modes & set(c.work_modes):
            reasons.append(f"work mode {'/'.join(sorted(modes))} not in {c.work_modes}")

    if c.max_posting_age_days is not None:
        posted = _parse_dt(p.posted_at)
        if posted is not None and (now - posted).days > c.max_posting_age_days:
            reasons.append(f"posting is {(now - posted).days} days old")

    if (
        c.min_salary is not None
        and c.salary_currency
        and p.salary_max is not None
        and (p.salary_currency or "").upper() == c.salary_currency.upper()
        and p.salary_max < c.min_salary
    ):
        reasons.append(f"listed salary {p.salary_max} below minimum {c.min_salary}")

    return FilterResult(keep=not reasons, reasons=reasons)

"""Why a job is (or is not) a match, in plain points, from facts that are really in the posting.

No model is called: each point comes from the stored score, the posting text and your own search
preferences and skills, so it costs nothing, cannot invent a reason, and is the same every time you
open the page. Colour follows the level the scorer chose (a dimension's own "flag" measures how
sure the model was, not how good the fit is)."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel

from applypilot.discovery.base import JobPosting
from applypilot.discovery.filters import _role_matches, has_word, seniority_of, work_modes_of
from applypilot.discovery.targets import SearchCriteria

Kind = Literal["match", "mismatch", "note"]
DIMENSIONS = {"role_fit": "Role fit", "seniority": "Seniority", "skills": "Skills"}
MAX_TERMS = 6


class Point(BaseModel):
    kind: Kind
    text: str


class Explanation(BaseModel):
    points: list[Point] = []
    headline_match: str = ""  # the single best reason, for the list
    headline_mismatch: str = ""  # the most important concern, for the list

    @property
    def mismatches(self) -> list[Point]:
        return [p for p in self.points if p.kind == "mismatch"]


def _match(text: str) -> Point:
    return Point(kind="match", text=text)


def _miss(text: str) -> Point:
    return Point(kind="mismatch", text=text)


def _note(text: str) -> Point:
    return Point(kind="note", text=text)


def _short(label: str) -> str:
    """ "Good match: the core work clearly overlaps ..." -> "Good match"."""
    return label.split(":", 1)[0].strip()


def _terms_in(text: str, terms: list[str]) -> list[str]:
    found: list[str] = []
    text = text.lower()  # has_word compares lowercase
    for t in terms:
        t = t.strip()
        if len(t) >= 2 and has_word(text, t) and t.lower() not in {f.lower() for f in found}:
            found.append(t)
    return found


def _model_points(detail: dict[str, Any]) -> list[Point]:
    out: list[Point] = []
    for d in detail.get("dimensions", []):
        name = DIMENSIONS.get(str(d.get("name")), str(d.get("name", "")).replace("_", " ").title())
        pos = float(d.get("position", 0.5))
        kind: Kind = "match" if pos >= 0.66 else "mismatch" if pos <= 0.34 else "note"
        out.append(Point(kind=kind, text=f"{name}: {_short(str(d.get('label', '')))}"))
    for b in detail.get("dealbreaker_details", []):
        if b.get("triggered"):
            out.append(Point(kind="mismatch", text=f"Dealbreaker: {b.get('text', '')}"))
    return out


def _rule_points(posting: JobPosting, search: SearchCriteria, skills: list[str]) -> list[Point]:
    """Points from your preferences and skills against the posting itself."""
    out: list[Point] = []
    if search.roles:
        hit = next((r for r in search.roles if _role_matches(posting.title, r)), None)
        out.append(
            _match(f"Title fits your target role '{hit}'")
            if hit
            else _miss("Title is not one of your target roles")
        )
    if search.seniority:
        level = seniority_of(posting.title)
        out.append(
            _match(f"Level looks like {level}, which you accept")
            if level in search.seniority
            else _miss(f"Level looks like {level}, outside {search.seniority}")
        )
    out += _location_points(posting, search)
    text = f"{posting.title}\n{posting.description}"
    if search.tech_stack:
        have = _terms_in(text, search.tech_stack)
        lack = [t for t in search.tech_stack if t.lower() not in {h.lower() for h in have}]
        if have:
            out.append(_match("Your preferred stack appears: " + ", ".join(have[:MAX_TERMS])))
        if lack:
            out.append(_note("Preferred but not mentioned: " + ", ".join(lack[:MAX_TERMS])))
    known = _terms_in(text, skills)
    if known:
        out.append(_match("Skills from your profile it mentions: " + ", ".join(known[:MAX_TERMS])))
    return out


def _location_points(posting: JobPosting, search: SearchCriteria) -> list[Point]:
    out: list[Point] = []
    if search.locations:
        loc = posting.location.lower()
        wanted = [w for w in search.locations if w.lower() != "remote" and w.lower() in loc]
        remote_ok = any(w.lower() == "remote" for w in search.locations) and (
            posting.remote is True or "remote" in loc
        )
        if wanted or remote_ok:
            out.append(_match(f"Location fits: {wanted[0] if wanted else 'remote'}"))
        elif not posting.location.strip():
            out.append(_note("The posting does not state a location"))
        else:
            out.append(_miss(f"Location is {posting.location}"))
    if search.work_modes:
        modes = work_modes_of(posting)
        if modes is None:
            out.append(_note("The posting does not say remote, hybrid or on-site"))
        elif modes & set(search.work_modes):
            out.append(_match(f"Work mode fits: {'/'.join(sorted(modes))}"))
        else:
            out.append(_miss(f"Work mode is {'/'.join(sorted(modes))}"))
    return out


def _pay_and_age_points(posting: JobPosting, search: SearchCriteria, now: datetime) -> list[Point]:
    out: list[Point] = []
    if search.min_salary is not None and search.salary_currency:
        top = posting.salary_max
        if top is None:
            out.append(_note("No salary listed"))
        elif (posting.salary_currency or "").upper() == search.salary_currency.upper():
            out.append(
                _miss(f"Listed pay tops out at {top:,}, below {search.min_salary:,}")
                if top < search.min_salary
                else _match(f"Listed pay reaches {top:,}")
            )
    if posting.posted_at:
        try:
            posted = datetime.fromisoformat(posting.posted_at.replace("Z", "+00:00"))
        except ValueError:
            return out
        posted = posted if posted.tzinfo else posted.replace(tzinfo=UTC)
        days = max((now - posted).days, 0)
        age = f"Posted {days} day{'s' if days != 1 else ''} ago"
        limit = search.max_posting_age_days
        out.append(_miss(age) if limit is not None and days > limit else _note(age))
    return out


def explain_job(
    posting: JobPosting,
    search: SearchCriteria,
    skills: list[str],
    score_detail: str | None = None,
    skip_reason: str | None = None,
    now: datetime | None = None,
) -> Explanation:
    """Points for one job. `score_detail` is the stored score's JSON (or None when unscored)."""
    try:
        detail = json.loads(score_detail) if score_detail else {}
    except ValueError:
        detail = {}
    points = _model_points(detail if isinstance(detail, dict) else {})
    points += _rule_points(posting, search, skills)
    points += _pay_and_age_points(posting, search, now or datetime.now(UTC))
    if skip_reason:
        points.append(_note("Filtered out: " + re.sub(r"^refilter: ", "", skip_reason)))
    best = next((p for p in points if p.kind == "match"), None)
    worst = next((p for p in points if p.kind == "mismatch"), None)
    return Explanation(
        points=points,
        headline_match=best.text if best else "",
        headline_mismatch=worst.text if worst else "",
    )

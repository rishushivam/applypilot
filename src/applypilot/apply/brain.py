"""Section-aware answers from your saved profile, for forms the extension scanned.

The mapper answers one question at a time. A work-history block ("Work Experience 2": Job Title,
Company, From, To, Role Description) is not one-at-a-time: the answer depends on WHICH job the
block is, and a bare "Month" only means something next to its "From" or "To". This reads those
blocks against the structured experience, education and projects in your profile.

Everything here is code over your saved profile: no model, nothing invented. A block with no
matching entry (a third job when the profile has two) gets no answer and is left to you."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from applypilot.profile.schema import Education, Profile, Project

Kind = Literal["text", "date", "month_part", "year_part", "bool"]
CONFIDENCE = 92  # copied from your own resume entry: high, but the entry itself may be stale

_EXP = re.compile(r"experience|employment|work history|job history|positions? held|\bjobs?\b", re.I)
_EDU = re.compile(r"education|academic|qualification|\bschool|\bdegree", re.I)
_PRJ = re.compile(r"\bprojects?\b", re.I)

_FROM = re.compile(r"\b(from|start(ed|ing)?|begin(ning)?|joined|joining)\b", re.I)
_TO = re.compile(r"\b(to|end(ed|ing)?|until|through|left|leaving|graduat\w*)\b", re.I)
_CURRENT = re.compile(r"currently|present|still (work|employ)|current (role|job|employer|position)")
_NOT_CURRENT = re.compile(r"title|company|employer name")
_DESC = re.compile(
    r"descri|responsib|dutie|achievement|summary|what did you do|about (the|your) role"
)
_MONTH = re.compile(r"\bmonth\b|\bmm\b", re.I)
_YEAR = re.compile(r"\byear\b|\byyyy\b", re.I)


@dataclass(frozen=True)
class BrainAnswer:
    value: str
    kind: Kind = "text"
    note: str = ""
    key: str = ""
    na: bool = False  # the question does not apply (e.g. "To" date of a current job)
    confidence: int = CONFIDENCE


def _words(label: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", label.lower()).strip()


def _index(section: str, position: int) -> int:
    """0-based entry number: the digit a heading ends with ("Work Experience 2"), else the order
    this heading appeared on the page."""
    m = re.search(r"(\d+)\s*$", section.strip())
    return max(int(m.group(1)) - 1, 0) if m else position


def _date_part(date: str, label: str) -> tuple[str, Kind]:
    """Whole date, or just its month / year when the form splits them into two controls."""
    year, _, month = date.partition("-")
    if _MONTH.search(label) and month:
        return str(int(month)), "month_part"
    if _YEAR.search(label):
        return year, "year_part"
    return date, "date"


class Brain:
    def __init__(self, profile: Profile) -> None:
        self._p = profile
        # most recent first, whatever order the profile lists them in
        self._exp = sorted(profile.experiences, key=lambda e: e.start, reverse=True)
        self._edu = sorted(profile.education, key=lambda e: e.end or e.start or "", reverse=True)
        self._prj = list(profile.projects)

    # ---- entry point -------------------------------------------------------------------------

    def answer(self, label: str, section: str, position: int = 0) -> BrainAnswer | None:
        """An answer for a question inside a repeated block, or None (the mapper handles it)."""
        if not section.strip():
            return None
        text = _words(label)
        if not text:
            return None
        idx = _index(section, position)
        if _EXP.search(section):
            return self._experience(text, idx)
        if _EDU.search(section):
            return self._education(text, idx)
        if _PRJ.search(section):
            return self._project(text, idx)
        return None

    # ---- work history ------------------------------------------------------------------------

    def _experience(self, text: str, idx: int) -> BrainAnswer | None:
        if idx >= len(self._exp):
            note = f"your profile has only {len(self._exp)} job(s): leave this block empty"
            return BrainAnswer("", note=note, na=True, confidence=0)
        e = self._exp[idx]
        key = f"experience[{e.id}]"
        if re.search(
            r"currently|present|still (work|employ)|current (role|job|employer|position)", text
        ) and not re.search(r"title|company|employer name", text):
            return BrainAnswer("true" if e.end is None else "false", "bool", key=key)
        if re.search(
            r"descri|responsib|dutie|achievement|summary|what did you do|about (the|your) role",
            text,
        ):
            body = "\n".join(b.text for b in e.bullets)
            return BrainAnswer(body, key=key, note="" if body else "no bullets saved for this job")
        if re.search(r"\b(job )?title\b|\brole\b|position|designation", text):
            return BrainAnswer(e.role, key=key)
        if re.search(r"company|employer|organi[sz]ation|business", text):
            return BrainAnswer(e.company, key=key)
        if re.search(r"location|city|where|place", text):
            return BrainAnswer(e.location or "", key=key) if e.location else None
        return self._dated(text, e.start, e.end, key, current=e.end is None)

    # ---- education ---------------------------------------------------------------------------

    def _education(self, text: str, idx: int) -> BrainAnswer | None:
        if idx >= len(self._edu):
            note = f"your profile has only {len(self._edu)} education entry(ies)"
            return BrainAnswer("", note=note, na=True, confidence=0)
        e: Education = self._edu[idx]
        key = f"education[{e.id}]"
        if re.search(r"school|university|college|institut", text):
            return BrainAnswer(e.institution, key=key)
        if re.search(r"field|major|discipline|speciali[sz]ation|branch|stream|subject", text):
            return BrainAnswer(e.field, key=key) if e.field else None
        if re.search(r"degree|qualification|level of education", text):
            return BrainAnswer(e.degree, key=key)
        if re.search(r"location|city|place", text):
            return BrainAnswer(e.place, key=key) if e.place else None
        if re.search(r"graduation year|year of (graduation|passing)|passing year", text) and e.end:
            return BrainAnswer(e.end[:4], "year_part", key=key)
        return self._dated(text, e.start or "", e.end, key, current=False)

    # ---- projects ----------------------------------------------------------------------------

    def _project(self, text: str, idx: int) -> BrainAnswer | None:
        if idx >= len(self._prj):
            note = f"your profile has only {len(self._prj)} project(s)"
            return BrainAnswer("", note=note, na=True, confidence=0)
        p: Project = self._prj[idx]
        key = f"project[{p.id}]"
        if re.search(r"descri|summary|about|what", text):
            body = p.description or "\n".join(b.text for b in p.bullets)
            return BrainAnswer(body, key=key) if body else None
        if re.search(r"name|title", text):
            return BrainAnswer(p.name, key=key)
        if re.search(r"link|url|website|repo", text):
            return BrainAnswer(p.link_url, key=key) if p.link_url else None
        if re.search(r"stack|technolog|tools|skills", text):
            return BrainAnswer(p.stack, key=key) if p.stack else None
        return None

    # ---- dates -------------------------------------------------------------------------------

    def _dated(
        self, text: str, start: str, end: str | None, key: str, current: bool
    ) -> BrainAnswer | None:
        is_from, is_to = bool(_FROM.search(text)), bool(_TO.search(text))
        if not (is_from or is_to) or is_from == is_to:
            return None  # a bare "Month" with no From/To next to it: never guess which
        if is_from:
            if not start:
                return None
            value, kind = _date_part(start, text)
            return BrainAnswer(value, kind, key=key)
        if end is None:
            return BrainAnswer("", "date", note="current role: no end date", key=key, na=current)
        value, kind = _date_part(end, text)
        return BrainAnswer(value, kind, key=key)


_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def _year_month(text: str) -> tuple[str, int | None]:
    """(year, month) found in a date as a page writes it: 11/2025, 2025-11, Nov 2025, November."""
    low = text.lower()
    year = re.search(r"\b(19|20)\d{2}\b", low)
    month: int | None = None
    for i, name in enumerate(_MONTHS, 1):
        if re.search(rf"\b{name}", low):
            month = i
            break
    if month is None:
        m = re.search(r"\b(0?[1-9]|1[0-2])\b", re.sub(r"\b(19|20)\d{2}\b", " ", low))
        month = int(m.group(1)) if m else None
    return (year.group(0) if year else "", month)


def same_value(kind: str, ours: str, page: str) -> bool:
    """Is what the page shows the same answer as ours? Dates compare by year and month, so
    "11/2025" and "2025-11" and "November 2025" agree; text ignores case, spacing, punctuation."""
    if kind == "bool":
        return (ours.strip().lower() == "true") == (
            page.strip().lower() in ("true", "yes", "on", "1")
        )
    if kind in ("date", "month_part", "year_part"):
        (oy, om), (py, pm) = _year_month(ours), _year_month(page)
        if kind == "year_part":
            return bool(oy) and oy == py
        if kind == "month_part":
            return om is not None and om == pm
        return bool(oy) and oy == py and (om is None or pm is None or om == pm)

    def norm(x: str) -> str:
        return re.sub(r"[^a-z0-9]+", " ", x.lower()).strip()

    return norm(ours) == norm(page)

"""field_memory: answers the user already approved for a question, reused on later forms.

Never holds a sensitive answer (those live only in FixedAnswers) and never an essay. A remembered
answer is used only if it is still valid for the field (a select's answer must still be an option).
"""

from __future__ import annotations

import hashlib
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from applypilot.apply.models import PlannedField
from applypilot.apply.sensitivity import classify
from applypilot.core.models import FieldMemory, utcnow_iso

REMEMBERED_SOURCES = ("mapper", "user", "field_memory")
MAX_REMEMBERED = 5000  # a page can not grow this table without bound

# an essay about ONE company or role must never travel to another application
ABOUT_THIS_JOB = re.compile(
    r"why .{0,40}(want|join|interest|apply|work (at|for|with))"
    r"|this (company|role|position|team|job)|our (team|company|mission)"
    r"|what (excites|attracts|draws)",
    re.I,
)
# the profile already answers these by rule: no need to learn them again
PROFILE_FIELD = re.compile(
    r"name|e-?mail|phone|mobile|address|linkedin|github|portfolio|website", re.I
)


def normalize_question(label: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", label.lower()).strip()


def question_hash(f: PlannedField) -> str:
    opts = sorted(o.label.strip().lower() for o in f.options)
    raw = "|".join([normalize_question(f.label), f.type, *opts])
    return hashlib.sha256(raw.encode()).hexdigest()


def lookup(session: Session, f: PlannedField) -> str | None:
    row = session.get(FieldMemory, question_hash(f))
    if row is None or row.sensitive:
        return None
    return row.answer


def touch(session: Session, f: PlannedField) -> None:
    row = session.get(FieldMemory, question_hash(f))
    if row is not None:
        row.last_used = utcnow_iso()


def remember(session: Session, fields: list[PlannedField]) -> int:
    """Store the approved, non-sensitive, non-essay answers. Returns how many were stored."""
    stored = 0
    for f in fields:
        if (
            f.sensitive
            or f.blank
            or f.source not in REMEMBERED_SOURCES
            or f.type in ("textarea", "file", "hidden")
        ):
            continue
        h = question_hash(f)
        row = session.get(FieldMemory, h)
        if row is None:
            session.add(
                FieldMemory(
                    question_hash=h,
                    normalized_question=normalize_question(f.label),
                    answer=f.value or "",
                    source=f.source,
                    sensitive=0,
                )
            )
        else:
            row.answer, row.source, row.last_used = f.value or "", f.source, utcnow_iso()
        stored += 1
    return stored


def remember_note(session: Session, f: PlannedField, answer: str) -> bool:
    """Keep a free-text answer the user wrote for exactly this question. The mapper never reuses
    these on its own (an essay can be about one company); the extension offers one back only as a
    suggestion, for the same question, to be read before it is used."""
    text = answer.strip()
    if f.sensitive or not text or f.type != "textarea":
        return False
    h = question_hash(f)
    row = session.get(FieldMemory, h)
    if row is None:
        session.add(
            FieldMemory(
                question_hash=h, normalized_question=normalize_question(f.label), answer=text,
                source="user_note", sensitive=0,
            )
        )  # fmt: skip
    else:
        row.answer, row.source, row.last_used = text, "user_note", utcnow_iso()
    return True


def learned(session: Session) -> list[FieldMemory]:
    """Everything remembered, newest use first."""
    return list(session.scalars(select(FieldMemory).order_by(FieldMemory.last_used.desc())))


def forget(session: Session, fragment: str) -> int:
    """Delete remembered answers whose question contains the words given. Returns how many."""
    needle = normalize_question(fragment)
    if not needle:
        return 0
    rows = [r for r in learned(session) if needle in r.normalized_question]
    for r in rows:
        session.delete(r)
    return len(rows)


def _employer_word(company: str) -> str:
    """The distinctive word of an employer: the name itself ("Acme"), or the registrable part of a
    site's host ("example" for careers.example.com). '' when there is nothing distinctive."""
    parts = company.lower().strip().split(".")
    word = parts[0] if len(parts) == 1 else parts[-2]
    return word if len(word) >= 4 else ""


def learnable(label: str, company: str = "") -> bool:
    """May an answer typed for this question be kept for other applications? Not a personal or
    legal one, not what the profile already knows, and nothing about one particular company."""
    if classify(label, False)[0] or PROFILE_FIELD.search(label) or ABOUT_THIS_JOB.search(label):
        return False
    word = _employer_word(company)
    return not (word and word in label.lower())


def trim(session: Session, keep: int = MAX_REMEMBERED) -> int:
    """Forget the least recently used answers beyond `keep`. Returns how many were dropped."""
    rows = learned(session)
    for row in rows[keep:]:
        session.delete(row)
    return max(len(rows) - keep, 0)

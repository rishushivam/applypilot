"""field_memory: answers the user already approved for a question, reused on later forms.

Never holds a sensitive answer (those live only in FixedAnswers) and never an essay. A remembered
answer is used only if it is still valid for the field (a select's answer must still be an option).
"""

from __future__ import annotations

import hashlib
import re

from sqlalchemy.orm import Session

from applypilot.apply.models import PlannedField
from applypilot.core.models import FieldMemory, utcnow_iso

REMEMBERED_SOURCES = ("mapper", "user", "field_memory")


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

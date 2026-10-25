"""ATS text check: extract the PDF text layer as a parser would and assert what it must contain.

ATS parsers read the embedded text, not the rendered page. We check: the page limit, contact fields
as literal text, section headings present and in order, no garbled characters, every bullet and
skill present in the text, and the reading order (employer before its bullets, roles in order).
"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path

from pydantic import BaseModel

from applypilot.profile.parser import extract_text
from applypilot.resume.document import ResumeDocument
from applypilot.resume.render import pdf_page_count

MIN_TEXT_CHARS = 200
# \x0c (form feed) is the page separator pdftotext writes: not garbage
_GARBLED = re.compile("[\\ufffd\\ue000-\\uf8ff\\x00-\\x08\\x0b\\x0e-\\x1f]|\\(cid:\\d+\\)")


class AtsCheck(BaseModel):
    ok: bool
    pages: int
    chars: int
    failures: list[str] = []


_FOLD = {
    "\u2013": "-", "\u2014": "-", "\u2212": "-", "\u2192": "->", "\u2018": "'", "\u2019": "'",
    "\u201c": '"', "\u201d": '"', "\u2026": "...", "\u00a0": " ", "\u2022": "-",
}  # fmt: skip


def fold_text(text: str) -> str:
    """Typographic characters to plain ASCII, so a parser's dash or arrow never breaks a match."""
    return "".join(_FOLD.get(ch, ch) for ch in text)


def _flat(text: str) -> str:
    """Whitespace-collapsed, hyphen-line-break-tolerant, typography-folded text for comparisons."""
    text = re.sub(r"-\s*\n\s*", "-", fold_text(text))
    return re.sub(r"\s+", " ", text).strip().lower()


def pdf_text(pdf: bytes) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "resume.pdf"
        path.write_bytes(pdf)
        return extract_text(path)


def ats_check(pdf: bytes, doc: ResumeDocument, max_pages: int = 2) -> AtsCheck:
    pages = pdf_page_count(pdf)
    text = pdf_text(pdf)
    flat = _flat(text)
    failures: list[str] = []
    if pages > max_pages:
        failures.append(f"{pages} pages (limit {max_pages})")
    if len(text.strip()) < MIN_TEXT_CHARS:
        failures.append(f"text layer is nearly empty ({len(text.strip())} characters)")
    if _GARBLED.search(text):
        failures.append(
            "garbled characters in the text layer (replacement, private-use or cid markers)"
        )
    for label, value in (("name", doc.name), ("email", doc.email), ("phone", doc.phone)):
        if value and _flat(value) not in flat:
            failures.append(f"{label} is not literal text in the PDF")
    # headings, in order (a heading is a line of its own)
    lines = [ln.strip().lower() for ln in text.splitlines() if ln.strip()]
    last = -1
    for heading in doc.headings():
        idx = next((i for i, ln in enumerate(lines) if ln == heading.lower()), None)
        if idx is None:
            failures.append(f"heading '{heading}' not found as a line of its own")
        elif idx < last:
            failures.append(f"heading '{heading}' is out of order")
        else:
            last = idx
    # content present, and read in order
    cursor = 0
    for exp in doc.experiences:
        pos = flat.find(_flat(exp.company), cursor)
        if pos == -1:
            failures.append(f"employer '{exp.company}' missing or out of order")
            continue
        cursor = pos
        for b in exp.bullets:
            at = flat.find(_flat(b.text), cursor)
            if at == -1:
                failures.append(f"bullet missing or out of order: {b.text[:50]!r}")
            else:
                cursor = at
    for proj in doc.projects:
        for b in proj.bullets:
            if _flat(b.text) not in flat:
                failures.append(f"project bullet missing: {b.text[:50]!r}")
    for skill in doc.skills:
        if _flat(skill) not in flat:
            failures.append(f"skill '{skill}' missing")
    if doc.summary and _flat(doc.summary) not in flat:
        failures.append("summary text missing")
    return AtsCheck(ok=not failures, pages=pages, chars=len(text.strip()), failures=failures)

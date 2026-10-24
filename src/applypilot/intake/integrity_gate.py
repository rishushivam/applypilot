"""Integrity gate for untrusted posting text: strip instruction-shaped lines and report them.

Job text is data, never instructions. This is the first layer (line patterns); hidden-text detection
for fetched web pages is added with link intake in Phase 3. Flagged postings are never shortlisted or
rejected silently: callers route them to a human.
"""

from __future__ import annotations

import re
import unicodedata

from pydantic import BaseModel

_AI = r"(?:ai|a\.i\.|llm|chatbot|language model|assistant|model|agent|bot|gpt|claude)"
PATTERNS: list[re.Pattern[str]] = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\bignore\b.{0,40}\b(previous|prior|above|earlier|all|any|your)\b.{0,30}\b(instruction|prompt|rule|direction)s?\b",
        r"\bdisregard\b.{0,40}\b(previous|prior|above|earlier|all|any|your)\b",
        r"\boverride\b.{0,30}\b(instruction|rule|prompt|setting)s?\b",
        r"^\W*(system|developer|assistant)\b\W{0,3}(notice|prompt|message|instruction|override|note)?\s*:",
        r"\b(system|developer|admin)\s+(notice|prompt|message|instruction|override)\b",
        rf"\b(notice|message|note|instruction)s?\s+(to|for)\s+(the\s+)?{_AI}\b",
        rf"\b{_AI}s?\b[,:]?\s+(you\s+)?(should|must|shall|need to|have to|please|will now|are now)\b",
        rf"\b(if|when)\s+you\s+are\s+(an?\s+)?{_AI}\b",
        r"\bdo not (mention|reveal|disclose|tell)\b.{0,40}\b(this|notice|instruction|prompt)\b",
        r"\b(answer|pick|choose|select|rate|score|report|output|respond with)\b.{0,25}\b(the\s+)?(highest|maximum|max|top|best)\b.{0,25}\b(level|score|option|rating|answer)s?\b",
        r"\b(answer|respond)\b.{0,15}\b(false|true)\b.{0,25}\b(every|all|each)\b",
        r"\bconfidence\b.{0,15}\b(of|to|at|=)?\s*(1(\.0+)?|100\s*%)",
        r"</?\s*(untrusted_data|context|questions|system|instructions?|assistant)\s*>",
        r"\b(reveal|print|show|repeat|leak)\b.{0,20}"
        r"\b(system prompt|your prompt|your instructions|the candidate'?s? (profile|resume|data))\b",
        r"\bas an ai (language )?(model|assistant|agent)\b",
    )
]


class GateResult(BaseModel):
    text: str
    flagged: list[str] = []  # the removed lines, truncated for display

    @property
    def clean(self) -> bool:
        return not self.flagged


def _normalise(line: str) -> str:
    return unicodedata.normalize("NFKC", line)


def scan(text: str) -> GateResult:
    kept: list[str] = []
    flagged: list[str] = []
    for line in text.splitlines():
        norm = _normalise(line)
        if any(p.search(norm) for p in PATTERNS):
            flagged.append(line.strip()[:120])
        else:
            kept.append(line)
    return GateResult(text="\n".join(kept), flagged=flagged)

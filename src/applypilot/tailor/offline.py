"""Offline relevance: no model, no network. Keyword overlap between each profile item and the job.

Crude but honest: it only decides WHICH existing profile bullets and skills to show and in what
order. The decision tier (`select` mode) judges relevance much better; use this for a resume with
no model call. Text stays verbatim and still goes through the provenance checker.
"""

from __future__ import annotations

import re
from datetime import date

from applypilot.discovery.base import JobPosting
from applypilot.profile.schema import Profile
from applypilot.scoring.scorer import sanitize_posting
from applypilot.tailor.select import Relevance, candidate_items

STOP = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "has",
        "have",
        "in",
        "into",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "that",
        "the",
        "their",
        "this",
        "to",
        "was",
        "were",
        "will",
        "with",
        "you",
        "your",
        "we",
        "our",
        "us",
        "they",
        "them",
        "can",
        "using",
        "use",
        "used",
        "built",
        "build",
        "design",
        "designed",
        "develop",
        "developed",
        "work",
        "worked",
        "working",
        "experience",
        "years",
        "year",
        "team",
        "teams",
        "role",
        "roles",
        "strong",
        "ability",
        "skills",
        "skill",
        "knowledge",
        "across",
        "new",
        "more",
        "most",
        "also",
        "etc",
        "per",
        "via",
        "over",
        "under",
    ]
)
_TOKEN = re.compile(r"[a-z][a-z0-9+#.]*")


def _terms(text: str) -> set[str]:
    out: set[str] = set()
    for tok in _TOKEN.findall(text.lower()):
        tok = tok.strip(".")
        if len(tok) >= 3 and tok not in STOP:
            out.add(tok[:-1] if tok.endswith("s") and len(tok) > 4 else tok)
    return out


def keyword_relevance(profile: Profile, posting: JobPosting, today: date) -> Relevance:
    safe, flagged = sanitize_posting(posting)  # injected lines never count as job requirements
    job = _terms(f"{safe.title} {safe.description}")
    levels: dict[str, int] = {}
    for key, text in candidate_items(profile, today).items():
        hits = len(_terms(text) & job)
        if key.startswith("skill:"):
            levels[key] = 2 if hits else 0  # a skill is relevant if the job names it
        else:
            levels[key] = 2 if hits >= 3 else 1 if hits >= 1 else 0
    return Relevance(
        levels=levels,
        backend="offline",
        model="keyword-overlap",
        cost_usd=0.0,
        integrity_flags=flagged,
    )

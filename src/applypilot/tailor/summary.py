"""Pick the user's own role-specific summary for a job, and prove it is grounded.

The summaries are written by the user (data/resume_extras.yaml). Choosing one is pure code: count
how many of its `focus` words the posting mentions (title words count triple). The text is only
used if the provenance checker finds every number, tool, proper noun and employer in it in the
saved profile. One rule is relaxed for text the USER wrote: naming a skill they only `list` (Java,
Kafka). That rule exists to stop a model from inventing hands-on claims; the user's own words are
their claim to make.
Anything else the checker reports skips the variant, and the code-built summary is used instead.
"""

from __future__ import annotations

import re
from datetime import date

from pydantic import BaseModel

from applypilot.profile.schema import Profile
from applypilot.resume.extras import SummaryVariant
from applypilot.scoring.profile_summary import years_of_experience
from applypilot.tailor.facts import DERIVED_YEARS, fact_map
from applypilot.tailor.models import TailoredResume
from applypilot.tailor.provenance import check_resume

MAX_LEN = 700
USER_OWN_RULE_RELAXED = "listed_skill_claim"


class SummaryChoice(BaseModel):
    name: str
    text: str
    source_ids: list[str]
    hits: int
    skipped: dict[str, str] = {}  # variant name -> why it was not used


def _words(text: str) -> str:
    return " " + re.sub(r"[^a-z0-9+#.]+", " ", text.lower()) + " "


def focus_hits(variant: SummaryVariant, title: str, description: str) -> int:
    """Distinct focus words found: 3 points in the title, 1 in the description."""
    t, d = _words(title), _words(description)
    score = 0
    for kw in variant.focus:
        k = _words(kw)
        score += 3 if k in t else 1 if k in d else 0
    return score


def citable_sources(profile: Profile, today: date) -> list[str]:
    """Every experience, project and bullet fact plus total years. Contact data is never cited."""
    return [
        k for k in fact_map(profile, today) if k == DERIVED_YEARS or k.startswith(("exp:", "proj:"))
    ]


def render_text(variant: SummaryVariant, profile: Profile, today: date) -> str:
    return variant.text.replace("{years}", str(years_of_experience(profile, today))).strip()


def choose_summary(
    variants: list[SummaryVariant],
    profile: Profile,
    base: TailoredResume,
    title: str,
    description: str,
    today: date,
) -> SummaryChoice | None:
    """The best grounded variant for this job, or None to keep the code-built summary."""
    if not variants:
        return None
    sources = citable_sources(profile, today)
    ranked = sorted(
        variants, key=lambda v: (-focus_hits(v, title, description), bool(v.focus) is False)
    )
    skipped: dict[str, str] = {}
    for v in ranked:
        hits = focus_hits(v, title, description)
        if v.focus and hits == 0:
            continue  # a focused variant that the posting never mentions
        text = render_text(v, profile, today)
        if not text or len(text) > MAX_LEN:
            skipped[v.name] = f"empty or longer than {MAX_LEN} characters"
            continue
        probe = base.model_copy(update={"summary": text, "summary_source_ids": sources})
        bad = [
            x
            for x in check_resume(probe, profile, today).violations
            if x.where == "summary" and x.kind != USER_OWN_RULE_RELAXED
        ]
        if bad:
            skipped[v.name] = "; ".join(f"{x.kind}: {x.detail}" for x in bad[:3])
            continue
        return SummaryChoice(name=v.name, text=text, source_ids=sources, hits=hits, skipped=skipped)
    return None

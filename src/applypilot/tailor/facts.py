"""The citable facts of a profile, as seen by the checker and (without contact data) by a model."""

from __future__ import annotations

import re
from datetime import date

from applypilot.profile.schema import Profile, slug
from applypilot.scoring.profile_summary import years_of_experience

DERIVED_YEARS = "derived:years"


def fact_map(profile: Profile, today: date) -> dict[str, str]:
    """Every fact key a resume may cite, including one derived fact: total years of experience."""
    facts = dict(profile.facts())
    facts[DERIVED_YEARS] = f"{years_of_experience(profile, today)} years of professional experience"
    return facts


def llm_visible_facts(profile: Profile, today: date) -> dict[str, str]:
    """What a text model may see: no name, email, phone, location or links."""
    return {
        k: v for k, v in fact_map(profile, today).items() if not k.startswith(("contact.", "link:"))
    }


def listed_only_skills(profile: Profile) -> dict[str, str]:
    """slug -> name for skills that are only 'listed' (in the skills section, tied to no role)."""
    return {
        slug(s.name): s.name
        for s in profile.skills
        if s.listed and not s.experience_ids and not s.project_ids
    }


_STOP = frozenset(
    re.split(
        r"\s+",
        "a an and are as at be by do does for from have how i in is it of on or our that the this "
        "to us we what when where which who why will with you your please describe tell about any "
        "can could would should my me more also than then they their there been being was were has "
        "had not",
    )
)
_EDUCATION_WORDS = frozenset(
    re.split(
        r"\s+",
        "education degree university college school study studies graduate graduated graduation "
        "qualification btech engineering academic",
    )
)


def _tokens(text: str) -> set[str]:
    out: set[str] = set()
    for t in re.findall(r"[a-z0-9+#.]{2,}", text.lower()):
        t = t.strip(".")
        if t and t not in _STOP:
            out.add(t[:-1] if len(t) > 3 and t.endswith("s") and not t.endswith("ss") else t)
    return out


def relevant_facts(
    facts: dict[str, str], question: str, job_text: str = "", max_bullets: int = 5
) -> dict[str, str]:
    """The few facts worth showing a model for ONE question, so it writes only from what matters.

    Bullets that share words with the question are ranked by that overlap (weight 3) plus overlap
    with the job text (weight 1), work before side projects. The best few are kept with the role or
    project line they belong to (so an employer named in the answer has its fact cited). Skills are
    shown only when the question names them,
    education only when the question is about it. When the question matches nothing (an open one
    like "Message for HR"), the two top bullets of the most recent role stand in; the job text alone
    never decides, so a side project is not picked just because the job says "platform".
    Everything else stays out: fewer tokens, and nothing irrelevant to be stretched into a claim."""
    q, j = _tokens(question), _tokens(job_text)
    bullets = [k for k in facts if k.startswith(("exp:", "proj:")) and k.count(":") >= 2]
    from_question = {k: len(_tokens(facts[k]) & q) for k in bullets}
    best: list[str] = []
    if any(
        from_question.values()
    ):  # the question itself points at some bullets: the job text ranks them
        scored = [
            (3 * from_question[k] + len(_tokens(facts[k]) & j), k.startswith("exp:"), -rank, k)
            for rank, k in enumerate(bullets)  # facts are listed most recent first
            if from_question[k]
        ]
        best = [k for *_rest, k in sorted(scored, reverse=True)][:max_bullets]
    else:  # an open question ("Message for HR"): the latest role speaks for the candidate
        latest = next((k.split(":")[1] for k in bullets if k.startswith("exp:")), None)
        best = [k for k in bullets if latest and k.startswith(f"exp:{latest}:")][:2]
    keep = set(best) | {k.rsplit(":", 1)[0] for k in best}
    if DERIVED_YEARS in facts:
        keep.add(DERIVED_YEARS)
    if q & _EDUCATION_WORDS:
        keep |= {k for k in facts if k.startswith("edu:")}
    for k, v in facts.items():  # a skill is offered only when the question names it
        if k.startswith("skill:") and _tokens(v) and _tokens(v) <= q:
            keep.add(k)
    return {k: v for k, v in facts.items() if k in keep}

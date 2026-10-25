"""Assemble a resume from existing profile text, ordered by relevance. Pure code."""

from __future__ import annotations

import re
from datetime import date

from applypilot.core.config import TailorConfig
from applypilot.profile.schema import Bullet, Profile, Skill, slug
from applypilot.scoring.profile_summary import years_of_experience
from applypilot.tailor.facts import DERIVED_YEARS, listed_only_skills
from applypilot.tailor.models import (
    TailoredBullet,
    TailoredExperience,
    TailoredProject,
    TailoredResume,
)

# A quantified outcome: 16x, 99.3%, 3K, 100K+, 6,100+, 3.4x. Used only to break relevance ties.
_METRIC = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?(?:[KkMm](?![A-Za-z])|x(?![A-Za-z])|%)?\+?")


def impact(text: str) -> int:
    """Distinct measurable results a bullet states. Pure code; never rewrites the bullet."""
    return len({m.group(0) for m in _METRIC.finditer(text)})


def _pick(
    bullets: list[Bullet], prefix: str, levels: dict[str, int], cap: int, floor: int, min_keep: int
) -> list[Bullet]:
    """Bullets at or above the relevance floor, best first, at most `cap`; at least `min_keep` are
    kept even if they score lower. Order: relevance, then the most measurable results, then profile
    order."""
    order = {b.id: i for i, b in enumerate(bullets)}
    ranked = sorted(
        bullets,
        key=lambda b: (-levels.get(f"{prefix}:{b.id}", 0), -impact(b.text), order[b.id]),
    )
    chosen = [b for b in ranked if levels.get(f"{prefix}:{b.id}", 0) >= floor][:cap]
    for b in ranked:
        if len(chosen) >= min(min_keep, len(bullets)):
            break
        if b not in chosen:
            chosen.append(b)
    return chosen


def _best(prefix_levels: dict[str, int], keys: list[str]) -> int:
    return max((prefix_levels.get(k, 0) for k in keys), default=0)


def assemble(
    profile: Profile, levels: dict[str, int], cfg: TailorConfig, today: date
) -> TailoredResume:
    experiences: list[TailoredExperience] = []
    for i, exp in enumerate(profile.experiences):
        cap = cfg.bullets_recent if i == 0 else cfg.bullets_other
        picked = _pick(
            exp.bullets, f"exp:{exp.id}", levels, cap, cfg.min_relevance, cfg.min_bullets
        )
        experiences.append(
            TailoredExperience(
                experience_id=exp.id,
                bullets=[
                    TailoredBullet(text=b.text, source_ids=[f"exp:{exp.id}:{b.id}"]) for b in picked
                ],
            )
        )
    ranked_projects = sorted(
        profile.projects,
        key=lambda p: -_best(levels, [f"proj:{p.id}:{b.id}" for b in p.bullets]),
    )
    projects: list[TailoredProject] = []
    for proj in ranked_projects[: cfg.projects_max]:
        keys = [f"proj:{proj.id}:{b.id}" for b in proj.bullets]
        if _best(levels, keys) < cfg.min_relevance:
            continue  # a project with nothing relevant is left out
        picked = _pick(
            proj.bullets, f"proj:{proj.id}", levels, cfg.project_bullets, cfg.min_relevance, 1
        )
        projects.append(
            TailoredProject(
                project_id=proj.id,
                bullets=[
                    TailoredBullet(text=b.text, source_ids=[f"proj:{proj.id}:{b.id}"])
                    for b in picked
                ],
            )
        )
    listed = listed_only_skills(profile)
    order = {slug(s.name): i for i, s in enumerate(profile.skills)}
    by_relevance = sorted(
        profile.skills,
        key=lambda s: (-levels.get(f"skill:{slug(s.name)}", 0), order[slug(s.name)]),
    )
    skills = [
        s for s in by_relevance if levels.get(f"skill:{slug(s.name)}", 0) >= cfg.min_relevance
    ][: cfg.skills_max]
    useful = min(6, cfg.skills_max, len(profile.skills))  # never above the cap
    if len(skills) < useful:  # keep the section useful on a poor match
        for s in by_relevance:
            if s not in skills and len(skills) < useful:
                skills.append(s)
    # prose may only name skills tied to real experience; listed-only ones stay in the skills list
    hands_on = [x for x in skills if slug(x.name) not in listed]
    summary, sources = build_summary(profile, hands_on[:4], today)
    return TailoredResume(
        summary=summary,
        summary_source_ids=sources,
        experiences=experiences,
        projects=projects,
        skills=[s.name for s in skills],
    )


def build_summary(profile: Profile, top_skills: list[Skill], today: date) -> tuple[str, list[str]]:
    """A summary made only of profile facts: latest role, total experience, employers, skills."""
    years = years_of_experience(profile, today)
    latest = profile.experiences[0] if profile.experiences else None
    sources = [DERIVED_YEARS]
    parts: list[str] = []
    if latest is not None:
        companies = ", ".join(e.company for e in profile.experiences[:3])
        parts.append(f"{latest.role} with {years} years of professional experience at {companies}.")
        sources += [f"exp:{e.id}" for e in profile.experiences[:3]]
    else:
        parts.append(f"{years} years of professional experience.")
    if top_skills:
        parts.append("Skills relevant to this role: " + ", ".join(s.name for s in top_skills) + ".")
        sources += [f"skill:{slug(s.name)}" for s in top_skills]
    return " ".join(parts), sources

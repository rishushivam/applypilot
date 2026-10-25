"""The citable facts of a profile, as seen by the checker and (without contact data) by a model."""

from __future__ import annotations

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

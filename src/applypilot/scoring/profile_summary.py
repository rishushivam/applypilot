"""Compact, privacy-minimal view of the profile for scoring. No contact details, no links."""

from __future__ import annotations

from datetime import date
from typing import Any

from applypilot.discovery.targets import SearchCriteria
from applypilot.profile.schema import Profile

MAX_BULLETS = 4
MAX_BULLET_CHARS = 160


def _start_index(d: str) -> int:
    y, _, m = d.partition("-")
    return int(y) * 12 + (int(m) - 1 if m else 0)


def _end_index(d: str | None, today: date) -> int:
    if d is None:
        return today.year * 12 + today.month - 1
    y, _, m = d.partition("-")
    return int(y) * 12 + (int(m) - 1 if m else 11)  # a bare year means the end of that year


def years_of_experience(profile: Profile, today: date) -> float:
    """Months covered by the union of all roles (overlaps counted once), in years."""
    spans = sorted((_start_index(e.start), _end_index(e.end, today)) for e in profile.experiences)
    total, cur_end = 0, -1
    for start, end in spans:
        if end < start:
            continue
        if start > cur_end:
            total += end - start + 1
            cur_end = end
        elif end > cur_end:
            total += end - cur_end
            cur_end = end
    return round(total / 12, 1)


def profile_summary(profile: Profile, today: date) -> dict[str, Any]:
    exp = [
        {
            "role": e.role,
            "company": e.company,
            "dates": f"{e.start} - {e.end or 'present'}",
            "highlights": [b.text[:MAX_BULLET_CHARS] for b in e.bullets[:MAX_BULLETS]],
        }
        for e in profile.experiences
    ]
    summary: dict[str, Any] = {
        "target_roles": profile.preferences.roles,
        "preferred_locations": profile.preferences.locations,
        "years_experience": years_of_experience(profile, today),
        "experience": exp,
        "skills": [s.name for s in profile.skills],
        "education": [f"{e.degree}, {e.institution}" for e in profile.education],
    }
    # only when the user set them: an unset preference must not change what the scorer is shown
    if profile.preferences.tech_stack:
        summary["preferred_tech"] = profile.preferences.tech_stack
    if profile.preferences.work_modes:
        summary["preferred_work_modes"] = profile.preferences.work_modes
    return summary


def effective_profile(profile: Profile, search: SearchCriteria) -> Profile:
    """targets.yaml wins for roles, places, tech and work mode when set; dealbreakers merge."""
    prefs = profile.preferences.model_copy(deep=True)
    if search.roles:
        prefs.roles = list(search.roles)
    if search.locations:
        prefs.locations = list(search.locations)
    if search.tech_stack:
        prefs.tech_stack = list(search.tech_stack)
    if search.work_modes:
        prefs.work_modes = list(search.work_modes)
    seen = {d.lower() for d in prefs.dealbreakers}
    prefs.dealbreakers = [
        *prefs.dealbreakers,
        *[d for d in search.dealbreakers if d.lower() not in seen],
    ]
    return profile.model_copy(update={"preferences": prefs})

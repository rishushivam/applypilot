"""Yes or No from structured fixed answers, so a question's wording never decides a legal answer.

- needs_sponsorship is a boolean: "Will you require sponsorship?" is its value.
- willing_to_relocate is a boolean.
- work authorization uses `authorized_countries`, the full list of countries you may work in: a
  question that names countries is Yes when every named country is on the list and No when a named
  country is not; a question that names none is judged by the country in the job's location. If no
  country can be found, nothing is answered (the field stays blank and red).
"""

from __future__ import annotations

import re

from applypilot.profile.fixed_answers import FixedAnswers

# canonical name -> aliases (lowercase); enough to recognise the countries ATS forms ask about
_COUNTRIES: dict[str, tuple[str, ...]] = {
    "united states": ("united states", "usa", "u.s.", "u.s.a", "us"),
    "united kingdom": ("united kingdom", "uk", "u.k.", "great britain", "england"),
    "india": ("india",),
    "canada": ("canada",),
    "germany": ("germany",),
    "france": ("france",),
    "ireland": ("ireland",),
    "netherlands": ("netherlands", "the netherlands"),
    "spain": ("spain",),
    "poland": ("poland",),
    "singapore": ("singapore",),
    "japan": ("japan",),
    "australia": ("australia",),
    "brazil": ("brazil",),
    "mexico": ("mexico",),
    "israel": ("israel",),
    "ukraine": ("ukraine",),
    "sweden": ("sweden",),
    "switzerland": ("switzerland",),
    "italy": ("italy",),
    "portugal": ("portugal",),
    "romania": ("romania",),
    "czech republic": ("czech republic", "czechia"),
    "united arab emirates": ("united arab emirates", "uae"),
    "south korea": ("south korea", "korea"),
    "china": ("china",),
    "new zealand": ("new zealand",),
    "argentina": ("argentina",),
    "colombia": ("colombia",),
    "philippines": ("philippines",),
    "indonesia": ("indonesia",),
    "turkey": ("turkey", "türkiye"),
    "south africa": ("south africa",),
    "denmark": ("denmark",),
    "norway": ("norway",),
    "finland": ("finland",),
    "belgium": ("belgium",),
    "austria": ("austria",),
    "hungary": ("hungary",),
    "bulgaria": ("bulgaria",),
    "greece": ("greece",),
}


def countries_in(text: str) -> set[str]:
    """Canonical names of the countries a text mentions, as whole words."""
    low = text.lower()
    found: set[str] = set()
    for canon, aliases in _COUNTRIES.items():
        for a in aliases:
            if re.search(rf"(?<![a-z0-9]){re.escape(a)}(?![a-z0-9])", low):
                found.add(canon)
    return found


def yes_no(kind: str, label: str, fixed: FixedAnswers, job_location: str = "") -> str | None:
    """ "Yes", "No" or None (cannot be derived). `kind` is the sensitivity kind name."""
    if kind == "sponsorship":
        return fixed.get("needs_sponsorship")
    if kind == "relocation":
        return fixed.get("willing_to_relocate")
    if kind == "work_authorization" and fixed.authorized_countries:
        mine: set[str] = set()
        for c in fixed.authorized_countries:
            mine |= countries_in(c) or {c.strip().lower()}
        named = countries_in(label) or countries_in(job_location)
        if not named:
            return None
        return "Yes" if named <= mine else "No"
    return None

"""A starter list of companies whose boards we can read, and suggestions from it.

The catalog (`catalog.yaml`, shipped with the app) holds only boards that were checked against the
live job-board APIs, with where each company hires. Suggestions rank it against YOUR search
preferences with plain rules, so each one comes with a reason you can read. Nothing here is fetched
at runtime and nothing is added to your targets without you pressing Add."""

from __future__ import annotations

import re
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

from applypilot.discovery.targets import SearchCriteria, Targets

CATALOG_PATH = Path(__file__).with_name("catalog.yaml")
INDIA = re.compile(
    r"india|bengaluru|bangalore|gurugram|gurgaon|delhi|noida|hyderabad|pune|mumbai|chennai|kolkata",
    re.I,
)
# a word in your roles / keywords / tech stack -> industries where that work is common
INDUSTRY_HINTS: dict[str, tuple[str, ...]] = {
    "payments": ("Fintech", "Payments"), "fintech": ("Fintech", "Payments"),
    "billing": ("Fintech", "Payments"), "ledger": ("Fintech", "Payments"),
    "data": ("Data", "Databases", "Analytics"), "database": ("Databases", "Data"),
    "analytics": ("Analytics", "Data"), "ai": ("AI",), "ml": ("AI",), "llm": ("AI",),
    "security": ("Security",), "infrastructure": ("Infrastructure", "Cloud", "Observability"),
    "platform": ("Infrastructure", "Developer tools", "Cloud"),
    "devops": ("Infrastructure", "Observability", "Cloud"),
    "sre": ("Observability", "Infrastructure"),
    "observability": ("Observability",), "developer": ("Developer tools",),
    "mobile": ("Consumer", "Social"), "ecommerce": ("E-commerce", "Marketplace"),
    "marketplace": ("Marketplace", "E-commerce"), "gaming": ("Gaming",),
}  # fmt: skip


class CatalogEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1)
    ats: str
    board: str
    region: str = "global"
    industry: str = ""
    hq: str = ""
    india: bool = False  # it had postings in India when the board was checked
    verified: str = ""  # the date the board was last checked against the live API

    @property
    def key(self) -> str:
        return f"{self.ats}:{self.board.lower()}:{self.region}"


class Suggestion(BaseModel):
    entry: CatalogEntry
    score: int
    why: list[str]


def load_catalog(path: Path = CATALOG_PATH) -> list[CatalogEntry]:
    raw = yaml.safe_load(path.read_text()) or {}
    return [CatalogEntry.model_validate(e) for e in raw.get("companies", [])]


def _words(criteria: SearchCriteria) -> list[str]:
    text = " ".join([*criteria.roles, *criteria.include_keywords, *criteria.tech_stack]).lower()
    return list(dict.fromkeys(re.findall(r"[a-z]+", text)))


def suggest(entries: list[CatalogEntry], targets: Targets, limit: int = 12) -> list[Suggestion]:
    """Companies not yet in `targets`, best fit first. Entries that fit nothing stay in catalog
    order after the ones that do, so a user with no preferences still sees a sensible list."""
    have = {c.key for c in targets.companies}
    names = {c.name.lower() for c in targets.companies}
    banned = {n.lower() for n in targets.search.excluded_companies}
    c = targets.search
    wants_india = any(INDIA.search(loc) for loc in c.locations)
    wants_remote = "remote" in c.work_modes or any(loc.lower() == "remote" for loc in c.locations)
    words = _words(c)
    out: list[Suggestion] = []
    for e in entries:
        if e.key in have or e.name.lower() in names or e.name.lower() in banned:
            continue
        score = 0
        why: list[str] = []
        if wants_india and e.india:
            score += 3
            why.append("hires in India")
        if wants_remote and e.hq == "Remote":
            score += 2
            why.append("remote-first")
        for w in words:
            if e.industry in INDUSTRY_HINTS.get(w, ()):
                score += 2
                why.append(f"{e.industry} fits '{w}'")
                break
        out.append(Suggestion(entry=e, score=score, why=why))
    ranked = sorted(enumerate(out), key=lambda t: (-t[1].score, t[0]))
    return [s for _i, s in ranked][:limit]

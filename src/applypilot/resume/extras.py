"""Resume extras: presentation facts the user writes once, rendered verbatim.

Headline, links, skill groups, achievements, project stacks and education places are things the
saved profile does not hold. They live in `data/resume_extras.yaml`, written only by the user, like
fixed_answers.yaml: a model never reads or writes them, and the code copies them into the resume as
they are. Skill groups only ARRANGE skills the tailored resume already shows (each must exist in the
profile and pass the provenance check); a group can never add a skill.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, field_validator


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LinkItem(_Strict):
    label: str
    url: str

    @field_validator("url")
    @classmethod
    def _web_or_contact_scheme(cls, v: str) -> str:
        if not v.startswith(("https://", "http://", "mailto:", "tel:")):
            raise ValueError(f"link must start with https://, http://, mailto: or tel: (got {v!r})")
        return v


class ProjectExtra(_Strict):
    stack: str | None = None  # e.g. "LangGraph, FastAPI, Next.js"
    link_label: str | None = None  # e.g. "Live"
    link_url: str | None = None


class SummaryVariant(_Strict):
    """A summary YOU wrote, picked when the job's title or text mentions one of `focus`.

    `{years}` is replaced by the years of experience computed from your profile. The text is checked
    by the provenance checker before use: every number, tool, proper noun and employer in it must
    exist in your saved profile, or the variant is skipped. An empty `focus` makes it the
    default."""

    name: str
    focus: list[str] = []
    text: str


class ResumeExtras(_Strict):
    summaries: list[SummaryVariant] = []  # role-specific summaries you wrote (see SummaryVariant)
    headline: str | None = None  # second line under the name, e.g. "Open to Remote & Relocation"
    links: list[LinkItem] = []  # shown in the contact line; replaces the profile's links when set
    skill_groups: dict[str, list[str]] = {}  # label -> profile skill names, in display order
    achievements: list[str] = []  # verbatim lines; **bold** and [text](https://url) are allowed
    bold_phrases: list[str] = []  # exact phrases to show in bold wherever they appear in a bullet
    projects: dict[str, ProjectExtra] = {}  # keyed by the project's name in the profile
    education_places: dict[str, str] = {}  # institution name in the profile -> "Prayagraj, India"

    @field_validator("headline", mode="before")
    @classmethod
    def _blank_is_none(cls, v: object) -> object:
        return None if isinstance(v, str) and not v.strip() else v

    @field_validator("achievements", "bold_phrases", mode="before")
    @classmethod
    def _drop_blank_lines(cls, v: object) -> object:
        if v is None:
            return []
        if isinstance(v, list):
            return [x for x in v if isinstance(x, str) and x.strip()]
        return v


def load_extras(path: Path) -> ResumeExtras:
    """A missing file is fine: the resume renders without extras."""
    if not path.exists():
        return ResumeExtras()
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if isinstance(raw, dict):
        raw = {k: v for k, v in raw.items() if v is not None}  # a bare `key:` means not set
    return ResumeExtras.model_validate(raw)

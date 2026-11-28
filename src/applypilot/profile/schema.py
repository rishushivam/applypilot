"""Profile: the only source of truth for resume content. FixedAnswers live elsewhere."""

from __future__ import annotations

import re
from typing import Annotated, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

_ID = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_DATE = re.compile(r"^\d{4}(-(0[1-9]|1[0-2]))?$")


def _check_id(v: str) -> str:
    if not _ID.match(v):
        raise ValueError(f"id {v!r} must be lowercase letters, digits, '_' or '-'")
    return v


def _check_date(v: str) -> str:
    if not _DATE.match(v):
        raise ValueError(f"date {v!r} must be YYYY or YYYY-MM")
    return v


Id = Annotated[str, AfterValidator(_check_id)]
PartialDate = Annotated[str, AfterValidator(_check_date)]
Text = Annotated[str, Field(min_length=1), AfterValidator(lambda s: s.strip() or _blank())]


def _blank() -> str:
    raise ValueError("text must not be blank")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Contact(_Strict):
    name: Text
    email: Text
    phone: str | None = None
    location: str | None = None


class Link(_Strict):
    label: Text
    url: Text


class Bullet(_Strict):
    id: Id
    text: Text


class Experience(_Strict):
    id: Id
    company: Text
    role: Text
    start: PartialDate
    end: PartialDate | None = None  # None means current
    location: str | None = None
    bullets: list[Bullet] = []

    @model_validator(mode="after")
    def _bullets_unique(self) -> Self:
        ids = [b.id for b in self.bullets]
        if len(ids) != len(set(ids)):
            raise ValueError(f"bullet ids must be unique within experience {self.id}")
        return self


class Project(_Strict):
    id: Id
    name: Text
    description: str | None = None
    stack: str | None = None  # "LangGraph, FastAPI": as the resume writes it, shown verbatim
    link_label: str | None = None  # "Live"
    link_url: str | None = None
    bullets: list[Bullet] = []

    @model_validator(mode="after")
    def _bullets_unique(self) -> Self:
        ids = [b.id for b in self.bullets]
        if len(ids) != len(set(ids)):
            raise ValueError(f"bullet ids must be unique within project {self.id}")
        return self


class Education(_Strict):
    id: Id
    institution: Text
    degree: Text
    field: str | None = None
    place: str | None = None  # "Prayagraj, India"
    start: PartialDate | None = None
    end: PartialDate | None = None


class Skill(_Strict):
    name: Text
    experience_ids: list[Id] = []
    project_ids: list[Id] = []
    # True = the candidate lists this skill in their own skills section without tying it to a role
    listed: bool = False

    @model_validator(mode="after")
    def _linked(self) -> Self:
        if not self.experience_ids and not self.project_ids and not self.listed:
            raise ValueError(
                f"skill {self.name!r} must be linked to an experience or project, or be listed"
            )
        return self


class Preferences(_Strict):
    roles: list[str] = []
    locations: list[str] = []
    salary_min: int | None = Field(default=None, ge=0)
    salary_max: int | None = Field(default=None, ge=0)
    salary_currency: str | None = None
    dealbreakers: list[str] = []
    # optional, and left out of the scorer's input unless set, so existing profiles score as before
    tech_stack: list[str] = []
    work_modes: list[str] = []

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if (
            self.salary_min is not None
            and self.salary_max is not None
            and self.salary_min > self.salary_max
        ):
            raise ValueError("salary_min must be <= salary_max")
        return self


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


class Profile(_Strict):
    contact: Contact
    links: list[Link] = []
    experiences: list[Experience] = []
    projects: list[Project] = []
    education: list[Education] = []
    skills: list[Skill] = []
    # the resume's own skill groups ("Languages": [...]); they only ARRANGE the skills above
    skill_groups: dict[str, list[str]] = {}
    achievements: list[str] = []  # verbatim lines from the resume, shown as written
    preferences: Preferences = Preferences()

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        for label, ids in (
            ("experience", [e.id for e in self.experiences]),
            ("project", [p.id for p in self.projects]),
            ("education", [e.id for e in self.education]),
        ):
            if len(ids) != len(set(ids)):
                raise ValueError(f"{label} ids must be unique")
        names = [slug(s.name) for s in self.skills]
        if len(names) != len(set(names)):
            raise ValueError("skill names must be unique")
        known = {s.name.lower() for s in self.skills}
        for label, names in self.skill_groups.items():
            for n in names:
                if n.lower() not in known:
                    raise ValueError(f"skill group {label!r} names {n!r}, which is not a skill")
        exp_ids = {e.id for e in self.experiences}
        proj_ids = {p.id for p in self.projects}
        for s in self.skills:
            for ref in s.experience_ids:
                if ref not in exp_ids:
                    raise ValueError(f"skill {s.name!r} references unknown experience {ref!r}")
            for ref in s.project_ids:
                if ref not in proj_ids:
                    raise ValueError(f"skill {s.name!r} references unknown project {ref!r}")
        return self

    def facts(self) -> dict[str, str]:
        """Every citable fact by stable fact key (Choice options and provenance source ids)."""
        f: dict[str, str] = {
            "contact.name": self.contact.name,
            "contact.email": self.contact.email,
        }
        if self.contact.phone:
            f["contact.phone"] = self.contact.phone
        if self.contact.location:
            f["contact.location"] = self.contact.location
        for link in self.links:
            f[f"link:{slug(link.label)}"] = link.url
        for e in self.experiences:
            f[f"exp:{e.id}"] = f"{e.role} at {e.company} ({e.start} - {e.end or 'present'})"
            for b in e.bullets:
                f[f"exp:{e.id}:{b.id}"] = b.text
        for p in self.projects:
            f[f"proj:{p.id}"] = p.name
            for b in p.bullets:
                f[f"proj:{p.id}:{b.id}"] = b.text
        for ed in self.education:
            f[f"edu:{ed.id}"] = f"{ed.degree}, {ed.institution}"
        for s in self.skills:
            f[f"skill:{slug(s.name)}"] = s.name
        return f

"""Targets file: which boards to watch and the hard filters on what to keep."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

AtsName = Literal[
    "greenhouse", "lever", "ashby", "workable", "smartrecruiters", "recruitee", "breezy",
    "pinpoint", "bamboohr", "teamtailor", "freshteam", "manatal", "rippling", "workday",
    "oracle", "zohorecruit", "jobvite", "trakstar",
]  # fmt: skip
WorkMode = Literal["remote", "hybrid", "onsite"]
SENIORITY_LEVELS = (
    "intern", "junior", "mid", "senior", "staff", "lead", "manager", "director", "executive",
)  # fmt: skip


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Company(_Strict):
    name: str = Field(min_length=1)
    ats: AtsName
    board: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
    region: Literal["global", "eu"] = "global"
    # descriptive and optional: nothing here changes what is fetched, except `enabled`
    industry: str = Field(default="", max_length=60)
    location: str = Field(default="", max_length=80)  # where it hires or is based, as free text
    careers_url: str = Field(default="", max_length=300)
    enabled: bool = True  # False: kept in the list but skipped by discovery
    note: str = Field(default="", max_length=200)

    @model_validator(mode="after")
    def _board_fits_the_platform(self) -> Company:
        """Workday/Oracle boards are `tenant.wdN.site` / `host.dc.site`: refuse a bad one early."""
        from applypilot.discovery.base import AdapterError

        try:
            if self.ats == "workday":
                from applypilot.discovery.workday import parse_board

                parse_board(self.board)
            elif self.ats == "oracle":
                from applypilot.discovery.oracle import parse_board as parse_oracle

                parse_oracle(self.board)
        except AdapterError as exc:
            raise ValueError(str(exc)) from exc
        return self

    @property
    def key(self) -> str:
        return company_key(self)


def company_key(c: Company) -> str:
    """Stable id of a board: `ats:board:region` (board compared case-insensitively)."""
    return f"{c.ats}:{c.board.lower()}:{c.region}"


def _clean_list(values: list[str]) -> list[str]:
    """Trimmed, no blanks, no repeats (case-insensitive), order kept: what a form posts."""
    out: list[str] = []
    for v in values:
        v = " ".join(v.split())
        if v and v.lower() not in {o.lower() for o in out}:
            out.append(v)
    return out


class SearchCriteria(_Strict):
    roles: list[str] = []
    locations: list[str] = []
    seniority: list[str] = []
    excluded_companies: list[str] = []
    excluded_keywords: list[str] = []  # dropped if found in the title or the description
    excluded_title_keywords: list[str] = []  # dropped only if found in the title
    dealbreakers: list[str] = []  # judged per job by the scorer (not keyword rules)
    max_posting_age_days: int | None = Field(default=None, ge=1)
    min_salary: int | None = Field(default=None, ge=0)
    salary_currency: str | None = None
    # remote / hybrid / onsite: applied only when a posting states its mode (unknown is kept)
    work_modes: list[WorkMode] = []
    # preferred technologies: a signal for scoring and for the match explanation, never a filter
    tech_stack: list[str] = []
    # a job must mention at least one of these (title or description); empty = any
    include_keywords: list[str] = []

    @field_validator(
        "roles", "locations", "excluded_companies", "excluded_keywords",
        "excluded_title_keywords", "dealbreakers", "tech_stack", "include_keywords",
    )  # fmt: skip
    @classmethod
    def _tidy(cls, v: list[str]) -> list[str]:
        return _clean_list(v)

    @field_validator("work_modes")
    @classmethod
    def _unique_modes(cls, v: list[str]) -> list[str]:
        return list(dict.fromkeys(v))

    @field_validator("seniority")
    @classmethod
    def _known_levels(cls, v: list[str]) -> list[str]:
        bad = [x for x in v if x.lower() not in SENIORITY_LEVELS]
        if bad:
            raise ValueError(f"unknown seniority {bad}; use {list(SENIORITY_LEVELS)}")
        return [x.lower() for x in v]


class Targets(_Strict):
    companies: list[Company] = []
    search: SearchCriteria = SearchCriteria()

    @field_validator("companies")
    @classmethod
    def _unique(cls, v: list[Company]) -> list[Company]:
        keys = [(c.ats, c.board.lower(), c.region) for c in v]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate company boards in targets")
        return v


class TargetsError(ValueError):
    """targets.yaml exists but cannot be used. The message says what to fix, without a traceback."""


def parse_targets(text: str) -> Targets:
    try:
        raw = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise TargetsError(f"not valid YAML: {str(exc).splitlines()[0][:160]}") from exc
    if not isinstance(raw, dict):
        raise TargetsError("the file must be a mapping with `companies` and `search`")
    try:
        return Targets.model_validate(raw)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first["loc"])
        raise TargetsError(f"{where or 'file'}: {first['msg']}") from exc


def load_targets(path: Path) -> Targets:
    if not path.exists():
        raise FileNotFoundError(
            f"{path} not found: copy data/targets.example.yaml to data/targets.yaml and edit it"
        )
    return parse_targets(path.read_text())

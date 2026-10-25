"""Targets file: which boards to watch and the hard filters on what to keep."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

AtsName = Literal["greenhouse", "lever", "ashby"]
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


def load_targets(path: Path) -> Targets:
    if not path.exists():
        raise FileNotFoundError(
            f"{path} not found: copy data/targets.example.yaml to data/targets.yaml and edit it"
        )
    return Targets.model_validate(yaml.safe_load(path.read_text()) or {})

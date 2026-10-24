"""FixedAnswers: sensitive and legal answers written only by the user, never by an LLM.

Stored in a separate file (not in profile_versions), never sent to any model, never logged.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, field_validator


class FixedAnswers(BaseModel):
    model_config = ConfigDict(extra="forbid")

    work_authorization: str | None = None
    needs_sponsorship: bool | None = None
    notice_period: str | None = None
    salary_expectation: str | None = None
    relocation: str | None = None
    demographics: dict[str, str] = {}
    extra: dict[str, str] = {}

    @field_validator("demographics", "extra", mode="before")
    @classmethod
    def _drop_blank(cls, v: object) -> object:
        """A copied-but-unfilled template has null values; treat those as not answered."""
        if v is None:
            return {}
        if isinstance(v, dict):
            return {k: val for k, val in v.items() if val is not None and str(val).strip() != ""}
        return v

    def keys(self) -> list[str]:
        out = [
            k
            for k in (
                "work_authorization",
                "needs_sponsorship",
                "notice_period",
                "salary_expectation",
                "relocation",
            )
            if getattr(self, k) is not None
        ]
        out += [f"demographics.{k}" for k in self.demographics]
        out += [f"extra.{k}" for k in self.extra]
        return out

    def sensitive_values(self) -> list[str]:
        """Every answered value, for the privacy guard that keeps them off third-party APIs."""
        return [v for k in self.keys() if (v := self.get(k))]

    def get(self, key: str) -> str | None:
        """Look up by canonical key, e.g. 'work_authorization' or 'demographics.gender'."""
        if key.startswith("demographics."):
            return self.demographics.get(key.removeprefix("demographics."))
        if key.startswith("extra."):
            return self.extra.get(key.removeprefix("extra."))
        if key not in {
            "work_authorization",
            "needs_sponsorship",
            "notice_period",
            "salary_expectation",
            "relocation",
        }:
            return None
        value = getattr(self, key)
        if value is None:
            return None
        if isinstance(value, bool):
            return "Yes" if value else "No"
        return str(value)

    def __repr__(self) -> str:
        return f"FixedAnswers(keys={self.keys()})"

    __str__ = __repr__


def load_fixed_answers(path: Path) -> FixedAnswers:
    if not path.exists():
        return FixedAnswers()
    return FixedAnswers.model_validate(yaml.safe_load(path.read_text()) or {})

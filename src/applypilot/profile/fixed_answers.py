"""FixedAnswers: sensitive and legal answers written only by the user, never by an LLM.

Stored in a separate file (not in profile_versions), never sent to any model, never logged.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, field_validator

CORE_KEYS = (
    "work_authorization",
    "needs_sponsorship",
    "notice_period",
    "salary_expectation",
    "relocation",
)
# optional structured companions of the free-text answers (yes/no derived by code, never by wording)
STRUCTURED_KEYS = ("authorized_countries", "willing_to_relocate")
# optional self-identification keys from the template; leaving one blank means "decline"
DEMOGRAPHIC_KEYS = (
    "gender",
    "race_ethnicity",
    "hispanic_latino",
    "veteran_status",
    "disability_status",
    "sexual_orientation",
    "transgender",
    "pronouns",
)


class FixedAnswers(BaseModel):
    """Blank or whitespace-only text counts as NOT answered everywhere (keys, get, values), so the
    form field stays blank and red instead of being filled with an empty or invisible answer."""

    model_config = ConfigDict(extra="forbid")

    work_authorization: str | None = None
    needs_sponsorship: bool | None = None
    notice_period: str | None = None
    salary_expectation: str | None = None
    relocation: str | None = None
    # structured companions, so a yes/no question never depends on free-text wording
    authorized_countries: list[str] = []  # every country you may work in, without sponsorship
    willing_to_relocate: bool | None = None
    demographics: dict[str, str] = {}
    extra: dict[str, str] = {}

    @field_validator(
        "work_authorization", "notice_period", "salary_expectation", "relocation", mode="before"
    )
    @classmethod
    def _blank_is_unanswered(cls, v: object) -> object:
        if isinstance(v, bool):  # YAML turns an unquoted Yes/No into a boolean
            return "Yes" if v else "No"
        if isinstance(v, str):
            return v.strip() or None
        return v

    @field_validator("authorized_countries", mode="before")
    @classmethod
    def _countries(cls, v: object) -> object:
        if v is None:
            return []
        if isinstance(v, str):  # "India, Germany" is fine too
            v = v.split(",")
        if isinstance(v, list):
            return [str(x).strip() for x in v if x is not None and str(x).strip()]
        return v

    @field_validator("demographics", "extra", mode="before")
    @classmethod
    def _drop_blank(cls, v: object) -> object:
        """A copied-but-unfilled template has null values; treat those as not answered."""
        if v is None:
            return {}
        if isinstance(v, dict):
            return {
                k: str(val).strip() for k, val in v.items() if val is not None and str(val).strip()
            }
        return v

    def keys(self) -> list[str]:
        out = [k for k in CORE_KEYS if getattr(self, k) is not None]
        out += [k for k in STRUCTURED_KEYS if self.get(k) is not None]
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
        if key == "authorized_countries":
            return ", ".join(self.authorized_countries) or None
        if key not in CORE_KEYS and key != "willing_to_relocate":
            return None
        value = getattr(self, key)
        if value is None:
            return None
        if isinstance(value, bool):
            return "Yes" if value else "No"
        return str(value).strip() or None

    def unanswered(self) -> tuple[list[str], list[str]]:
        """(core keys not answered, optional demographic keys not answered). Names, never values.

        An unanswered core key leaves its form field blank and red for the user to fill.
        """
        answered = set(self.keys())
        core = [k for k in CORE_KEYS if k not in answered]
        optional = [
            f"demographics.{k}" for k in DEMOGRAPHIC_KEYS if f"demographics.{k}" not in answered
        ]
        return core, optional

    def __repr__(self) -> str:
        return f"FixedAnswers(keys={self.keys()})"

    __str__ = __repr__


def load_fixed_answers(path: Path) -> FixedAnswers:
    if not path.exists():
        return FixedAnswers()
    return FixedAnswers.model_validate(yaml.safe_load(path.read_text()) or {})

"""What the tailor produces. Contact details, company names, titles and dates are never part of it:
code renders those from the saved profile, so a model cannot alter them."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TailoredBullet(_Strict):
    text: str = Field(min_length=1, max_length=500)
    source_ids: list[str] = Field(
        min_length=1
    )  # fact keys of the profile bullets/facts it comes from


class TailoredExperience(_Strict):
    experience_id: str
    bullets: list[TailoredBullet]


class TailoredProject(_Strict):
    project_id: str
    bullets: list[TailoredBullet]


class TailoredResume(_Strict):
    summary: str = Field(min_length=1, max_length=700)
    summary_source_ids: list[str] = Field(min_length=1)
    experiences: list[TailoredExperience]
    projects: list[TailoredProject] = []
    skills: list[str] = []  # names that must exist in the profile

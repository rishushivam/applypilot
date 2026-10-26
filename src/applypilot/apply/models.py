"""The review package: everything the user approves, and the hash that binds approval to it."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from applypilot.discovery.base import FieldType, FormOption, FormSchema

Flag = Literal["green", "yellow", "red"]
Source = Literal[
    "profile",
    "fixed_answers",
    "field_memory",
    "mapper",
    "essay_draft",
    "resume",
    "user",
    "page",
    "agent",
    "none",
]


class PlannedField(BaseModel):
    """One form field with the answer we intend to put in it, where it came from and how sure."""

    name: str
    label: str
    type: FieldType
    required: bool = False
    section: str = "application"
    sensitive: bool = False
    options: list[FormOption] = []
    value: str | None = None  # None: left blank
    source: Source = "none"
    flag: Flag = "red"
    key: str | None = None  # the fixed-answer key, fact key or option that supplied it (names only)
    prefilled: bool = False  # the page itself shows a value we did not plan (default, autofill)
    upload: str | None = None  # a file YOU attached to this field (path on this machine)
    upload_sha256: str | None = None  # its bytes, bound by the approval hash
    note: str = ""

    @property
    def blank(self) -> bool:
        return not (self.value or "").strip()


class ReviewPackage(BaseModel):
    job_id: str
    company: str = ""
    title: str = ""
    apply_url: str
    job_url: str = ""
    score: int | None = None
    score_bucket: str | None = None
    resume_path: str = ""
    resume_sha256: str = ""
    schema_signature: str = ""
    fields: list[PlannedField] = Field(default_factory=list)
    warnings: list[str] = []
    screenshots: list[str] = []  # not part of the hash: pictures of the form, for the reviewer
    observed: dict[str, str] = {}  # what the page showed after filling (not part of the hash)

    def blocking_reds(self) -> list[PlannedField]:
        """Fields that stop approval: required ones that are blank or red, and any field the page
        pre-fills with a value nobody planned (it would be sent as it is)."""
        return [
            f for f in self.fields if f.prefilled or (f.required and (f.blank or f.flag == "red"))
        ]

    def counts(self) -> dict[str, int]:
        out = {"green": 0, "yellow": 0, "red": 0}
        for f in self.fields:
            out[f.flag] += 1
        return out


def schema_signature(schema: FormSchema) -> str:
    """Hash of the ordered field names, labels, types and options: changes when the form changes."""
    parts = [
        [f.name, f.label, f.type, f.required, [[o.label, o.value] for o in f.options]]
        for f in schema.fields
    ]
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()[:24]


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def package_hash(pkg: ReviewPackage) -> str:
    """What approval binds to: the job and page, the resume bytes, the form and every field with
    its answer, source, flag and options (anything that decides what is filled or whether the
    package may be approved). Only evidence is left out: screenshots, notes, warnings, the score
    and what the page showed."""
    body = {
        "job_id": pkg.job_id,
        "apply_url": pkg.apply_url,
        "resume_sha256": pkg.resume_sha256,
        "schema_signature": pkg.schema_signature,
        "fields": [
            {
                "name": f.name,
                "label": f.label,
                "type": f.type,
                "required": f.required,
                "section": f.section,
                "sensitive": f.sensitive,
                "options": [[o.label, o.value] for o in f.options],
                "value": f.value or "",
                "source": f.source,
                "flag": f.flag,
                "key": f.key,
                "prefilled": f.prefilled,
                # only when a file was attached, so packages built before this keep their hash
                **({"upload": f.upload_sha256} if f.upload_sha256 else {}),
            }
            for f in pkg.fields
        ],
    }
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()

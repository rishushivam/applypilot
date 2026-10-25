"""Shared fixtures for the apply tests: a saved profile and fixed answers, a stub for the board API,
a scripted driver, and a database with one tailored job ready to be filled."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any

import httpx
from test_tailor import PROFILE

from applypilot.apply.browser import Blocked, FillReport, SubmitReport
from applypilot.apply.models import PlannedField
from applypilot.core.db import make_engine, make_session_factory, session_scope, sqlite_url, upgrade
from applypilot.core.models import Job, Resume
from applypilot.discovery.base import JobPosting
from applypilot.profile.fixed_answers import FixedAnswers

ROOT = Path(__file__).resolve().parents[1]
TODAY = date(2026, 10, 25)
STRIPE = json.loads((ROOT / "tests/fixtures/ats/greenhouse_job_questions.json").read_text())

FIXED = FixedAnswers(
    work_authorization="Yes",
    needs_sponsorship=False,
    notice_period="30 days",
    salary_expectation="4000000 INR",
    relocation="Yes",
    demographics={
        "gender": "Male",
        "race_ethnicity": "Decline To Self Identify",
        "veteran_status": "I am not a protected veteran",
    },
)


class LocalJson:
    """Stands in for `Http` when the board API is the local fake site."""

    def get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        return httpx.get(url, params=params, timeout=10).json()


def make_factory(tmp_path: Path):  # type: ignore[no-untyped-def]
    url = sqlite_url(tmp_path / "t.sqlite")
    upgrade(url)
    return make_session_factory(make_engine(url))


def add_tailored_job(
    factory: Any, tmp_path: Path, apply_url: str, job_id: str = "greenhouse:acme:1001",
    pdf: bytes = b"%PDF-1.4 resume bytes",
) -> Path:  # fmt: skip
    pdf_path = tmp_path / "resume.pdf"
    pdf_path.write_bytes(pdf)
    _ats, board, number = job_id.split(":")
    p = JobPosting(
        id=job_id, ats="greenhouse", board=board, job_id=number,
        company="Acme", title="Backend Engineer", url=apply_url, apply_url=apply_url,
        description="Build services.",
    )  # fmt: skip
    with session_scope(factory) as s:
        s.add(
            Job(
                id=job_id, source="manual_link", company="Acme", title="Backend Engineer",
                url=apply_url, apply_url=apply_url, ats="greenhouse", description="Build services.",
                meta_json=p.model_dump_json(exclude={"description"}), state="tailored",
            )
        )  # fmt: skip
        s.add(Resume(job_id=job_id, pdf_path=str(pdf_path)))
    return pdf_path


class FakeDriver:
    """A scripted FormDriver. `observed` defaults to echoing every planned value back."""

    def __init__(
        self,
        block: Blocked | None = None,
        fail: dict[str, str] | None = None,
        shown: dict[str, str] | None = None,
        confirmed: bool = True,
        click_error: BaseException | None = None,
        missing: list[str] | None = None,
        unplanned: list[dict[str, str]] | None = None,
    ) -> None:
        self.block, self.fail, self.shown = block, fail or {}, shown or {}
        self.confirmed, self.click_error, self.missing = confirmed, click_error, missing or []
        self.unplanned = unplanned or []
        self.schema_to_read: Any = None
        self.fingerprint = "fp-test"
        self.events: list[str] = []
        self.resume_paths: list[Path | None] = []
        self.url = ""

    # context manager + driver in one object
    def __enter__(self) -> FakeDriver:
        return self

    def __exit__(self, *_a: object) -> None:
        return None

    def open(self, url: str) -> None:
        self.events.append("open")
        self.url = url
        if self.block is not None:
            raise self.block

    def fill(self, fields: list[PlannedField], resume_path: Path | None) -> FillReport:
        self.events.append("fill")
        observed = {
            f.name: self.shown.get(f.name, f.value or "")
            for f in fields
            if not f.blank and f.name not in self.fail and f.name not in self.missing
        }
        for f in fields:  # what the page itself shows in a field we planned to leave blank
            if f.blank and f.name in self.shown:
                observed[f.name] = self.shown[f.name]
        self.resume_paths.append(resume_path)
        return FillReport(
            observed=observed, failed=self.fail, missing=self.missing, unplanned=self.unplanned
        )

    def screenshot(self, path: Path) -> None:
        self.events.append("screenshot")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"png")

    def read_form_schema(self, ats: str, board: str, job_id: str) -> Any:
        if self.schema_to_read is None:
            raise NotImplementedError
        return self.schema_to_read

    def form_fingerprint(self) -> str:
        return self.fingerprint

    def click_submit(self) -> SubmitReport:
        self.events.append("click")
        if self.click_error is not None:
            raise self.click_error
        return SubmitReport(
            clicked=True, confirmed=self.confirmed, detail="fake", final_url=self.url
        )

    def final_url(self) -> str:
        return self.url


def driver_factory(driver: FakeDriver) -> Callable[[], Any]:
    @contextmanager
    def open_driver() -> Iterator[FakeDriver]:
        yield driver

    return open_driver


__all__ = [
    "FIXED", "PROFILE", "STRIPE", "TODAY", "FakeDriver", "LocalJson", "add_tailored_job",
    "driver_factory", "make_factory",
]  # fmt: skip

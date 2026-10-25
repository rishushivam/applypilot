"""The 20 forms recorded live from Lever and Ashby (sanitized): the reader and the mapper must handle
every one of them. Fill and submit are exercised live and on the local fake boards."""

from pathlib import Path
from typing import Any

import pytest
from helpers_apply import FIXED, PROFILE, TODAY, add_tailored_job, make_factory

from applypilot.apply import service
from applypilot.apply.browser import FormBrowser
from applypilot.apply.snapshot import check_snapshots, serve_dir
from applypilot.core.db import session_scope
from applypilot.core.models import Job
from applypilot.core.paths import detect_chrome
from applypilot.discovery.base import FormSchema

pytestmark = pytest.mark.skipif(detect_chrome() is None, reason="needs Chrome")
ROOT = Path(__file__).resolve().parents[1] / "fixtures" / "forms"
FILES = sorted(ROOT.glob("*.html"))


class NoApi:
    def get_form_schema(self, ref: Any) -> FormSchema:
        return FormSchema(ats="x", board="b", job_id="1", readable=False, note="none")


class Shared:
    def __init__(self, b: FormBrowser) -> None:
        self.b = b

    def __enter__(self) -> FormBrowser:
        return self.b

    def __exit__(self, *a: object) -> None:
        return None


@pytest.fixture(scope="module")
def site():  # type: ignore[no-untyped-def]
    with serve_dir(ROOT) as base:
        yield base


@pytest.fixture(scope="module")
def browser(tmp_path_factory: pytest.TempPathFactory):  # type: ignore[no-untyped-def]
    with FormBrowser(tmp_path_factory.mktemp("p"), allow_local=True) as b:
        yield Shared(b)


def test_there_are_ten_lever_and_ten_ashby_snapshots() -> None:
    assert len([f for f in FILES if f.name.startswith("lever_")]) >= 10
    assert len([f for f in FILES if f.name.startswith("ashby_")]) >= 10


def test_every_snapshot_reads_back_to_its_saved_schema() -> None:
    bad = [r for r in check_snapshots(ROOT) if not r.ok]
    assert not bad, [(r.name, r.detail) for r in bad]


@pytest.mark.parametrize("html", FILES, ids=lambda p: p.stem)
def test_each_form_is_read_and_mapped_without_a_wrong_or_sensitive_guess(
    html: Path, site: str, browser: Shared, tmp_path: Path
) -> None:
    ats = html.name.split("_")[0]
    jid = f"{ats}:acme:{abs(hash(html.stem)) % 10**6}"
    factory = make_factory(tmp_path)
    add_tailored_job(factory, tmp_path, f"{site}/{html.name}", job_id=jid)
    with session_scope(factory) as s:
        job = s.get(Job, jid)
        assert job is not None
        job.ats = ats
    with session_scope(factory) as s:
        res = service.prepare_application(
            s, jid, profile=PROFILE, fixed=FIXED, today=TODAY, adapter=NoApi(),  # type: ignore[arg-type]
            open_driver=lambda: browser, shots_dir=tmp_path / "shots",
        )  # fmt: skip
    assert res.state in ("awaiting_review", "manual"), res.reason
    if res.state == "manual":
        return  # e.g. a captcha-protected form: stopping with a reason is the correct outcome
    with session_scope(factory) as s:
        pkg = service.load_package(service.latest_application(s, jid))  # type: ignore[arg-type]
    for f in pkg.fields:
        if f.sensitive and f.value:
            assert f.source == "fixed_answers", (f.label, f.source)
        if f.label.lower().startswith(("by selecting", "i agree", "i consent")):
            assert not f.value, f"consent answered by code: {f.label}"
    resume = next((f for f in pkg.fields if f.type == "file"), None)
    assert resume is not None and resume.value

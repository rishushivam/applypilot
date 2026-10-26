"""Stage 3: real Chrome against local Lever-style and Ashby-style pages, prepare -> approve -> submit."""

from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fake_boards import FakeBoard
from helpers_apply import FIXED, PROFILE, TODAY, add_tailored_job, make_factory

from applypilot.apply import service
from applypilot.apply.browser import FormBrowser
from applypilot.apply.models import package_hash
from applypilot.core.db import session_scope
from applypilot.core.models import Job
from applypilot.core.paths import detect_chrome
from applypilot.discovery.base import FormSchema

pytestmark = pytest.mark.skipif(detect_chrome() is None, reason="needs Chrome")


class NoApi:
    def get_form_schema(self, ref: Any) -> FormSchema:
        return FormSchema(ats="x", board="b", job_id="1", readable=False, note="no public schema")


class Shared:
    def __init__(self, b: FormBrowser) -> None:
        self.b = b

    def __enter__(self) -> FormBrowser:
        return self.b

    def __exit__(self, *a: object) -> None:
        return None


@pytest.fixture(scope="module")
def browser(tmp_path_factory: pytest.TempPathFactory):  # type: ignore[no-untyped-def]
    with FormBrowser(tmp_path_factory.mktemp("profile"), allow_local=True) as b:
        yield Shared(b)


def prepare(kind: str, board: FakeBoard, tmp: Path, browser: Shared) -> tuple[Any, str]:
    jid = f"{kind}:acme:1"
    factory = make_factory(tmp)
    add_tailored_job(factory, tmp, board.apply_url, job_id=jid)
    with session_scope(factory) as s:
        job = s.get(Job, jid)
        assert job is not None
        job.ats = kind
    with session_scope(factory) as s:
        res = service.prepare_application(
            s, jid, profile=PROFILE, fixed=FIXED, today=TODAY, adapter=NoApi(),  # type: ignore[arg-type]
            open_driver=lambda: browser, shots_dir=tmp / "shots",
        )  # fmt: skip
    assert res.state in ("awaiting_review", "manual"), res.reason
    return factory, jid


def fix_reds_and_approve(factory: Any, jid: str) -> None:
    with session_scope(factory) as s:
        pkg = service.load_package(service.latest_application(s, jid))  # type: ignore[arg-type]
        for f in pkg.blocking_reds():
            service.set_answer(s, jid, f.name, "Because the work is interesting.")
    with session_scope(factory) as s:
        pkg = service.load_package(service.latest_application(s, jid))  # type: ignore[arg-type]
        assert not pkg.blocking_reds()
        service.approve(s, jid, package_hash(pkg))


def do_submit(factory: Any, jid: str, tmp: Path, browser: Shared, dry_run: bool) -> Any:
    with session_scope(factory) as s:
        return service.submit(
            s, jid, open_driver=lambda: browser, shots_dir=tmp / "shots",
            dry_run=dry_run, daily_cap=3, today=date.today(),
        )  # fmt: skip


@pytest.mark.parametrize("kind", ["lever", "ashby"])
def test_dry_run_fills_and_reads_back_but_sends_nothing(
    kind: str, browser: Shared, tmp_path: Path
) -> None:
    with FakeBoard(kind) as board:
        factory, jid = prepare(kind, board, tmp_path, browser)
        fix_reds_and_approve(factory, jid)
        do_submit(factory, jid, tmp_path, browser, dry_run=True)
        assert board.posts == []


@pytest.mark.parametrize("kind", ["lever", "ashby"])
def test_a_real_submit_sends_one_post_with_the_approved_values_and_the_resume(
    kind: str, browser: Shared, tmp_path: Path
) -> None:
    with FakeBoard(kind) as board:
        factory, jid = prepare(kind, board, tmp_path, browser)
        fix_reds_and_approve(factory, jid)
        res = do_submit(factory, jid, tmp_path, browser, dry_run=False)
        assert len(board.posts) == 1
        post = board.posts[0]
        assert post["files"], "the resume must be uploaded"
        name = "name" if kind == "lever" else "_systemfield_name"
        email = "email" if kind == "lever" else "_systemfield_email"
        assert post["fields"][name] == "Jane Roe" and post["fields"][email] == "jane@roe.example"
        assert res is not None
        with session_scope(factory) as s:
            job = s.get(Job, jid)
            assert job is not None and job.state == "submitted"


def test_sensitive_answers_come_only_from_fixed_answers(browser: Shared, tmp_path: Path) -> None:
    with FakeBoard("ashby") as board:
        factory, jid = prepare("ashby", board, tmp_path, browser)
        with session_scope(factory) as s:
            pkg = service.load_package(service.latest_application(s, jid))  # type: ignore[arg-type]
        auth = next(f for f in pkg.fields if f.name == "auth")
        assert auth.sensitive and auth.value == "Yes" and auth.source == "fixed_answers"


def test_a_second_submit_of_the_same_job_is_refused(browser: Shared, tmp_path: Path) -> None:
    with FakeBoard("lever") as board:
        factory, jid = prepare("lever", board, tmp_path, browser)
        fix_reds_and_approve(factory, jid)
        do_submit(factory, jid, tmp_path, browser, dry_run=False)
        with pytest.raises(Exception):  # noqa: B017, PT011 - any refusal is the point
            do_submit(factory, jid, tmp_path, browser, dry_run=False)
        assert len(board.posts) == 1


def test_a_form_without_a_form_element_and_with_yes_no_buttons_fills_and_submits(
    browser: Shared, tmp_path: Path
) -> None:
    with FakeBoard("ashby_js") as board:
        factory, jid = prepare("ashby", board, tmp_path, browser)
        with session_scope(factory) as s:
            pkg = service.load_package(service.latest_application(s, jid))  # type: ignore[arg-type]
        sp = next(f for f in pkg.fields if f.name == "sp1")
        assert sp.sensitive and sp.value == "No" and sp.source == "fixed_answers"
        fix_reds_and_approve(factory, jid)
        do_submit(factory, jid, tmp_path, browser, dry_run=False)
        assert len(board.posts) == 1
        post = board.posts[0]
        assert post["fields"]["sp1"] == "no" and post["fields"]["_systemfield_name"] == "Jane Roe"
        assert post["files"]


def test_the_handoff_panel_lists_open_questions_fills_drafts_rescans_and_records(
    browser: Shared, tmp_path: Path
) -> None:
    from applypilot.apply.handoff_ui import HandoffPanel, install

    with FakeBoard("lever") as board:
        factory, jid = prepare("lever", board, tmp_path, browser)
        with session_scope(factory) as s:
            pkg = service.load_package(service.latest_application(s, jid))  # type: ignore[arg-type]
        driver = browser.b
        drafted: list[tuple[str, str]] = []

        def draft(field: Any, instruction: str) -> str:
            drafted.append((field.name, instruction))
            return "A grounded draft."

        panel = HandoffPanel(driver, pkg.fields, draft, "Acme", "Backend Engineer")
        driver.open(board.apply_url)
        install(panel, driver.page)
        page = driver.page
        page.wait_for_selector("text=ApplyPilot", state="attached")

        def call(op: str, **payload: Any) -> Any:
            """Run a panel request the way the panel does: the page awaits, the main loop pumps."""
            page.evaluate(
                "([o, p]) => { window.__r = null; window.__apRun(o, p).then(r => { window.__r = r; }); }",
                [op, payload],
            )
            for _ in range(200):
                panel.pump()
                got = page.evaluate("() => window.__r")
                if got is not None:
                    return got
                page.wait_for_timeout(50)
            raise AssertionError(f"no answer for {op}")

        state = call("state")
        names = {r["name"]: r for r in state["rows"]}
        assert "cards[x][field0]" in names and names["cards[x][field0]"]["ai"] is True
        assert all(r["name"] != "name" for r in state["rows"])  # filled fields are not listed
        gender = names.get("eeo[gender]")
        assert gender is None or (gender["sensitive"] and gender["ai"] is False)
        res = call("draft", name="cards[x][field0]", instruction="keep it short")
        assert res == {"ok": True, "text": "A grounded draft."}
        assert drafted == [("cards[x][field0]", "keep it short")]
        assert call("draft", name="eeo[gender]", instruction="")["ok"] is False or gender is None
        filled = call("fill", name="cards[x][field0]", value="A grounded draft.")
        assert filled["ok"] and filled["shown"] == "A grounded draft."
        assert page.input_value('[name="cards[x][field0]"]') == "A grounded draft."
        assert call("fill", name="nope", value="x")["ok"] is False
        page.evaluate(  # the page grows a new question, as a country choice does on Lever
            "() => { const l = document.createElement('label'); l.setAttribute('for', 'extra1');"
            " l.textContent = 'Anything else?'; const i = document.createElement('input');"
            " i.id = 'extra1'; i.name = 'extra1'; const f = document.querySelector('form');"
            " f.insertBefore(l, f.firstChild); f.insertBefore(i, f.firstChild); }"
        )
        again = call("rescan")
        assert any(r["name"] == "extra1" for r in again["rows"])
        assert call("done", answer="yes") == {"ok": True} and panel.result == "yes"
        assert board.posts == []  # the panel never submits


def test_a_file_you_attach_is_bound_by_the_approval_and_sent_with_the_form(
    browser: Shared, tmp_path: Path
) -> None:
    from applypilot.apply.models import file_sha256

    with FakeBoard("lever") as board:
        factory, jid = prepare("lever", board, tmp_path, browser)
        letter = b"%PDF-1.4 my cover letter"
        uploads = tmp_path / "uploads"
        with session_scope(factory) as s:
            service.set_upload(s, jid, "cover", "My Letter (final).pdf", letter, uploads)
            pkg = service.load_package(service.latest_application(s, jid))  # type: ignore[arg-type]
        cover = next(f for f in pkg.fields if f.name == "cover")
        assert cover.value == "My Letter _final_.pdf" and cover.source == "user"
        assert cover.upload_sha256 == file_sha256(Path(cover.upload or ""))
        fix_reds_and_approve(factory, jid)
        # the file changing after approval is refused, nothing is sent
        Path(cover.upload or "").write_bytes(b"something else")
        with pytest.raises(service.SubmitRefused, match="changed or is missing"):
            do_submit(factory, jid, tmp_path, browser, dry_run=False)
        assert board.posts == []
        Path(cover.upload or "").write_bytes(letter)
        do_submit(factory, jid, tmp_path, browser, dry_run=False)
        assert len(board.posts) == 1
        assert board.posts[0]["filenames"]["cover"] == "My Letter _final_.pdf"
        assert "resume" in board.posts[0]["files"]


def test_attaching_files_is_checked(tmp_path: Path) -> None:
    from applypilot.apply.service import ApplyError, check_upload, clean_upload_name

    assert clean_upload_name("../../etc/passwd") == "passwd"
    assert clean_upload_name("C:\\docs\\cv final.pdf") == "cv final.pdf"
    with pytest.raises(ApplyError, match="allowed files"):
        check_upload("run.exe", b"x")
    with pytest.raises(ApplyError, match="empty"):
        check_upload("a.pdf", b"")
    with pytest.raises(ApplyError, match="larger"):
        check_upload("a.pdf", b"x" * 5_000_001)


def test_the_handoff_panel_can_attach_a_file_to_an_optional_file_field(
    browser: Shared, tmp_path: Path
) -> None:
    import base64

    from applypilot.apply.handoff_ui import HandoffPanel

    with FakeBoard("lever") as board:
        factory, jid = prepare("lever", board, tmp_path, browser)
        with session_scope(factory) as s:
            pkg = service.load_package(service.latest_application(s, jid))  # type: ignore[arg-type]
        driver = browser.b
        panel = HandoffPanel(driver, pkg.fields, None, "Acme", "Eng", uploads_dir=tmp_path / "up")
        driver.open(board.apply_url)
        assert any(r["name"] == "cover" and r["type"] == "file" for r in panel.state()["rows"])
        res = panel.upload("cover", "notes.txt", base64.b64encode(b"hello").decode())
        assert res == {"ok": True, "shown": "notes.txt"}
        assert panel.upload("resume", "x.pdf", "AAAA")["ok"] is False  # not an open file field

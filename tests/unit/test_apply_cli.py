import shutil
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from helpers_apply import FIXED, PROFILE, STRIPE, FakeDriver, driver_factory
from helpers_pdf import FakeRenderer
from sqlalchemy import select
from test_apply_service import Adapter, schema
from typer.testing import CliRunner

from applypilot import cli_apply
from applypilot.apply import service
from applypilot.apply.browser import Blocked
from applypilot.apply.mapper import NONE_OPTION
from applypilot.cli import app
from applypilot.cli_common import load, session_factory
from applypilot.core.config import DecisionConfig
from applypilot.core.db import session_scope
from applypilot.core.models import Application, Event, Job, Score
from applypilot.discovery.base import Http
from applypilot.llm.decision import Answer, DecisionClient, ScoreQuestion
from applypilot.llm.fake_decision import FakeDecisionClient
from applypilot.profile.parser import save_profile
from applypilot.scoring.scorer import ScoreResult

ROOT = Path(__file__).resolve().parents[2]
runner = CliRunner()
GH = {
    **STRIPE,
    "id": 555,
    "title": "Staff Engineer",
    "company_name": "Acme",
    "content": "&lt;p&gt;Build things.&lt;/p&gt;",
}
COMPANY_PAGE = '<html><title>Staff Engineer</title><body><iframe src="https://boards.greenhouse.io/embed/job_app?for=acme&token=555"></iframe></body></html>'
JID = "greenhouse:acme:555"


def intake_http(pages: dict[str, tuple[int, str]] | None = None) -> Http:
    table = pages or {}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "boards-api.greenhouse.io":
            return httpx.Response(200, json=GH)
        status, body = table.get(f"{req.url.host}{req.url.path}", (404, "nope"))
        return httpx.Response(status, text=body, headers={"content-type": "text/html"})

    return Http(
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        allowed_hosts=None,
        allow_http=True,
        resolver=lambda h: ["93.184.216.34"],
        retries=0,
        sleep=lambda s: None,
    )


class Scorer:
    def score(self, posting: Any, job_id: Any = None) -> ScoreResult:
        return ScoreResult(
            score=41,
            bucket="reject",
            reasons=["not a fit on paper"],
            dealbreakers=[],
            dimensions=[],
            confidence=0.8,
            backend="fallback",
            model="m",
            cost_usd=0.001,
            latency_ms=1.0,
        )


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    cfg = tmp_path / "config.yaml"
    shutil.copy(ROOT / "config.groq.example.yaml", cfg)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "fixed_answers.yaml").write_text(
        yaml.safe_dump(
            {
                "work_authorization": "Yes", "needs_sponsorship": False, "notice_period": "30 days",
                "salary_expectation": "40 LPA", "relocation": "Yes",
                "demographics": {"gender": "Male", "race_ethnicity": "Decline To Self Identify", "veteran_status": "I am not a protected veteran"},
            }
        )
    )  # fmt: skip
    monkeypatch.chdir(tmp_path)
    loaded = load(cfg)
    factory = session_factory(loaded)
    with session_scope(factory) as s:
        save_profile(s, PROFILE, confirmed=True)
    driver = FakeDriver()
    monkeypatch.setattr(
        cli_apply, "_http", lambda: intake_http({"www.acme.com/careers": (200, COMPANY_PAGE)})
    )
    monkeypatch.setattr(cli_apply, "_adapter", lambda *a: Adapter(schema()))
    monkeypatch.setattr(cli_apply, "_driver_factory", lambda loaded, headed: driver_factory(driver))
    monkeypatch.setattr(cli_apply, "_renderer", lambda loaded: FakeRenderer(200))
    monkeypatch.setattr(cli_apply, "_make_scorer", lambda *a, **k: Scorer())

    def responder(task: Any, qs: Any) -> list[Answer]:
        out: list[Answer] = []
        for q in qs:
            if isinstance(q, ScoreQuestion):  # tailoring relevance: everything highly relevant
                out.append(
                    Answer(
                        id=q.id,
                        kind="score",
                        value=q.rubric[-1],
                        probabilities={q.rubric[-1]: 1.0},
                        confidence=0.95,
                    )
                )
            else:  # field mapping: "the profile does not say"
                out.append(
                    Answer(
                        id=q.id,
                        kind="choice",
                        value=NONE_OPTION,
                        probabilities={NONE_OPTION: 1.0},
                        confidence=0.95,
                    )
                )
        return out

    dc = DecisionClient(
        DecisionConfig(backend="fallback"), fallback=FakeDecisionClient(responder=responder)
    )
    monkeypatch.setattr(cli_apply, "_build_decisions", lambda *a, **k: dc)
    return {"cfg": str(cfg), "factory": factory, "driver": driver, "root": tmp_path}


def run(env: dict[str, Any], *args: str) -> Any:
    return runner.invoke(app, [*args, "--config", env["cfg"]])


def job_state(env: dict[str, Any], jid: str = JID) -> str:
    with session_scope(env["factory"]) as s:
        return s.get(Job, jid).state  # type: ignore[union-attr]


def package_hash_of(env: dict[str, Any]) -> str:
    with session_scope(env["factory"]) as s:
        return service.latest_application(s, JID).package_hash  # type: ignore[union-attr]


def test_apply_a_pasted_company_link_runs_the_whole_pipeline_to_awaiting_review(
    env: dict[str, Any],
) -> None:
    r = run(env, "apply", "https://www.acme.com/careers?gh_jid=555", "--no-essays")
    assert r.exit_code == 0, r.output
    assert "ATS: greenhouse" in r.output and "advisory score 41 (reject)" in r.output
    assert (
        "PACKAGE HASH:" in r.output
        and "[RED   ]" in r.output
        and "Country of residence" in r.output
    )
    assert "need your input before you can approve: q_country" in r.output
    assert job_state(env) == "awaiting_review"
    assert "click" not in env["driver"].events  # apply never submits
    with session_scope(env["factory"]) as s:
        assert (
            s.scalars(select(Score)).one().bucket == "reject"
        )  # advisory: it did not skip the job
        trail = [
            e.to_state
            for e in s.scalars(select(Event).where(Event.job_id == JID).order_by(Event.id))
        ]
    assert trail == ["scored", "shortlisted", "tailoring", "tailored", "filling", "awaiting_review"]
    assert Path(service.load_package(_app(env)).resume_path).read_bytes().startswith(b"%PDF")


def _app(env: dict[str, Any]) -> Application:
    with session_scope(env["factory"]) as s:
        return service.latest_application(s, JID)  # type: ignore[return-value]


def test_apply_with_a_greenhouse_board_link_and_no_score(env: dict[str, Any]) -> None:
    r = run(
        env,
        "apply",
        "https://boards.greenhouse.io/acme/jobs/555",
        "--no-score",
        "--no-essays",
        "--offline",
    )
    assert r.exit_code == 0, r.output
    with session_scope(env["factory"]) as s:
        assert s.scalars(select(Score)).first() is None
        assert s.get(Job, JID).source == "manual_link"  # type: ignore[union-attr]
    assert job_state(env) == "awaiting_review"


def test_a_scoring_failure_never_blocks_a_pasted_link(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*a: Any, **k: Any) -> Any:
        raise RuntimeError("no provider")

    monkeypatch.setattr(cli_apply, "_make_scorer", broken)
    r = run(env, "apply", "https://boards.greenhouse.io/acme/jobs/555", "--no-essays")
    assert r.exit_code == 0 and "no score" in r.output
    assert job_state(env) == "awaiting_review"


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("https://jobs.lever.co/acme/abc", "Lever"),
        ("https://acme.wd5.myworkdayjobs.com/x", "Workday"),
        ("https://acme.icims.com/jobs/1", "no filler"),
    ],
)
def test_unsupported_links_end_as_manual_with_a_reason_and_fill_nothing(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, url: str, reason: str
) -> None:
    host, _, path = url.removeprefix("https://").partition("/")
    monkeypatch.setattr(
        cli_apply,
        "_http",
        lambda: intake_http(
            {f"{host}/{path}": (200, "<html><title>Engineer</title><body>Job</body></html>")}
        ),
    )
    r = run(env, "apply", url)
    assert r.exit_code == cli_apply.MANUAL_EXIT and "MANUAL:" in r.output and reason in r.output
    assert env["driver"].events == []
    with session_scope(env["factory"]) as s:
        job = s.scalars(select(Job)).one()
        assert job.state == "manual" and job.source == "manual_link"


@pytest.mark.parametrize(
    "url",
    [
        "ftp://x/y",
        "http://127.0.0.1:9/x",
        "http://localhost/x",
        "https://user:pw@acme.com/x",
        "http://169.254.169.254/",
    ],
)
def test_dangerous_links_are_refused_with_exit_2_and_no_job_is_created(
    env: dict[str, Any], url: str
) -> None:
    r = run(env, "apply", url)
    assert r.exit_code == 2 and "Refused" in r.output
    with session_scope(env["factory"]) as s:
        assert s.scalars(select(Job)).first() is None


def test_a_captcha_during_filling_leaves_the_job_manual_with_drafts(env: dict[str, Any]) -> None:
    env["driver"].block = Blocked("captcha", "challenge showing")
    r = run(env, "apply", "https://boards.greenhouse.io/acme/jobs/555", "--no-essays")
    assert r.exit_code == cli_apply.MANUAL_EXIT and "captcha" in r.output
    assert job_state(env) == "manual" and _app(env).failure_reason.startswith("captcha")  # type: ignore[union-attr]
    again = run(env, "apply", JID)
    assert again.exit_code == cli_apply.MANUAL_EXIT and "--retry" in again.output


def test_retry_refills_a_manual_job(env: dict[str, Any]) -> None:
    env["driver"].block = Blocked("blocked", "temporary")
    run(env, "apply", "https://boards.greenhouse.io/acme/jobs/555", "--no-essays")
    env["driver"].block = None
    r = run(env, "apply", JID, "--retry", "--no-essays")
    assert r.exit_code == 0, r.output
    assert job_state(env) == "awaiting_review"


def test_apply_on_a_prepared_job_points_to_review(env: dict[str, Any]) -> None:
    run(env, "apply", "https://boards.greenhouse.io/acme/jobs/555", "--no-essays")
    r = run(env, "apply", JID)
    assert r.exit_code == 0 and "Already prepared" in r.output


def test_review_set_approve_and_submit_dry_run_then_live(env: dict[str, Any]) -> None:
    run(env, "apply", "https://boards.greenhouse.io/acme/jobs/555", "--no-essays")
    shown = run(env, "review", JID)
    assert (
        shown.exit_code == 0
        and "PACKAGE HASH:" in shown.output
        and "To approve exactly this" in shown.output
    )
    # the hash printed is the one approval needs; a red required field blocks it
    h = package_hash_of(env)
    blocked = run(env, "review", JID, "--approve", h[:12])
    assert blocked.exit_code == 2 and "required fields are blank" in blocked.output
    assert job_state(env) == "awaiting_review"
    bad = run(env, "review", JID, "--set", "q_country=Atlantis")
    assert bad.exit_code == 2 and "not an option" in bad.output
    assert run(env, "review", JID, "--set", "nonsense").exit_code != 0
    ok = run(env, "review", JID, "--set", "q_country=India")
    assert ok.exit_code == 0 and "India" in ok.output
    stale = run(env, "review", JID, "--approve", h[:12])  # the hash changed when the answer did
    assert stale.exit_code == 2 and "not the hash of the current package" in stale.output
    h2 = package_hash_of(env)
    assert h2 != h
    approved = run(env, "review", JID, "--approve", h2[:12])
    assert approved.exit_code == 0 and "Approved" in approved.output
    assert job_state(env) == "approved"

    dry = run(env, "submit", JID)  # config dry_run defaults to true
    assert dry.exit_code == 0 and "DRY RUN" in dry.output and job_state(env) == "approved"
    assert "click" not in env["driver"].events

    # dry_run off: refuses without --yes, sends with it
    cfg = yaml.safe_load(Path(env["cfg"]).read_text())
    cfg["dry_run"] = False
    Path(env["cfg"]).write_text(yaml.safe_dump(cfg))
    refused = run(env, "submit", JID)
    assert (
        refused.exit_code == 2 and "--yes" in refused.output and "click" not in env["driver"].events
    )
    unconfirmed = run(env, "submit", JID, "--yes")  # --yes alone is not enough the first time
    assert unconfirmed.exit_code == 2 and "confirm-live" in unconfirmed.output
    runner.invoke(app, ["confirm-live", "--config", env["cfg"]], input="send real applications\n")
    sent = run(env, "submit", JID, "--yes")
    assert sent.exit_code == 0 and job_state(env) == "submitted"
    assert env["driver"].events.count("click") == 1
    again = run(env, "submit", JID, "--yes")
    assert again.exit_code == 2 and env["driver"].events.count("click") == 1


def test_review_skip_drops_the_job(env: dict[str, Any]) -> None:
    run(env, "apply", "https://boards.greenhouse.io/acme/jobs/555", "--no-essays")
    r = run(env, "review", JID, "--skip")
    assert r.exit_code == 0 and job_state(env) == "skipped"


def test_review_and_submit_on_the_wrong_state_are_refused(env: dict[str, Any]) -> None:
    run(env, "apply", "https://boards.greenhouse.io/acme/jobs/555", "--no-essays")
    r = run(env, "submit", JID)
    assert r.exit_code == 2 and "only an approved job" in r.output
    assert env["driver"].events.count("click") == 0
    missing = run(env, "review", "does-not-exist")
    assert missing.exit_code == 1


def test_a_previous_submit_attempt_blocks_apply(env: dict[str, Any]) -> None:
    run(env, "apply", "https://boards.greenhouse.io/acme/jobs/555", "--no-essays")
    with session_scope(env["factory"]) as s:
        service.latest_application(s, JID).confirmation = service.CONF_IN_FLIGHT  # type: ignore[union-attr]
        s.get(Job, JID).state = "needs_attention"  # type: ignore[union-attr]
    r = run(env, "apply", JID)
    assert r.exit_code == 2 and "Check your email" in r.output
    assert env["driver"].events.count("click") == 0


def test_shortlist_lists_applications_that_wait_for_you(env: dict[str, Any]) -> None:
    run(env, "apply", "https://boards.greenhouse.io/acme/jobs/555", "--no-essays")
    r = run(env, "shortlist")
    assert r.exit_code == 0 and "awaiting_review" in r.output and JID in r.output


def test_a_bad_set_changes_nothing_not_even_the_good_ones(env: dict[str, Any]) -> None:
    run(env, "apply", "https://boards.greenhouse.io/acme/jobs/555", "--no-essays")
    before = package_hash_of(env)
    r = run(env, "review", JID, "--set", "q_country=India", "--set", "q_country=Atlantis")
    assert r.exit_code == 2 and "Nothing was changed" in r.output
    assert package_hash_of(env) == before  # the first --set was rolled back with the failed one


# ---- findings from the independent review ---------------------------------------------------------


def test_a_job_a_stopped_process_left_running_is_parked_at_the_next_command(
    env: dict[str, Any],
) -> None:
    from datetime import UTC, datetime, timedelta

    run(env, "apply", "https://boards.greenhouse.io/acme/jobs/555", "--no-essays")
    old = (datetime.now(UTC) - timedelta(hours=2)).isoformat(timespec="seconds")
    with session_scope(env["factory"]) as s:
        job = s.get(Job, JID)
        job.state, job.updated_at = "submitting", old  # type: ignore[union-attr]
        service.latest_application(s, JID).confirmation = service.CONF_IN_FLIGHT  # type: ignore[union-attr]
    r = run(env, "shortlist")
    assert r.exit_code == 0 and job_state(env) == "needs_attention"
    with session_scope(env["factory"]) as s:  # and the same at the start of review/apply/submit
        job = s.get(Job, JID)
        job.state, job.updated_at = "filling", old  # type: ignore[union-attr]
    run(env, "review", JID)
    assert job_state(env) == "needs_attention"
    blocked = run(env, "apply", JID)  # the in-flight mark still forbids a second attempt
    assert blocked.exit_code == 2 and "Check your email" in blocked.output
    assert env["driver"].events.count("click") == 0


def test_a_recent_job_is_never_parked_by_another_command(env: dict[str, Any]) -> None:
    run(env, "apply", "https://boards.greenhouse.io/acme/jobs/555", "--no-essays")
    with session_scope(env["factory"]) as s:
        s.get(Job, JID).state = "submitting"  # type: ignore[union-attr]
    run(env, "shortlist")
    assert job_state(env) == "submitting"  # another terminal may still be submitting it


def test_an_approved_job_can_be_unapproved_edited_and_skipped(env: dict[str, Any]) -> None:
    run(env, "apply", "https://boards.greenhouse.io/acme/jobs/555", "--no-essays")
    run(env, "review", JID, "--set", "q_country=India")
    h = package_hash_of(env)
    assert run(env, "review", JID, "--approve", h[:12]).exit_code == 0
    r = run(env, "review", JID, "--unapprove")
    assert r.exit_code == 0 and job_state(env) == "awaiting_review"
    with session_scope(env["factory"]) as s:
        assert service.latest_application(s, JID).approved_hash is None  # type: ignore[union-attr]
    assert run(env, "review", JID, "--set", "q_country=Germany").exit_code == 0
    stale = run(env, "review", JID, "--approve", h[:12])  # the old hash can no longer approve
    assert stale.exit_code == 2
    assert run(env, "submit", JID).exit_code == 2  # not approved any more
    h2 = package_hash_of(env)
    run(env, "review", JID, "--approve", h2[:12])
    skipped = run(env, "review", JID, "--skip")
    assert skipped.exit_code == 0 and job_state(env) == "skipped"


def test_unapprove_only_works_on_an_approved_job(env: dict[str, Any]) -> None:
    run(env, "apply", "https://boards.greenhouse.io/acme/jobs/555", "--no-essays")
    r = run(env, "review", JID, "--unapprove")
    assert r.exit_code == 2 and "only an approved job" in r.output


def test_a_tailoring_failure_leaves_the_job_in_the_recorded_state_and_says_so(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from applypilot.resume.render import RenderError

    class Broken:
        def render(self, html: str) -> bytes:
            raise RenderError("chrome crashed")

    monkeypatch.setattr(cli_apply, "_renderer", lambda loaded: Broken())
    r = run(env, "apply", "https://boards.greenhouse.io/acme/jobs/555", "--no-essays")
    assert r.exit_code == 1 and "job is now needs_attention" in r.output
    assert job_state(env) == "needs_attention"  # the failure survived the non-zero exit
    assert env["driver"].events == []


# ---- step 3.5: pilot safety switches --------------------------------------------------------------


def set_dry_run(env: dict[str, Any], value: bool) -> None:
    cfg = yaml.safe_load(Path(env["cfg"]).read_text())
    cfg["dry_run"] = value
    Path(env["cfg"]).write_text(yaml.safe_dump(cfg))


def approved(env: dict[str, Any]) -> None:
    run(env, "apply", "https://boards.greenhouse.io/acme/jobs/555", "--no-essays")
    run(env, "review", JID, "--set", "q_country=India")
    run(env, "review", JID, "--approve", package_hash_of(env)[:12])


def test_pause_stops_apply_and_submit_until_resume(env: dict[str, Any]) -> None:
    approved(env)
    p = run(env, "pause", "--reason", "testing the stop")
    assert p.exit_code == 0 and (env["root"] / "data" / "PAUSED").exists()
    events_before = len(env["driver"].events)
    for args in (["apply", "https://boards.greenhouse.io/acme/jobs/999"], ["submit", JID]):
        r = run(env, *args)
        assert r.exit_code == 2 and "emergency stop" in r.output and "testing the stop" in r.output
    assert len(env["driver"].events) == events_before  # not even a dry run opened a page
    with session_scope(env["factory"]) as s:
        assert s.get(Job, "greenhouse:acme:999") is None  # the link was never fetched
    assert run(env, "resume").exit_code == 0 and not (env["root"] / "data" / "PAUSED").exists()
    assert run(env, "submit", JID).exit_code == 0  # dry run works again
    assert "Was not paused" in run(env, "resume").output


def test_the_service_itself_refuses_while_halted(env: dict[str, Any]) -> None:
    approved(env)
    with session_scope(env["factory"]) as s, pytest.raises(service.SubmitRefused, match="stop"):
        service.submit(
            s, JID, open_driver=driver_factory(env["driver"]), shots_dir=env["root"],
            dry_run=True, daily_cap=3, today=date.today(), halt=lambda: "the emergency stop is on",
        )  # fmt: skip
    with session_scope(env["factory"]) as s, pytest.raises(service.ApplyError, match="stop"):
        service.prepare_application(
            s, JID, profile=PROFILE, fixed=FIXED, today=date.today(), adapter=Adapter(schema()),
            open_driver=driver_factory(env["driver"]), shots_dir=env["root"],
            halt=lambda: "the emergency stop is on",
        )  # fmt: skip
    assert env["driver"].events.count("click") == 0


def test_live_sending_needs_a_one_time_typed_confirmation(env: dict[str, Any]) -> None:
    approved(env)
    set_dry_run(env, False)
    r = run(env, "submit", JID, "--yes")
    assert (
        r.exit_code == 2 and "confirm-live" in r.output and env["driver"].events.count("click") == 0
    )
    wrong = runner.invoke(app, ["confirm-live", "--config", env["cfg"]], input="yes\n")
    assert wrong.exit_code == 2 and "Not confirmed" in wrong.output
    assert run(env, "submit", JID, "--yes").exit_code == 2
    ok = runner.invoke(
        app, ["confirm-live", "--config", env["cfg"]], input="send real applications\n"
    )
    assert ok.exit_code == 0 and (env["root"] / "data" / ".live_confirmed").exists()
    assert "daily cap is 3" in ok.output
    sent = run(env, "submit", JID, "--yes")
    assert sent.exit_code == 0 and job_state(env) == "submitted"
    assert "already confirmed" in run(env, "confirm-live").output  # one time only


def test_a_dry_run_never_needs_the_live_confirmation(env: dict[str, Any]) -> None:
    approved(env)
    assert run(env, "submit", JID).exit_code == 0


def test_the_pilot_cap_defaults_to_three(env: dict[str, Any]) -> None:
    from applypilot.core.config import load_config

    assert load_config(Path(env["cfg"]), env_file=env["root"] / ".env").config.daily_apply_cap == 3
    for name in ("config.example.yaml", "config.groq.example.yaml", "config.gemini.example.yaml"):
        assert yaml.safe_load((ROOT / name).read_text())["daily_apply_cap"] == 3
        assert yaml.safe_load((ROOT / name).read_text())["dry_run"] is True


def test_the_fourth_attempt_of_a_day_is_refused(env: dict[str, Any]) -> None:
    approved(env)
    with session_scope(env["factory"]) as s:  # three attempts already happened today
        for i in range(3):
            s.add(Event(job_id=f"other:{i}", from_state="approved", to_state="submitting"))
    set_dry_run(env, False)
    runner.invoke(app, ["confirm-live", "--config", env["cfg"]], input="send real applications\n")
    r = run(env, "submit", JID, "--yes")
    assert r.exit_code == 2 and "daily application cap" in r.output
    assert env["driver"].events.count("click") == 0

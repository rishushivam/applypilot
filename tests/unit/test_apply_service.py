import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from helpers_apply import (
    FIXED,
    PROFILE,
    TODAY,
    FakeDriver,
    add_tailored_job,
    driver_factory,
    make_factory,
)
from sqlalchemy import select

from applypilot.apply import service
from applypilot.apply.browser import Blocked
from applypilot.apply.models import (
    PlannedField,
    ReviewPackage,
    file_sha256,
    package_hash,
    schema_signature,
)
from applypilot.core.db import session_scope
from applypilot.core.models import Application, Event, FieldMemory, Job
from applypilot.core.states import reconcile_stuck
from applypilot.discovery.base import (
    AdapterError,
    FormField,
    FormOption,
    FormSchema,
    JobPosting,
    JobRef,
)

JID = "greenhouse:acme:1001"
URL = "https://boards.greenhouse.io/acme/jobs/1001"


def schema(extra: list[FormField] | None = None, readable: bool = True) -> FormSchema:
    fields = [
        FormField(name="first_name", label="First Name", type="text", required=True),
        FormField(name="last_name", label="Last Name", type="text", required=True),
        FormField(name="email", label="Email", type="text", required=True),
        FormField(name="resume", label="Resume/CV", type="file", required=True),
        FormField(
            name="q_country", label="Country of residence", type="single_select", required=True,
            options=[FormOption(label="India", value="1"), FormOption(label="Germany", value="2")],
        ),
        FormField(
            name="q_auth", label="Are you legally authorized to work here?", type="single_select",
            required=True, options=[FormOption(label="Yes", value="1"), FormOption(label="No", value="0")],
        ),
        *(extra or []),
    ]  # fmt: skip
    return FormSchema(
        ats="greenhouse", board="acme", job_id="1001", readable=readable, fields=fields
    )


class Adapter:
    """Just enough of an AtsAdapter for the apply service: it only reads the form schema."""

    ats = "greenhouse"

    def __init__(self, sch: FormSchema | None = None, error: Exception | None = None) -> None:
        self.sch, self.error = sch or schema(), error

    def matches(self, url: str) -> bool:
        return True

    def parse_url(self, url: str) -> JobRef:
        raise NotImplementedError

    def list_jobs(self, board: str, company: str | None = None) -> list[JobPosting]:
        raise NotImplementedError

    def get_job(self, ref: JobRef) -> JobPosting:
        raise NotImplementedError

    def get_form_schema(self, ref: Any) -> FormSchema:
        if self.error:
            raise self.error
        return self.sch


@pytest.fixture
def env(tmp_path: Path) -> dict[str, Any]:
    factory = make_factory(tmp_path)
    pdf = add_tailored_job(factory, tmp_path, URL)
    return {"factory": factory, "tmp": tmp_path, "pdf": pdf, "shots": tmp_path / "shots"}


def prepare(
    env: dict[str, Any], driver: FakeDriver, adapter: Adapter | None = None
) -> service.PrepareResult:
    with session_scope(env["factory"]) as s:
        return service.prepare_application(
            s, JID, profile=PROFILE, fixed=FIXED, today=TODAY, adapter=adapter or Adapter(),
            open_driver=driver_factory(driver), shots_dir=env["shots"],
        )  # fmt: skip


def state(env: dict[str, Any]) -> str:
    with session_scope(env["factory"]) as s:
        return s.get(Job, JID).state  # type: ignore[union-attr]


def app_row(env: dict[str, Any]) -> Application:
    with session_scope(env["factory"]) as s:
        return service.latest_application(s, JID)  # type: ignore[return-value]


def ready(env: dict[str, Any], country: str = "India") -> str:
    """Prepare, fix the one red field, approve. Returns the approved hash."""
    prepare(env, FakeDriver())
    with session_scope(env["factory"]) as s:
        pkg = service.set_answer(s, JID, "q_country", country)
        h = package_hash(pkg)
    with session_scope(env["factory"]) as s:
        return service.approve(s, JID, h[:12])


def do_submit(
    env: dict[str, Any], driver: FakeDriver, dry_run: bool = False, cap: int = 15
) -> service.SubmitResult:
    with session_scope(env["factory"]) as s:
        return service.submit(
            s, JID, open_driver=driver_factory(driver), shots_dir=env["shots"], dry_run=dry_run,
            daily_cap=cap, today=TODAY,
        )  # fmt: skip


# ---- prepare -------------------------------------------------------------------------------------


def test_prepare_fills_but_never_clicks_and_ends_awaiting_review(env: dict[str, Any]) -> None:
    d = FakeDriver()
    res = prepare(env, d)
    assert res.state == "awaiting_review" and d.events == ["open", "fill", "screenshot"]
    app = app_row(env)
    pkg = service.load_package(app)
    assert app.package_hash == package_hash(pkg) == res.package_hash
    assert pkg.apply_url == URL and pkg.resume_sha256 == file_sha256(env["pdf"])
    assert pkg.schema_signature == schema_signature(schema())
    assert Path(pkg.screenshots[0]).exists()
    f = {x.name: x for x in pkg.fields}
    assert f["first_name"].value == "Jane" and f["q_auth"].value == "Yes"
    assert f["q_country"].blank and f["q_country"].flag == "red"
    assert [f.name for f in pkg.blocking_reds()] == ["q_country"]
    with session_scope(env["factory"]) as s:
        trail = [
            (e.from_state, e.to_state)
            for e in s.scalars(select(Event).where(Event.job_id == JID).order_by(Event.id))
        ]
    assert trail == [("tailored", "filling"), ("filling", "awaiting_review")]


@pytest.mark.parametrize("kind", ["captcha", "login", "blocked", "closed", "unexpected"])
def test_a_stop_condition_makes_the_job_manual_and_keeps_the_drafts(
    env: dict[str, Any], kind: str
) -> None:
    d = FakeDriver(block=Blocked(kind, f"{kind} reason"))  # type: ignore[arg-type]
    res = prepare(env, d)
    assert res.state == "manual" and kind in (res.reason or "")
    assert state(env) == "manual" and "click" not in d.events
    app = app_row(env)
    assert app.failure_reason == f"{kind}: {kind} reason"
    assert service.load_package(app).fields  # the drafts survive for the user


def test_an_unreadable_schema_is_manual_not_a_guess(env: dict[str, Any]) -> None:
    bad = FormSchema(ats="greenhouse", board="acme", job_id="1", readable=False, note="not public")
    res = prepare(env, FakeDriver(), Adapter(bad))
    assert res.state == "manual" and "not public" in (res.reason or "")


def test_an_api_failure_needs_attention_and_does_not_raise(env: dict[str, Any]) -> None:
    res = prepare(env, FakeDriver(), Adapter(error=AdapterError("HTTP 500")))
    assert res.state == "needs_attention" and "HTTP 500" in (res.reason or "")
    assert state(env) == "needs_attention"


def test_a_field_the_page_shows_differently_or_lacks_turns_red(env: dict[str, Any]) -> None:
    d = FakeDriver(
        shown={"first_name": "Mallory"}, fail={"email": "no such input"}, missing=["q_auth"]
    )
    prepare(env, d)
    f = {x.name: x for x in service.load_package(app_row(env)).fields}
    assert f["first_name"].flag == "red" and "different value" in f["first_name"].note
    assert f["email"].flag == "red" and "could not fill" in f["email"].note
    assert f["q_auth"].flag == "red" and "not on the page" in f["q_auth"].note


def test_prepare_needs_a_tailored_job_and_a_resume_file(env: dict[str, Any]) -> None:
    env["pdf"].unlink()
    with (
        pytest.raises(service.ApplyError, match="no resume PDF"),
        session_scope(env["factory"]) as s,
    ):
        service.prepare_application(
            s,
            JID,
            profile=PROFILE,
            fixed=FIXED,
            today=TODAY,
            adapter=Adapter(),
            open_driver=driver_factory(FakeDriver()),
            shots_dir=env["shots"],
        )
    assert state(env) == "tailored"
    with session_scope(env["factory"]) as s:
        s.get(Job, JID).state = "scored"  # type: ignore[union-attr]
    with (
        pytest.raises(service.ApplyError, match="only a tailored job"),
        session_scope(env["factory"]) as s,
    ):
        service.prepare_application(
            s,
            JID,
            profile=PROFILE,
            fixed=FIXED,
            today=TODAY,
            adapter=Adapter(),
            open_driver=driver_factory(FakeDriver()),
            shots_dir=env["shots"],
        )


# ---- review and approval -------------------------------------------------------------------------


def test_approval_needs_the_exact_hash_and_a_complete_form(env: dict[str, Any]) -> None:
    res = prepare(env, FakeDriver())
    h = res.package_hash
    for bad in ("", "abc", "0" * 12, h[:7]):
        with pytest.raises(service.ApplyError), session_scope(env["factory"]) as s:
            service.approve(s, JID, bad)
    assert state(env) == "awaiting_review"
    with (
        pytest.raises(service.ApplyError, match="required fields are blank"),
        session_scope(env["factory"]) as s,
    ):
        service.approve(s, JID, h[:12])  # the correct hash, but a required field is red
    assert state(env) == "awaiting_review"


def test_editing_an_answer_changes_the_hash_so_the_old_one_cannot_approve(
    env: dict[str, Any],
) -> None:
    old = prepare(env, FakeDriver()).package_hash
    with session_scope(env["factory"]) as s:
        pkg = service.set_answer(s, JID, "q_country", "Germany")
    new = package_hash(pkg)
    assert new != old
    f = next(x for x in pkg.fields if x.name == "q_country")
    assert f.value == "Germany" and f.source == "user" and f.flag == "green"
    with pytest.raises(service.ApplyError), session_scope(env["factory"]) as s:
        service.approve(s, JID, old[:12])
    with session_scope(env["factory"]) as s:
        assert service.approve(s, JID, new[:12]) == new
    assert state(env) == "approved" and app_row(env).approved_hash == new


def test_set_answer_validates_field_option_and_state(env: dict[str, Any]) -> None:
    prepare(env, FakeDriver())
    for name, value, msg in (
        ("nope", "x", "no field named"),
        ("q_country", "Atlantis", "not an option"),
        ("resume", "x", "resume"),
    ):
        with pytest.raises(service.ApplyError, match=msg), session_scope(env["factory"]) as s:
            service.set_answer(s, JID, name, value)
    ready_hash = ready_after_prepare(env)
    assert ready_hash
    with (
        pytest.raises(service.ApplyError, match="only be edited while"),
        session_scope(env["factory"]) as s,
    ):
        service.set_answer(s, JID, "q_country", "Germany")


def ready_after_prepare(env: dict[str, Any]) -> str:
    with session_scope(env["factory"]) as s:
        pkg = service.set_answer(s, JID, "q_country", "India")
    with session_scope(env["factory"]) as s:
        return service.approve(s, JID, package_hash(pkg)[:12])


def test_multi_select_answers_are_split_and_validated(env: dict[str, Any]) -> None:
    multi = FormField(
        name="m[]",
        label="Countries",
        type="multi_select",
        required=True,
        options=[FormOption(label="India", value="1"), FormOption(label="Germany", value="2")],
    )
    prepare(env, FakeDriver(), Adapter(schema([multi])))
    with session_scope(env["factory"]) as s:
        pkg = service.set_answer(s, JID, "m[]", "india; germany")
    assert next(x for x in pkg.fields if x.name == "m[]").value == "India; Germany"
    with pytest.raises(service.ApplyError), session_scope(env["factory"]) as s:
        service.set_answer(s, JID, "m[]", "India; Mars")
    with (
        pytest.raises(service.ApplyError, match="at least one"),
        session_scope(env["factory"]) as s,
    ):
        service.set_answer(s, JID, "m[]", " ; ")


def test_approval_stores_remembered_answers_but_not_sensitive_ones(env: dict[str, Any]) -> None:
    ready(env)
    with session_scope(env["factory"]) as s:
        rows = list(s.scalars(select(FieldMemory)))
    assert [r.normalized_question for r in rows] == ["country of residence"]


def test_approval_refuses_when_the_resume_changed_or_the_row_was_tampered(
    env: dict[str, Any],
) -> None:
    res = prepare(env, FakeDriver())
    with session_scope(env["factory"]) as s:
        pkg = service.set_answer(s, JID, "q_country", "India")
    env["pdf"].write_bytes(b"%PDF-1.4 a different resume")
    with (
        pytest.raises(service.ApplyError, match="resume file changed"),
        session_scope(env["factory"]) as s,
    ):
        service.approve(s, JID, package_hash(pkg)[:12])
    env["pdf"].write_bytes(b"%PDF-1.4 resume bytes")  # restore: same bytes as before
    with session_scope(env["factory"]) as s:  # change an answer behind review's back
        app = service.latest_application(s, JID)
        body = json.loads(app.answers_json)  # type: ignore[union-attr]
        body["fields"][0]["value"] = "Mallory"
        app.answers_json = json.dumps(body)  # type: ignore[union-attr]
    with (
        pytest.raises(service.ApplyError, match="changed outside review"),
        session_scope(env["factory"]) as s,
    ):
        service.approve(s, JID, res.package_hash[:12])


# ---- submit: every refusal clicks nothing -------------------------------------------------------


def test_submit_refuses_unless_the_job_is_approved(env: dict[str, Any]) -> None:
    prepare(env, FakeDriver())
    d = FakeDriver()
    with pytest.raises(service.SubmitRefused, match="only an approved job"):
        do_submit(env, d)
    assert d.events == [] and state(env) == "awaiting_review"


def test_submit_refuses_when_the_approval_no_longer_matches_the_package(
    env: dict[str, Any],
) -> None:
    ready(env)
    with session_scope(env["factory"]) as s:
        app = service.latest_application(s, JID)
        body = json.loads(app.answers_json)  # type: ignore[union-attr]
        for f in body["fields"]:
            if f["name"] == "q_auth":
                f["value"] = "No"  # someone edits an approved answer
        app.answers_json = json.dumps(body)  # type: ignore[union-attr]
    d = FakeDriver()
    with pytest.raises(service.SubmitRefused, match="approval does not match"):
        do_submit(env, d)
    assert d.events == [] and state(env) == "approved"


def test_submit_refuses_when_the_approved_hash_was_cleared(env: dict[str, Any]) -> None:
    ready(env)
    with session_scope(env["factory"]) as s:
        service.latest_application(s, JID).approved_hash = None  # type: ignore[union-attr]
    with pytest.raises(service.SubmitRefused):
        do_submit(env, FakeDriver())


def test_submit_refuses_when_the_resume_bytes_changed_after_approval(env: dict[str, Any]) -> None:
    ready(env)
    env["pdf"].write_bytes(b"%PDF-1.4 swapped")
    d = FakeDriver()
    with pytest.raises(service.SubmitRefused, match="resume file changed"):
        do_submit(env, d)
    assert d.events == []


def test_submit_refuses_over_the_daily_cap_but_a_dry_run_ignores_it(env: dict[str, Any]) -> None:
    ready(env)
    d = FakeDriver()
    with pytest.raises(service.SubmitRefused, match="daily application cap"):
        do_submit(env, d, cap=0)
    assert d.events == [] and state(env) == "approved"
    assert do_submit(env, FakeDriver(), dry_run=True, cap=0).dry_run


def test_dry_run_fills_and_verifies_but_never_clicks_or_changes_state(env: dict[str, Any]) -> None:
    ready(env)
    d = FakeDriver()
    res = do_submit(env, d, dry_run=True)
    assert res.dry_run and "NOT clicked" in res.detail and Path(res.screenshot).exists()
    assert "click" not in d.events and state(env) == "approved"
    assert app_row(env).confirmation is None


def test_dry_run_reports_a_form_that_differs_from_the_package(env: dict[str, Any]) -> None:
    ready(env)
    res = do_submit(env, FakeDriver(shown={"first_name": "Mallory"}), dry_run=True)
    assert "differs" in res.detail and "first_name" in res.detail


def test_a_confirmed_submit_ends_submitted_after_one_click(env: dict[str, Any]) -> None:
    ready(env)
    d = FakeDriver()
    res = do_submit(env, d)
    assert res.state == "submitted" and d.events.count("click") == 1
    assert d.events == ["open", "fill", "screenshot", "click", "screenshot"]
    app = app_row(env)
    assert app.submitted_at and app.confirmation == "submitted: fake"
    assert Path(res.screenshot).exists()
    with pytest.raises(service.SubmitRefused):  # a second submit of the same approval is refused
        do_submit(env, FakeDriver())


def test_no_confirmation_signal_is_recorded_as_unconfirmed_not_submitted(
    env: dict[str, Any],
) -> None:
    ready(env)
    res = do_submit(env, FakeDriver(confirmed=False))
    assert res.state == "submitted_unconfirmed"
    assert app_row(env).submitted_at is None and app_row(env).confirmation.startswith("unconfirmed")  # type: ignore[union-attr]


def test_the_state_is_durably_submitting_before_the_click(env: dict[str, Any]) -> None:
    ready(env)
    seen: dict[str, Any] = {}

    class Probe(FakeDriver):
        def click_submit(self) -> Any:
            with session_scope(env["factory"]) as other:  # a different connection, like a restart
                seen["state"] = other.get(Job, JID).state  # type: ignore[union-attr]
                seen["mark"] = service.latest_application(other, JID).confirmation  # type: ignore[union-attr]
            return super().click_submit()

    do_submit(env, Probe())
    assert seen == {"state": "submitting", "mark": service.CONF_IN_FLIGHT}


def test_a_form_that_differs_from_the_package_is_never_submitted(env: dict[str, Any]) -> None:
    ready(env)
    d = FakeDriver(shown={"last_name": "Someone Else"})
    res = do_submit(env, d)
    assert res.state == "needs_attention" and "click" not in d.events
    assert app_row(env).confirmation is None  # nothing was attempted, so a retry is allowed
    assert state(env) == "needs_attention"


def test_a_stop_condition_while_submitting_never_clicks(env: dict[str, Any]) -> None:
    ready(env)
    d = FakeDriver(block=Blocked("captcha", "challenge showing"))
    res = do_submit(env, d)
    assert res.state == "needs_attention" and "captcha" in res.detail and "click" not in d.events


def test_an_error_after_the_click_is_unknown_and_blocks_any_second_attempt(
    env: dict[str, Any],
) -> None:
    ready(env)
    res = do_submit(env, FakeDriver(click_error=RuntimeError("connection reset")))
    assert res.state == "needs_attention"
    assert app_row(env).confirmation == "unconfirmed: error after the click"
    with pytest.raises(service.AlreadyAttempted), session_scope(env["factory"]) as s:
        service.check_not_attempted(s, JID)
    with session_scope(env["factory"]) as s:  # the user routes it back to the start
        s.get(Job, JID).state = "tailored"  # type: ignore[union-attr]
    with pytest.raises(service.AlreadyAttempted), session_scope(env["factory"]) as s:
        service.prepare_application(
            s,
            JID,
            profile=PROFILE,
            fixed=FIXED,
            today=TODAY,
            adapter=Adapter(),
            open_driver=driver_factory(FakeDriver()),
            shots_dir=env["shots"],
        )


def test_ctrl_c_during_the_click_is_recorded_then_propagates(env: dict[str, Any]) -> None:
    ready(env)
    with pytest.raises(KeyboardInterrupt):
        do_submit(env, FakeDriver(click_error=KeyboardInterrupt()))
    assert state(env) == "needs_attention"
    assert app_row(env).confirmation == "unconfirmed: error after the click"


def test_restart_reconcile_never_retries_a_submit_that_was_in_flight(env: dict[str, Any]) -> None:
    ready(env)
    with session_scope(env["factory"]) as s:  # the worker died right after the commit
        s.get(Job, JID).state = "submitting"  # type: ignore[union-attr]
        service.latest_application(s, JID).confirmation = service.CONF_IN_FLIGHT  # type: ignore[union-attr]
    with session_scope(env["factory"]) as s:
        assert reconcile_stuck(s) == [JID]
    assert state(env) == "needs_attention"
    d = FakeDriver()
    with pytest.raises(service.SubmitRefused):
        do_submit(env, d)
    assert d.events == []


def test_package_hash_binds_content_not_evidence() -> None:
    f = PlannedField(name="a", label="A", type="text", value="x", source="profile", flag="green")
    base = ReviewPackage(
        job_id="j", apply_url="https://x/y", resume_sha256="r", schema_signature="s", fields=[f]
    )
    h = package_hash(base)
    evidence = base.model_copy(
        update={"screenshots": ["a.png"], "observed": {"a": "x"}, "warnings": ["w"], "score": 5}
    )
    evidence.fields = [f.model_copy(update={"note": "a different note"})]
    assert package_hash(evidence) == h  # evidence is not content
    for change in (
        {"apply_url": "https://x/z"},
        {"resume_sha256": "r2"},
        {"schema_signature": "s2"},
        {"job_id": "k"},
    ):
        assert package_hash(base.model_copy(update=change)) != h
    for patch in (
        {"value": "y"}, {"source": "user"}, {"name": "b"}, {"type": "textarea"},
        {"label": "Z"}, {"flag": "red"}, {"required": True}, {"sensitive": True},
        {"options": [FormOption(label="o", value="1")]}, {"key": "k"}, {"prefilled": True},
        {"section": "compliance"},
    ):  # fmt: skip
        changed = base.model_copy(update={"fields": [f.model_copy(update=patch)]})
        assert package_hash(changed) != h
    assert package_hash(base.model_copy(update={"fields": [f, f]})) != h


def test_blocking_reds_ignore_optional_fields() -> None:
    req = PlannedField(name="a", label="A", type="text", required=True)
    opt = PlannedField(name="b", label="B", type="text", required=False)
    ok = PlannedField(name="c", label="C", type="text", required=True, value="v", flag="green")
    bad_obs = PlannedField(name="d", label="D", type="text", required=True, value="v", flag="red")
    pkg = ReviewPackage(job_id="j", apply_url="u", fields=[req, opt, ok, bad_obs])
    assert [f.name for f in pkg.blocking_reds()] == ["a", "d"]
    assert pkg.counts() == {"green": 1, "yellow": 0, "red": 3}


def test_set_answer_takes_yes_no_or_a_unique_part_of_a_long_option(env: dict[str, Any]) -> None:
    long = FormField(
        name="q_remote", label="Remote?", type="single_select", required=True,
        options=[
            FormOption(label="Yes, I intend to work remotely.", value="1"),
            FormOption(label="No, I intend to work from an office location.", value="0"),
        ],
    )  # fmt: skip
    prepare(env, FakeDriver(), Adapter(schema([long])))
    with session_scope(env["factory"]) as s:
        pkg = service.set_answer(s, JID, "q_remote", "No")
        assert next(f for f in pkg.fields if f.name == "q_remote").value.startswith("No, I intend")  # type: ignore[union-attr]
        pkg = service.set_answer(s, JID, "q_remote", "yes")
        assert next(f for f in pkg.fields if f.name == "q_remote").value.startswith("Yes, I intend")  # type: ignore[union-attr]
    with (
        pytest.raises(service.ApplyError, match="not an option"),
        session_scope(env["factory"]) as s,
    ):
        service.set_answer(s, JID, "q_remote", "maybe")


# ---- findings from the independent review ---------------------------------------------------------


@pytest.mark.parametrize("bad", ["        ", "", "   ", "zzzzzzzz", "g" * 12, "abc"])
def test_a_blank_or_non_hex_hash_never_approves(env: dict[str, Any], bad: str) -> None:
    prepare(env, FakeDriver())
    with session_scope(env["factory"]) as s:
        service.set_answer(s, JID, "q_country", "India")
    with (
        pytest.raises(service.ApplyError, match="not the hash"),
        session_scope(env["factory"]) as s,
    ):
        service.approve(s, JID, bad)
    assert state(env) == "awaiting_review"


def test_a_planned_blank_field_the_page_fills_by_itself_blocks_approval_until_set(
    env: dict[str, Any],
) -> None:
    opt = FormField(name="optin", label="Newsletter", type="text", required=False)
    prepare(env, FakeDriver(shown={"optin": "yes please"}), Adapter(schema([opt])))
    pkg = service.load_package(app_row(env))
    f = next(x for x in pkg.fields if x.name == "optin")
    assert f.prefilled and f.flag == "red" and "pre-fills" in f.note
    assert f in pkg.blocking_reds() and not f.required  # optional, but still blocks
    with session_scope(env["factory"]) as s:
        pkg = service.set_answer(s, JID, "q_country", "India")
    with pytest.raises(service.ApplyError, match="optin"), session_scope(env["factory"]) as s:
        service.approve(s, JID, package_hash(pkg)[:12])
    with session_scope(env["factory"]) as s:  # the user accepts it by setting it explicitly
        pkg = service.set_answer(s, JID, "optin", "yes please")
    assert not next(x for x in pkg.fields if x.name == "optin").prefilled
    with session_scope(env["factory"]) as s:
        service.approve(s, JID, package_hash(pkg)[:12])


def test_submit_refuses_when_a_blank_planned_field_now_shows_a_value(env: dict[str, Any]) -> None:
    opt = FormField(name="optin", label="Newsletter", type="text", required=False)
    prepare(env, FakeDriver(), Adapter(schema([opt])))
    with session_scope(env["factory"]) as s:
        pkg = service.set_answer(s, JID, "q_country", "India")
    with session_scope(env["factory"]) as s:
        service.approve(s, JID, package_hash(pkg)[:12])
    d = FakeDriver(shown={"optin": "sneaky default"})  # appears only now, after approval
    res = do_submit(env, d)
    assert res.state == "needs_attention" and "optin" in res.detail and "click" not in d.events


def test_values_must_match_exactly_not_by_substring() -> None:
    sel = PlannedField(
        name="a", label="A", type="single_select", value="No", source="user", flag="green"
    )
    assert service.values_match("No", sel) and service.values_match("  no ", sel)
    assert not service.values_match("No, but I will need sponsorship later", sel)
    decline = PlannedField(
        name="a",
        label="A",
        type="single_select",
        value="I do not wish to answer",
        source="user",
        flag="green",
    )
    assert not service.values_match("No", decline)  # "no" is inside "not": must not pass
    phone = PlannedField(
        name="p",
        label="Phone",
        type="text",
        value="+91 99999 11111",
        source="profile",
        flag="green",
    )
    assert service.values_match("+919999911111", phone)  # spacing and punctuation do not matter
    assert not service.values_match("+91 99999 11112", phone)
    multi = PlannedField(
        name="m",
        label="M",
        type="multi_select",
        value="India; Germany",
        source="user",
        flag="green",
    )
    assert service.values_match("germany; india", multi) and not service.values_match(
        "India", multi
    )


def test_the_form_receives_a_pinned_copy_of_the_approved_resume(env: dict[str, Any]) -> None:
    ready(env)
    d = FakeDriver()
    do_submit(env, d)
    sent = d.resume_paths[-1]
    assert sent is not None and sent != env["pdf"] and sent.read_bytes() == env["pdf"].read_bytes()
    assert (sent.stat().st_mode & 0o077) == 0  # private to the user
    with session_scope(env["factory"]) as s:
        pkg = service.load_package(service.latest_application(s, JID))  # type: ignore[arg-type]
    env["pdf"].write_bytes(b"changed")
    with pytest.raises(service.SubmitRefused, match="resume file changed"):
        service._pin_resume(pkg, env["tmp"] / "pin")


def test_every_attempt_counts_against_the_daily_cap_whatever_its_outcome(
    env: dict[str, Any],
) -> None:
    ready(env)
    do_submit(env, FakeDriver(click_error=RuntimeError("reset")))  # ends needs_attention
    with session_scope(env["factory"]) as s:
        assert service.applied_today(s, date.today()) == 1
    with session_scope(env["factory"]) as s:
        assert service.applied_today(s, date(2001, 1, 1)) == 1  # the clock is only a lower bound


def test_stale_filling_and_submitting_jobs_are_parked_but_fresh_ones_are_left_alone(
    env: dict[str, Any],
) -> None:
    from datetime import UTC, datetime, timedelta

    with session_scope(env["factory"]) as s:
        s.get(Job, JID).state = "submitting"  # type: ignore[union-attr]
    with session_scope(env["factory"]) as s:  # just now: another terminal may still be working
        assert service.reconcile_stale(s) == []
    assert state(env) == "submitting"
    later = datetime.now(UTC) + timedelta(minutes=45)
    with session_scope(env["factory"]) as s:
        assert service.reconcile_stale(s, now=later) == [JID]
    assert state(env) == "needs_attention"
    with session_scope(env["factory"]) as s:
        s.get(Job, JID).state = "filling"  # type: ignore[union-attr]
    with session_scope(env["factory"]) as s:
        assert service.reconcile_stale(s, now=later + timedelta(minutes=45)) == [JID]


def test_a_failed_prepare_is_parked_even_when_the_session_is_broken(env: dict[str, Any]) -> None:
    class Boom(Adapter):
        def get_form_schema(self, ref: Any) -> FormSchema:
            raise AdapterError("network down")

    with session_scope(env["factory"]) as s:
        res = service.prepare_application(
            s, JID, profile=PROFILE, fixed=FIXED, today=TODAY, adapter=Boom(),
            open_driver=driver_factory(FakeDriver()), shots_dir=env["shots"],
        )  # fmt: skip
    assert res.state == "needs_attention" and "network down" in (res.reason or "")
    assert app_row(env).failure_reason and "network down" in app_row(env).failure_reason  # type: ignore[operator]


def test_a_model_call_that_records_its_cost_through_another_connection_does_not_deadlock(
    env: dict[str, Any],
) -> None:
    """The cost recorder writes llm_calls on its own session; prepare must not hold a write lock."""
    from applypilot.apply.mapper import NONE_OPTION
    from applypilot.core.config import DecisionConfig
    from applypilot.core.models import LLMCall
    from applypilot.llm.decision import Answer, DecisionClient
    from applypilot.llm.fake_decision import FakeDecisionClient

    def responder(task: Any, qs: Any) -> list[Answer]:
        with session_scope(env["factory"]) as other:  # like DbCostRecorder: another connection
            other.add(LLMCall(job_id=JID, purpose="decision:field_map", model="m", cost_usd=0.001))
        return [
            Answer(
                id=q.id,
                kind="choice",
                value=NONE_OPTION,
                probabilities={NONE_OPTION: 1.0},
                confidence=0.9,
            )
            for q in qs
        ]

    dc = DecisionClient(
        DecisionConfig(backend="fallback"), fallback=FakeDecisionClient(responder=responder)
    )
    extra = FormField(name="q_x", label="Anything else?", type="text", required=False)
    with session_scope(env["factory"]) as s:
        res = service.prepare_application(
            s, JID, profile=PROFILE, fixed=FIXED, today=TODAY, adapter=Adapter(schema([extra])),
            open_driver=driver_factory(FakeDriver()), shots_dir=env["shots"], decisions=dc,
        )  # fmt: skip
    assert res.state == "awaiting_review", res.reason


# ---- handoff: you solve the captcha and press submit ---------------------------------------------


def do_handoff(env: dict[str, Any], driver: FakeDriver, answer: str) -> service.SubmitResult:
    with session_scope(env["factory"]) as s:
        return service.handoff(
            s, JID, open_driver=driver_factory(driver), shots_dir=env["shots"], daily_cap=15,
            today=TODAY, ask=lambda _d, _bad, _p: answer,
        )  # fmt: skip


def test_handoff_fills_the_form_never_clicks_and_records_what_you_say(env: dict[str, Any]) -> None:
    ready(env)
    driver = FakeDriver()
    res = do_handoff(env, driver, "yes")
    assert "click" not in driver.events
    assert res.state == "submitted" and state(env) == "submitted"
    assert "by hand" in (app_row(env).confirmation or "")


def test_handoff_unsure_is_unconfirmed_and_no_changes_nothing(env: dict[str, Any]) -> None:
    ready(env)
    do_handoff(env, FakeDriver(), "no")
    assert state(env) == "approved"
    do_handoff(env, FakeDriver(), "unsure")
    assert state(env) == "submitted_unconfirmed"


def test_handoff_can_finish_an_unconfirmed_job_once_you_confirm_it(env: dict[str, Any]) -> None:
    ready(env)
    do_handoff(env, FakeDriver(), "unsure")
    do_handoff(env, FakeDriver(), "yes")
    assert state(env) == "submitted"


def test_handoff_needs_an_approved_job_and_respects_the_daily_cap(env: dict[str, Any]) -> None:
    prepare(env, FakeDriver())
    with pytest.raises(service.SubmitRefused):
        do_handoff(env, FakeDriver(), "yes")
    with session_scope(env["factory"]) as s:
        pkg = service.load_package(service.latest_application(s, JID))  # type: ignore[arg-type]
        for f in pkg.blocking_reds():
            service.set_answer(s, JID, f.name, "India")
    with session_scope(env["factory"]) as s:
        pkg = service.load_package(service.latest_application(s, JID))  # type: ignore[arg-type]
        service.approve(s, JID, package_hash(pkg)[:12])
    with pytest.raises(service.SubmitRefused), session_scope(env["factory"]) as s:
        service.handoff(
            s, JID, open_driver=driver_factory(FakeDriver()), shots_dir=env["shots"],
            daily_cap=0, today=TODAY, ask=lambda _d, _b, _p: "yes",
        )  # fmt: skip


def test_an_optional_field_the_page_does_not_have_does_not_block_a_send(
    env: dict[str, Any],
) -> None:
    pkg = ReviewPackage(
        job_id=JID, apply_url=URL,
        fields=[
            PlannedField(name="race", label="Race", type="single_select", value="Asian",
                         source="fixed_answers", flag="red", required=False),
            PlannedField(name="first_name", label="First Name", type="text", required=True,
                         value="Jane", source="profile", flag="green"),
        ],
    )  # fmt: skip
    assert service._verify(pkg, {"first_name": "Jane"}, {}) == []  # race is simply not on the page
    required = pkg.fields[0].model_copy(update={"required": True})
    pkg2 = pkg.model_copy(update={"fields": [required, pkg.fields[1]]})
    assert service._verify(pkg2, {"first_name": "Jane"}, {}) == [
        "race"
    ]  # a required one still blocks

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from test_apply_cli import env  # noqa: F401
from test_extension_api import auth, client, hooks

from applypilot.apply import memory
from applypilot.apply.models import PlannedField
from applypilot.cli_common import load
from applypilot.core.db import session_scope
from applypilot.extension_service import ExtensionService
from applypilot.web.extension_api import HarvestItem, HarvestRequest


def services(env: dict[str, Any]) -> ExtensionService:
    return ExtensionService(load(Path(env["cfg"])), env["factory"])


def item(label: str, value: str, type: str = "text") -> HarvestItem:
    return HarvestItem(label=label, type=type, value=value)


def req(company: str, *items: HarvestItem) -> HarvestRequest:
    return HarvestRequest(url="https://jobs.example.com/a", company=company, items=list(items))


def test_typed_answers_are_kept_but_never_personal_or_company_essays(env: dict[str, Any]) -> None:
    svc = services(env)
    out = svc.harvest(
        req(
            "Acme",
            item("How many years have you used Kafka?", "2"),
            item(
                "Do you have experience in B2B e-commerce?",
                "Yes, at ixigo: partner payments.",
                "textarea",
            ),
            item("Why do you want to work at Acme?", "Because Acme is great", "textarea"),
            item("Is a family member employed by Deloitte?", "No"),
            item("Email address", "me@example.com"),
            item("Tell us about Acme Corp culture", "x", "textarea"),
            item("Anything else?", "   "),
        )
    )
    assert out == {"stored": 2, "skipped": 5}
    with session_scope(env["factory"]) as s:
        rows = {r.normalized_question: r for r in memory.learned(s)}
    assert "how many years have you used kafka" in rows
    assert rows["do you have experience in b2b e commerce"].source == "user_note"


def test_a_saved_long_answer_comes_back_only_as_a_yellow_suggestion(env: dict[str, Any]) -> None:
    svc = services(env)
    q = "Do you have experience in B2B e-commerce?"
    svc.harvest(req("Acme", item(q, "Yes: partner payments at ixigo.", "textarea")))
    form = HarvestRequest(url="https://x.example/a", items=[])  # unused shape check
    assert form.items == []
    from applypilot.web.extension_api import PlanRequest

    plan = PlanRequest.model_validate(
        {
            "url": "https://other.example/apply",
            "fields": [{"id": "f0", "label": q, "type": "textarea"}],
        }
    )
    rows = [{"value": "", "sensitive": False, "na": False}]
    svc._suggest_notes(plan, rows)
    assert rows[0]["value"] == "Yes: partner payments at ixigo."
    assert rows[0]["flag"] == "yellow" and rows[0]["confidence"] < 80  # type: ignore[operator]


def test_forget_removes_by_words_and_notes_are_not_reused_by_the_mapper(
    env: dict[str, Any],
) -> None:
    svc = services(env)
    svc.harvest(req("Acme", item("Years of Python?", "2")))
    with session_scope(env["factory"]) as s:
        assert memory.forget(s, "python") == 1
        assert memory.forget(s, "python") == 0
        probe = PlannedField(name="x", label="Open", type="textarea")
        assert memory.remember_note(s, probe, "text") is True
        assert memory.lookup(s, PlannedField(name="x", label="Open", type="text")) is None


def test_harvest_route(env: dict[str, Any]) -> None:
    c, token = client(env, hooks([]))
    body = {"url": "https://x.example/a", "items": [{"label": "Q", "type": "text", "value": "a"}]}
    assert c.post("/ext/harvest", json=body).status_code == 401
    r: Any = c.post("/ext/harvest", json=body, headers=auth(token))
    assert r.status_code == 200 and r.json()["ok"] is True
    assert isinstance(c, TestClient)


# ---- relevant facts for a draft ----------------------------------------------------------------

FACTS = {
    "exp:ixigo": "Software Engineer 2 at ixigo (2025-11 - present)",
    "exp:ixigo:b1": "Scaled Metro bookings 16x using a Redis-backed async pipeline",
    "exp:ixigo:b2": "Designed a config-driven campaign engine that issued 3M coupons",
    "exp:policybazaar": "Software Engineer 1 at Policybazaar (2024-06 - 2025-10)",
    "exp:policybazaar:b1": "Built a plan comparison system for insurance partners",
    "edu:mnnit": "B.Tech in Electronics, MNNIT Allahabad",
    "skill:kafka": "Kafka",
    "skill:aws": "AWS",
    "derived:years": "2.7 years of professional experience",
}


def test_only_facts_that_match_the_question_are_sent() -> None:
    from applypilot.tailor.facts import relevant_facts

    got = relevant_facts(FACTS, "Describe your experience with campaign engines")
    assert "exp:ixigo:b2" in got and "exp:ixigo" in got  # the bullet and its employer line
    assert "exp:policybazaar:b1" not in got and "skill:aws" not in got and "edu:mnnit" not in got
    assert "derived:years" in got


def test_an_open_question_falls_back_to_the_latest_role_and_skills_stay_out() -> None:
    from applypilot.tailor.facts import relevant_facts

    got = relevant_facts(FACTS, "Message for HR")
    assert {"exp:ixigo:b1", "exp:ixigo:b2", "exp:ixigo"} <= set(got)
    assert not any(k.startswith(("skill:", "edu:")) for k in got)


def test_skills_and_education_appear_only_when_the_question_names_them() -> None:
    from applypilot.tailor.facts import relevant_facts

    assert "skill:kafka" in relevant_facts(FACTS, "Kafka")
    assert "skill:kafka" not in relevant_facts(
        FACTS, "Describe your experience with campaign engines"
    )
    assert "edu:mnnit" in relevant_facts(FACTS, "What is your highest degree?")


def test_job_text_ranks_bullets_the_question_already_points_at() -> None:
    from applypilot.tailor.facts import relevant_facts

    facts = {
        **FACTS,
        "exp:ixigo:b3": "Built a payments refund system with retries",
        "exp:policybazaar:b2": "Built a payments voucher system for partners",
    }
    got = relevant_facts(
        facts, "Describe a payments system you built", job_text="partners vouchers", max_bullets=1
    )
    assert "exp:policybazaar:b2" in got and "exp:ixigo:b3" not in got


def test_job_text_alone_never_picks_a_bullet_for_an_open_question() -> None:
    from applypilot.tailor.facts import relevant_facts

    facts = {**FACTS, "proj:side": "x", "proj:side:b1": "Built a hobby platform for fun"}
    got = relevant_facts(facts, "Message for HR", job_text="marketplace platform")
    assert "proj:side:b1" not in got and "exp:ixigo:b1" in got


def test_one_rule_decides_what_may_be_learned_for_every_question_type() -> None:
    from applypilot.apply.memory import learnable

    # a single-line box is as company-specific as a text area; so is a hostname-style company
    assert not learnable("Why do you want to work at Acme?")
    assert not learnable("Tell us about Example culture", "careers.example.com")
    assert not learnable("Is a family member employed by Deloitte?")
    assert not learnable("Full name")
    assert learnable("How many years have you used Kafka?", "careers.example.com")


def test_payment_and_one_time_code_fields_are_sensitive_and_never_learned() -> None:
    from applypilot.apply.memory import learnable
    from applypilot.apply.sensitivity import classify

    for label in (
        "Card number",
        "CVV",
        "One-time code",
        "Enter the OTP",
        "IBAN",
        "Bank account number",
    ):
        assert classify(label)[0], label
        assert not learnable(label), label
    assert not classify("Certification expiration date")[0]  # job-related, not a card


def test_the_learned_answer_table_is_capped_least_recently_used_first(env: dict[str, Any]) -> None:
    from applypilot.core.models import FieldMemory

    with session_scope(env["factory"]) as s:
        for i in range(6):
            s.add(
                FieldMemory(
                    question_hash=f"h{i}",
                    normalized_question=f"q{i}",
                    answer="a",
                    last_used=f"2026-01-0{i + 1}",
                )
            )
        s.flush()
        assert memory.trim(s, keep=4) == 2
        s.flush()
        assert {r.question_hash for r in memory.learned(s)} == {"h2", "h3", "h4", "h5"}


def test_the_token_file_is_never_empty_and_an_empty_token_authenticates_nobody(
    env: dict[str, Any], tmp_path: Path
) -> None:
    from applypilot.web.extension_api import TOKEN_FILE, load_token

    (tmp_path / TOKEN_FILE).write_text("  \n")  # a crash or a stray `touch` left it empty
    token = load_token(tmp_path)
    assert len(token) >= 40 and load_token(tmp_path) == token
    assert (tmp_path / TOKEN_FILE).stat().st_mode & 0o077 == 0
    assert not list(tmp_path.glob(f"{TOKEN_FILE}.*.tmp"))  # no temp file left behind
    # even if the token were somehow empty, "Bearer " + nothing must not get in
    loaded_app = client(env, hooks([]))[0]
    assert loaded_app.get("/ext/ping", headers={"authorization": "Bearer "}).status_code == 401
    assert loaded_app.get("/ext/ping", headers={"authorization": "Bearer ~"}).status_code == 401

"""Job facts: read on request, shown with their quotes, logged as spend, and off unless enabled."""

import re
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from test_apply_cli import env  # noqa: F401
from test_web_app import PASSWORD, SECRET, login, post

from applypilot.core.config import ExtractionConfig, load_config
from applypilot.core.db import session_scope
from applypilot.core.models import Job, LLMCall
from applypilot.job_facts import job_facts, rows
from applypilot.llm.clairic import Extracted, ExtractionResult
from applypilot.web.app import WebDeps, create_app
from applypilot.web.security import hash_password

ROOT = Path(__file__).resolve().parents[2]
PATH = "/client/v4/accounts/ACC123/ai/run/@cf/cloudflare/clairic"
URL = "https://api.cloudflare.com" + PATH
DESC = "We need 5+ years of Python. Remote (India). Apply by 2026-12-01. Tools: Python, Redis."
ANSWERS = {
    "years_required": {"type": "number", "value": 5, "confidence": 0.97},
    "work_arrangement": {"type": "text", "value": "Remote (India)", "confidence": 0.99},
    "location": {"type": "text", "value": None, "p_null": 0.98},
    "application_deadline": {"type": "date", "value": "2026-12-01", "confidence": 0.99},
    "required_tools": {"type": "list", "value": ["Python", "Redis"], "confidence": 0.95},
}


def extraction_loaded(env: dict[str, Any]) -> Any:
    base = load_config(Path(env["cfg"]), environ={"GROQ_API_KEY": "g", "CLOUDFLARE_API_TOKEN": "t"})
    ext = ExtractionConfig(enabled=True, path=PATH)
    return base.with_config(base.config.model_copy(update={"extraction": ext}))


def add_job(env: dict[str, Any], jid: str = "greenhouse:acme:77") -> None:
    posting = (
        f'{{"id": "{jid}", "ats": "greenhouse", "board": "acme", "job_id": "77", '
        '"company": "Acme", "title": "Backend Engineer", "location": "Remote"}'
    )
    with session_scope(env["factory"]) as s:
        s.add(
            Job(
                id=jid,
                source="x",
                company="Acme",
                title="Backend Engineer",
                description=DESC,
                meta_json=posting,
                state="scored",
            )
        )


def reply() -> httpx.Response:
    body = {"model": "clairic", "answers": ANSWERS, "usage": {"input_tokens": 400}}
    return httpx.Response(200, json={"result": body, "success": True, "errors": []})


@respx.mock
def test_facts_come_with_their_quotes_and_the_spend_is_logged(env: dict[str, Any]) -> None:
    add_job(env)
    respx.post(URL).mock(return_value=reply())
    out = job_facts(extraction_loaded(env), env["factory"], "greenhouse:acme:77")
    by = {r["label"]: r for r in out}
    assert by["Years of experience asked"]["value"] == "5"
    assert by["Remote, hybrid or on-site"]["quote"] == "Remote (India)"
    assert by["Required tools"]["value"] == "Python, Redis"
    assert by["Location"]["found"] is False and by["Location"]["value"] == ""
    with session_scope(env["factory"]) as s:
        call = s.query(LLMCall).filter_by(purpose="extract:job_facts").one()
        assert (
            call.model == "clairic"
            and call.input_tokens == 400
            and call.job_id == "greenhouse:acme:77"
        )
        assert call.cost_usd == pytest.approx(400 * 0.10 / 1_000_000)


def test_off_by_default_and_unknown_jobs_are_refused(env: dict[str, Any]) -> None:
    off = load_config(Path(env["cfg"]), environ={"GROQ_API_KEY": "g"})
    with pytest.raises(ValueError, match="extraction is off"):
        job_facts(off, env["factory"], "x")
    with pytest.raises(ValueError, match="no such job"):
        job_facts(extraction_loaded(env), env["factory"], "nope")


def test_rows_say_plainly_when_a_fact_is_not_stated() -> None:
    values = {name: Extracted(None) for name in ANSWERS}
    shown = rows(ExtractionResult(values=values))
    assert len(shown) == 5 and not any(r["found"] for r in shown)


def make_web(env: dict[str, Any], facts: Any) -> TestClient:
    deps = WebDeps(
        factory=env["factory"], data_dir=env["root"] / "data",
        config=load_config(Path(env["cfg"])).config, password_hash=hash_password(PASSWORD),
        session_secret=SECRET, allowed_hosts=["testserver"], job_facts=facts,
    )  # fmt: skip
    return TestClient(create_app(deps), follow_redirects=False)


def test_the_job_page_reads_facts_on_request_and_shows_quotes_escaped(env: dict[str, Any]) -> None:
    add_job(env)
    seen: list[str] = []

    def fake(job_id: str) -> list[dict[str, Any]]:
        seen.append(job_id)
        return [
            {
                "label": "Location",
                "value": "Pune",
                "found": True,
                "quote": "<b>Pune</b>",
                "confidence": 97,
            }
        ]

    c = make_web(env, fake)
    csrf = login(c)
    before = c.get("/jobs/greenhouse:acme:77").text
    assert "Read facts from the posting" in before and "Pune" not in before
    page = post(c, "/jobs/greenhouse:acme:77/facts", csrf).text
    assert seen == ["greenhouse:acme:77"] and "Facts from the posting" in page
    assert "<q>&lt;b&gt;Pune&lt;/b&gt;</q>" in page and "<q><b>" not in page  # the quote is escaped


def test_without_extraction_the_job_page_has_no_facts_section_and_the_route_refuses(
    env: dict[str, Any],
) -> None:
    add_job(env)
    c = make_web(env, None)
    csrf = login(c)
    assert "Facts from the posting" not in c.get("/jobs/greenhouse:acme:77").text
    r = post(c, "/jobs/greenhouse:acme:77/facts", csrf)
    assert r.status_code == 303 and "err=" in r.headers["location"]


def test_a_failed_read_is_a_message_not_a_stack_trace(env: dict[str, Any]) -> None:
    from applypilot.llm.clairic import ExtractionError

    add_job(env)

    def boom(_job: str) -> list[dict[str, Any]]:
        raise ExtractionError("Clairic HTTP 500")

    c = make_web(env, boom)
    csrf = login(c)
    r = post(c, "/jobs/greenhouse:acme:77/facts", csrf)
    assert r.status_code == 303 and re.search(r"err=.*Clairic", r.headers["location"])

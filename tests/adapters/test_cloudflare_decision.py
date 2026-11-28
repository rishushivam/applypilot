"""Cloudflare's Clef speaks the System One contract through the Jev slot: the REST envelope is
unwrapped, errors are named without leaking the token, and long question lists are split."""

import json
from typing import Any

import httpx
import pytest
import respx

from applypilot.core.config import DecisionTask, JevConfig
from applypilot.llm.decision import DecisionBackendError, NoulQuestion, ScoreQuestion
from applypilot.llm.jev import JevDecisionClient

BASE = "https://api.cloudflare.com"
PATH = "/client/v4/accounts/ACC123/ai/run/@cf/cloudflare/clef-flash"
URL = BASE + PATH
TOKEN = "cf-secret-token"  # noqa: S105
CFG = {
    "base_url": BASE, "path": PATH, "model": "clef-flash", "label": "Cloudflare Clef",
    "max_questions": 64, "input_price_per_mtok": 0.09,
}  # fmt: skip


def client(**over: Any) -> JevDecisionClient:
    return JevDecisionClient(JevConfig(**{**CFG, **over}), TOKEN)


def noul_answers(body: dict[str, Any], tokens: int = 1000) -> dict[str, Any]:
    return {
        "model": "clef-flash",
        "answers": {qid: {"type": "noul", "noul": 0.9, "confidence": 0.95} for qid in body["questions"]},
        "usage": {"input_tokens": tokens, "output_tokens": 0},
    }  # fmt: skip


def envelope(result: Any, success: bool = True, errors: list[Any] | None = None) -> dict[str, Any]:
    return {"result": result, "success": success, "errors": errors or [], "messages": []}


@respx.mock
def test_the_cloudflare_envelope_is_unwrapped_and_priced_from_the_config() -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        body = json.loads(request.content)
        assert body["model"] == "clef-flash"
        return httpx.Response(200, json=envelope(noul_answers(body, tokens=2_000_000)))

    respx.post(URL).mock(side_effect=reply)
    out = client().decide(DecisionTask.SCORE, "state", [NoulQuestion(id="q", statement="s")])
    assert out.answers[0].value is True and out.model == "clef-flash"
    assert out.cost_usd == pytest.approx(0.18)  # 2M input tokens at $0.09 per million, output free


@respx.mock
def test_an_error_envelope_on_http_200_is_a_named_failure_without_the_token() -> None:
    err = [{"code": 10000, "message": "Authentication error"}]
    respx.post(URL).mock(return_value=httpx.Response(200, json=envelope(None, False, err)))
    with pytest.raises(DecisionBackendError) as exc:
        client().decide(DecisionTask.SCORE, "s", [NoulQuestion(id="q", statement="s")])
    text = str(exc.value)
    assert "Cloudflare Clef reported an error" in text and "10000" in text and TOKEN not in text


@respx.mock
def test_http_errors_are_labelled_with_the_provider_and_never_leak_the_token() -> None:
    respx.post(URL).mock(return_value=httpx.Response(403, json=envelope(None, False, [])))
    with pytest.raises(DecisionBackendError) as exc:
        client().decide(DecisionTask.SCORE, "s", [NoulQuestion(id="q", statement="s")])
    assert "Cloudflare Clef HTTP 403" in str(exc.value) and TOKEN not in str(exc.value)


@respx.mock
def test_long_question_lists_are_split_at_the_limit_and_merged_in_order() -> None:
    sizes: list[int] = []

    def reply(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sizes.append(len(body["questions"]))
        return httpx.Response(200, json=envelope(noul_answers(body, tokens=500)))

    respx.post(URL).mock(side_effect=reply)
    qs = [NoulQuestion(id=f"q{i}", statement="s") for i in range(130)]
    out = client().decide(DecisionTask.TAILOR_SELECT, "state", qs)
    assert sizes == [64, 64, 2]
    assert [a.id for a in out.answers] == [q.id for q in qs]
    assert out.usage.input_tokens == 1500
    assert out.cost_usd == pytest.approx(1500 * 0.09 / 1_000_000)


@respx.mock
def test_without_a_limit_everything_goes_in_one_request() -> None:
    calls = respx.post(URL).mock(
        side_effect=lambda r: httpx.Response(200, json=noul_answers(json.loads(r.content)))
    )
    qs = [NoulQuestion(id=f"q{i}", statement="s") for i in range(100)]
    client(max_questions=None).decide(DecisionTask.SCORE, "state", qs)
    assert calls.call_count == 1


@respx.mock
def test_a_score_question_through_clef_uses_the_same_parsing_as_jev() -> None:
    rubric = ["poor", "ok", "great", "excellent"]
    q = ScoreQuestion(id="fit", prompt="How well?", rubric=rubric)
    answer = {"type": "score", "score": 0.9, "confidence": 0.8,
              "probabilities": {"0": 0.0, "1": 0.1, "2": 0.2, "3": 0.7}}  # fmt: skip
    body = {"model": "clef-flash", "answers": {"fit": answer}, "usage": {"input_tokens": 10}}
    respx.post(URL).mock(return_value=httpx.Response(200, json=envelope(body)))
    out = client().decide(DecisionTask.SCORE, "s", [q])
    assert out.answers[0].value == "excellent"

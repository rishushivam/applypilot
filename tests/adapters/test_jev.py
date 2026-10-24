import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from structlog.testing import capture_logs

from applypilot.core.config import DecisionConfig, DecisionTask, JevConfig, load_config
from applypilot.llm.decision import (
    ChoiceQuestion,
    DecisionBackendError,
    DecisionClient,
    NoulQuestion,
    Question,
    ScoreQuestion,
    build_decision_client,
)
from applypilot.llm.fake_decision import FakeDecisionClient
from applypilot.llm.jev import JevDecisionClient, build_request, jev_factory
from applypilot.llm.stack import build_decisions

ROOT = Path(__file__).resolve().parents[2]
URL = "https://api.typesafe.ai/v1/systemone"
T = DecisionTask
CHOICE = ChoiceQuestion(
    id="team", prompt="Which team?", options=["billing", "tech"], descriptions={"billing": "money"}
)
SCORE = ScoreQuestion(id="fit", prompt="How fit?", rubric=["poor", "ok", "great"])
NOUL = NoulQuestion(id="visa", statement="requires a visa")
QS: list[Question] = [CHOICE, SCORE, NOUL]

RESPONSE: dict[str, Any] = {
    "model": "jev-1.13.0",
    "answers": {
        "team": {"type": "choice", "choice": "tech", "confidence": 0.9, "probabilities": {"billing": 0.1, "tech": 0.9}},
        "fit": {"type": "score", "score": 0.67, "confidence": 0.8,
                "probabilities": {"0": 0.05, "1": 0.15, "2": 0.8}, "legend": {"0": "poor", "1": "ok", "2": "great"}},
        "visa": {"type": "noul", "noul": 0.2, "confidence": 0.95},
    },
    "usage": {"input_tokens": 1_000_000, "output_tokens": 73},
}  # fmt: skip


def client(key: str = "jev-secret-key", **cfg: Any) -> JevDecisionClient:
    return JevDecisionClient(JevConfig(**cfg), key)


# ---- request -------------------------------------------------------------------------------------


def test_request_shape_matches_the_documented_contract() -> None:
    body = build_request("jev-latest", {"candidate": {"x": 1}, "job": "text"}, QS)
    assert body["model"] == "jev-latest" and body["state"] == {"candidate": {"x": 1}, "job": "text"}
    q = body["questions"]
    assert q["team"] == {
        "type": "choice",
        "instructions": "Which team?",
        "criteria": {"billing": "money", "tech": "tech"},
    }
    assert q["fit"] == {
        "type": "score",
        "instructions": "How fit?",
        "criteria": ["poor", "ok", "great"],
    }
    assert q["visa"] == {"type": "noul", "instructions": "requires a visa"}


def test_string_state_is_passed_through() -> None:
    assert build_request("m", "hello", [NOUL])["state"] == "hello"


@respx.mock
def test_posts_with_bearer_auth_and_maps_answers_usage_and_cost() -> None:
    route = respx.post(URL).mock(return_value=httpx.Response(200, json=RESPONSE))
    resp = client().decide(T.SCORE, "state", QS)
    req = route.calls[0].request
    assert req.headers["authorization"] == "Bearer jev-secret-key"
    assert json.loads(req.content)["questions"]["fit"]["type"] == "score"
    team, fit, visa = resp.answers
    assert team.value == "tech" and team.probabilities == {
        "billing": pytest.approx(0.1),
        "tech": pytest.approx(0.9),
    }
    assert (
        fit.value == "great"
        and fit.confidence == 0.8
        and fit.probabilities["great"] == pytest.approx(0.8)
    )
    assert (
        visa.value is False
        and visa.probabilities["true"] == pytest.approx(0.2)
        and visa.confidence == 0.95
    )
    assert resp.model == "jev-1.13.0"
    assert resp.cost_usd == pytest.approx(0.042)  # $0.042 per 1M input tokens, output free
    assert resp.usage.input_tokens == 1_000_000 and resp.usage.output_tokens == 73


@respx.mock
def test_score_without_probabilities_falls_back_to_position() -> None:
    body = json.loads(json.dumps(RESPONSE))
    body["answers"]["fit"] = {"type": "score", "score": 1.0, "confidence": 0.7}
    respx.post(URL).mock(return_value=httpx.Response(200, json=body))
    fit = client().decide(T.SCORE, "s", [SCORE]).answers[0]
    assert fit.value == "great" and fit.probabilities == {"great": 1.0}


@respx.mock
def test_score_probabilities_keyed_by_label_are_understood() -> None:
    body = json.loads(json.dumps(RESPONSE))
    body["answers"]["fit"]["probabilities"] = {"poor": 0.1, "ok": 0.7, "great": 0.2}
    respx.post(URL).mock(return_value=httpx.Response(200, json=body))
    assert client().decide(T.SCORE, "s", [SCORE]).answers[0].value == "ok"


def test_gateway_route_is_only_a_different_url() -> None:
    c = JevDecisionClient(
        JevConfig(base_url="https://gateway.example.com/jev/", path="/v9/decide"), "k"
    )
    assert c._url == "https://gateway.example.com/jev/v9/decide"


# ---- failures become backend errors (so DecisionClient can retry and fall back) --------------


@respx.mock
@pytest.mark.parametrize("status", [400, 401, 429, 500, 503])
def test_http_errors_become_backend_errors_without_leaking_the_key(status: int) -> None:
    respx.post(URL).mock(
        return_value=httpx.Response(
            status, text="jev-secret-key rejected", headers={"retry-after": "4"}
        )
    )
    with pytest.raises(DecisionBackendError) as e:
        client().decide(T.SCORE, "s", QS)
    assert f"HTTP {status}" in str(e.value) and "jev-secret-key" not in str(e.value)


@respx.mock
def test_timeouts_and_network_errors_become_backend_errors() -> None:
    respx.post(URL).mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(DecisionBackendError, match="ReadTimeout"):
        client().decide(T.SCORE, "s", QS)


@respx.mock
@pytest.mark.parametrize(
    "payload",
    [
        {"nope": 1},
        {"answers": {"team": {"choice": "tech"}}},  # no confidence
        {"answers": {"team": "tech"}},
        {
            "answers": {k: v for k, v in RESPONSE["answers"].items() if k != "visa"}
        },  # missing question
    ],
)
def test_malformed_responses_are_rejected(payload: dict[str, Any]) -> None:
    respx.post(URL).mock(return_value=httpx.Response(200, json=payload))
    with pytest.raises(DecisionBackendError):
        client().decide(T.SCORE, "s", QS)


@respx.mock
def test_non_json_body_is_rejected() -> None:
    respx.post(URL).mock(return_value=httpx.Response(200, content=b"<html>"))
    with pytest.raises(DecisionBackendError):
        client().decide(T.SCORE, "s", QS)


@respx.mock
def test_out_of_range_score_level_rejected() -> None:
    body = json.loads(json.dumps(RESPONSE))
    body["answers"]["fit"]["probabilities"] = {"7": 1.0}
    respx.post(URL).mock(return_value=httpx.Response(200, json=body))
    with pytest.raises(DecisionBackendError, match="out of range"):
        client().decide(T.SCORE, "s", [SCORE])


# ---- activation rules through DecisionClient ---------------------------------------------------


@respx.mock
def test_jev_answers_are_validated_by_code_so_an_invented_option_falls_back() -> None:
    body = json.loads(json.dumps(RESPONSE))
    body["answers"]["team"]["choice"] = "marketing"  # not an offered option
    route = respx.post(URL).mock(return_value=httpx.Response(200, json=body))
    fb = FakeDecisionClient()
    dc = DecisionClient(DecisionConfig(jev_tasks=["score"]), fb, client())
    res = dc.decide(T.SCORE, "s", QS)
    assert res.backend == "fallback" and res.fell_back and route.call_count == 2  # retried once


@respx.mock
def test_jev_never_called_when_task_not_approved_and_shadow_off() -> None:
    route = respx.post(URL).mock(return_value=httpx.Response(200, json=RESPONSE))
    dc = DecisionClient(DecisionConfig(jev_tasks=["intake"]), FakeDecisionClient(), client())
    assert dc.decide(T.SCORE, "s", QS).backend == "fallback"
    assert route.call_count == 0


@respx.mock
def test_shadow_mode_calls_jev_and_logs_both_but_returns_fallback() -> None:
    route = respx.post(URL).mock(return_value=httpx.Response(200, json=RESPONSE))
    dc = DecisionClient(DecisionConfig(shadow_mode=True), FakeDecisionClient(), client())
    with capture_logs() as logs:
        res = dc.decide(T.SCORE, "s", QS)
    assert res.backend == "fallback" and route.call_count == 1
    shadow = next(e for e in logs if e["event"] == "decision.shadow")
    assert shadow["ok"] and shadow["jev_model"] == "jev-latest"


@respx.mock
def test_approved_task_uses_jev_and_flags_use_jev_thresholds() -> None:
    respx.post(URL).mock(return_value=httpx.Response(200, json=RESPONSE))
    dc = DecisionClient(DecisionConfig(jev_tasks=["score"]), FakeDecisionClient(), client())
    res = dc.decide(T.SCORE, "s", QS)
    assert res.backend == "jev" and res.model == "jev-1.13.0"
    assert [a.flag for a in res.answers] == [
        "green",
        "yellow",
        "green",
    ]  # 0.9, 0.8, 0.95 vs 0.85/0.60


# ---- inactive without a key: the stack ----------------------------------------------------------


def test_stack_without_key_never_builds_or_calls_jev(monkeypatch: pytest.MonkeyPatch) -> None:
    loaded = load_config(ROOT / "config.groq.example.yaml", environ={"GROQ_API_KEY": "g"})
    with respx.mock(assert_all_called=False) as router:
        route = router.post(URL).mock(return_value=httpx.Response(200, json=RESPONSE))
        with capture_logs() as logs:
            dc = build_decisions(loaded)
        assert next(e for e in logs if e["event"] == "decision.backend")["reason"] == "no_jev_key"
        assert route.call_count == 0 and dc.breaker.state == "closed"


def test_stack_with_key_builds_jev_but_stays_on_fallback_until_a_task_is_approved() -> None:
    loaded = load_config(
        ROOT / "config.groq.example.yaml", environ={"GROQ_API_KEY": "g", "JEV_API_KEY": "jk"}
    )
    with capture_logs() as logs:
        build_decisions(loaded)
    start = next(e for e in logs if e["event"] == "decision.backend")
    assert start["active"] == "auto" and start["jev_tasks"] == []


def test_backend_override_forces_one_backend() -> None:
    loaded = load_config(
        ROOT / "config.groq.example.yaml", environ={"GROQ_API_KEY": "g", "JEV_API_KEY": "jk"}
    )
    with capture_logs() as logs:
        build_decisions(loaded, backend_override="fallback")
    assert next(e for e in logs if e["event"] == "decision.backend")["reason"] == "config_fallback"
    with pytest.raises(Exception, match="Jev key"):
        build_decisions(
            load_config(ROOT / "config.groq.example.yaml", environ={"GROQ_API_KEY": "g"}),
            backend_override="jev",
        )


def test_factory_returns_a_jev_client_and_build_without_adapter_falls_back() -> None:
    assert isinstance(jev_factory(JevConfig(), "k"), JevDecisionClient)
    loaded = load_config(
        ROOT / "config.groq.example.yaml", environ={"GROQ_API_KEY": "g", "JEV_API_KEY": "jk"}
    )
    with capture_logs() as logs:
        build_decision_client(loaded, FakeDecisionClient())
    assert (
        next(e for e in logs if e["event"] == "decision.backend")["reason"]
        == "jev_adapter_unavailable"
    )

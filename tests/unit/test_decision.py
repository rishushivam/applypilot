from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from structlog.testing import capture_logs

from applypilot.core.config import DecisionConfig, DecisionTask, load_config
from applypilot.core.costs import CostCapExceeded
from applypilot.llm.decision import (
    Answer,
    ChoiceQuestion,
    CircuitBreaker,
    DecisionBackendError,
    DecisionClient,
    DecisionError,
    DecisionRecord,
    DecisionUnavailable,
    InvalidDecisionAnswer,
    NoulQuestion,
    Question,
    ScoreQuestion,
    StateTooLarge,
    build_decision_client,
    flag_for,
    validate_answers,
)
from applypilot.llm.fake_decision import FakeDecisionClient
from applypilot.llm.types import CallRecord

T = DecisionTask
ROOT = Path(__file__).resolve().parents[2]
CHOICE = ChoiceQuestion(id="c", options=["a", "b", "c"])
SCORE = ScoreQuestion(id="s", rubric=["low", "mid", "high"])
NOUL = NoulQuestion(id="n", statement="is expired")
QS: list[Question] = [CHOICE, SCORE, NOUL]


def cfg(**over: Any) -> DecisionConfig:
    return DecisionConfig.model_validate(over)


def jev_fake(**kw: Any) -> FakeDecisionClient:
    return FakeDecisionClient(name="jev", model="jev-fake", **kw)


# ---- question and answer contracts -------------------------------------------------------------


def test_choice_limits() -> None:
    ChoiceQuestion(id="x", options=[str(i) for i in range(255)])
    with pytest.raises(ValidationError):
        ChoiceQuestion(id="x", options=[str(i) for i in range(256)])
    with pytest.raises(ValidationError):
        ChoiceQuestion(id="x", options=["a", "a"])
    with pytest.raises(ValidationError):
        ChoiceQuestion(id="x", options=[])


def test_score_needs_ordered_unique_rubric() -> None:
    with pytest.raises(ValidationError):
        ScoreQuestion(id="x", rubric=["only"])
    with pytest.raises(ValidationError):
        ScoreQuestion(id="x", rubric=["a", "a"])


def _ans(**kw: Any) -> Answer:
    base: dict[str, Any] = {
        "id": "c",
        "kind": "choice",
        "value": "a",
        "probabilities": {"a": 0.9, "b": 0.1},
        "confidence": 0.9,
    }
    base.update(kw)
    return Answer(**base)


@pytest.mark.parametrize(
    "bad",
    [
        {"value": "zzz"},  # invented option
        {"confidence": 1.5},
        {"probabilities": {"a": 0.5}},  # does not sum to 1
        {"probabilities": {"a": 0.5, "invented": 0.5}},
        {"id": "other"},
        {"kind": "noul", "value": True, "probabilities": {"true": 1.0}},
    ],
)
def test_validate_rejects_bad_choice_answers(bad: dict[str, Any]) -> None:
    with pytest.raises(InvalidDecisionAnswer):
        validate_answers([CHOICE], [_ans(**bad)])


def test_validate_accepts_good_answer_and_rejects_duplicates_and_missing() -> None:
    validate_answers([CHOICE], [_ans()])
    with pytest.raises(InvalidDecisionAnswer):
        validate_answers([CHOICE], [_ans(), _ans()])
    with pytest.raises(InvalidDecisionAnswer):
        validate_answers([CHOICE, SCORE], [_ans()])


def test_validate_noul_and_score() -> None:
    n = Answer(
        id="n", kind="noul", value=True, probabilities={"true": 0.8, "false": 0.2}, confidence=0.8
    )
    validate_answers([NOUL], [n])
    with pytest.raises(InvalidDecisionAnswer):
        validate_answers([NOUL], [n.model_copy(update={"value": "yes"})])
    with pytest.raises(InvalidDecisionAnswer):
        validate_answers([NOUL], [n.model_copy(update={"probabilities": {"maybe": 1.0}})])
    s = Answer(id="s", kind="score", value="mid", probabilities={"mid": 1.0}, confidence=0.7)
    validate_answers([SCORE], [s])
    with pytest.raises(InvalidDecisionAnswer):
        validate_answers([SCORE], [s.model_copy(update={"value": "extreme"})])


# ---- circuit breaker -----------------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def test_breaker_opens_after_n_consecutive_failures_and_closes_after_trial_success() -> None:
    clock = Clock()
    b = CircuitBreaker(3, 60, clock)
    assert str(b.state) == "closed" and b.allow()
    b.record_failure()
    b.record_failure()
    b.record_success()  # consecutive count resets
    b.record_failure()
    b.record_failure()
    assert str(b.state) == "closed"
    b.record_failure()
    assert str(b.state) == "open" and not b.allow()
    clock.t += 59
    assert not b.allow()
    clock.t += 2
    assert b.allow() and str(b.state) == "half_open"
    b.record_success()
    assert str(b.state) == "closed" and b.allow()


def test_breaker_reopens_when_trial_fails() -> None:
    clock = Clock()
    b = CircuitBreaker(1, 10, clock)
    b.record_failure()
    clock.t += 11
    assert b.allow()
    b.record_failure()
    assert str(b.state) == "open" and not b.allow()
    clock.t += 11
    assert b.allow()


# ---- backend selection ---------------------------------------------------------------------------


def test_no_jev_key_means_fallback_with_single_startup_line() -> None:
    fb = FakeDecisionClient()
    loaded = load_config(ROOT / "config.example.yaml", environ={})
    with capture_logs() as logs:
        client = build_decision_client(loaded, fb)
        res = client.decide(T.SCORE, {"job": "x"}, QS)
    startup = [e for e in logs if e["event"] == "decision.backend"]
    assert len(startup) == 1
    assert startup[0]["active"] == "fallback" and startup[0]["reason"] == "no_jev_key"
    assert res.backend == "fallback" and not res.fell_back
    assert len(fb.calls) == 1


def test_whole_pipeline_of_task_types_runs_with_no_jev_key() -> None:
    loaded = load_config(ROOT / "config.example.yaml", environ={})
    client = build_decision_client(loaded, FakeDecisionClient())
    for task in DecisionTask:
        assert client.decide(task, "state", QS).backend == "fallback"


def test_key_present_but_no_adapter_still_falls_back_without_error() -> None:
    loaded = load_config(ROOT / "config.example.yaml", environ={"JEV_API_KEY": "k"})
    with capture_logs() as logs:
        client = build_decision_client(loaded, FakeDecisionClient())
    assert [e["reason"] for e in logs if e["event"] == "decision.backend"] == [
        "jev_adapter_unavailable"
    ]
    assert client.decide(T.SCORE, "s", QS).backend == "fallback"


def test_factory_builds_jev_when_key_present_and_passes_key() -> None:
    seen: list[tuple[Any, str]] = []

    def factory(jcfg: Any, key: str) -> FakeDecisionClient:
        seen.append((jcfg, key))
        return jev_fake()

    loaded = load_config(ROOT / "config.example.yaml", environ={"JEV_API_KEY": "secret-k"})
    client = build_decision_client(loaded, FakeDecisionClient(), factory)
    assert seen[0][1] == "secret-k"
    assert client.decide(T.SCORE, "s", QS).backend == "fallback"  # key present, task not approved


def test_backend_jev_without_key_is_a_config_error() -> None:
    with pytest.raises(Exception, match="Jev key"):
        DecisionClient(cfg(backend="jev"), FakeDecisionClient(), None)


def test_backend_fallback_never_uses_jev_even_with_key() -> None:
    jev = jev_fake()
    c = DecisionClient(cfg(backend="fallback", jev_tasks=["score"]), FakeDecisionClient(), jev)
    assert c.decide(T.SCORE, "s", QS).backend == "fallback"
    assert jev.calls == []


def test_key_present_task_not_approved_uses_fallback_and_does_not_call_jev() -> None:
    jev, fb = jev_fake(), FakeDecisionClient()
    c = DecisionClient(cfg(jev_tasks=["intake"]), fb, jev)
    assert c.decide(T.SCORE, "s", QS).backend == "fallback"
    assert jev.calls == [] and len(fb.calls) == 1


def test_approved_task_uses_jev() -> None:
    jev, fb = jev_fake(), FakeDecisionClient()
    c = DecisionClient(cfg(jev_tasks=["score"]), fb, jev)
    res = c.decide(T.SCORE, "s", QS)
    assert res.backend == "jev" and res.model == "jev-fake" and fb.calls == []


def test_shadow_mode_logs_both_answers_and_returns_fallback() -> None:
    jev, fb = jev_fake(confidence=0.99), FakeDecisionClient(confidence=0.9)
    c = DecisionClient(cfg(shadow_mode=True), fb, jev)
    with capture_logs() as logs:
        res = c.decide(T.SCORE, "s", QS)
    assert res.backend == "fallback" and len(jev.calls) == 1
    (shadow,) = [e for e in logs if e["event"] == "decision.shadow"]
    assert shadow["ok"] is True and shadow["jev"] and shadow["primary"]
    assert shadow["jev"][0][2] == 0.99 and shadow["primary"][0][2] == 0.9


def test_shadow_failure_is_harmless_and_does_not_trip_breaker() -> None:
    jev = jev_fake(always_fail=DecisionBackendError("down"))
    c = DecisionClient(
        cfg(shadow_mode=True, breaker={"failure_threshold": 1}), FakeDecisionClient(), jev
    )
    for _ in range(3):
        assert c.decide(T.SCORE, "s", QS).backend == "fallback"
    assert str(c.breaker.state) == "closed"


def test_shadow_off_by_default() -> None:
    assert cfg().shadow_mode is False


# ---- failure handling ----------------------------------------------------------------------------


def test_jev_error_retries_once_then_succeeds_without_fallback() -> None:
    jev, fb = jev_fake(failures=[DecisionBackendError("timeout")]), FakeDecisionClient()
    c = DecisionClient(cfg(jev_tasks=["score"]), fb, jev)
    res = c.decide(T.SCORE, "s", QS)
    assert res.backend == "jev" and len(jev.calls) == 2 and fb.calls == []


def test_jev_fails_twice_falls_back_for_that_call() -> None:
    jev = jev_fake(failures=[DecisionBackendError("429"), DecisionBackendError("429")])
    fb = FakeDecisionClient()
    c = DecisionClient(cfg(jev_tasks=["score"]), fb, jev)
    res = c.decide(T.SCORE, "s", QS)
    assert res.backend == "fallback" and res.fell_back
    assert res.reason == "jev_failed:DecisionBackendError" and len(jev.calls) == 2


def test_invalid_jev_answer_is_a_failure_and_falls_back() -> None:
    bad = lambda _t, qs: [  # noqa: E731
        Answer(id=q.id, kind=q.kind, value="INVENTED", probabilities={}, confidence=0.99)
        for q in qs
    ]
    jev = jev_fake(responder=bad)
    c = DecisionClient(cfg(jev_tasks=["score"]), FakeDecisionClient(), jev)
    res = c.decide(T.SCORE, "s", [CHOICE])
    assert res.backend == "fallback" and res.fell_back
    assert res.answers[0].value in CHOICE.options


def test_breaker_opens_then_skips_jev_then_recovers() -> None:
    clock = Clock()
    jev = jev_fake(always_fail=DecisionBackendError("down"))
    fb = FakeDecisionClient()
    c = DecisionClient(
        cfg(jev_tasks=["score"], breaker={"failure_threshold": 2, "cooldown_s": 60}),
        fb,
        jev,
        clock=clock,
    )
    c.decide(T.SCORE, "s", QS)
    c.decide(T.SCORE, "s", QS)
    assert str(c.breaker.state) == "open" and len(jev.calls) == 4
    res = c.decide(T.SCORE, "s", QS)  # open: jev not even tried
    assert len(jev.calls) == 4 and res.fell_back and res.reason == "circuit_open"
    clock.t += 61
    jev._always_fail = None  # Jev recovers
    res = c.decide(T.SCORE, "s", QS)
    assert res.backend == "jev" and str(c.breaker.state) == "closed"


def test_breaker_reopens_if_trial_call_fails() -> None:
    clock = Clock()
    jev = jev_fake(always_fail=DecisionBackendError("down"))
    c = DecisionClient(
        cfg(jev_tasks=["score"], breaker={"failure_threshold": 1, "cooldown_s": 10}),
        FakeDecisionClient(),
        jev,
        clock=clock,
    )
    c.decide(T.SCORE, "s", QS)
    assert str(c.breaker.state) == "open"
    clock.t += 11
    c.decide(T.SCORE, "s", QS)  # half-open trial fails
    assert str(c.breaker.state) == "open"


def test_fallback_failure_raises_unavailable_never_guesses() -> None:
    fb = FakeDecisionClient(always_fail=DecisionBackendError("llm down"))
    c = DecisionClient(cfg(), fb, None)
    with pytest.raises(DecisionUnavailable):
        c.decide(T.SCORE, "s", QS)


def test_both_backends_failing_raises_unavailable() -> None:
    jev = jev_fake(always_fail=DecisionBackendError("x"))
    fb = FakeDecisionClient(always_fail=DecisionBackendError("y"))
    c = DecisionClient(cfg(jev_tasks=["score"]), fb, jev)
    with pytest.raises(DecisionUnavailable):
        c.decide(T.SCORE, "s", QS)


def test_fallback_answer_outside_option_set_is_rejected_too() -> None:
    bad = lambda _t, qs: [  # noqa: E731
        Answer(id=q.id, kind=q.kind, value="INVENTED", probabilities={}, confidence=0.99)
        for q in qs
    ]
    c = DecisionClient(cfg(), FakeDecisionClient(responder=bad), None)
    with pytest.raises(DecisionUnavailable):
        c.decide(T.SCORE, "s", [CHOICE])


# ---- thresholds ----------------------------------------------------------------------------------


def test_flag_boundaries() -> None:
    from applypilot.core.config import Thresholds

    th = Thresholds(green=0.9, yellow=0.6)
    assert [flag_for(c, th) for c in (0.95, 0.9, 0.89, 0.6, 0.59)] == [
        "green", "green", "yellow", "yellow", "red",
    ]  # fmt: skip


def test_same_confidence_gets_different_flags_per_backend() -> None:
    conf = 0.88  # jev green (>=0.85) but fallback only yellow (green at 0.92)
    fb_client = DecisionClient(cfg(), FakeDecisionClient(confidence=conf), None)
    jev_client = DecisionClient(
        cfg(jev_tasks=["score"]), FakeDecisionClient(), jev_fake(confidence=conf)
    )
    assert {a.flag for a in fb_client.decide(T.SCORE, "s", QS).answers} == {"yellow"}
    assert {a.flag for a in jev_client.decide(T.SCORE, "s", QS).answers} == {"green"}


def test_low_confidence_is_red_never_silent() -> None:
    c = DecisionClient(cfg(), FakeDecisionClient(confidence=0.3), None)
    assert {a.flag for a in c.decide(T.SCORE, "s", QS).answers} == {"red"}


# ---- input limits, logging, cost hooks -----------------------------------------------------------


def test_state_larger_than_limit_rejected() -> None:
    c = DecisionClient(cfg(max_state_tokens=100), FakeDecisionClient(), None)
    with pytest.raises(StateTooLarge):
        c.decide(T.SCORE, "x" * 1000, QS)


def test_no_questions_or_duplicate_ids_rejected() -> None:
    c = DecisionClient(cfg(), FakeDecisionClient(), None)
    with pytest.raises(DecisionError):
        c.decide(T.SCORE, "s", [])
    with pytest.raises(DecisionError):
        c.decide(T.SCORE, "s", [CHOICE, CHOICE])


def test_every_decision_logs_backend_model_latency_cost_confidence() -> None:
    c = DecisionClient(cfg(), FakeDecisionClient(model="m1", cost_usd=0.002, confidence=0.9), None)
    with capture_logs() as logs:
        c.decide(T.FIELD_MAP, "s", QS, job_id="j9")
    (e,) = [x for x in logs if x["event"] == "decision"]
    assert e["backend"] == "fallback" and e["model"] == "m1" and e["cost_usd"] == 0.002
    assert e["latency_ms"] >= 0 and e["confidences"] == [0.9, 0.9, 0.9]
    assert e["task"] == "field_map" and e["job_id"] == "j9"


def test_on_decision_hook_and_recorder() -> None:
    records: list[DecisionRecord] = []
    calls: list[CallRecord] = []

    class Rec:
        def before(self, job_id: str | None) -> None:
            calls.append(
                CallRecord(job_id=job_id, purpose="before", model="", usage=_u(), cost_usd=0)
            )

        def record(self, rec: CallRecord) -> None:
            calls.append(rec)

    c = DecisionClient(
        cfg(), FakeDecisionClient(cost_usd=0.01), None, recorder=Rec(), on_decision=records.append
    )
    c.decide(T.SCORE, "s", QS, job_id="j1")
    assert records[0].backend == "fallback" and records[0].task == "score"
    assert calls[1].purpose == "decision:score" and calls[1].cost_usd == 0.01


def _u() -> Any:
    from applypilot.llm.types import Usage

    return Usage()


def test_cost_cap_propagates_and_does_not_trigger_fallback() -> None:
    class Capped:
        def before(self, job_id: str | None) -> None:
            raise CostCapExceeded("cap")

        def record(self, rec: CallRecord) -> None:
            raise AssertionError("unreachable")

    fb = FakeDecisionClient()
    c = DecisionClient(cfg(jev_tasks=["score"]), fb, jev_fake(), recorder=Capped())
    with pytest.raises(CostCapExceeded):
        c.decide(T.SCORE, "s", QS)
    assert fb.calls == []


# ---- the fake itself -----------------------------------------------------------------------------


def test_fake_default_answers_validate_for_every_question_kind() -> None:
    fake = FakeDecisionClient(confidence=0.8)
    resp = fake.decide(T.SCORE, "s", QS)
    validate_answers(QS, resp.answers)
    assert all(a.confidence == 0.8 for a in resp.answers)


def test_fake_failures_consumed_in_order_then_succeed() -> None:
    fake = FakeDecisionClient(failures=[DecisionBackendError("a"), None])
    with pytest.raises(DecisionBackendError):
        fake.decide(T.SCORE, "s", QS)
    fake.decide(T.SCORE, "s", QS)
    fake.decide(T.SCORE, "s", QS)
    assert len(fake.calls) == 3


def test_config_yaml_roundtrip_of_decision_section(tmp_path: Path) -> None:
    data = yaml.safe_load((ROOT / "config.example.yaml").read_text())
    data["decision"]["jev_tasks"] = ["score", "guardrail"]
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump(data))
    assert load_config(p, environ={}).config.decision.jev_tasks == [T.SCORE, T.GUARDRAIL]

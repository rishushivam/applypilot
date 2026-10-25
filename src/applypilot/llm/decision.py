"""DecisionClient: typed questions about a state, answered by Jev or the LLM fallback.

Rule: a backend picks a key, option or score; code supplies every value. Code validates every
answer against the allowed option set regardless of backend. Backends are Jev (Phase 1 adapter) and
FallbackDecisionClient (Phase 1, answers through LLMClient). Both are injected, so the whole system
runs with no Jev key.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Annotated, Any, Literal, Protocol

import structlog
from pydantic import BaseModel, ConfigDict, Field, field_validator

from applypilot.core.config import (
    ConfigError,
    DecisionConfig,
    DecisionTask,
    JevConfig,
    LoadedConfig,
    Thresholds,
)
from applypilot.llm.client import CallRecorder
from applypilot.llm.types import CallRecord, Usage

MAX_OPTIONS = 255  # Jev's Choice limit; longer lists use two stages (score, then choose)
MAX_RUBRIC = 10  # Jev's Score takes 2 to 10 levels
PROB_TOLERANCE = 0.05
BackendName = Literal["jev", "fallback"]
Flag = Literal["green", "yellow", "red"]


class DecisionError(RuntimeError):
    pass


class DecisionBackendError(DecisionError):
    """Transient or protocol failure of one backend (error, timeout, rate limit)."""


class InvalidDecisionAnswer(DecisionError):
    """An answer violated the allowed option set or the answer contract."""


class StateTooLarge(DecisionError):
    pass


class PrivacyViolation(DecisionError):
    """The request contains a value that must never leave the machine (e.g. a FixedAnswer)."""


class DecisionUnavailable(DecisionError):
    """Every backend failed. The caller sends the job to needs_attention; we never guess."""


class _Q(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str = Field(min_length=1)
    prompt: str = ""


class ChoiceQuestion(_Q):
    kind: Literal["choice"] = "choice"
    options: list[str] = Field(min_length=1, max_length=MAX_OPTIONS)
    descriptions: dict[str, str] = {}  # optional per-option help (Jev "criteria", fallback prompt)

    @field_validator("options")
    @classmethod
    def _unique(cls, v: list[str]) -> list[str]:
        if len(set(v)) != len(v):
            raise ValueError("options must be unique")
        return v


class ScoreQuestion(_Q):
    kind: Literal["score"] = "score"
    rubric: list[str] = Field(min_length=2, max_length=MAX_RUBRIC)  # ordered, low to high

    @field_validator("rubric")
    @classmethod
    def _unique(cls, v: list[str]) -> list[str]:
        if len(set(v)) != len(v):
            raise ValueError("rubric labels must be unique")
        return v


class NoulQuestion(_Q):
    kind: Literal["noul"] = "noul"
    statement: str = Field(min_length=1)


Question = Annotated[ChoiceQuestion | ScoreQuestion | NoulQuestion, Field(discriminator="kind")]


class Answer(BaseModel):
    id: str
    kind: Literal["choice", "score", "noul"]
    value: str | bool
    probabilities: dict[str, float]
    confidence: float


class DecidedAnswer(Answer):
    flag: Flag


class BackendResponse(BaseModel):
    answers: list[Answer]
    model: str | None = None  # the model that actually answered (a backend may route by task)
    usage: Usage = Usage()
    cost_usd: float = 0.0


class DecisionBackend(Protocol):
    @property
    def name(self) -> BackendName: ...
    @property
    def model(self) -> str: ...

    def decide(
        self, task: DecisionTask, state: str | Mapping[str, Any], questions: Sequence[Question]
    ) -> BackendResponse: ...


class DecisionResult(BaseModel):
    answers: list[DecidedAnswer]
    backend: BackendName
    model: str
    latency_ms: float
    cost_usd: float
    fell_back: bool = False
    reason: str | None = None


class DecisionRecord(BaseModel):
    task: str
    job_id: str | None
    backend: BackendName
    model: str
    latency_ms: float
    cost_usd: float
    confidences: list[float]
    fell_back: bool
    reason: str | None


def estimate_tokens(state: str | Mapping[str, Any]) -> int:
    text = state if isinstance(state, str) else json.dumps(state, default=str)
    return len(text) // 3 + 1  # deliberately pessimistic (~3 chars per token)


def validate_answers(questions: Sequence[Question], answers: Sequence[Answer]) -> None:
    by_id = {a.id: a for a in answers}
    if len(by_id) != len(answers):
        raise InvalidDecisionAnswer("duplicate answer ids")
    if set(by_id) != {q.id for q in questions}:
        raise InvalidDecisionAnswer("answer ids do not match question ids")
    for q in questions:
        a = by_id[q.id]
        if a.kind != q.kind:
            raise InvalidDecisionAnswer(f"{q.id}: answer kind {a.kind} != question kind {q.kind}")
        if not 0.0 <= a.confidence <= 1.0:
            raise InvalidDecisionAnswer(f"{q.id}: confidence out of range")
        if any(not 0.0 <= p <= 1.0 for p in a.probabilities.values()):
            raise InvalidDecisionAnswer(f"{q.id}: probability out of range")
        if abs(sum(a.probabilities.values()) - 1.0) > PROB_TOLERANCE:
            raise InvalidDecisionAnswer(f"{q.id}: probabilities do not sum to 1")
        if isinstance(q, ChoiceQuestion | ScoreQuestion):
            allowed = q.options if isinstance(q, ChoiceQuestion) else q.rubric
            if not isinstance(a.value, str) or a.value not in allowed:
                raise InvalidDecisionAnswer(f"{q.id}: value {a.value!r} is not an allowed option")
            if not set(a.probabilities) <= set(allowed):
                raise InvalidDecisionAnswer(f"{q.id}: probabilities for unknown options")
        else:
            if not isinstance(a.value, bool):
                raise InvalidDecisionAnswer(f"{q.id}: noul value must be a bool")
            if not set(a.probabilities) <= {"true", "false"}:
                raise InvalidDecisionAnswer(f"{q.id}: noul probabilities must be true/false")


def flag_for(confidence: float, thresholds: Thresholds) -> Flag:
    if confidence >= thresholds.green:
        return "green"
    if confidence >= thresholds.yellow:
        return "yellow"
    return "red"


class CircuitBreaker:
    """closed -> open after N consecutive failures; half-open trial after the cooldown."""

    def __init__(
        self,
        failure_threshold: int,
        cooldown_s: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._threshold = failure_threshold
        self._cooldown = cooldown_s
        self._clock = clock
        self._failures = 0
        self._opened_at: float | None = None
        self._half_open = False

    @property
    def state(self) -> Literal["closed", "open", "half_open"]:
        if self._opened_at is None:
            return "closed"
        return "half_open" if self._half_open else "open"

    def allow(self) -> bool:
        if self._opened_at is None:
            return True
        if self._half_open:
            return True
        if self._clock() - self._opened_at >= self._cooldown:
            self._half_open = True
            return True
        return False

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = None
        self._half_open = False

    def record_failure(self) -> None:
        if self._half_open:
            self._open()
            return
        self._failures += 1
        if self._failures >= self._threshold:
            self._open()

    def _open(self) -> None:
        self._opened_at = self._clock()
        self._half_open = False


class DecisionClient:
    def __init__(
        self,
        config: DecisionConfig,
        fallback: DecisionBackend,
        jev: DecisionBackend | None = None,
        recorder: CallRecorder | None = None,
        on_decision: Callable[[DecisionRecord], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        startup_reason: str | None = None,
        forbidden: Sequence[str] | Mapping[str, str] = (),
    ) -> None:
        if config.backend == "jev" and jev is None:
            raise ConfigError("decision.backend=jev needs a Jev key (set the variable and retry)")
        self._cfg = config
        pairs = (
            list(forbidden.items())
            if isinstance(forbidden, Mapping)
            else [("protected value", v) for v in forbidden]
        )
        # label -> lowercase value. Labels are key NAMES (for messages); values are never reported.
        self._forbidden = [(k, v.lower()) for k, v in pairs if len(v.strip()) >= 4]
        self._fallback = fallback
        self._jev = None if config.backend == "fallback" else jev
        self._recorder = recorder
        self._on_decision = on_decision
        self._log = structlog.get_logger()
        self._breaker = CircuitBreaker(
            config.breaker.failure_threshold, config.breaker.cooldown_s, clock
        )
        if self._jev is None:
            reason = startup_reason or (
                "config_fallback" if config.backend == "fallback" else "no_jev_key"
            )
            self._log.info("decision.backend", active="fallback", reason=reason)
        else:
            self._log.info(
                "decision.backend",
                active="auto" if config.backend == "auto" else "jev",
                jev_tasks=[t.value for t in config.jev_tasks],
                shadow_mode=config.shadow_mode,
            )

    @property
    def breaker(self) -> CircuitBreaker:
        return self._breaker

    def decide(
        self,
        task: DecisionTask,
        state: str | Mapping[str, Any],
        questions: Sequence[Question],
        job_id: str | None = None,
    ) -> DecisionResult:
        qs = list(questions)
        self._check_input(state, qs)
        jev = self._jev
        approved = jev is not None and (self._cfg.backend == "jev" or task in self._cfg.jev_tasks)
        if jev is not None and approved:
            result, reason = self._try_jev(jev, task, state, qs, job_id)
            if result is not None:
                return result
            return self._run_fallback(task, state, qs, job_id, fell_back=True, reason=reason)
        result = self._run_fallback(task, state, qs, job_id, fell_back=False, reason=None)
        if jev is not None and self._cfg.shadow_mode:
            self._shadow(jev, task, state, qs, job_id, result)
        return result

    def _check_input(self, state: str | Mapping[str, Any], qs: list[Question]) -> None:
        if not qs:
            raise DecisionError("no questions")
        if len({q.id for q in qs}) != len(qs):
            raise DecisionError("duplicate question ids")
        if self._forbidden:
            # Only user data that WE send out is checked: the trusted context entries and the
            # questions. The last mapping entry (job, form, page) and plain-string states are
            # public text from outside and may legitimately contain any word.
            trusted: list[object] = [q.model_dump() for q in qs]
            if isinstance(state, Mapping):
                trusted.append(list(state.items())[:-1])
            blob = json.dumps(trusted, default=str, ensure_ascii=False).lower()
            for label, value in self._forbidden:
                if value in blob:
                    raise PrivacyViolation(
                        f"request contains a value that must stay local (protected: {label})"
                    )
        if estimate_tokens(state) > self._cfg.max_state_tokens:
            raise StateTooLarge(
                f"state is ~{estimate_tokens(state)} tokens; limit {self._cfg.max_state_tokens}"
            )

    def _call(
        self,
        backend: DecisionBackend,
        task: DecisionTask,
        state: str | Mapping[str, Any],
        qs: list[Question],
        job_id: str | None,
    ) -> tuple[list[Answer], float, float, str]:
        if self._recorder:
            self._recorder.before(job_id)  # CostCapExceeded propagates; never falls back
        t0 = time.perf_counter()
        resp = backend.decide(task, state, qs)
        latency_ms = (time.perf_counter() - t0) * 1000
        if self._recorder:
            self._recorder.record(
                CallRecord(
                    job_id=job_id,
                    purpose=f"decision:{task.value}",
                    model=resp.model or backend.model,
                    usage=resp.usage,
                    cost_usd=resp.cost_usd,
                )
            )
        validate_answers(qs, resp.answers)
        return resp.answers, latency_ms, resp.cost_usd, resp.model or backend.model

    def _thresholds(self, backend: BackendName) -> Thresholds:
        return getattr(self._cfg.thresholds, backend)  # type: ignore[no-any-return]

    def _result(
        self,
        backend: DecisionBackend,
        task: DecisionTask,
        answers: list[Answer],
        latency_ms: float,
        cost: float,
        model: str,
        job_id: str | None,
        fell_back: bool,
        reason: str | None,
    ) -> DecisionResult:
        th = self._thresholds(backend.name)
        decided = [
            DecidedAnswer(**a.model_dump(), flag=flag_for(a.confidence, th)) for a in answers
        ]
        rec = DecisionRecord(
            task=task.value,
            job_id=job_id,
            backend=backend.name,
            model=model,
            latency_ms=round(latency_ms, 2),
            cost_usd=cost,
            confidences=[a.confidence for a in answers],
            fell_back=fell_back,
            reason=reason,
        )
        self._log.info("decision", **rec.model_dump())
        if self._on_decision:
            self._on_decision(rec)
        return DecisionResult(
            answers=decided,
            backend=backend.name,
            model=model,
            latency_ms=latency_ms,
            cost_usd=cost,
            fell_back=fell_back,
            reason=reason,
        )

    def _try_jev(
        self,
        jev: DecisionBackend,
        task: DecisionTask,
        state: str | Mapping[str, Any],
        qs: list[Question],
        job_id: str | None,
    ) -> tuple[DecisionResult | None, str]:
        if not self._breaker.allow():
            return None, "circuit_open"
        last: DecisionError | None = None
        for _ in range(2):  # first try + one retry
            try:
                answers, latency, cost, model = self._call(jev, task, state, qs, job_id)
            except (DecisionBackendError, InvalidDecisionAnswer) as exc:
                last = exc
                continue
            self._breaker.record_success()
            return self._result(jev, task, answers, latency, cost, model, job_id, False, None), ""
        self._breaker.record_failure()
        reason = f"jev_failed:{type(last).__name__}"
        self._log.warning(
            "decision.jev_failed",
            task=task.value,
            error=str(last)[:200],
            breaker=self._breaker.state,
        )
        return None, reason

    def _run_fallback(
        self,
        task: DecisionTask,
        state: str | Mapping[str, Any],
        qs: list[Question],
        job_id: str | None,
        fell_back: bool,
        reason: str | None,
    ) -> DecisionResult:
        try:
            answers, latency, cost, model = self._call(self._fallback, task, state, qs, job_id)
        except (DecisionBackendError, InvalidDecisionAnswer) as exc:
            self._log.error("decision.unavailable", task=task.value, error=str(exc)[:1500])
            raise DecisionUnavailable(f"no backend could answer {task.value}: {exc}") from exc
        return self._result(
            self._fallback, task, answers, latency, cost, model, job_id, fell_back, reason
        )

    def _shadow(
        self,
        jev: DecisionBackend,
        task: DecisionTask,
        state: str | Mapping[str, Any],
        qs: list[Question],
        job_id: str | None,
        primary: DecisionResult,
    ) -> None:
        """Ask Jev too and log both answers for comparison. Never affects the result or breaker."""
        try:
            answers, latency, cost, _model = self._call(jev, task, state, qs, job_id)
        except (DecisionBackendError, InvalidDecisionAnswer) as exc:
            self._log.info("decision.shadow", task=task.value, ok=False, error=str(exc)[:200])
            return
        self._log.info(
            "decision.shadow",
            task=task.value,
            ok=True,
            jev_model=jev.model,
            jev_latency_ms=round(latency, 2),
            jev_cost_usd=cost,
            jev=[(a.id, a.value, a.confidence) for a in answers],
            primary=[(a.id, a.value, a.confidence) for a in primary.answers],
        )


JevFactory = Callable[[JevConfig, str], DecisionBackend]


def build_decision_client(
    loaded: LoadedConfig,
    fallback: DecisionBackend,
    jev_factory: JevFactory | None = None,
    recorder: CallRecorder | None = None,
    on_decision: Callable[[DecisionRecord], None] | None = None,
    forbidden: Sequence[str] | Mapping[str, str] = (),
) -> DecisionClient:
    """Wire the selector. No Jev key (or no Jev adapter yet) means fallback only, never an error."""
    cfg = loaded.config.decision
    key = loaded.jev_key()
    jev: DecisionBackend | None = None
    reason: str | None = None
    if cfg.backend == "fallback":
        reason = "config_fallback"
    elif key is None:
        reason = "no_jev_key"
    elif jev_factory is None:
        reason = "jev_adapter_unavailable"
    else:
        jev = jev_factory(cfg.jev, key.get_secret_value())
    return DecisionClient(
        cfg,
        fallback,
        jev,
        recorder=recorder,
        on_decision=on_decision,
        startup_reason=reason,
        forbidden=forbidden,
    )


__all__ = [
    "Answer",
    "BackendResponse",
    "ChoiceQuestion",
    "CircuitBreaker",
    "DecidedAnswer",
    "DecisionBackend",
    "DecisionBackendError",
    "DecisionClient",
    "DecisionError",
    "DecisionRecord",
    "DecisionResult",
    "DecisionUnavailable",
    "InvalidDecisionAnswer",
    "NoulQuestion",
    "PrivacyViolation",
    "Question",
    "ScoreQuestion",
    "StateTooLarge",
    "build_decision_client",
    "validate_answers",
]

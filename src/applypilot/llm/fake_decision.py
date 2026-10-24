"""Scripted decision backend for tests (and the stand-in for Jev or the fallback)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from applypilot.core.config import DecisionTask
from applypilot.llm.decision import (
    Answer,
    BackendName,
    BackendResponse,
    ChoiceQuestion,
    NoulQuestion,
    Question,
    ScoreQuestion,
)
from applypilot.llm.types import Usage

Responder = Callable[[DecisionTask, Sequence[Question]], list[Answer]]


def default_answers(questions: Sequence[Question], confidence: float) -> list[Answer]:
    out: list[Answer] = []
    for q in questions:
        if isinstance(q, ChoiceQuestion | ScoreQuestion):
            opts = q.options if isinstance(q, ChoiceQuestion) else q.rubric
            rest = (1.0 - confidence) / max(len(opts) - 1, 1) if len(opts) > 1 else 0.0
            probs = {o: (confidence if i == 0 else rest) for i, o in enumerate(opts)}
            total = sum(probs.values())
            probs = {k: v / total for k, v in probs.items()}
            out.append(
                Answer(
                    id=q.id, kind=q.kind, value=opts[0], probabilities=probs, confidence=confidence
                )
            )
        elif isinstance(q, NoulQuestion):
            out.append(
                Answer(
                    id=q.id,
                    kind="noul",
                    value=False,
                    probabilities={"true": 0.1, "false": 0.9},
                    confidence=confidence,
                )
            )
    return out


class FakeDecisionClient:
    """Implements DecisionBackend. Failures are consumed in order, then it succeeds."""

    def __init__(
        self,
        name: BackendName = "fallback",
        model: str = "fake-decision",
        confidence: float = 0.95,
        cost_usd: float = 0.0,
        failures: Sequence[Exception | None] = (),
        always_fail: Exception | None = None,
        responder: Responder | None = None,
    ) -> None:
        self.name: BackendName = name
        self.model = model
        self.confidence = confidence
        self.cost_usd = cost_usd
        self._failures = list(failures)
        self._always_fail = always_fail
        self._responder = responder
        self.calls: list[tuple[DecisionTask, Any, list[Question]]] = []

    def decide(
        self, task: DecisionTask, state: str | Mapping[str, Any], questions: Sequence[Question]
    ) -> BackendResponse:
        self.calls.append((task, state, list(questions)))
        if self._always_fail is not None:
            raise self._always_fail
        if self._failures:
            err = self._failures.pop(0)
            if err is not None:
                raise err
        answers = (
            self._responder(task, questions)
            if self._responder
            else default_answers(questions, self.confidence)
        )
        return BackendResponse(
            answers=answers, usage=Usage(input_tokens=100), cost_usd=self.cost_usd
        )

"""FallbackDecisionClient: answers typed questions through the ordinary LLM (structured output).

Always available (needs no Jev key). Models pick a key, level or true/false; code builds the
probabilities from the model's stated confidence and validates every pick against the option set.
Evaluated against TypeSafe's "open-source System One adapter": no such wrapper could be found in the
vendor, LangChain or Langfuse docs (see docs/jev.md), so this is our own implementation.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel, Field

from applypilot.core.config import DecisionTask
from applypilot.llm.client import (
    DailyCapReached,
    LLMClient,
    ProviderError,
    StructuredOutputError,
    load_prompt,
    wrap_untrusted,
)
from applypilot.llm.decision import (
    Answer,
    BackendName,
    BackendResponse,
    ChoiceQuestion,
    DecisionBackendError,
    Question,
    ScoreQuestion,
)
from applypilot.llm.types import Message, Usage

TASK_TIER: dict[DecisionTask, str] = {
    DecisionTask.SCORE: "score",
    DecisionTask.TAILOR_SELECT: "score",
    DecisionTask.INTAKE: "map",
    DecisionTask.FIELD_MAP: "map",
    DecisionTask.OPTIONS: "map",
    DecisionTask.GUARDRAIL: "map",
    DecisionTask.AGENT_STEP: "agent",
}


class LLMPick(BaseModel):
    id: str
    pick: str
    confidence: float = Field(ge=0, le=1)


class LLMPicks(BaseModel):
    answers: list[LLMPick]


def render_questions(questions: Sequence[Question]) -> str:
    out: list[dict[str, Any]] = []
    for q in questions:
        if isinstance(q, ChoiceQuestion):
            opts = [{"key": o, "meaning": q.descriptions.get(o, "")} for o in q.options]
            out.append({"id": q.id, "type": "choice", "question": q.prompt, "options": opts})
        elif isinstance(q, ScoreQuestion):
            levels = {str(i): text for i, text in enumerate(q.rubric)}
            out.append({"id": q.id, "type": "score", "question": q.prompt, "levels": levels})
        else:
            out.append({"id": q.id, "type": "noul", "statement": q.statement})
    return json.dumps(out, ensure_ascii=False, indent=1)


def render_user_message(state: str | Mapping[str, Any], questions: Sequence[Question]) -> str:
    """Stable parts first (context, questions) so provider prefix caching can reuse them.

    For a mapping state the LAST entry is the volatile, untrusted part (job, form, page); earlier
    entries are trusted context (e.g. the candidate profile summary).
    """
    qblock = f"<questions>\n{render_questions(questions)}\n</questions>"
    if isinstance(state, str):
        return f"{qblock}\n\n{wrap_untrusted(state)}"
    items = list(state.items())
    context = dict(items[:-1])
    volatile = items[-1][1] if items else ""
    text = volatile if isinstance(volatile, str) else json.dumps(volatile, ensure_ascii=False)
    parts = []
    if context:
        parts.append(f"<context>\n{json.dumps(context, ensure_ascii=False)}\n</context>")
    parts.append(qblock)
    parts.append(wrap_untrusted(text))
    return "\n\n".join(parts)


def _to_answer(q: Question, pick: LLMPick) -> Answer:
    """Convert one model pick into an Answer. Raises ValueError with a message the model can fix."""
    conf = pick.confidence
    if isinstance(q, ChoiceQuestion | ScoreQuestion):
        if isinstance(q, ChoiceQuestion):
            labels = q.options
            if pick.pick not in labels:
                raise ValueError(f"{q.id}: {pick.pick!r} is not one of the option keys")
            chosen = pick.pick
        else:
            try:
                idx = int(pick.pick)
            except ValueError:
                raise ValueError(f"{q.id}: pick the level number, got {pick.pick!r}") from None
            if not 0 <= idx < len(q.rubric):
                raise ValueError(f"{q.id}: level {idx} is out of range 0-{len(q.rubric) - 1}")
            labels = q.rubric
            chosen = q.rubric[idx]
        rest = (1.0 - conf) / (len(labels) - 1) if len(labels) > 1 else 0.0
        probs = {label: (conf if label == chosen else rest) for label in labels}
        return Answer(id=q.id, kind=q.kind, value=chosen, probabilities=probs, confidence=conf)
    word = pick.pick.strip().lower()
    if word not in ("true", "false"):
        raise ValueError(f"{q.id}: pick must be 'true' or 'false', got {pick.pick!r}")
    is_true = word == "true"
    p_true = conf if is_true else 1.0 - conf
    return Answer(
        id=q.id,
        kind="noul",
        value=is_true,
        probabilities={"true": p_true, "false": 1.0 - p_true},
        confidence=conf,
    )


def picks_to_answers(
    questions: Sequence[Question], picks: Sequence[LLMPick]
) -> tuple[list[Answer], list[str]]:
    by_id = {p.id: p for p in picks}
    answers: list[Answer] = []
    problems: list[str] = []
    for q in questions:
        pick = by_id.get(q.id)
        if pick is None:
            problems.append(f"{q.id}: missing answer")
            continue
        try:
            answers.append(_to_answer(q, pick))
        except ValueError as exc:
            problems.append(str(exc))
    return answers, problems


class FallbackDecisionClient:
    name: BackendName = "fallback"

    def __init__(
        self,
        llm: LLMClient,
        models: Mapping[str, str],
        max_tokens: int = 2000,
    ) -> None:
        # The LLMClient given here must NOT carry a cost recorder: DecisionClient records each
        # decision (purpose "decision:<task>") using the usage and cost returned below.
        self._llm = llm
        self._models = dict(models)
        self._max_tokens = max_tokens
        self.model = self._models.get("score", next(iter(self._models.values()), "llm"))

    def decide(
        self, task: DecisionTask, state: str | Mapping[str, Any], questions: Sequence[Question]
    ) -> BackendResponse:
        tier = TASK_TIER[task]
        system = load_prompt("decide_fallback")
        convo = [Message(role="user", content=render_user_message(state, questions))]
        usage, cost = Usage(), 0.0
        problems: list[str] = []
        for attempt in range(2):
            try:
                res = self._llm.complete_structured(
                    tier,
                    system,
                    convo,
                    LLMPicks,
                    max(self._max_tokens, 80 * len(questions) + 500),  # long question sets
                    purpose=f"decision:{task.value}",
                )
            except DailyCapReached:
                raise  # not a backend glitch: nothing can run until the quota resets
            except (StructuredOutputError, ProviderError) as exc:
                raise DecisionBackendError(f"fallback LLM failed: {exc}") from exc
            usage, cost = usage + res.usage, cost + res.cost_usd
            answers, problems = picks_to_answers(questions, res.parsed.answers)
            if not problems:
                return BackendResponse(answers=answers, usage=usage, cost_usd=cost, model=res.model)
            if attempt == 0:
                convo = [
                    *convo,
                    Message(role="assistant", content=res.parsed.model_dump_json()),
                    Message(
                        role="user",
                        content="Fix these problems and return the full JSON again: "
                        + "; ".join(problems),
                    ),
                ]
        raise DecisionBackendError("fallback LLM gave invalid picks: " + "; ".join(problems))

"""JevDecisionClient: thin HTTP adapter for TypeSafe's System One API (POST /v1/systemone).

Inactive unless a Jev key is configured and the task is approved (see DecisionClient). A gateway
route (OpenRouter, Cloudflare Workers AI) is just a different base_url/path/key variable here.
Contract verified 2026-10-25 against docs.typesafe.ai/introduction/quickstart (see docs/jev.md).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import httpx

from applypilot.core.config import DecisionTask, JevConfig
from applypilot.llm.decision import (
    Answer,
    BackendName,
    BackendResponse,
    ChoiceQuestion,
    DecisionBackend,
    DecisionBackendError,
    NoulQuestion,
    Question,
    ScoreQuestion,
)
from applypilot.llm.types import Usage

DEFAULT_BASE_URL = "https://api.typesafe.ai"


def build_request(
    model: str, state: str | Mapping[str, Any], questions: Sequence[Question]
) -> dict[str, Any]:
    qmap: dict[str, Any] = {}
    for q in questions:
        if isinstance(q, ChoiceQuestion):
            qmap[q.id] = {
                "type": "choice",
                "instructions": q.prompt or q.id,
                "criteria": {o: q.descriptions.get(o) or o for o in q.options},
            }
        elif isinstance(q, ScoreQuestion):
            qmap[q.id] = {
                "type": "score",
                "instructions": q.prompt or q.id,
                "criteria": list(q.rubric),
            }
        elif isinstance(q, NoulQuestion):
            qmap[q.id] = {"type": "noul", "instructions": q.statement}
    return {
        "state": dict(state) if isinstance(state, Mapping) else state,
        "model": model,
        "questions": qmap,
    }


def _normalise(probs: dict[str, float]) -> dict[str, float]:
    total = sum(probs.values())
    return {k: v / total for k, v in probs.items()} if total > 0 else probs


def parse_answer(q: Question, raw: Any) -> Answer:
    if not isinstance(raw, dict):
        raise DecisionBackendError(f"Jev answer for {q.id} is not an object")
    try:
        conf = float(raw["confidence"])
        if isinstance(q, ChoiceQuestion):
            probs = {str(k): float(v) for k, v in (raw.get("probabilities") or {}).items()}
            return Answer(
                id=q.id, kind="choice", value=str(raw["choice"]),
                probabilities=_normalise(probs), confidence=conf,
            )  # fmt: skip
        if isinstance(q, ScoreQuestion):
            n = len(q.rubric)
            by_level: dict[int, float] = {}
            for k, v in (raw.get("probabilities") or {}).items():
                idx = int(k) if str(k).isdigit() else q.rubric.index(str(k))
                by_level[idx] = float(v)
            if by_level:
                best = max(by_level, key=lambda i: by_level[i])
            else:  # only the 0..1 position was given
                best = round(float(raw["score"]) * (n - 1))
            if not 0 <= best < n:
                raise DecisionBackendError(f"Jev score level {best} out of range for {q.id}")
            probs = _normalise({q.rubric[i]: p for i, p in by_level.items() if 0 <= i < n})
            return Answer(
                id=q.id, kind="score", value=q.rubric[best],
                probabilities=probs or {q.rubric[best]: 1.0}, confidence=conf,
            )  # fmt: skip
        p_true = float(raw["noul"])
        return Answer(
            id=q.id, kind="noul", value=p_true >= 0.5,
            probabilities={"true": p_true, "false": 1.0 - p_true}, confidence=conf,
        )  # fmt: skip
    except DecisionBackendError:
        raise
    except (KeyError, ValueError, TypeError) as exc:
        raise DecisionBackendError(f"malformed Jev answer for {q.id}: {exc!r}") from exc


def unwrap(data: Any, label: str) -> Any:
    """The body of a System One answer. Cloudflare's REST API wraps it as
    {"result": {...}, "success": true, "errors": []}; a failure there is HTTP 200-with-errors or a
    non-200 with the same envelope. The message names the error code and text, never a key."""
    if isinstance(data, dict) and "answers" not in data and ("result" in data or "errors" in data):
        errors = data.get("errors") or []
        if data.get("success") is False or (errors and not data.get("result")):
            first = errors[0] if errors and isinstance(errors[0], dict) else {}
            detail = f"{first.get('code', '')} {first.get('message', '')}".strip()[:160]
            raise DecisionBackendError(f"{label} reported an error: {detail or 'no detail'}")
        return data.get("result")
    return data


class JevDecisionClient:
    name: BackendName = "jev"

    def __init__(self, cfg: JevConfig, api_key: str, client: httpx.Client | None = None) -> None:
        self._cfg = cfg
        self._key = api_key
        self._url = (cfg.base_url or DEFAULT_BASE_URL).rstrip("/") + cfg.path
        self._client = client or httpx.Client(timeout=httpx.Timeout(cfg.timeout_s))

    @property
    def model(self) -> str:
        return self._cfg.model

    def decide(
        self, task: DecisionTask, state: str | Mapping[str, Any], questions: Sequence[Question]
    ) -> BackendResponse:
        """One request per `max_questions` questions (all of them in one when unset); the answers,
        usage and cost of the batches are merged."""
        size = self._cfg.max_questions or max(len(questions), 1)
        batches = [questions[i : i + size] for i in range(0, len(questions), size)] or [questions]
        answers: list[Answer] = []
        usage = Usage(input_tokens=0, output_tokens=0)
        cost = 0.0
        model: str | None = self.model
        for batch in batches:
            part = self._decide_batch(state, batch)
            answers += part.answers
            usage = Usage(
                input_tokens=usage.input_tokens + part.usage.input_tokens,
                output_tokens=usage.output_tokens + part.usage.output_tokens,
            )
            cost += part.cost_usd
            model = part.model
        return BackendResponse(answers=answers, usage=usage, cost_usd=cost, model=model)

    def _decide_batch(
        self, state: str | Mapping[str, Any], questions: Sequence[Question]
    ) -> BackendResponse:
        label = self._cfg.label
        body = build_request(self._cfg.model, state, questions)
        try:
            resp = self._client.post(
                self._url,
                json=body,
                headers={"Authorization": f"Bearer {self._key}"},
                timeout=self._cfg.timeout_s,
            )
        except httpx.HTTPError as exc:
            raise DecisionBackendError(f"{label} request failed: {type(exc).__name__}") from exc
        if resp.status_code != 200:
            hint = (
                f" (retry-after {resp.headers['retry-after']}s)"
                if "retry-after" in resp.headers
                else ""
            )
            raise DecisionBackendError(f"{label} HTTP {resp.status_code}{hint}")
        try:
            data = unwrap(resp.json(), label)
            raw_answers = data["answers"]
        except DecisionBackendError:
            raise
        except (ValueError, KeyError, TypeError) as exc:
            raise DecisionBackendError(f"{label} response is not the expected JSON") from exc
        answers: list[Answer] = []
        for q in questions:
            if q.id not in raw_answers:
                raise DecisionBackendError(f"{label} response is missing question {q.id}")
            answers.append(parse_answer(q, raw_answers[q.id]))
        usage_raw = data.get("usage") or {}
        usage = Usage(
            input_tokens=int(usage_raw.get("input_tokens") or 0),
            output_tokens=int(usage_raw.get("output_tokens") or 0),
        )
        cost = usage.input_tokens * self._cfg.input_price_per_mtok / 1_000_000  # output is free
        return BackendResponse(
            answers=answers, usage=usage, cost_usd=cost, model=str(data.get("model") or self.model)
        )


def jev_factory(cfg: JevConfig, api_key: str) -> DecisionBackend:
    return JevDecisionClient(cfg, api_key)

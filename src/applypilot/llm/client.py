"""The single door to model calls. No module outside llm/providers imports a provider SDK."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel, ValidationError

from applypilot.core.config import TierConfig
from applypilot.llm.types import CallRecord, Message, Prices, Usage

T = TypeVar("T", bound=BaseModel)
MAX_RETRIES = 2
PROMPTS_DIR = Path(__file__).resolve().parents[3] / "prompts"
_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)


class ProviderError(RuntimeError):
    """A provider call failed (network, auth, rate limit, server). SDK errors never leak out.

    format_error: the provider rejected or failed structured generation (for example Groq's
    intermittent 400 "failed to generate JSON"); the client retries once without native schema mode.
    """

    def __init__(self, message: str, format_error: bool = False) -> None:
        super().__init__(message)
        self.format_error = format_error


class StructuredOutputError(RuntimeError):
    """The model never produced output that validates against the schema."""


class ProviderRequest(BaseModel):
    model: str
    system: str
    messages: list[Message]
    max_tokens: int
    temperature: float | None = None
    json_schema: dict[str, Any] | None = None
    native_structured: bool = False
    cache_system: bool = False
    extra_params: dict[str, Any] = {}


class ProviderResponse(BaseModel):
    text: str
    usage: Usage = Usage()


class ProviderAdapter(Protocol):
    def complete(self, request: ProviderRequest) -> ProviderResponse: ...


class CallRecorder(Protocol):
    def before(self, job_id: str | None) -> None: ...
    def record(self, rec: CallRecord) -> None: ...


class CompletionResult[T: BaseModel](BaseModel):
    parsed: T
    usage: Usage
    cost_usd: float
    model: str


def load_prompt(name: str) -> str:
    return (PROMPTS_DIR / f"{name}.md").read_text()


def wrap_untrusted(text: str) -> str:
    """Delimit outside text as data. A closing tag inside the text cannot break out."""
    safe = text.replace("</untrusted_data>", "</ untrusted_data>")
    return f"<untrusted_data>\n{safe}\n</untrusted_data>"


def _extract_json(text: str) -> Any:
    body = text.strip()
    m = _FENCE.match(body)
    return json.loads(m.group(1) if m else body)


class LLMClient:
    def __init__(
        self,
        tiers: Mapping[str, TierConfig],
        adapters: Mapping[str, ProviderAdapter],
        recorder: CallRecorder | None = None,
    ) -> None:
        self._tiers = dict(tiers)
        self._adapters = dict(adapters)
        self._recorder = recorder

    def complete_structured(
        self,
        tier: str,
        system: str,
        messages: Sequence[Message],
        schema: type[T],
        max_tokens: int,
        job_id: str | None = None,
        purpose: str | None = None,
    ) -> CompletionResult[T]:
        cfg = self._tiers[tier]
        adapter = self._adapters[tier]
        native = cfg.capabilities.structured_output
        json_schema = schema.model_json_schema()
        base_system = f"{system}\n\n{load_prompt('system_untrusted_data')}"
        suffix = load_prompt("structured_json_suffix").replace("{schema}", json.dumps(json_schema))
        prices = Prices(
            input_per_mtok=cfg.input_price_per_mtok,
            output_per_mtok=cfg.output_price_per_mtok,
            cached_input_per_mtok=cfg.cached_input_price_per_mtok,
        )
        convo = list(messages)
        total_usage, total_cost = Usage(), 0.0
        last_error = ""
        for _attempt in range(1 + MAX_RETRIES):
            if self._recorder:
                self._recorder.before(job_id)
            full_system = base_system if native else f"{base_system}\n\n{suffix}"
            try:
                resp = adapter.complete(
                    ProviderRequest(
                        model=cfg.model,
                        system=full_system,
                        messages=convo,
                        max_tokens=max_tokens,
                        temperature=cfg.temperature,
                        json_schema=json_schema,
                        native_structured=native,
                        cache_system=cfg.capabilities.prompt_caching,
                        extra_params=cfg.extra_params,
                    )
                )
            except ProviderError as exc:
                if exc.format_error and native:  # retry once in prompt-only JSON mode
                    native = False
                    last_error = str(exc)[:300]
                    continue
                raise
            cost = prices.cost(resp.usage)
            total_usage, total_cost = total_usage + resp.usage, total_cost + cost
            if self._recorder:
                self._recorder.record(
                    CallRecord(
                        job_id=job_id,
                        purpose=purpose or tier,
                        model=cfg.model,
                        usage=resp.usage,
                        cost_usd=cost,
                    )
                )
            try:
                parsed = schema.model_validate(_extract_json(resp.text))
            except (ValueError, ValidationError) as exc:
                last_error = str(exc)[:500]
                convo = [
                    *convo,
                    Message(role="assistant", content=resp.text[:2000]),
                    Message(
                        role="user",
                        content=(
                            f"Your previous output was invalid ({last_error}). "
                            "Return only the corrected JSON object."
                        ),
                    ),
                ]
                continue
            return CompletionResult[T](
                parsed=parsed, usage=total_usage, cost_usd=total_cost, model=cfg.model
            )
        raise StructuredOutputError(
            f"tier {tier!r} gave no valid output after {1 + MAX_RETRIES} attempts: {last_error}"
        )

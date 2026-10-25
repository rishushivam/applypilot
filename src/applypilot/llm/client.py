"""The single door to model calls. No module outside llm/providers imports a provider SDK."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel, ValidationError

from applypilot.core.config import TierConfig
from applypilot.llm.types import CallRecord, Message, Prices, Usage

T = TypeVar("T", bound=BaseModel)
MAX_RETRIES = 2
PROMPTS_DIR = Path(__file__).resolve().parents[3] / "prompts"
_FENCE = re.compile(r"```(?:json|JSON)?\s*(.*?)\s*```", re.DOTALL)


class ProviderError(RuntimeError):
    """A provider call failed (network, auth, rate limit, server). SDK errors never leak out.

    format_error: structured generation failed or was rejected (for example Groq's intermittent
    400 "failed to generate JSON"); the client retries once without native schema mode.
    rate_limited / retry_after: a per-minute style 429; the client waits and retries.
    """

    def __init__(
        self,
        message: str,
        format_error: bool = False,
        rate_limited: bool = False,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.format_error = format_error
        self.rate_limited = rate_limited
        self.retry_after = retry_after


class DailyCapReached(ProviderError):
    """The provider's per-day token or request quota is used up. Nothing more can run today."""


_DAILY = re.compile(r"per\s?day|\bTPD\b|\bRPD\b|daily", re.IGNORECASE)


def classify_rate_limit(message: str, retry_after: float | None) -> ProviderError:
    """Daily quotas stop everything; per-minute limits are waited out.

    If one message names both a daily and a per-minute quota, the daily quota wins: waiting a minute
    cannot help when the day's quota is already used up.
    """
    if _DAILY.search(message):
        return DailyCapReached(message, rate_limited=True, retry_after=retry_after)
    return ProviderError(message, rate_limited=True, retry_after=retry_after)


class Pacer:
    """Keeps calls to one tier at least 60/requests_per_minute seconds apart."""

    def __init__(
        self,
        requests_per_minute: int | None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._gap = 60.0 / requests_per_minute if requests_per_minute else 0.0
        self._clock = clock
        self._sleep = sleep
        self._next = 0.0

    def wait(self) -> None:
        if self._gap <= 0:
            return
        now = self._clock()
        if now < self._next:
            self._sleep(self._next - now)
            now = self._next
        self._next = now + self._gap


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
    """Models wrap JSON in ```json fences or add a sentence around it; accept all of those."""
    body = text.strip()
    try:
        return json.loads(body)
    except ValueError:
        pass
    fenced = _FENCE.search(body)
    if fenced:
        return json.loads(fenced.group(1).strip())
    start, end = body.find("{"), body.rfind("}")
    if start != -1 and end > start:
        return json.loads(body[start : end + 1])
    return json.loads(body)  # raises the usual error


class LLMClient:
    def __init__(
        self,
        tiers: Mapping[str, TierConfig],
        adapters: Mapping[str, ProviderAdapter],
        recorder: CallRecorder | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._tiers = dict(tiers)
        self._adapters = dict(adapters)
        self._recorder = recorder
        self._sleep = sleep
        self._pacers = {
            name: Pacer(cfg.requests_per_minute, clock, sleep) for name, cfg in self._tiers.items()
        }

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
        attempts = 0  # model answers that failed validation, plus format errors
        waits = 0  # per-minute rate-limit waits, counted separately
        pacer = self._pacers[tier]
        while attempts < 1 + MAX_RETRIES:
            if self._recorder:
                self._recorder.before(job_id)
            pacer.wait()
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
            except DailyCapReached:
                raise  # no point waiting: the quota resets tomorrow
            except ProviderError as exc:
                if exc.rate_limited and waits < cfg.rate_limit_waits:
                    pause = max(exc.retry_after or 0.0, min(15.0 * 2**waits, 90.0))
                    waits += 1
                    self._sleep(min(pause, 120.0))
                    continue
                if exc.format_error and native:  # retry once in prompt-only JSON mode
                    native = False
                    last_error = str(exc)
                    attempts += 1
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
                attempts += 1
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

"""OpenAI-compatible adapter: OpenAI, local servers (Ollama, LM Studio, vLLM), gateways."""

from __future__ import annotations

from typing import Any

import openai

from applypilot.llm.client import (
    ProviderError,
    ProviderRequest,
    ProviderResponse,
    classify_rate_limit,
)
from applypilot.llm.types import Usage

MAX_ERROR_CHARS = 2000  # keep the provider's full explanation (quota names, limits)
NO_KEY_PLACEHOLDER = "not-needed"  # local servers ignore it; the SDK refuses an empty key


def _full(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"[:MAX_ERROR_CHARS]


def _retry_after(exc: Exception) -> float | None:
    response = getattr(exc, "response", None)
    try:
        return float(response.headers.get("retry-after")) if response is not None else None
    except (TypeError, ValueError, AttributeError):
        return None


class OpenAICompatAdapter:
    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        client: Any | None = None,
        max_retries: int = 4,
    ) -> None:
        self._client = client or openai.OpenAI(
            api_key=api_key or NO_KEY_PLACEHOLDER,
            base_url=base_url,
            max_retries=max_retries,  # the SDK honours retry-after on 429 (limits are per minute)
        )

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        messages: list[dict[str, str]] = [{"role": "system", "content": request.system}]
        messages += [m.model_dump() for m in request.messages]
        kwargs: dict[str, Any] = {
            "model": request.model,
            "messages": messages,
            "max_tokens": request.max_tokens,
        }
        if request.temperature is not None:
            kwargs["temperature"] = request.temperature
        if request.native_structured and request.json_schema is not None:
            kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "output",
                    "strict": False,  # best-effort: our Pydantic schemas allow optional fields
                    "schema": request.json_schema,
                },
            }
        if request.extra_params:
            kwargs["extra_body"] = request.extra_params
        try:
            resp = self._client.chat.completions.create(**kwargs)
        except openai.RateLimitError as exc:
            raise classify_rate_limit(_full(exc), _retry_after(exc)) from exc
        except openai.BadRequestError as exc:
            text = str(exc).lower()
            fmt = any(w in text for w in ("json", "schema", "failed to generate", "structured"))
            raise ProviderError(_full(exc), format_error=fmt) from exc
        except openai.OpenAIError as exc:
            raise ProviderError(_full(exc)) from exc
        text = resp.choices[0].message.content or ""
        u = resp.usage
        cached = 0
        details = getattr(u, "prompt_tokens_details", None)
        if details is not None:
            cached = getattr(details, "cached_tokens", 0) or 0
        prompt = (getattr(u, "prompt_tokens", 0) or 0) if u else 0
        return ProviderResponse(
            text=text,
            usage=Usage(
                input_tokens=max(prompt - cached, 0),
                output_tokens=(getattr(u, "completion_tokens", 0) or 0) if u else 0,
                cached_input_tokens=cached,
            ),
        )

"""OpenAI-compatible adapter: OpenAI, local servers (Ollama, LM Studio, vLLM), gateways."""

from __future__ import annotations

from typing import Any

import openai

from applypilot.llm.client import ProviderRequest, ProviderResponse
from applypilot.llm.types import Usage

NO_KEY_PLACEHOLDER = "not-needed"  # local servers ignore it; the SDK refuses an empty key


class OpenAICompatAdapter:
    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        client: Any | None = None,
    ) -> None:
        self._client = client or openai.OpenAI(
            api_key=api_key or NO_KEY_PLACEHOLDER, base_url=base_url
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
                "json_schema": {"name": "output", "schema": request.json_schema},
            }
        resp = self._client.chat.completions.create(**kwargs)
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

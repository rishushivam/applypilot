"""Anthropic Messages API adapter. Provider-specific tricks stay in this file."""

from __future__ import annotations

from typing import Any

import anthropic

from applypilot.llm.client import (
    ProviderError,
    ProviderRequest,
    ProviderResponse,
    classify_rate_limit,
)
from applypilot.llm.types import Usage


class AnthropicAdapter:
    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        client: Any | None = None,
    ) -> None:
        self._client = client or anthropic.Anthropic(api_key=api_key, base_url=base_url)

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        system: Any = request.system
        if request.cache_system:
            # Prompt caching: the stable system/profile block is the cached prefix.
            system = [
                {"type": "text", "text": request.system, "cache_control": {"type": "ephemeral"}}
            ]
        kwargs: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "system": system,
            "messages": [m.model_dump() for m in request.messages],
        }
        if request.temperature is not None:
            kwargs["temperature"] = request.temperature
        if request.native_structured and request.json_schema is not None:
            kwargs["output_config"] = {
                "format": {
                    "type": "json_schema",
                    "schema": anthropic.transform_schema(request.json_schema),
                }
            }
        if request.extra_params:
            kwargs["extra_body"] = request.extra_params
        try:
            resp = self._client.messages.create(**kwargs)
        except anthropic.RateLimitError as exc:
            raise classify_rate_limit(
                f"anthropic: {type(exc).__name__}: {exc}"[:2000], None
            ) from exc
        except anthropic.AnthropicError as exc:
            raise ProviderError(f"anthropic: {type(exc).__name__}: {exc}"[:2000]) from exc
        text = "".join(b.text for b in resp.content if b.type == "text")
        u = resp.usage
        return ProviderResponse(
            text=text,
            usage=Usage(
                input_tokens=u.input_tokens or 0,
                output_tokens=u.output_tokens or 0,
                cached_input_tokens=getattr(u, "cache_read_input_tokens", 0) or 0,
            ),
        )

"""Deterministic provider for tests: queued responses, recorded requests."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from applypilot.llm.client import ProviderRequest, ProviderResponse
from applypilot.llm.types import Usage

Responder = Callable[[ProviderRequest], str]


class FakeLLM:
    def __init__(
        self,
        responses: Sequence[str] | Responder,
        usage: Usage | None = None,
    ) -> None:
        self._responses = responses
        self._i = 0
        self._usage = usage or Usage(input_tokens=10, output_tokens=5)
        self.requests: list[ProviderRequest] = []

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        self.requests.append(request)
        if callable(self._responses):
            text = self._responses(request)
        else:
            text = self._responses[min(self._i, len(self._responses) - 1)]
            self._i += 1
        return ProviderResponse(text=text, usage=self._usage)

from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

import pytest

from applypilot.core.config import ConfigError, load_config
from applypilot.llm.client import ProviderRequest
from applypilot.llm.providers.anthropic_adapter import AnthropicAdapter
from applypilot.llm.providers.factory import build_llm_client
from applypilot.llm.providers.openai_compat import OpenAICompatAdapter
from applypilot.llm.types import Message, Usage

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}


def _req(**kw: Any) -> ProviderRequest:
    base: dict[str, Any] = {
        "model": "m",
        "system": "SYS",
        "messages": [Message(role="user", content="hi")],
        "max_tokens": 10,
    }
    base.update(kw)
    return ProviderRequest(**base)


class _Anthropic:
    def __init__(self) -> None:
        self.kwargs: dict[str, Any] = {}
        self.messages = NS(create=self._create)

    def _create(self, **kw: Any) -> Any:
        self.kwargs = kw
        return NS(
            content=[NS(type="thinking", text="x"), NS(type="text", text='{"a": "b"}')],
            usage=NS(input_tokens=5, output_tokens=3, cache_read_input_tokens=100),
        )


def test_anthropic_maps_request_and_usage() -> None:
    c = _Anthropic()
    out = AnthropicAdapter(client=c).complete(
        _req(json_schema=SCHEMA, native_structured=True, cache_system=True, temperature=0.0)
    )
    assert out.text == '{"a": "b"}'  # non-text blocks ignored
    assert out.usage == Usage(input_tokens=5, output_tokens=3, cached_input_tokens=100)
    k = c.kwargs
    assert k["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert k["output_config"]["format"]["type"] == "json_schema"
    assert k["output_config"]["format"]["schema"]["additionalProperties"] is False
    assert k["temperature"] == 0.0 and k["messages"] == [{"role": "user", "content": "hi"}]


def test_anthropic_omits_optional_params() -> None:
    c = _Anthropic()
    AnthropicAdapter(client=c).complete(_req())
    assert c.kwargs["system"] == "SYS"
    assert "output_config" not in c.kwargs and "temperature" not in c.kwargs


class _OpenAI:
    def __init__(self) -> None:
        self.kwargs: dict[str, Any] = {}
        self.chat = NS(completions=NS(create=self._create))

    def _create(self, **kw: Any) -> Any:
        self.kwargs = kw
        return NS(
            choices=[NS(message=NS(content='{"a": "b"}'))],
            usage=NS(
                prompt_tokens=120, completion_tokens=7, prompt_tokens_details=NS(cached_tokens=100)
            ),
        )


def test_openai_compat_maps_request_and_usage() -> None:
    c = _OpenAI()
    out = OpenAICompatAdapter(client=c).complete(_req(json_schema=SCHEMA, native_structured=True))
    assert out.usage == Usage(input_tokens=20, output_tokens=7, cached_input_tokens=100)
    k = c.kwargs
    assert k["messages"][0] == {"role": "system", "content": "SYS"}
    assert k["response_format"]["type"] == "json_schema"


def test_openai_compat_tolerates_missing_usage_and_content() -> None:
    c = _OpenAI()
    c.chat.completions.create = lambda **_: NS(choices=[NS(message=NS(content=None))], usage=None)
    out = OpenAICompatAdapter(client=c).complete(_req())
    assert out.text == "" and out.usage == Usage()


def test_openai_compat_constructs_without_key_for_local_servers() -> None:
    OpenAICompatAdapter(api_key=None, base_url="http://localhost:11434/v1")


def test_factory_builds_client_from_example_config() -> None:
    loaded = load_config(ROOT / "config.example.yaml", environ={"ANTHROPIC_API_KEY": "k"})
    assert build_llm_client(loaded) is not None


def test_factory_fails_clearly_without_key() -> None:
    loaded = load_config(ROOT / "config.example.yaml", environ={})
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY"):
        build_llm_client(loaded)


def test_groq_preset_loads_and_builds_a_client() -> None:
    loaded = load_config(ROOT / "config.groq.example.yaml", environ={"GROQ_API_KEY": "gsk_x"})
    t = loaded.config.tiers
    assert t.parse.provider == "openai_compat" and "groq.com" in (t.parse.base_url or "")
    assert t.parse.api_key_env == "GROQ_API_KEY"
    assert build_llm_client(loaded) is not None


def test_openai_compat_with_configured_key_var_fails_when_missing() -> None:
    loaded = load_config(ROOT / "config.groq.example.yaml", environ={})
    with pytest.raises(ConfigError, match="GROQ_API_KEY"):
        build_llm_client(loaded)


def test_openai_compat_wraps_sdk_errors_and_passes_extra_params() -> None:
    import openai

    from applypilot.llm.client import ProviderError

    c = _OpenAI()
    OpenAICompatAdapter(client=c).complete(_req(extra_params={"reasoning_effort": "low"}))
    assert c.kwargs["extra_body"] == {"reasoning_effort": "low"}

    def raise_rate_limit(**_: Any) -> Any:
        raise openai.APIConnectionError(request=None)  # type: ignore[arg-type]

    c.chat.completions.create = raise_rate_limit
    with pytest.raises(ProviderError):
        OpenAICompatAdapter(client=c).complete(_req())


def test_anthropic_wraps_sdk_errors_and_passes_extra_params() -> None:
    import anthropic

    from applypilot.llm.client import ProviderError

    c = _Anthropic()
    AnthropicAdapter(client=c).complete(_req(extra_params={"foo": 1}))
    assert c.kwargs["extra_body"] == {"foo": 1}

    def raise_err(**_: Any) -> Any:
        raise anthropic.APIConnectionError(request=None)  # type: ignore[arg-type]

    c.messages.create = raise_err
    with pytest.raises(ProviderError):
        AnthropicAdapter(client=c).complete(_req())


def test_openai_bad_request_about_json_is_flagged_as_a_format_error() -> None:
    import httpx2 as sdk_httpx  # the openai SDK is built on httpx2
    import openai

    from applypilot.llm.client import ProviderError

    c = _OpenAI()

    def bad_json(**_: Any) -> Any:
        req = sdk_httpx.Request("POST", "https://x/y")
        raise openai.BadRequestError(
            "Failed to generate JSON", response=sdk_httpx.Response(400, request=req), body=None
        )

    def bad_other(**_: Any) -> Any:
        req = sdk_httpx.Request("POST", "https://x/y")
        raise openai.BadRequestError(
            "model not found", response=sdk_httpx.Response(400, request=req), body=None
        )

    c.chat.completions.create = bad_json
    with pytest.raises(ProviderError) as e1:
        OpenAICompatAdapter(client=c).complete(_req())
    assert e1.value.format_error is True
    c.chat.completions.create = bad_other
    with pytest.raises(ProviderError) as e2:
        OpenAICompatAdapter(client=c).complete(_req())
    assert e2.value.format_error is False

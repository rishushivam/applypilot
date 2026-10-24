"""Build an LLMClient from config. The only place that knows which adapter serves which provider."""

from __future__ import annotations

from applypilot.core.config import LoadedConfig, TierConfig
from applypilot.llm.client import CallRecorder, LLMClient, ProviderAdapter
from applypilot.llm.providers.anthropic_adapter import AnthropicAdapter
from applypilot.llm.providers.openai_compat import OpenAICompatAdapter

TIER_NAMES = ("score", "map", "tailor", "agent", "parse")


def build_adapter(tier: str, cfg: TierConfig, loaded: LoadedConfig) -> ProviderAdapter:
    key = loaded.secrets.get(cfg.api_key_env) if cfg.api_key_env else None
    if cfg.provider == "anthropic":
        return AnthropicAdapter(
            api_key=loaded.api_key_for(tier).get_secret_value(), base_url=cfg.base_url
        )
    if cfg.provider in ("openai", "openai_compat"):
        if cfg.api_key_env and key is None:
            loaded.api_key_for(tier)  # raises ConfigError naming the missing variable
        return OpenAICompatAdapter(
            api_key=key.get_secret_value() if key else None,
            base_url=cfg.base_url,
            max_retries=cfg.max_retries,
        )
    raise ValueError(f"provider {cfg.provider!r} has no real adapter (use FakeLLM in tests)")


def build_llm_client(loaded: LoadedConfig, recorder: CallRecorder | None = None) -> LLMClient:
    tiers = {name: getattr(loaded.config.tiers, name) for name in TIER_NAMES}
    adapters = {name: build_adapter(name, cfg, loaded) for name, cfg in tiers.items()}
    return LLMClient(tiers=tiers, adapters=adapters, recorder=recorder)

"""Typed configuration: config.yaml (behaviour) + environment/.env (secrets)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Self

import yaml
from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from applypilot.core.paths import resolve_under

Provider = Literal["anthropic", "openai", "openai_compat", "fake"]
FIXED_SECRET_NAMES = (
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_ALLOWED_CHAT_ID",
    "WEB_PASSWORD_HASH",
    "SESSION_SECRET",
)


class ConfigError(RuntimeError):
    pass


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DecisionTask(StrEnum):
    SCORE = "score"
    INTAKE = "intake"
    FIELD_MAP = "field_map"
    OPTIONS = "options"
    AGENT_STEP = "agent_step"
    TAILOR_SELECT = "tailor_select"
    GUARDRAIL = "guardrail"


class Capabilities(_Strict):
    structured_output: bool = False
    prompt_caching: bool = False
    vision: bool = False


class TierConfig(_Strict):
    provider: Provider
    model: str = Field(min_length=1)
    base_url: str | None = None
    api_key_env: str | None = None
    input_price_per_mtok: float = Field(ge=0)
    output_price_per_mtok: float = Field(ge=0)
    cached_input_price_per_mtok: float = Field(default=0.0, ge=0)
    temperature: float | None = Field(default=None, ge=0, le=2)
    capabilities: Capabilities = Capabilities()
    # sent as-is in the request body, e.g. {reasoning_effort: low} for reasoning models
    extra_params: dict[str, Any] = {}
    max_retries: int = Field(
        default=4, ge=0, le=20
    )  # SDK retries on 429/5xx, honouring retry-after
    # Pacing: at most this many calls a minute to this tier (None = no pacing). For free tiers with
    # per-minute limits: jobs are spaced out instead of failing after the SDK's retries.
    requests_per_minute: int | None = Field(default=None, ge=1)
    # Extra waits (15 s, 30 s, 60 s ... capped) after the SDK gave up on per-minute 429s.
    rate_limit_waits: int = Field(default=6, ge=0, le=30)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.provider == "openai_compat" and not self.base_url:
            raise ValueError("openai_compat tiers need base_url")
        if self.provider in ("anthropic", "openai") and not self.api_key_env:
            raise ValueError(f"{self.provider} tiers need api_key_env")
        return self


class Tiers(_Strict):
    score: TierConfig
    map: TierConfig
    tailor: TierConfig
    agent: TierConfig
    parse: TierConfig


class Thresholds(_Strict):
    """Confidence >= green is green, >= yellow is yellow, otherwise red."""

    green: float = Field(ge=0, le=1)
    yellow: float = Field(ge=0, le=1)

    @model_validator(mode="after")
    def _order(self) -> Self:
        if self.green < self.yellow:
            raise ValueError("green threshold must be >= yellow threshold")
        return self


class JevConfig(_Strict):
    base_url: str | None = None  # default https://api.typesafe.ai; a gateway route sets its own
    path: str = "/v1/systemone"
    api_key_env: str = "JEV_API_KEY"
    model: str = "jev-latest"
    timeout_s: float = Field(default=10.0, gt=0)
    input_price_per_mtok: float = Field(default=0.042, ge=0)
    # The slot is named for Jev but speaks the System One contract, which Cloudflare's Clef also
    # speaks. `label` names the provider in errors; `max_questions` splits a long list across calls
    # (Clef takes at most 64 per request).
    label: str = "Jev"
    max_questions: int | None = Field(default=None, ge=1)


class ExtractionConfig(_Strict):
    """Cloudflare Clairic: reads typed values out of text, each tied to its exact source words.
    It never writes or chooses, so it is a helper beside the decision and text models. Off by
    default."""

    enabled: bool = False
    base_url: str = "https://api.cloudflare.com"
    path: str = "/client/v4/accounts/YOUR_ACCOUNT_ID/ai/run/@cf/cloudflare/clairic"
    api_key_env: str = "CLOUDFLARE_API_TOKEN"
    model: str = "clairic"
    timeout_s: float = Field(default=20.0, gt=0)
    input_price_per_mtok: float = Field(default=0.10, ge=0)  # field definitions count as input


class BreakerConfig(_Strict):
    failure_threshold: int = Field(default=5, ge=1)
    cooldown_s: float = Field(default=300.0, gt=0)


class DecisionThresholds(_Strict):
    jev: Thresholds = Thresholds(green=0.85, yellow=0.6)
    fallback: Thresholds = Thresholds(green=0.92, yellow=0.75)


class DecisionConfig(_Strict):
    backend: Literal["auto", "jev", "fallback"] = "auto"
    jev_tasks: list[DecisionTask] = []
    shadow_mode: bool = False
    # Jev context is 32k tokens; keep our state well below it.
    max_state_tokens: int = Field(default=24_000, ge=1, le=32_000)
    jev: JevConfig = JevConfig()
    breaker: BreakerConfig = BreakerConfig()
    thresholds: DecisionThresholds = DecisionThresholds()

    @model_validator(mode="after")
    def _fallback_is_stricter(self) -> Self:
        j, f = self.thresholds.jev, self.thresholds.fallback
        if f.green < j.green or f.yellow < j.yellow:
            raise ValueError("fallback thresholds must be at least as strict as jev thresholds")
        return self


class PathsConfig(_Strict):
    data_dir: str = "data"
    targets_file: str = "targets.yaml"  # relative to data_dir
    chrome_path: str | None = None
    # the Chrome profile the tool drives; default data/chrome-profile (its own, separate profile)
    chrome_profile_dir: str | None = None


class ScoringConfig(_Strict):
    weights: dict[str, float] = {"role_fit": 0.4, "seniority": 0.2, "skills": 0.4}
    uncertain_margin: int = Field(default=7, ge=0, le=50)  # scores within this of the threshold
    # auto-reject only a score this far below the threshold (or a triggered dealbreaker)
    reject_gap: int = Field(default=20, ge=0, le=100)
    max_description_chars: int = Field(default=6000, ge=500)  # keeps the call inside small limits
    dealbreaker_threshold: float = Field(default=0.5, ge=0, le=1)
    # Borderline jobs flip by a level between identical calls (QA, 2026-10-25): re-ask with the
    # questions reordered and take the per-dimension median. 1 disables.
    borderline_samples: int = Field(default=3, ge=1, le=5)
    resample_band: int = Field(default=25, ge=0, le=100)  # score distance from the threshold

    @model_validator(mode="after")
    def _weights(self) -> Self:
        if set(self.weights) != {"role_fit", "seniority", "skills"}:
            raise ValueError("weights must be exactly role_fit, seniority, skills")
        if any(w < 0 for w in self.weights.values()) or sum(self.weights.values()) <= 0:
            raise ValueError("weights must be non-negative and not all zero")
        return self


class TailorConfig(_Strict):
    # select: bullets are chosen from the profile verbatim (no model-written text). rewrite: a text
    # model may reword them, and the provenance checker must accept every word.
    mode: Literal["select", "rewrite"] = "select"
    max_regenerations: int = Field(
        default=2, ge=0, le=2
    )  # spec 7.5: at most 2, then needs_attention
    max_pages: int = Field(default=2, ge=1, le=2)
    min_relevance: int = Field(default=1, ge=0, le=2)  # 0 not relevant, 1 somewhat, 2 highly
    bullets_recent: int = Field(default=5, ge=1, le=10)  # most recent role
    bullets_other: int = Field(default=3, ge=1, le=10)  # every other role
    min_bullets: int = Field(default=2, ge=1, le=5)  # each role keeps at least this many
    projects_max: int = Field(default=2, ge=0, le=5)
    project_bullets: int = Field(default=2, ge=1, le=5)
    skills_max: int = Field(default=14, ge=1, le=40)
    description_chars: int = Field(default=6000, ge=500)


class WebConfig(_Strict):
    """The web app. It binds only to loopback and the Tailscale interface, never to 0.0.0.0."""

    port: int = Field(default=8787, ge=1, le=65535)
    bind: list[str] = [
        "127.0.0.1"
    ]  # loopback addresses and/or "tailscale" (this Mac's 100.x address)
    allowed_hosts: list[str] = []  # extra Host names to accept, e.g. mac.tailnet-name.ts.net
    # None = automatic: off for a loopback-only app on http://localhost (Secure cookies are not sent
    # there by every browser), on in the optional https / Tailscale mode (allowed_hosts or a
    # "tailscale" bind). Set true or false to force it.
    secure_cookies: bool | None = None
    session_hours: int = Field(default=12, ge=1, le=168)
    login_max_failures: int = Field(default=5, ge=1, le=50)
    login_window_minutes: int = Field(default=15, ge=1, le=1440)

    def effective_secure_cookies(self) -> bool:
        if self.secure_cookies is not None:
            return self.secure_cookies
        return bool(self.allowed_hosts) or any(b.strip().lower() == "tailscale" for b in self.bind)


class TelegramConfig(_Strict):
    enabled: bool = True  # needs TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_CHAT_ID in .env


class AlertConfig(_Strict):
    worker_stale_seconds: int = Field(
        default=180, ge=30
    )  # alert when the worker heartbeat is older
    discovery_max_age_hours: int = Field(
        default=30, ge=1
    )  # alert when no discovery succeeded since


class AgentConfig(_Strict):
    """The fallback for forms no adapter knows. Off unless you turn it on."""

    enabled: bool = False
    allowed_hosts: list[str] = []  # extra hosts besides the job's own
    max_input_tokens: int = Field(default=60_000, ge=1000)  # per run, on top of the per-job budget


class Config(_Strict):
    score_threshold: int = Field(default=70, ge=0, le=100)
    daily_apply_cap: int = Field(default=3, ge=0)  # pilot default; raise it deliberately
    daily_spend_cap_usd: float = Field(default=2.0, ge=0)
    per_job_token_budget: int = Field(default=150_000, ge=1)
    dry_run: bool = True
    agent_step_cap: int = Field(default=25, ge=1)
    discovery_time: str = Field(default="07:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    tiers: Tiers
    decision: DecisionConfig = DecisionConfig()
    extraction: ExtractionConfig = ExtractionConfig()
    scoring: ScoringConfig = ScoringConfig()
    tailor: TailorConfig = TailorConfig()
    paths: PathsConfig = PathsConfig()
    web: WebConfig = WebConfig()
    telegram: TelegramConfig = TelegramConfig()
    alerts: AlertConfig = AlertConfig()
    agent: AgentConfig = AgentConfig()


class Secrets:
    """Holds secret values; repr/str never reveal them."""

    def __init__(self, values: Mapping[str, str]) -> None:
        self._values = {k: SecretStr(v) for k, v in values.items() if v}

    def get(self, name: str) -> SecretStr | None:
        return self._values.get(name)

    def require(self, name: str) -> SecretStr:
        value = self.get(name)
        if value is None:
            raise ConfigError(f"Missing required secret {name}; set it in .env")
        return value

    def values(self) -> list[str]:
        """Raw values, for the log redactor only."""
        return [v.get_secret_value() for v in self._values.values()]

    def __repr__(self) -> str:
        return f"Secrets(names={sorted(self._values)})"

    __str__ = __repr__


class LoadedConfig:
    def __init__(
        self,
        config: Config,
        secrets: Secrets,
        base_dir: Path,
        data_dir_override: Path | None = None,
        config_path: Path | None = None,
    ) -> None:
        self.config = config
        self.secrets = secrets
        self.base_dir = base_dir
        self.data_dir_override = data_dir_override
        self.config_path = config_path

    @property
    def data_dir(self) -> Path:
        """Default: paths.data_dir resolved NEXT TO THE CONFIG FILE. `--data-dir` overrides it."""
        if self.data_dir_override is not None:
            return self.data_dir_override.expanduser().resolve()
        return resolve_under(self.base_dir, self.config.paths.data_dir)

    def with_config(self, config: Config) -> LoadedConfig:
        return LoadedConfig(
            config, self.secrets, self.base_dir, self.data_dir_override, self.config_path
        )

    def api_key_for(self, tier: str) -> SecretStr:
        env = getattr(self.config.tiers, tier).api_key_env
        if env is None:
            raise ConfigError(f"Tier {tier} has no api_key_env")
        return self.secrets.require(env)

    def jev_key(self) -> SecretStr | None:
        return self.secrets.get(self.config.decision.jev.api_key_env)

    def __repr__(self) -> str:
        return f"LoadedConfig(base_dir={self.base_dir}, secrets={self.secrets!r})"

    __str__ = __repr__


def load_config(
    path: Path,
    env_file: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> LoadedConfig:
    config = Config.model_validate(yaml.safe_load(path.read_text()) or {})
    names = {*FIXED_SECRET_NAMES, config.decision.jev.api_key_env, config.extraction.api_key_env}
    names.update(
        t.api_key_env
        for t in (config.tiers.score, config.tiers.map, config.tiers.tailor)
        + (config.tiers.agent, config.tiers.parse)
        if t.api_key_env
    )
    file_values = dict(dotenv_values(env_file)) if env_file and env_file.exists() else {}
    env = os.environ if environ is None else environ
    found = {n: (env.get(n) or file_values.get(n) or "") for n in names}
    return LoadedConfig(config, Secrets(found), path.resolve().parent, config_path=path.resolve())

"""`applypilot cloudflare-check`: one tiny real call to each Cloudflare piece the config uses.

It runs the app's own code paths (the decision adapter, the LLM client, the extraction client), so
a PASS means the app works against your account, not that a test script did. Nothing is changed;
the only cost is a few hundred tokens. Messages never contain a token: secrets are redacted."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

import httpx
from pydantic import BaseModel

from applypilot.core.config import DecisionTask, LoadedConfig
from applypilot.llm.clairic import build_extractor
from applypilot.llm.client import LLMClient
from applypilot.llm.decision import ChoiceQuestion, NoulQuestion, Question, ScoreQuestion
from applypilot.llm.jev import JevDecisionClient
from applypilot.llm.providers.factory import TIER_NAMES, build_llm_client
from applypilot.llm.types import Message

Status = Literal["PASS", "WARN", "FAIL"]
HOST = "api.cloudflare.com"
PLACEHOLDER = "YOUR_ACCOUNT_ID"
STATE = "The cat sat on the mat. The invoice total is 12 dollars."
INVOICE = "Invoice INV-2291 from Northwind Supply, issued 2026-09-02. 4 pallets at $250.00 each."


@dataclass(frozen=True)
class Check:
    status: Status
    name: str
    detail: str


class _Pong(BaseModel):
    answer: str


def _clean(text: str, loaded: LoadedConfig) -> str:
    for secret in loaded.secrets.values():
        text = text.replace(secret, "***")
    return text[:200]


def _fail(name: str, exc: Exception, loaded: LoadedConfig) -> Check:
    return Check("FAIL", name, f"{type(exc).__name__}: {_clean(str(exc), loaded)}")


def _ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


def cloudflare_tiers(loaded: LoadedConfig) -> list[str]:
    tiers = loaded.config.tiers
    return [
        n for n in TIER_NAMES if HOST in (getattr(tiers, n).base_url or "")
    ]  # the text tiers served by Cloudflare


def uses_decision(loaded: LoadedConfig) -> bool:
    return HOST in (loaded.config.decision.jev.base_url or "")


def check_setup(loaded: LoadedConfig) -> list[Check]:
    cfg = loaded.config
    urls = [
        *(getattr(cfg.tiers, n).base_url or "" for n in cloudflare_tiers(loaded)),
        cfg.decision.jev.path if uses_decision(loaded) else "",
        cfg.extraction.path if cfg.extraction.enabled else "",
    ]
    envs = {
        *(getattr(cfg.tiers, n).api_key_env for n in cloudflare_tiers(loaded)),
        *([cfg.decision.jev.api_key_env] if uses_decision(loaded) else []),
        *([cfg.extraction.api_key_env] if cfg.extraction.enabled else []),
    } - {None}
    out: list[Check] = []
    missing = sorted(e for e in envs if e and loaded.secrets.get(e) is None)
    out.append(
        Check("FAIL", "token", "missing in .env: " + ", ".join(missing))
        if missing
        else Check("PASS", "token", "present: " + ", ".join(sorted(e for e in envs if e)))
    )
    if any(PLACEHOLDER in u for u in urls):
        out.append(Check("FAIL", "account id", f"replace {PLACEHOLDER} in the config with yours"))
    else:
        out.append(Check("PASS", "account id", "set in every Cloudflare URL"))
    return out


def check_decision(loaded: LoadedConfig, http: httpx.Client | None) -> Check:
    name = f"decision model ({loaded.config.decision.jev.model})"
    key = loaded.jev_key()
    if key is None:
        return Check("FAIL", name, f"{loaded.config.decision.jev.api_key_env} is not set")
    cfg = loaded.config.decision.jev
    backend = JevDecisionClient(cfg, key.get_secret_value(), http)
    questions: list[Question] = [
        NoulQuestion(id="animal", statement="The text mentions an animal."),
        ChoiceQuestion(
            id="topic",
            prompt="Which topic does the text fit best?",
            options=["pets", "finance"],
            descriptions={"pets": "animals and pets", "finance": "money and invoices"},
        ),  # fmt: skip
        ScoreQuestion(
            id="money", prompt="How much money is involved?", rubric=["none", "small", "large"]
        ),
    ]
    start = time.monotonic()
    try:
        res = backend.decide(DecisionTask.FIELD_MAP, STATE, questions)
    except Exception as exc:  # noqa: BLE001 - reported, never raised
        return _fail(name, exc, loaded)
    got = {a.id: a.value for a in res.answers}
    detail = (
        f"{_ms(start)} ms, {res.usage.input_tokens} input tokens, ${res.cost_usd:.6f}; "
        f"noul={got['animal']}, choice={got['topic']}, score={got['money']}"
    )
    if got["animal"] is not True:
        return Check(
            "WARN", name, detail + " (the cat question was not answered true: investigate)"
        )
    return Check("PASS", name, detail)


def check_text(loaded: LoadedConfig, llm_factory: Callable[[LoadedConfig], LLMClient]) -> Check:
    tier = cloudflare_tiers(loaded)[0]
    cfg = getattr(loaded.config.tiers, tier)
    name = f"text model ({cfg.model})"
    start = time.monotonic()
    try:
        res = llm_factory(loaded).complete_structured(
            tier,
            'Reply with JSON only: {"answer": "pong"}.',
            [Message(role="user", content="ping")],
            _Pong,
            max_tokens=300,
            purpose="cloudflare_check",
        )
    except Exception as exc:  # noqa: BLE001
        return _fail(name, exc, loaded)
    mode = "json_schema" if cfg.capabilities.structured_output else "plain JSON"
    detail = f"{_ms(start)} ms via tier '{tier}' ({mode}), {res.usage.total_tokens} tokens"
    return Check("PASS", name, f"{detail}, answer={res.parsed.answer!r}")


def check_extraction(loaded: LoadedConfig, http: httpx.Client | None) -> Check:
    name = f"extraction ({loaded.config.extraction.model})"
    fields: dict[str, dict[str, Any]] = {
        "invoice_number": {"type": "text"},
        "total": {"type": "number", "decimals": 2},
    }
    try:
        client = build_extractor(loaded, http)
        if client is None:
            return Check("WARN", name, "extraction is off in this config")
        start = time.monotonic()
        res = client.extract(INVOICE, fields)
    except Exception as exc:  # noqa: BLE001 - reported, never raised
        return _fail(name, exc, loaded)
    v = res.values["invoice_number"]
    detail = f"{_ms(start)} ms, {res.input_tokens} input tokens; invoice_number={v.value!r}"
    if v.value != "INV-2291":
        return Check("WARN", name, detail + " (expected 'INV-2291')")
    return Check("PASS", name, detail)


def run_checks(
    loaded: LoadedConfig,
    http: httpx.Client | None = None,
    llm_factory: Callable[[LoadedConfig], LLMClient] = build_llm_client,
) -> list[Check]:
    cfg = loaded.config
    if not (cloudflare_tiers(loaded) or uses_decision(loaded) or cfg.extraction.enabled):
        return [
            Check(
                "WARN",
                "config",
                "nothing in this config uses Cloudflare (see config.cloudflare.example.yaml)",
            )
        ]
    out = check_setup(loaded)
    if any(c.status == "FAIL" for c in out):
        return out
    if uses_decision(loaded):
        out.append(check_decision(loaded, http))
    if cloudflare_tiers(loaded):
        out.append(check_text(loaded, llm_factory))
    if cfg.extraction.enabled:
        out.append(check_extraction(loaded, http))
    return out


def format_checks(checks: list[Check]) -> str:
    lines = [f"{c.status:<5} {c.name}: {c.detail}" for c in checks]
    n = {s: sum(1 for c in checks if c.status == s) for s in ("PASS", "WARN", "FAIL")}
    lines.append(f"\n{n['PASS']} pass, {n['WARN']} warn, {n['FAIL']} fail")
    return "\n".join(lines)

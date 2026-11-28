"""Cloudflare Clairic: typed values read out of text, each tied to the words it came from.

Clairic extracts and computes; it never writes and never chooses (decisions are Clef's job, text is
a text model's). Like every model answer in this app it is checked by code before anyone relies on
it: an "exact text" answer must really occur in the source, a number must be a number, a date must
parse. Whatever fails the check becomes "not found", never a guess.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import httpx

from applypilot.core.config import ConfigError, ExtractionConfig, LoadedConfig
from applypilot.discovery.base import JobPosting
from applypilot.llm.decision import DecisionBackendError
from applypilot.llm.jev import unwrap
from applypilot.scoring.scorer import sanitize_posting


class ExtractionError(RuntimeError):
    """The extraction call failed (network, HTTP, malformed answer). Never carries a credential."""


@dataclass(frozen=True)
class Extracted:
    value: Any  # None: not found in the text
    quote: str | None = None  # the exact words it was read from (text fields)
    confidence: float | None = None
    p_null: float | None = None  # how likely the value is simply absent


@dataclass
class ExtractionResult:
    values: dict[str, Extracted]
    input_tokens: int = 0
    cost_usd: float = 0.0
    flagged: list[str] = field(default_factory=list)  # instruction-shaped lines removed first


def _check_text(value: Any, state: str, span: Any) -> tuple[str | None, str | None]:
    """(value, quote): only text that really occurs in the source, at the span when one is given."""
    if not isinstance(value, str) or not value.strip():
        return None, None
    if isinstance(span, list) and len(span) == 2 and all(isinstance(i, int) for i in span):
        if state[span[0] : span[1]] == value:
            return value, value
        return None, None  # the span does not hold those words: reject
    return (value, value) if value in state else (None, None)


def _check(kind: str, raw: Mapping[str, Any], state: str) -> Extracted:
    conf = raw.get("confidence")
    conf = float(conf) if isinstance(conf, int | float) and not isinstance(conf, bool) else None
    p_null = raw.get("p_null")
    p_null = (
        float(p_null) if isinstance(p_null, int | float) and not isinstance(p_null, bool) else None
    )
    value = raw.get("value")
    if value is None:
        return Extracted(None, None, conf, p_null)
    if kind == "text":
        text, quote = _check_text(value, state, raw.get("span"))
        return Extracted(text, quote, conf, p_null)
    if kind == "number":
        ok = isinstance(value, int | float) and not isinstance(value, bool)
        return Extracted(value if ok else None, None, conf, p_null)
    if kind == "date":
        try:
            date.fromisoformat(str(value))
        except ValueError:
            return Extracted(None, None, conf, p_null)
        return Extracted(str(value), None, conf, p_null)
    if kind == "list":
        items = [v for v in value if isinstance(v, str)] if isinstance(value, list) else []
        kept = [v for v in items if v in state]  # a listed phrase must come from the source
        return Extracted(kept or None, None, conf, p_null)
    return Extracted(None, None, conf, p_null)  # a kind we did not ask for: not trusted


class ClairicClient:
    def __init__(
        self, cfg: ExtractionConfig, api_key: str, client: httpx.Client | None = None
    ) -> None:
        self._cfg = cfg
        self._key = api_key
        self._url = cfg.base_url.rstrip("/") + cfg.path
        self._client = client or httpx.Client(timeout=httpx.Timeout(cfg.timeout_s))

    def extract(
        self,
        state: str,
        fields: Mapping[str, Mapping[str, Any]],
        reference_date: str | None = None,
    ) -> ExtractionResult:
        body: dict[str, Any] = {"model": self._cfg.model, "state": state, "fields": dict(fields)}
        if reference_date:
            body["reference_date"] = reference_date
        try:
            resp = self._client.post(
                self._url,
                json=body,
                headers={"Authorization": f"Bearer {self._key}"},
                timeout=self._cfg.timeout_s,
            )
        except httpx.HTTPError as exc:
            raise ExtractionError(f"Clairic request failed: {type(exc).__name__}") from exc
        if resp.status_code != 200:
            raise ExtractionError(f"Clairic HTTP {resp.status_code}")
        try:
            data = unwrap(resp.json(), "Clairic")
            answers = data["answers"]
        except DecisionBackendError as exc:
            raise ExtractionError(str(exc)) from exc
        except (ValueError, KeyError, TypeError) as exc:
            raise ExtractionError("Clairic response is not the expected JSON") from exc
        values = {
            name: _check(str(spec.get("type")), answers.get(name) or {}, state)
            for name, spec in fields.items()
        }
        tokens = int((data.get("usage") or {}).get("input_tokens") or 0)
        cost = tokens * self._cfg.input_price_per_mtok / 1_000_000
        return ExtractionResult(values=values, input_tokens=tokens, cost_usd=cost)


def build_extractor(
    loaded: LoadedConfig, client: httpx.Client | None = None
) -> ClairicClient | None:
    """None when extraction is off. On, it needs the key and a real account id in the path."""
    cfg = loaded.config.extraction
    if not cfg.enabled:
        return None
    if "YOUR_ACCOUNT_ID" in cfg.path:
        raise ConfigError(
            "extraction.path still has YOUR_ACCOUNT_ID: put your Cloudflare account id there"
        )
    return ClairicClient(cfg, loaded.secrets.require(cfg.api_key_env).get_secret_value(), client)


# ---- facts from a job posting -------------------------------------------------------------------

JOB_FIELDS: dict[str, dict[str, Any]] = {
    "years_required": {
        "type": "number", "decimals": 0, "unit": "years",
        "instructions": "Minimum years of professional experience the posting asks for.",
    },
    "work_arrangement": {
        "type": "text",
        "instructions": "The words saying whether the job is remote, hybrid or on-site.",
    },
    "location": {"type": "text", "instructions": "The job's location, as written."},
    "application_deadline": {
        "type": "date", "instructions": "The last day to apply, if the posting states one.",
    },
    "required_tools": {
        "type": "list", "items": "text",
        "instructions": "Technologies or tools the posting says are required.",
    },
}  # fmt: skip


def extract_job_facts(client: ClairicClient, posting: JobPosting) -> ExtractionResult:
    """Facts a posting states, with the quote each came from. Instruction-shaped lines in the
    posting are removed first, like for every other model that reads job text."""
    safe, flagged = sanitize_posting(posting)
    state = f"{safe.title} at {safe.company}\n{safe.location}\n\n{safe.description}"[:12_000]
    result = client.extract(state, JOB_FIELDS)
    result.flagged = flagged
    return result

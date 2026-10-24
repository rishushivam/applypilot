"""Wire the whole decision stack from config: LLM fallback always, Jev only when a key exists."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from applypilot.core.config import DecisionTask, LoadedConfig
from applypilot.llm.client import CallRecorder
from applypilot.llm.decision import DecisionClient, DecisionRecord, build_decision_client
from applypilot.llm.fallback import FallbackDecisionClient
from applypilot.llm.jev import jev_factory
from applypilot.llm.providers.factory import TIER_NAMES, build_llm_client


def build_decisions(
    loaded: LoadedConfig,
    recorder: CallRecorder | None = None,
    on_decision: Callable[[DecisionRecord], None] | None = None,
    forbidden: Sequence[str] = (),
    backend_override: str | None = None,
) -> DecisionClient:
    """backend_override: 'fallback' or 'jev' forces one backend (used by `eval run`)."""
    # No recorder on this LLMClient: DecisionClient records each decision itself (no double count).
    llm = build_llm_client(loaded, recorder=None)
    models = {t: getattr(loaded.config.tiers, t).model for t in TIER_NAMES}
    fallback = FallbackDecisionClient(llm, models)
    cfg = loaded
    if backend_override:
        update: dict[str, object] = {"backend": backend_override}
        if backend_override == "jev":
            update["jev_tasks"] = list(DecisionTask)
        decision = loaded.config.decision.model_copy(update=update)
        cfg = LoadedConfig(
            loaded.config.model_copy(update={"decision": decision}), loaded.secrets, loaded.base_dir
        )
    return build_decision_client(
        cfg, fallback, jev_factory, recorder=recorder, on_decision=on_decision, forbidden=forbidden
    )

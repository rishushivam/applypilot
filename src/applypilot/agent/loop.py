"""The agent loop: snapshot, ask for one action, police it, run it, repeat. Hard limits everywhere.

Limits: `step_cap` actions (config `agent_step_cap`, default 25), an input-token budget for the run, the
per-job cost guard of the LLM client, a host allow-list (leaving it stops the run), three refusals in a
run end it, and the model has no way to submit. The page is untrusted: labels go through the integrity
gate and are wrapped as data, and the model never sees a value typed into a field.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel

from applypilot.agent.actions import Action, Element, StepOut, check_action
from applypilot.apply.mapper import match_option, split_name
from applypilot.core.costs import CostCapExceeded
from applypilot.discovery.base import FormOption
from applypilot.intake.integrity_gate import scan
from applypilot.llm.client import (
    DailyCapReached,
    LLMClient,
    StructuredOutputError,
    load_prompt,
    wrap_untrusted,
)
from applypilot.llm.types import Message
from applypilot.profile.fixed_answers import FixedAnswers
from applypilot.profile.schema import Profile
from applypilot.scoring.profile_summary import years_of_experience

Status = Literal[
    "done", "gave_up", "step_cap", "budget", "refused_too_often", "left_domain", "error"
]
MAX_REFUSALS = 3
HISTORY = 6


class Surface(Protocol):
    @property
    def url(self) -> str: ...
    def left_domain(self) -> bool: ...
    def snapshot(self) -> list[Element]: ...
    def fill(self, ref: str, text: str) -> None: ...
    def select(self, ref: str, option: str) -> None: ...
    def upload(self, ref: str, path: Path) -> None: ...
    def click(self, ref: str, el: Element) -> None: ...
    def scroll(self, direction: str) -> None: ...


class AgentResult(BaseModel):
    status: Status
    steps: int
    reason: str = ""
    trace: list[str] = []
    cost_usd: float = 0.0
    typed: dict[str, str] = {}  # ref -> the text code typed (kept in the package, never sent out)
    chosen: dict[str, str] = {}  # ref -> option chosen
    uploaded: list[str] = []


def build_keys(profile: Profile, fixed: FixedAnswers, today: date) -> dict[str, tuple[str, bool]]:
    """key name -> (value, is_fixed_answer). The model sees the NAMES only."""
    first, last = split_name(profile.contact.name)
    keys: dict[str, tuple[str, bool]] = {
        "contact.name": (profile.contact.name, False),
        "contact.first_name": (first, False),
        "contact.last_name": (last, False),
        "contact.email": (profile.contact.email, False),
        "work.years_experience": (str(years_of_experience(profile, today)), False),
    }
    if profile.contact.phone:
        keys["contact.phone"] = (profile.contact.phone, False)
    if profile.contact.location:
        keys["contact.location"] = (profile.contact.location, False)
    for lk in profile.links:
        keys[f"link.{lk.label.lower().replace(' ', '_')}"] = (lk.url, False)
    if profile.experiences:
        cur = max(
            [e for e in profile.experiences if e.end is None] or profile.experiences,
            key=lambda e: e.start,
        )
        keys["work.current_company"], keys["work.current_title"] = (
            (cur.company, False),
            (cur.role, False),
        )
    if profile.education:
        keys["edu.school"] = (profile.education[0].institution, False)
        keys["edu.degree"] = (profile.education[0].degree, False)
    answered = fixed.keys()
    for k in answered:
        v = fixed.get(k)
        if v:
            keys[f"fixed:{k}"] = (v, True)
    return keys


@dataclass
class _State:
    history: list[str] = field(default_factory=list)
    refusals: int = 0
    tokens: int = 0
    cost: float = 0.0


def _view(elements: list[Element]) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for e in elements:
        label = scan(e.label).text if scan(e.label).clean else "[removed: instruction-like text]"
        opts = [o for o in e.options if scan(o).clean][:25]
        out.append(
            {
                "ref": e.ref,
                "kind": e.kind,
                "label": label,
                "required": e.required,
                "options": opts,
                "filled": e.filled,
            }
        )
    return out


def run_agent(
    surface: Surface,
    llm: LLMClient,
    keys: Mapping[str, tuple[str, bool]],
    resume_path: Path,
    step_cap: int,
    max_input_tokens: int,
    job_id: str | None = None,
) -> AgentResult:
    system = load_prompt("agent_step")
    state = _State()
    res = AgentResult(status="step_cap", steps=0)
    key_names = sorted(keys)
    key_map = dict(keys)
    for step in range(1, step_cap + 1):
        res.steps = step
        if surface.left_domain():
            res.status, res.reason = (
                "left_domain",
                f"the page left the allowed hosts ({surface.url[:80]})",
            )
            break
        elements = surface.snapshot()
        by_ref = {e.ref: e for e in elements}
        user = (
            f"<keys>{json.dumps(key_names)}</keys>\n<recent>{json.dumps(state.history[-HISTORY:])}</recent>\n"
            + wrap_untrusted(json.dumps(_view(elements)))
        )
        if state.tokens > max_input_tokens:
            res.status, res.reason = "budget", "the input token budget for this run is used up"
            break
        try:
            out = llm.complete_structured(
                "agent",
                system,
                [Message(role="user", content=user)],
                StepOut,
                600,
                job_id=job_id,
                purpose="agent",
            )
        except (CostCapExceeded, DailyCapReached) as exc:
            res.status, res.reason = "budget", str(exc)[:160]
            break
        except StructuredOutputError as exc:
            res.status, res.reason = "error", f"the model gave no valid action: {str(exc)[:120]}"
            break
        state.tokens += out.usage.total_tokens
        state.cost += out.cost_usd
        action: Action = out.parsed.action
        desc = f"{action.kind} {action.ref or ''} {action.key or action.option or action.direction or ''}".strip()
        if state.history and state.history[-1].startswith(desc):
            # the same action twice in a row counts as a refusal
            state.refusals += 1
            state.history.append(f"{desc} -> refused: you already did that")
        elif (refused := check_action(action, by_ref, key_map)) is not None:
            state.refusals += 1
            state.history.append(f"{desc} -> refused: {refused.code}")
            res.trace.append(f"{step}: {desc} REFUSED {refused.code}")
        else:
            if action.kind == "done":
                res.status = "done"
                res.trace.append(f"{step}: done")
                break
            if action.kind == "give_up":
                res.status, res.reason = "gave_up", action.reason
                res.trace.append(f"{step}: give_up")
                break
            _execute(surface, action, by_ref, key_map, resume_path, res)
            state.history.append(f"{desc} -> ok")
            res.trace.append(f"{step}: {desc}")
        if state.refusals >= MAX_REFUSALS:
            res.status, res.reason = (
                "refused_too_often",
                "the model kept proposing actions that are not allowed",
            )
            break
    res.cost_usd = state.cost
    return res


def _execute(
    surface: Surface, action: Action, by_ref: dict[str, Element],
    keys: dict[str, tuple[str, bool]], resume: Path, res: AgentResult,
) -> None:  # fmt: skip
    ref = action.ref or ""
    if action.kind == "fill" and action.key:
        text = keys[action.key][0]
        surface.fill(ref, text)
        res.typed[ref] = text
    elif action.kind == "select":
        el = by_ref[ref]
        if action.key:
            opt = match_option(
                keys[action.key][0], [FormOption(label=o, value=o) for o in el.options]
            )
            option = opt.label if opt else ""
        else:
            option = action.option or ""
        surface.select(ref, option)
        res.chosen[ref] = option
    elif action.kind == "upload":
        surface.upload(ref, resume)
        res.uploaded.append(ref)
    elif action.kind == "click":
        surface.click(ref, by_ref[ref])
    elif action.kind == "scroll":
        surface.scroll(action.direction or "down")

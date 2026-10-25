"""The agent's vocabulary and the code that polices it.

The model proposes ONE action per step. Code decides whether it may run:
- `fill` and `select` name a KEY (a profile fact or a fixed answer); the value comes from code, never
  from the model. A sensitive field (code-classified) accepts only fixed-answer keys.
- `select` may also name one of the element's own option labels, but never on a sensitive field.
- `upload` is the resume, nothing else.
- `click` may open or reveal things; it can NEVER be the final submit: a submit-typed control or one
  whose label says submit, send, finish, apply or confirm is refused, whatever the model says.
- There is no `submit` action and no way to type a URL, run a script or download a file.
"""

from __future__ import annotations

import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field

from applypilot.apply.mapper import match_option
from applypilot.apply.sensitivity import classify
from applypilot.discovery.base import FormOption

ActionKind = Literal["click", "fill", "select", "upload", "scroll", "done", "give_up"]
# a control that sends the application, or a link that would leave the form for good
SUBMIT_LABEL = re.compile(
    r"\bsubmit\b|send (my )?application|apply now|apply for this|\bfinish\b|complete (my )?application"
    r"|\bconfirm\b|\bsend\b|place order|\bpay\b",
    re.I,
)


class Element(BaseModel):
    """One control the page shows, as the model may see it (never the values typed into it)."""

    ref: str
    tag: str
    kind: str  # text, textarea, select, file, checkbox, radio, button, link
    label: str
    required: bool = False
    options: list[str] = []
    filled: bool = False
    submit_like: bool = False  # type=submit, or inside the form's submit position


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: ActionKind
    ref: str | None = None
    key: str | None = None  # a name from the key list: code supplies the value
    option: str | None = None  # one of the element's own option labels (non-sensitive only)
    direction: Literal["down", "up"] | None = None
    reason: str = Field(default="", max_length=200)


class StepOut(BaseModel):
    action: Action


class Refusal(BaseModel):
    code: str
    detail: str


def host_allowed(url: str, allowed: list[str]) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(host == a.lower() or host.endswith("." + a.lower()) for a in allowed)


def is_submit_like(el: Element) -> bool:
    return el.submit_like or bool(SUBMIT_LABEL.search(el.label))


def check_action(
    action: Action,
    elements: dict[str, Element],
    keys: dict[str, tuple[str, bool]],
) -> Refusal | None:
    """None if the action may run. `keys` maps key name -> (value, is_fixed_answer)."""
    if action.kind in ("done", "give_up", "scroll"):
        return None
    el = elements.get(action.ref or "")
    if el is None:
        return Refusal(code="unknown_ref", detail=f"no element {action.ref!r} on the page")
    if action.kind == "click":
        if is_submit_like(el):
            return Refusal(code="submit_refused", detail=f"{el.label!r} would send the application")
        if el.kind not in ("button", "link", "checkbox", "radio"):
            return Refusal(code="not_clickable", detail=f"{el.kind} is not clicked, it is filled")
        if el.kind in ("checkbox", "radio"):
            sensitive, _k = classify(el.label)
            if sensitive:
                return Refusal(
                    code="sensitive_click", detail="a sensitive choice is never ticked here"
                )
        return None
    sensitive, _kind = classify(el.label)
    if action.kind == "upload":
        if el.kind != "file":
            return Refusal(code="not_a_file", detail="upload needs a file input")
        return None
    if action.kind == "fill":
        if el.kind not in ("text", "textarea"):
            return Refusal(code="not_text", detail=f"cannot type into a {el.kind}")
        if action.key is None or action.key not in keys:
            return Refusal(code="unknown_key", detail=f"{action.key!r} is not a key you may use")
        if sensitive and not keys[action.key][1]:
            return Refusal(
                code="sensitive_key", detail="a sensitive field takes only fixed answers"
            )
        return None
    if action.kind == "select":
        if el.kind != "select":
            return Refusal(code="not_select", detail=f"cannot select in a {el.kind}")
        opts = [FormOption(label=o, value=o) for o in el.options]
        if action.key is not None:
            if action.key not in keys:
                return Refusal(
                    code="unknown_key", detail=f"{action.key!r} is not a key you may use"
                )
            value, fixed = keys[action.key]
            if sensitive and not fixed:
                return Refusal(
                    code="sensitive_key", detail="a sensitive field takes only fixed answers"
                )
            if match_option(value, opts) is None:
                return Refusal(
                    code="no_matching_option", detail="that answer matches none of the options"
                )
            return None
        if sensitive:
            return Refusal(
                code="sensitive_option",
                detail="a sensitive field is answered from fixed answers only",
            )
        if action.option not in el.options:
            return Refusal(
                code="unknown_option", detail=f"{action.option!r} is not one of the options"
            )
        return None
    return Refusal(code="unknown_action", detail=str(action.kind))

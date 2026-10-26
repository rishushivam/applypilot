"""Rewrite mode: a text model may reword and reorder, but every word is checked by code.

The model sees profile facts without contact data, plus the job as untrusted data. Its answer is
only used if the provenance checker accepts it; otherwise it is regenerated (at most
`max_regenerations` times, spec 7.5) with the violations as feedback, and after that tailoring
fails: unchecked text is never shipped.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date

from pydantic import BaseModel

from applypilot.core.config import TailorConfig
from applypilot.discovery.base import JobPosting
from applypilot.llm.client import LLMClient, StructuredOutputError, load_prompt, wrap_untrusted
from applypilot.llm.decision import PrivacyViolation
from applypilot.llm.privacy import find_protected
from applypilot.llm.types import Message
from applypilot.profile.schema import Profile
from applypilot.scoring.scorer import job_state, sanitize_posting
from applypilot.tailor.facts import llm_visible_facts
from applypilot.tailor.models import TailoredResume
from applypilot.tailor.provenance import CheckResult, Violation, check_resume

MAX_TOKENS = 4000


class TailorFailed(RuntimeError):
    """No answer passed the provenance checker within the allowed attempts."""

    def __init__(self, message: str, violations: list[Violation], attempts: int) -> None:
        super().__init__(message)
        self.violations = violations
        self.attempts = attempts


class RewriteOutcome(BaseModel):
    resume: TailoredResume
    check: CheckResult
    attempts: int
    regenerations: int
    cost_usd: float
    model: str
    rejected: list[str] = []  # short summaries of the answers that were thrown away


def _user_message(profile: Profile, posting: JobPosting, today: date, cfg: TailorConfig) -> str:
    safe, _flagged = sanitize_posting(posting)
    facts = llm_visible_facts(profile, today)
    limits = (
        f"At most {cfg.bullets_recent} bullets for the first experience and "
        f"{cfg.bullets_other} for each other, {cfg.projects_max} projects with at most "
        f"{cfg.project_bullets} bullets, "
        f"{cfg.skills_max} skills."
    )
    job = json.dumps(job_state(safe, cfg.description_chars), ensure_ascii=False)
    return (
        f"<facts>\n{json.dumps(facts, ensure_ascii=False, indent=1)}\n</facts>\n\n"
        f"<limits>{limits}</limits>\n\n{wrap_untrusted(job)}"
    )


def rewrite_resume(
    llm: LLMClient,
    profile: Profile,
    posting: JobPosting,
    today: date,
    cfg: TailorConfig,
    protected: Mapping[str, str],
    job_id: str | None = None,
) -> RewriteOutcome:
    system = load_prompt("tailor_rewrite")
    messages = [Message(role="user", content=_user_message(profile, posting, today, cfg))]
    # only what WE send from your side is checked; the job text is public and may hold any word
    ours = f"{system}\n{json.dumps(llm_visible_facts(profile, today), ensure_ascii=False)}"
    leaked = find_protected(ours, protected)
    if leaked is not None:  # checked before anything is sent
        raise PrivacyViolation(f"tailor request holds a value that must stay local ({leaked})")
    cost = 0.0
    rejected: list[str] = []
    last: list[Violation] = []
    attempts = 1 + cfg.max_regenerations
    for attempt in range(1, attempts + 1):
        try:
            res = llm.complete_structured(
                "tailor",
                system,
                messages,
                TailoredResume,
                MAX_TOKENS,
                job_id=job_id,
                purpose="tailor",
            )
        except StructuredOutputError as exc:
            last = [Violation(kind="invalid_output", where="response", detail=str(exc)[:300])]
            rejected.append(f"attempt {attempt}: invalid output")
            messages = [
                *messages,
                Message(
                    role="user",
                    content="That output was not valid JSON. Return only the corrected JSON.",
                ),
            ]
            continue
        cost += res.cost_usd
        check = check_resume(res.parsed, profile, today)
        if check.ok:
            return RewriteOutcome(
                resume=res.parsed, check=check, attempts=attempt, regenerations=attempt - 1,
                cost_usd=cost, model=res.model, rejected=rejected,
            )  # fmt: skip
        last = check.violations
        rejected.append(f"attempt {attempt}: {check.short(limit=6)}")
        messages = [
            *messages,
            Message(role="assistant", content=res.parsed.model_dump_json()),
            Message(
                role="user",
                content=(
                    "The provenance checker rejected that answer: "
                    + check.short(limit=12)
                    + ". Return the full corrected JSON. Use only facts you cite; remove any claim "
                    "that is not in them."
                ),
            ),
        ]
    raise TailorFailed(
        f"no answer passed the provenance checker in {attempts} attempt(s)", last, attempts
    )

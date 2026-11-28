"""Essay drafts for free-text questions. A draft is only a starting point (flagged yellow).

The model sees profile facts without contact data, the question and the job as untrusted data. Its
answer must cite the facts it uses, and the same provenance check as the resume (numbers, tools,
proper nouns, employers) must pass; otherwise the field stays blank and red. No contact detail,
link or fixed answer can appear in a draft.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import date
from typing import Protocol

from pydantic import BaseModel, Field

from applypilot.discovery.base import JobPosting
from applypilot.llm.client import LLMClient, StructuredOutputError, load_prompt, wrap_untrusted
from applypilot.llm.decision import PrivacyViolation
from applypilot.llm.privacy import find_protected
from applypilot.llm.types import Message
from applypilot.profile.schema import Profile
from applypilot.scoring.scorer import job_state, sanitize_posting
from applypilot.tailor.facts import llm_visible_facts, relevant_facts
from applypilot.tailor.provenance import check_text

MAX_CHARS = 1500
MAX_TOKENS = 700
_CONTACTISH = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+|https?://|www\.|\+?\d[\d\s().-]{8,}\d", re.I)


class Draft(BaseModel):
    answer: str = Field(max_length=4000)
    source_ids: list[str] = []


class EssayResult(BaseModel):
    text: str | None
    reason: str = ""
    cost_usd: float = 0.0


class EssayDrafter(Protocol):
    def draft(
        self, question: str, profile: Profile, posting: JobPosting, today: date, job_id: str | None
    ) -> EssayResult: ...


class LlmEssayDrafter:
    def __init__(
        self,
        llm: LLMClient,
        protected: Mapping[str, str] | None = None,
        max_chars: int = MAX_CHARS,
        attempts: int = 2,
    ) -> None:
        self._llm = llm
        self._protected = dict(protected or {})
        self._max = max_chars
        self._attempts = attempts

    def draft(
        self,
        question: str,
        profile: Profile,
        posting: JobPosting,
        today: date,
        job_id: str | None,
        instruction: str = "",
    ) -> EssayResult:
        """`instruction` is the user's own guidance for this one answer (tone, length, emphasis);
        it travels inside the untrusted block and cannot add facts: every claim is still checked
        against the profile."""
        safe, _flagged = sanitize_posting(posting)
        # only what matters for THIS question and job: fewer tokens, nothing irrelevant to stretch
        facts = relevant_facts(
            llm_visible_facts(profile, today),
            f"{question} {instruction} {posting.title}",
            posting.description[:3000],
        )
        system = load_prompt("essay_draft")
        user = (
            f"<facts>\n{json.dumps(facts, ensure_ascii=False, indent=1)}\n</facts>\n\n"
            f"<limit>At most {self._max} characters.</limit>\n\n"
            + wrap_untrusted(
                json.dumps(
                    {
                        "question": question,
                        "user_instruction": instruction[:600],
                        "job": job_state(safe, 3000),
                    },
                    ensure_ascii=False,
                )
            )
        )
        # only what WE send from your side is checked (facts, question, your instruction); the job
        # text is public and may hold any word ("Hybrid", "India") that is also a fixed answer
        ours = f"{system}\n{json.dumps(facts, ensure_ascii=False)}\n{question}\n{instruction}"
        leaked = find_protected(ours, self._protected)
        if leaked is not None:
            raise PrivacyViolation(f"essay request holds a value that must stay local ({leaked})")
        public = f"{question} {posting.title} {posting.company}"
        messages = [Message(role="user", content=user)]
        cost = 0.0
        reason = "no attempt passed the checks"
        for _ in range(self._attempts):
            try:
                res = self._llm.complete_structured(
                    "tailor", system, messages, Draft, MAX_TOKENS, job_id=job_id, purpose="essay"
                )
            except StructuredOutputError as exc:
                reason = f"invalid model output: {str(exc)[:120]}"
                continue
            cost += res.cost_usd
            text = res.parsed.answer.strip()
            if not text and not res.parsed.source_ids:  # nothing relevant: believe it
                return EssayResult(
                    text=None,
                    reason="nothing in your profile is relevant here: write this one yourself",
                    cost_usd=cost,
                )
            problems: list[str] = []
            if not text:
                problems.append("empty answer")
            if len(text) > self._max:
                problems.append(f"longer than {self._max} characters")
            if _CONTACTISH.search(text):
                problems.append("contains an email, link or phone number")
            public_text = f"{public} {posting.description} {posting.location}"
            private = {
                k: v for k, v in self._protected.items() if not find_protected(public_text, {k: v})
            }  # a value the job text itself contains is not a leak when the answer repeats it
            if find_protected(text, private):
                problems.append("contains a protected value")
            check = check_text(
                text, res.parsed.source_ids, profile, today, "essay", extra_evidence=public
            )
            if not check.ok:
                problems.append(check.short(limit=4))
            if not problems:
                return EssayResult(text=text, cost_usd=cost)
            reason = "; ".join(problems)[:300]
            messages = [
                *messages,
                Message(role="assistant", content=res.parsed.model_dump_json()),
                Message(
                    role="user",
                    content=(
                        f"Rejected: {reason}. Return corrected JSON: cite only facts you use, "
                        "add nothing that is not in them."
                    ),
                ),
            ]
        return EssayResult(text=None, reason=reason, cost_usd=cost)

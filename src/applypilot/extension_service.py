"""What the browser extension asks of the app: answers for a form it scanned, drafts for open
questions, answers to remember, and the Submit it saw. The HTTP layer (web/extension_api.py) only
checks the token and the shape of the request; the decisions are made here, over your profile."""

from __future__ import annotations

import hashlib
import re
from datetime import date
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from applypilot.apply import memory
from applypilot.apply.brain import Brain, BrainAnswer, same_value
from applypilot.apply.essays import LlmEssayDrafter
from applypilot.apply.mapper import Mapper
from applypilot.apply.models import PlannedField
from applypilot.apply.sensitivity import classify
from applypilot.cli_pipeline import _build_decisions, _profile
from applypilot.cli_tailor import _build_llm_client, protected_values
from applypilot.core.config import LoadedConfig
from applypilot.core.costs import CostGuard, DbCostRecorder
from applypilot.core.db import session_scope
from applypilot.core.models import Event, Job
from applypilot.core.states import JobState
from applypilot.discovery.base import FormField, FormOption, FormSchema, JobPosting
from applypilot.profile.fixed_answers import load_fixed_answers
from applypilot.resume.extras import load_extras
from applypilot.web.extension_api import (
    CONFIDENCE,
    AiRequest,
    ExtHooks,
    HarvestRequest,
    LearnRequest,
    PageInfo,
    PlanRequest,
    ScannedField,
    ScannedOption,
)

# a big text box asking for a number is answered like a short one ("Total years of experience")
_NUMERIC = re.compile(r"\b(years?|how many|how long)\b", re.I)


def _options(options: list[ScannedOption]) -> list[FormOption]:
    return [FormOption(label=o.label, value=o.value or o.label) for o in options]


class ExtensionService:
    def __init__(self, loaded: LoadedConfig, factory: sessionmaker[Session]) -> None:
        self.loaded, self.factory = loaded, factory
        self.cfg = loaded.config
        self.data_dir = loaded.data_dir

    def hooks(self) -> ExtHooks:
        return ExtHooks(self.plan, self.ai, self.learn, self.harvest, self.applied)

    def _recorder(self) -> DbCostRecorder:
        return DbCostRecorder(
            self.factory, CostGuard(self.cfg.daily_spend_cap_usd, self.cfg.per_job_token_budget)
        )

    @staticmethod
    def _page_posting(req: PageInfo, description: str = "") -> JobPosting:
        host = urlparse(req.url).hostname or "web"
        jid = hashlib.sha256(req.url.encode()).hexdigest()[:16]
        return JobPosting(
            id=f"web:{host}:{jid}", ats="web", board=host, job_id=jid,
            company=req.company or host, title=req.title or "this role", url=req.url,
            apply_url=req.url, description=description,
        )  # fmt: skip

    # ---- answers for a scanned form ---------------------------------------------------------

    def plan(self, req: PlanRequest) -> list[dict[str, Any]]:
        """Answers for a form scanned on any page: your structured history first (work, education),
        then rules, your fixed answers, answers you gave before, and the decision model. Free-text
        essays are left for the Draft button."""
        today = date.today()
        profile = _profile(self.loaded, self.factory, use_draft=False)
        fixed = load_fixed_answers(self.data_dir / "fixed_answers.yaml")
        extras = load_extras(self.data_dir / "resume_extras.yaml")
        decisions = _build_decisions(
            self.loaded, self._recorder(), protected_values(self.loaded, profile, today), None
        )
        posting = self._page_posting(req)
        brain = Brain(profile)
        answers: dict[str, BrainAnswer] = {}
        to_map: list[ScannedField] = []
        for f in req.fields:
            hit = brain.answer(f.label, f.section, f.section_n)
            if hit is not None:
                answers[f.id] = hit
            elif not f.current.strip():  # the site already filled it: nothing to ask the mapper
                to_map.append(f)
        planned: dict[str, PlannedField] = {}
        short: set[str] = set()
        if to_map:
            with session_scope(self.factory) as s:
                mapper = Mapper(
                    profile, fixed, today, posting, None, s, decisions, None, None,
                    [(lk.label, lk.url) for lk in extras.links],
                )  # fmt: skip
                short = {
                    f.id
                    for f in to_map
                    if f.type == "textarea" and _NUMERIC.search(f.label) and mapper.fits(f.label)
                }
                schema = FormSchema(
                    ats="web", board=posting.board, job_id=posting.job_id, readable=True,
                    source="browser",
                    fields=[
                        FormField(
                            name=f.id, label=f.label, required=f.required,
                            type="text" if f.id in short else f.type, options=_options(f.options),
                        )
                        for f in to_map
                    ],
                )  # fmt: skip
                planned = {p.name: p for p in mapper.map(schema)}
        rows: list[dict[str, Any]] = []
        for f in req.fields:
            row = self._row(f, answers.get(f.id), planned.get(f.id))
            if f.id in short and row["source"] == "mapper":
                # your TOTAL years may not be what this particular question means: always check it
                row.update(flag="yellow", confidence=min(row["confidence"], 70))
                row["note"] = "From your profile. Check it fits this exact question."
            rows.append(row)
        self._suggest_notes(req, rows)
        return rows

    @staticmethod
    def _row(f: ScannedField, brain: BrainAnswer | None, p: PlannedField | None) -> dict[str, Any]:
        """One answer row. A value the site already put in a field is kept (never overwritten
        silently); our own answer, when it differs, travels as a `suggestion`."""
        row: dict[str, Any] = {
            "id": f.id, "value": "", "flag": "red", "confidence": 0, "source": "none",
            "note": "", "sensitive": False, "kind": "text", "na": False, "suggestion": "",
        }  # fmt: skip
        if brain is not None:
            answered = bool(brain.value or brain.na)
            row.update(
                value=brain.value, kind=brain.kind, note=brain.note, source="profile", na=brain.na,
                confidence=brain.confidence if answered else 0, flag="green" if answered else "red",
            )  # fmt: skip
        elif p is not None:
            row.update(
                value=p.value or "", flag=p.flag, source=p.source, note=p.note,
                sensitive=p.sensitive, confidence=CONFIDENCE[p.flag] if not p.blank else 0,
            )  # fmt: skip
        if str(row["note"]).startswith("essay question: no drafter"):
            row["note"] = "Open question: write it yourself, or use Draft with AI."
        page = f.current.strip()
        if page:
            ours = str(row["value"]).strip()
            agrees = not ours or same_value(str(row["kind"]), ours, page)
            row["suggestion"] = "" if agrees else row["value"]
            row.update(value=page, flag="green" if agrees else "yellow", source="page", na=False)
            row["confidence"] = 95 if agrees else 65
            row["note"] = (
                "Already filled on the page."
                if agrees
                else "The page has a different value. Keep it, or use ours."
            )
        return row

    def _suggest_notes(self, req: PlanRequest, rows: list[dict[str, Any]]) -> None:
        """For an open question still blank: what you wrote for exactly this question before, as a
        yellow suggestion to read (never green, never filled without you)."""
        with session_scope(self.factory) as s:
            for f, row in zip(req.fields, rows, strict=True):
                if f.type != "textarea" or row["value"] or row["sensitive"] or row["na"]:
                    continue
                if memory.ABOUT_THIS_JOB.search(f.label):
                    continue
                probe = PlannedField(
                    name="x", label=f.label, type="textarea", options=_options(f.options)
                )
                note = memory.lookup(s, probe)
                if note:
                    row.update(
                        value=note, flag="yellow", confidence=65, source="field_memory",
                        note="You wrote this for the same question before. Check it fits this job.",
                    )  # fmt: skip

    # ---- a draft for one open question -------------------------------------------------------

    def ai(self, req: AiRequest) -> dict[str, Any]:
        """A draft for one open question, from the profile facts that matter for it (same checks as
        the review page's Ask AI)."""
        if classify(req.question, False)[0]:
            raise ValueError("this is a personal or legal question: answer it yourself")
        today = date.today()
        profile = _profile(self.loaded, self.factory, use_draft=False)
        drafter = LlmEssayDrafter(
            _build_llm_client(self.loaded, self._recorder()),
            protected_values(self.loaded, profile, today),
        )
        posting = self._page_posting(req, req.description)
        res = drafter.draft(
            req.question, profile, posting, today, None, instruction=req.instruction
        )
        if res.text is None:
            raise ValueError(f"no draft passed the checks: {res.reason}")
        return {"text": res.text}

    # ---- what you typed ----------------------------------------------------------------------

    @staticmethod
    def _remember(
        s: Session, label: str, type_: str, value: str, options: list[ScannedOption]
    ) -> bool:
        f = PlannedField(
            name="x", label=label, type=type_, value=value, source="user", flag="green",
            options=_options(options),
        )  # fmt: skip
        if type_ == "textarea":
            return memory.remember_note(s, f, value)
        return bool(memory.remember(s, [f]))

    def learn(self, req: LearnRequest) -> int:
        """Remember an answer you corrected in the panel, so the same question is green next."""
        if req.type == "textarea" or not memory.learnable(req.label, req.company):
            return 0
        with session_scope(self.factory) as s:
            stored = int(self._remember(s, req.label, req.type, req.value, req.options))
            memory.trim(s)
            return stored

    def harvest(self, req: HarvestRequest) -> dict[str, int]:
        """Answers you typed yourself, for questions we had nothing for: kept for next time (see
        `memory.learnable` for what is never kept)."""
        stored = skipped = 0
        with session_scope(self.factory) as s:
            for it in req.items:
                value = it.value.strip()
                if not value or not memory.learnable(it.label, req.company):
                    skipped += 1
                    continue
                ok = self._remember(s, it.label, it.type, value, it.options)
                stored += ok
                skipped += not ok
            memory.trim(s)
        return {"stored": stored, "skipped": skipped}

    # ---- tracking ---------------------------------------------------------------------------

    def applied(self, req: PageInfo) -> dict[str, Any]:
        """You pressed Submit on a page you opened the panel on. A click is not proof the site
        accepted it, so it is tracked as `submitted_unconfirmed` until you say it went through. A
        posting the app already tracks is left alone: its own state is the truth."""
        posting = self._page_posting(req)
        state = JobState.SUBMITTED_UNCONFIRMED.value
        with session_scope(self.factory) as s:
            known = s.scalars(
                select(Job).where(
                    (Job.id == posting.id) | (Job.apply_url == req.url) | (Job.url == req.url)
                )
            ).first()
            if known is not None:
                return {"id": known.id, "state": known.state, "created": False}
            s.add(
                Job(
                    id=posting.id, source="extension", company=posting.company, title=posting.title,
                    url=req.url, apply_url=req.url, ats="web", meta_json=posting.model_dump_json(),
                    state=state,
                )
            )  # fmt: skip
            s.add(
                Event(
                    job_id=posting.id, from_state=None, to_state=state,
                    note="you pressed Submit in the browser extension; not confirmed",
                )
            )  # fmt: skip
        return {"id": posting.id, "state": state, "created": True}

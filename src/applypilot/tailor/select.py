"""Selection tailoring: the decision tier scores how relevant each profile item is to the job, and
code assembles the resume from existing text. Nothing is written by a model."""

from __future__ import annotations

from datetime import date

from pydantic import BaseModel

from applypilot.core.config import DecisionTask
from applypilot.discovery.base import JobPosting
from applypilot.llm.decision import DecisionClient, Question, ScoreQuestion
from applypilot.profile.schema import Profile
from applypilot.scoring.scorer import job_state, sanitize_posting
from applypilot.tailor.facts import llm_visible_facts

RELEVANCE = [
    "Not relevant to this job",
    "Somewhat relevant to this job",
    "Highly relevant to this job",
]
QUESTION = "How relevant is this item of the candidate's background to what the job asks for?"


class Relevance(BaseModel):
    levels: dict[str, int]  # fact key -> 0, 1 or 2
    backend: str
    model: str
    cost_usd: float
    fell_back: bool = False
    integrity_flags: list[str] = []


def candidate_items(profile: Profile, today: date) -> dict[str, str]:
    """The profile bullets and skills a resume can pick from (no contact data)."""
    facts = llm_visible_facts(profile, today)
    return {
        k: v
        for k, v in facts.items()
        if k.startswith(("exp:", "proj:", "skill:")) and k.count(":") >= 2
    } | {k: v for k, v in facts.items() if k.startswith("skill:")}


def score_relevance(
    decisions: DecisionClient,
    profile: Profile,
    posting: JobPosting,
    today: date,
    description_chars: int = 6000,
    job_id: str | None = None,
) -> Relevance:
    items = candidate_items(profile, today)
    questions: list[Question] = [
        ScoreQuestion(id=key, prompt=QUESTION, rubric=RELEVANCE) for key in items
    ]
    safe, flagged = sanitize_posting(posting)
    state = {  # stable first, the untrusted job last
        "candidate_items": items,
        "job": job_state(safe, description_chars),
    }
    res = decisions.decide(DecisionTask.TAILOR_SELECT, state, questions, job_id=job_id)
    levels = {a.id: RELEVANCE.index(str(a.value)) for a in res.answers}
    return Relevance(
        levels=levels,
        backend=res.backend,
        model=res.model,
        cost_usd=res.cost_usd,
        fell_back=res.fell_back,
        integrity_flags=flagged,
    )

"""Rule-based pre-fill for the `suggested` column of a label sheet. It is a convenience for the human
labeler only: the eval ignores this column (see evals/labels.read_labels)."""

from __future__ import annotations

import re

from applypilot.discovery.base import JobPosting
from applypilot.discovery.filters import seniority_of

_ML = re.compile(
    r"\b(ml|machine learning|data scien\w*|deep learning|ai|applied scientist|research(er)?|llm|nlp|"
    r"computer vision|genai)\b"
)
_DESIGN = re.compile(r"\b(design(er)?|ux|ui|creative|brand)\b")
_SECURITY = re.compile(r"\b(security|secops|appsec|cyber|infosec|pentest|trust and safety)\b")
_NEW_GRAD = re.compile(r"\b(new grad(uate)?s?|graduate|early career|university)\b")
_NOT_BACKEND = re.compile(
    r"\b(front ?end|ios|android|mobile|embedded|firmware|hardware|qa|test|sdet|solutions?|sales|"
    r"support|customer|account)\b"
)
_YES = re.compile(
    r"\b(back ?end|full ?stack|software (engineer|development engineer|developer)|sde|swe|"
    r"api engineer|server)\b"
)
_ADJACENT = re.compile(
    r"\b(platform|infrastructure|infra|sre|reliability|devops|data engineer|integration|payments?)\b"
)


def _words(title: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", title.lower().replace("-", " ")))


def suggest(p: JobPosting) -> tuple[str, str]:
    """(yes | no | maybe, one-line reason) for: backend or full-stack software engineer, mid to
    senior, not ML/design/security/intern/new-grad/staff-plus."""
    t = _words(p.title)
    level = seniority_of(p.title)
    if level == "intern":
        return "no", "intern role"
    if _NEW_GRAD.search(t):
        return "no", "new-grad role"
    if _ML.search(t):
        return "no", "ML, AI or research role"
    if _DESIGN.search(t):
        return "no", "design role"
    if _SECURITY.search(t):
        return "no", "security role"
    if level in ("staff", "executive", "director"):
        return "no", f"{level}-level role (staff-plus)"
    if level == "manager":
        return "no", "management role, not an individual-contributor engineer"
    if _NOT_BACKEND.search(t):
        return "no", "not a backend or full-stack software engineering role"
    if _YES.search(t):
        if level == "junior":
            return "maybe", "backend or software role but junior-titled (you are mid level)"
        if level == "lead":
            return "maybe", "backend or software role at lead level"
        return "yes", f"backend or full-stack software engineer, {level} level"
    if _ADJACENT.search(t) and "engineer" in t:
        return (
            "maybe",
            "adjacent engineering role (platform, infra, SRE, data, integration, payments)",
        )
    return "no", "not a backend or full-stack software engineering role"

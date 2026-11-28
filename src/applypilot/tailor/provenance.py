"""Provenance checker: every generated claim must be backed by the profile. Pure code, no model.

A resume passes only if, for every bullet and the summary:
  * it cites at least one source id and every id exists;
  * its cited sources belong to the experience or project it sits in (no mixing employers);
  * every number, year, tool or technology, proper noun and employer it mentions appears in the
    text of its cited sources (case-insensitive, word level);
  * a skill that is only `listed` (named in the skills section, tied to no role) is never claimed
    as hands-on experience: its skill fact is not evidence, only a real bullet that mentions it is;
and every skill in the skills section exists in the profile.
Safety rules in spec section 9: this runs in code so changing the model cannot weaken it.
"""

from __future__ import annotations

import re
from datetime import date

from pydantic import BaseModel

from applypilot.profile.schema import Profile, slug
from applypilot.tailor.facts import DERIVED_YEARS, fact_map, listed_only_skills
from applypilot.tailor.models import TailoredBullet, TailoredResume

# Technologies a model might invent. Matched anywhere, in any case, as whole words.
KNOWN_TOOLS = (
    "python",
    "java",
    "javascript",
    "typescript",
    "golang",
    "rust",
    "kotlin",
    "swift",
    "scala",
    "ruby",
    "php",
    "perl",
    "c++",
    "c#",
    ".net",
    "kafka",
    "rabbitmq",
    "redis",
    "memcached",
    "postgres",
    "postgresql",
    "mysql",
    "mongodb",
    "cassandra",
    "dynamodb",
    "elasticsearch",
    "clickhouse",
    "snowflake",
    "spark",
    "hadoop",
    "airflow",
    "kubernetes",
    "k8s",
    "docker",
    "terraform",
    "ansible",
    "jenkins",
    "aws",
    "gcp",
    "azure",
    "lambda",
    "react",
    "angular",
    "vue",
    "node.js",
    "nodejs",
    "django",
    "flask",
    "fastapi",
    "spring",
    "grpc",
    "graphql",
    "kibana",
    "grafana",
    "prometheus",
    "datadog",
    "splunk",
    "linux",
    "nginx",
    "tensorflow",
    "pytorch",
    "langchain",
    "langgraph",
    "openai",
    "llm",
    "microservices",
    "ci/cd",
    "devops",
    "sre",
    "kinesis",
    "sqs",
    "sns",
    "bigquery",
    "redshift",
    "databricks",
    "dbt",
    "flink",
    "pulsar",
    "cockroachdb",
    "oracle",
    "sqlite",
    "gitlab",
    "github",
    "bitbucket",
    "jira",
    "celery",
    "mqtt",
    "websocket",
    "websockets",
    "oauth",
    "kubeflow",
)
CASE_SENSITIVE_TOOLS = ("Go",)  # "go" is also an ordinary English word
_NUM = re.compile(r"(?<![A-Za-z0-9])(\d[\d,]*(?:\.\d+)?)\s?(k|m|b|x|%)?", re.IGNORECASE)
_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9+#.]*(?:[-/][A-Za-z][A-Za-z0-9+#.]*)*|\d[\w+#.]*")
_SENTENCE_END = re.compile(r"[.!?:;]\s*$")


class Violation(BaseModel):
    kind: str
    where: str  # "summary", "experience:<id>#<n>", "project:<id>#<n>", "skills"
    detail: str


class CheckResult(BaseModel):
    ok: bool
    violations: list[Violation] = []

    def short(self, limit: int = 12) -> str:
        shown = [f"[{v.where}] {v.kind}: {v.detail}" for v in self.violations[:limit]]
        more = len(self.violations) - limit
        return "; ".join(shown) + (f"; ... and {more} more" if more > 0 else "")


def _norm(token: str) -> str:
    t = token.lower().strip(".,;:()[]{}\"'")
    t = t.removesuffix("'s")
    return t[:-1] if len(t) > 3 and t.endswith("s") and not t.endswith("ss") else t


def _numbers(text: str) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for m in _NUM.finditer(text):
        out.add((m.group(1).replace(",", ""), (m.group(2) or "").lower()))
    return out


def _evidence_words(text: str) -> set[str]:
    words: set[str] = set()
    for tok in _TOKEN.findall(text):
        words.add(_norm(tok))
        for part in re.split(r"[-/]", tok):
            if part:
                words.add(_norm(part))
    return words


def _terms(text: str) -> list[str]:
    """Proper nouns, acronyms and technology-looking tokens in `text` (capitalised mid-sentence, or
    containing a digit, '+', '#' or an inner capital). A capitalised first word of a sentence is
    ignored here; known tools are checked separately, in any position."""
    found: list[str] = []
    start = True
    for m in _TOKEN.finditer(text):
        tok = m.group(0)
        before = text[: m.start()]
        first = start or bool(_SENTENCE_END.search(before))
        start = False
        for part in re.split(r"[-/]", tok):
            if not part or part == "I":  # the pronoun is not a claim to verify
                continue
            inner_capital = bool(re.search(r"[a-z][A-Z]", part))
            odd = bool(re.search(r"[\d+#]", part)) or inner_capital
            if part[0].isupper() and not first or odd:
                found.append(part)
    return found


def _mentions_tool(text: str, tool: str) -> bool:
    pattern = rf"(?<![A-Za-z0-9+#]){re.escape(tool)}(?![A-Za-z0-9+#])"
    return (
        re.search(pattern, text, 0 if tool in CASE_SENSITIVE_TOOLS else re.IGNORECASE) is not None
    )


def _tools_in(text: str, vocab: set[str]) -> set[str]:
    out = {t for t in vocab if _mentions_tool(text, t)}
    out |= {t for t in CASE_SENSITIVE_TOOLS if _mentions_tool(text, t)}
    return out


def _owner(source_id: str) -> tuple[str, str] | None:
    """('experience'|'project', id) for exp:<id>[:<bullet>] and proj:<id>[:<bullet>] sources."""
    parts = source_id.split(":")
    if parts[0] == "exp" and len(parts) >= 2:
        return "experience", parts[1]
    if parts[0] == "proj" and len(parts) >= 2:
        return "project", parts[1]
    return None


class _Context:
    def __init__(self, profile: Profile, today: date) -> None:
        self.profile = profile
        self.facts = fact_map(profile, today)
        self.listed = listed_only_skills(profile)  # slug -> name
        self.skill_names = {slug(s.name): s.name for s in profile.skills}
        self.vocab = {t for t in KNOWN_TOOLS if t not in CASE_SENSITIVE_TOOLS}
        self.vocab |= {s.name.lower() for s in profile.skills if len(s.name) > 1}
        self.companies = [e.company for e in profile.experiences] + [
            p.name for p in profile.projects
        ]
        self.skill_links = {
            slug(s.name): set(s.experience_ids) | set(s.project_ids) for s in profile.skills
        }


def _evidence(ctx: _Context, source_ids: list[str], own: tuple[str, str] | None) -> str:
    """Text a claim may rest on. Listed-only skill facts are NOT evidence of hands-on use."""
    texts: list[str] = []
    for sid in source_ids:
        if sid.startswith("skill:") and sid.removeprefix("skill:") in ctx.listed:
            continue
        text = ctx.facts.get(sid)
        if text:
            texts.append(text)
    if own is not None:  # the experience's own role, employer and dates are context, not a claim
        prefix = "exp:" if own[0] == "experience" else "proj:"
        texts.append(ctx.facts.get(f"{prefix}{own[1]}", ""))
    return " \n ".join(texts)


def _check_claim(
    ctx: _Context,
    text: str,
    source_ids: list[str],
    own: tuple[str, str] | None,
    where: str,
    out: list[Violation],
    extra_evidence: str = "",
) -> None:
    missing = [s for s in source_ids if s not in ctx.facts]
    for sid in missing:
        out.append(
            Violation(
                kind="unknown_source", where=where, detail=f"source id {sid!r} does not exist"
            )
        )
    if not source_ids:
        out.append(Violation(kind="missing_sources", where=where, detail="no source ids"))
        return
    if own is not None:
        for sid in source_ids:
            owner = _owner(sid)
            if owner is not None and owner != own:
                out.append(
                    Violation(
                        kind="source_wrong_owner",
                        where=where,
                        detail=f"cites {sid!r} which belongs to {owner[0]} {owner[1]!r}",
                    )
                )
            if sid.startswith("skill:"):
                links = ctx.skill_links.get(sid.removeprefix("skill:"))
                if links is not None and links and own[1] not in links:
                    out.append(
                        Violation(
                            kind="source_wrong_owner",
                            where=where,
                            detail=f"skill source {sid!r} is not linked to {own[1]!r}",
                        )
                    )
    evidence = _evidence(ctx, [s for s in source_ids if s in ctx.facts], own)
    if extra_evidence:  # public context the answer may restate: the question, job title, employer
        evidence = f"{evidence} \n {extra_evidence}"
    ev_words = _evidence_words(evidence)
    ev_numbers = _numbers(evidence)
    reported: set[str] = set()

    def report(kind: str, detail: str) -> None:
        key = f"{kind}:{detail.lower()}"
        if key not in reported:
            reported.add(key)
            out.append(Violation(kind=kind, where=where, detail=detail))

    for value, suffix in sorted(_numbers(text)):
        if (value, suffix) not in ev_numbers:
            report("number_not_in_sources", f"{value}{suffix or ''} is not in the cited sources")
    flagged_tools: set[str] = set()
    for tool in sorted(_tools_in(text, ctx.vocab)):
        if _norm(tool) in ev_words or _mentions_tool(evidence, tool):
            continue
        flagged_tools.add(_norm(tool))
        if tool.lower() in ctx.listed or slug(tool) in ctx.listed:
            report(
                "listed_skill_claim",
                f"{tool!r} is only listed in the skills section; no cited bullet shows use",
            )
        else:
            report("tool_not_in_sources", f"{tool!r} is not in the cited sources")
    for term in _terms(text):
        n = _norm(term)
        if n in ev_words or n in flagged_tools:  # present, or already reported as a tool
            continue
        report("term_not_in_sources", f"{term!r} is not in the cited sources")
    for company in ctx.companies:
        if _mentions_tool(text, company) and company.lower() not in evidence.lower():
            report("employer_not_in_sources", f"{company!r} is named but not in the cited sources")


def check_text(
    text: str,
    source_ids: list[str],
    profile: Profile,
    today: date,
    where: str = "answer",
    extra_evidence: str = "",
) -> CheckResult:
    """The same claim check for one free-text answer (a form essay): every number, tool, proper noun
    and employer must be in the cited profile facts or in `extra_evidence` (question and job)."""
    out: list[Violation] = []
    _check_claim(_Context(profile, today), text, source_ids, None, where, out, extra_evidence)
    return CheckResult(ok=not out, violations=out)


def check_resume(resume: TailoredResume, profile: Profile, today: date) -> CheckResult:
    ctx = _Context(profile, today)
    out: list[Violation] = []

    _check_claim(ctx, resume.summary, resume.summary_source_ids, None, "summary", out)

    seen_exp: set[str] = set()
    exp_ids = {e.id for e in profile.experiences}
    for exp in resume.experiences:
        where0 = f"experience:{exp.experience_id}"
        if exp.experience_id not in exp_ids:
            out.append(
                Violation(
                    kind="unknown_experience",
                    where=where0,
                    detail=f"{exp.experience_id!r} is not in the profile",
                )
            )
            continue
        if exp.experience_id in seen_exp:
            out.append(Violation(kind="duplicate_experience", where=where0, detail="listed twice"))
        seen_exp.add(exp.experience_id)
        for i, b in enumerate(exp.bullets):
            _bullet(ctx, b, ("experience", exp.experience_id), f"{where0}#{i + 1}", out)

    seen_proj: set[str] = set()
    proj_ids = {p.id for p in profile.projects}
    for proj in resume.projects:
        where0 = f"project:{proj.project_id}"
        if proj.project_id not in proj_ids:
            out.append(
                Violation(
                    kind="unknown_project",
                    where=where0,
                    detail=f"{proj.project_id!r} is not in the profile",
                )
            )
            continue
        if proj.project_id in seen_proj:
            out.append(Violation(kind="duplicate_project", where=where0, detail="listed twice"))
        seen_proj.add(proj.project_id)
        for i, b in enumerate(proj.bullets):
            _bullet(ctx, b, ("project", proj.project_id), f"{where0}#{i + 1}", out)

    seen_skill: set[str] = set()
    for name in resume.skills:
        s = slug(name)
        if s not in ctx.skill_names:
            out.append(
                Violation(
                    kind="skill_not_in_profile",
                    where="skills",
                    detail=f"{name!r} is not a skill in the profile",
                )
            )
        elif s in seen_skill:
            out.append(
                Violation(kind="duplicate_skill", where="skills", detail=f"{name!r} listed twice")
            )
        seen_skill.add(s)
    return CheckResult(ok=not out, violations=out)


def _bullet(
    ctx: _Context, b: TailoredBullet, own: tuple[str, str], where: str, out: list[Violation]
) -> None:
    if not b.text.strip():
        out.append(Violation(kind="empty", where=where, detail="empty bullet"))
        return
    _check_claim(ctx, b.text, b.source_ids, own, where, out)


__all__ = ["CheckResult", "DERIVED_YEARS", "Violation", "check_resume"]

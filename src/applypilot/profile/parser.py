"""Resume text -> Profile draft. The saved, user-reviewed profile is the only source of truth."""

from __future__ import annotations

import re
import shutil
import subprocess  # noqa: S404
from collections.abc import Sequence
from pathlib import Path

import structlog
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from applypilot.core.models import ProfileVersion, utcnow_iso
from applypilot.llm.client import LLMClient, load_prompt, wrap_untrusted
from applypilot.llm.types import Message
from applypilot.profile.schema import (
    Bullet,
    Contact,
    Education,
    Experience,
    Link,
    Profile,
    Project,
    Skill,
    slug,
)

DATE_PATTERN = r"^\d{4}(-(0[1-9]|1[0-2]))?$"


class ProfileNotConfirmed(RuntimeError):
    pass


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ParsedExperience(_Strict):
    company: str = Field(min_length=1)
    role: str = Field(min_length=1)
    start: str = Field(pattern=DATE_PATTERN)
    end: str | None = Field(default=None, pattern=DATE_PATTERN)
    location: str | None = None
    bullets: list[str] = []


class ParsedProject(_Strict):
    name: str = Field(min_length=1)
    description: str | None = None
    stack: str | None = None  # the "Stack: ..." line, as written
    link_label: str | None = None  # "Live", "GitHub"
    link_url: str | None = None
    bullets: list[str] = []


class ParsedEducation(_Strict):
    institution: str = Field(min_length=1)
    degree: str = Field(min_length=1)
    field: str | None = None
    place: str | None = None  # "Prayagraj, India"
    start: str | None = Field(default=None, pattern=DATE_PATTERN)
    end: str | None = Field(default=None, pattern=DATE_PATTERN)


class ParsedSkillGroup(_Strict):
    label: str = Field(min_length=1)  # "Languages"
    skills: list[str] = []


class ParsedSkill(_Strict):
    name: str = Field(min_length=1)
    used_in: list[str] = []


class ParsedLink(_Strict):
    label: str = Field(min_length=1)
    url: str = Field(min_length=1)


class ParsedResume(_Strict):
    """What the parse-tier model returns. Ids are assigned by code, never by the model."""

    contact: Contact
    links: list[ParsedLink] = []
    experiences: list[ParsedExperience] = []
    projects: list[ParsedProject] = []
    education: list[ParsedEducation] = []
    skills: list[ParsedSkill] = []
    skill_groups: list[ParsedSkillGroup] = []
    achievements: list[str] = []


class ProfileDraft(_Strict):
    profile: Profile
    warnings: list[str] = []
    unlinked_skills: list[str] = []


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9%$+#.]+", " ", text.lower()).strip()


def _mentions(haystack: str, needle: str) -> bool:
    n = _norm(needle)
    return bool(n) and re.search(rf"(?<![a-z0-9]){re.escape(n)}(?![a-z0-9])", haystack) is not None


def _unique_id(base: str, used: set[str], fallback: str) -> str:
    base = base or fallback
    cand, i = base, 2
    while cand in used:
        cand = f"{base}-{i}"
        i += 1
    used.add(cand)
    return cand


def _bullets(texts: list[str]) -> list[Bullet]:
    return [Bullet(id=f"b{i}", text=t) for i, t in enumerate(texts, 1)]


_URL_SCHEME = re.compile(r"^(https?://)?(www\.)?", re.IGNORECASE)
_KNOWN_LABELS = {"linkedin.com": "LinkedIn", "github.com": "GitHub", "gitlab.com": "GitLab"}


def _url_key(url: str) -> str:
    return _URL_SCHEME.sub("", url.strip()).rstrip("/").lower()


def link_label_for(url: str) -> str:
    host = _url_key(url).split("/")[0]
    for domain, label in _KNOWN_LABELS.items():
        if host == domain or host.endswith("." + domain):
            return label
    return host or "Link"


def build_draft(
    parsed: ParsedResume, resume_text: str, pdf_urls: Sequence[str] = ()
) -> ProfileDraft:
    """Pure: assign ids, link skills by text evidence, and flag anything not in the resume.

    Text the resume renders verbatim (project stacks and links, education places, achievements,
    skill-group labels) is dropped, with a warning, unless the resume text or the PDF's own link
    annotations contain it: a model can never add a line to the printed resume. `pdf_urls` are
    the link targets read from the PDF (a hyperlinked word like "LinkedIn" has its URL only
    there)."""
    source = _norm(resume_text)
    warnings: list[str] = []
    grounded_urls = {_url_key(u) for u in pdf_urls}

    def check(kind: str, text: str) -> None:
        if _norm(text) not in source:
            warnings.append(f"{kind} not found in resume text: {text!r}")

    def keep(kind: str, text: str | None) -> str | None:
        """The text if the resume contains it, else None (dropped, with a warning)."""
        if text is None or not text.strip():
            return None
        if _norm(text) in source:
            return text.strip()
        warnings.append(f"{kind} dropped, not found in resume text: {text!r}")
        return None

    def keep_url(kind: str, url: str | None) -> str | None:
        if url is None or not url.strip():
            return None
        key = _url_key(url)
        if key in grounded_urls or key in _norm_url_text(resume_text):
            return url.strip()
        warnings.append(f"{kind} dropped, not found in the resume or its PDF links: {url!r}")
        return None

    used: set[str] = set()
    experiences: list[Experience] = []
    exp_text: dict[str, str] = {}
    for e in parsed.experiences:
        check("company", e.company)
        check("role", e.role)
        for b in e.bullets:
            check("bullet", b)
        eid = _unique_id(slug(e.company), used, "exp")
        experiences.append(
            Experience(
                id=eid, company=e.company, role=e.role, start=e.start, end=e.end,
                location=e.location, bullets=_bullets(e.bullets),
            )
        )  # fmt: skip
        exp_text[eid] = _norm(" ".join([e.role, *e.bullets]))

    proj_used: set[str] = set()
    projects: list[Project] = []
    proj_text: dict[str, str] = {}
    for p in parsed.projects:
        check("project", p.name)
        for b in p.bullets:
            check("bullet", b)
        pid = _unique_id(slug(p.name), proj_used, "proj")
        link_url = keep_url(f"project {p.name!r} link", p.link_url)
        projects.append(
            Project(
                id=pid, name=p.name, description=p.description,
                stack=keep(f"project {p.name!r} stack", p.stack),
                link_label=(p.link_label or "Link").strip() if link_url else None,
                link_url=link_url, bullets=_bullets(p.bullets),
            )
        )  # fmt: skip
        proj_text[pid] = _norm(" ".join([p.name, p.description or "", *p.bullets]))

    edu_used: set[str] = set()
    education: list[Education] = []
    for ed in parsed.education:
        check("institution", ed.institution)
        education.append(
            Education(
                id=_unique_id(slug(ed.institution), edu_used, "edu"),
                institution=ed.institution, degree=ed.degree, field=ed.field,
                place=keep(f"education {ed.institution!r} place", ed.place),
                start=ed.start, end=ed.end,
            )
        )  # fmt: skip

    by_name = {e.company.lower(): e.id for e in experiences}
    by_name.update({p.name.lower(): p.id for p in projects})
    skills: list[Skill] = []
    unlinked: list[str] = []
    # A skill named in a labelled row ("Languages: Python, SQL") is a skill even when the model left
    # it out of the flat list. It still has to occur in the resume text, and is linked the same way.
    declared = list(parsed.skills)
    seen_names = {s.name.lower() for s in declared}
    for g in parsed.skill_groups:
        for name in g.skills:
            if name.strip() and name.lower() not in seen_names:
                seen_names.add(name.lower())
                declared.append(ParsedSkill(name=name))
    for s in declared:
        check("skill", s.name)
        if not _mentions(source, s.name):  # never accept a skill the resume does not contain
            unlinked.append(s.name)
            continue
        exp_ids = {i for i, t in exp_text.items() if _mentions(t, s.name)}
        proj_ids = {i for i, t in proj_text.items() if _mentions(t, s.name)}
        for hint in s.used_in:  # the model's hint only counts if it names a real role/project
            target = by_name.get(hint.lower())
            if target in exp_text:
                exp_ids.add(target)
            elif target in proj_text:
                proj_ids.add(target)
        if not exp_ids and not proj_ids:  # only in the candidate's own skills list: untied
            skills.append(Skill(name=s.name, listed=True))
            continue
        skills.append(
            Skill(
                name=s.name,
                experience_ids=[e.id for e in experiences if e.id in exp_ids],
                project_ids=[p.id for p in projects if p.id in proj_ids],
            )
        )
    links: list[Link] = []
    seen_urls: set[str] = set()
    for lk in parsed.links:
        url = keep_url(f"link {lk.label!r}", lk.url)
        if url is not None and _url_key(url) not in seen_urls:
            seen_urls.add(_url_key(url))
            links.append(Link(label=lk.label, url=url))
    for url in pdf_urls:  # every hyperlink printed in the PDF the candidate wrote
        if (
            url.startswith(("http://", "https://"))
            and _url_key(url) not in seen_urls
            and not _is_project_link(url, projects)
        ):
            seen_urls.add(_url_key(url))
            links.append(Link(label=link_label_for(url), url=url))
    achievements = [a for a in (keep("achievement", x) for x in parsed.achievements) if a]
    known = {s.name.lower() for s in skills}
    groups: dict[str, list[str]] = {}
    for g in parsed.skill_groups:
        if keep("skill group", g.label) is None:
            continue
        names: list[str] = []
        for n in g.skills:
            if n.lower() in known and n.lower() not in {m.lower() for m in names}:
                names.append(n)
        for n in g.skills:
            if n.lower() not in known:
                warnings.append(f"skill group {g.label!r}: {n!r} is not a skill in the profile")
        if names and g.label not in groups:
            groups[g.label] = names
    profile = Profile(
        contact=parsed.contact,
        links=links,
        skill_groups=groups,
        achievements=achievements,
        experiences=experiences,
        projects=projects,
        education=education,
        skills=skills,
    )
    return ProfileDraft(profile=profile, warnings=warnings, unlinked_skills=unlinked)


def _norm_url_text(text: str) -> str:
    """Resume text with URL schemes removed, for finding a link written out in the text."""
    return re.sub(r"https?://(www\.)?", "", text, flags=re.IGNORECASE).lower()


def _is_project_link(url: str, projects: list[Project]) -> bool:
    return any(p.link_url and _url_key(p.link_url) == _url_key(url) for p in projects)


def pdf_links(path: Path) -> list[str]:
    """Hyperlink targets stored in a PDF's link annotations, in page order, without duplicates.
    Unreadable PDFs or odd annotations give an empty list: links are best effort."""
    from pypdf import PdfReader

    urls: list[str] = []
    try:
        for page in PdfReader(path).pages:
            for annot in page.get("/Annots") or []:
                obj = annot.get_object()
                action = obj.get("/A")
                uri = action.get_object().get("/URI") if action is not None else None
                if (
                    isinstance(uri, str)
                    and uri.startswith(("http://", "https://"))
                    and len(uri) <= 500
                    and uri not in urls
                ):
                    urls.append(uri)
    except Exception as exc:  # noqa: BLE001 - a damaged annotation must not stop parsing
        structlog.get_logger().warning("pdf.links_unreadable", error=type(exc).__name__)
    return urls


def _pdftotext(path: Path) -> str | None:
    """Poppler's pdftotext keeps word spaces that pypdf drops on some resume PDFs."""
    exe = shutil.which("pdftotext")
    if exe is None:
        return None
    try:
        done = subprocess.run(  # noqa: S603
            [exe, "-enc", "UTF-8", str(path), "-"],
            capture_output=True, text=True, timeout=60, check=False,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 and done.stdout.strip() else None


def extract_text(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in (".txt", ".md"):
        return path.read_text()
    if suffix == ".pdf":
        text = _pdftotext(path)
        if text is not None:
            return text
        from pypdf import PdfReader

        structlog.get_logger().warning(
            "pdf.fallback", note="pdftotext not found; pypdf may merge words (install poppler)"
        )
        return "\n".join(page.extract_text() or "" for page in PdfReader(path).pages)
    raise ValueError(f"Unsupported resume type {suffix!r}; use .pdf, .txt or .md")


def parse_resume(llm: LLMClient, resume_text: str, pdf_urls: Sequence[str] = ()) -> ProfileDraft:
    result = llm.complete_structured(
        "parse",
        load_prompt("parse_profile"),
        [Message(role="user", content=wrap_untrusted(resume_text))],
        ParsedResume,
        max_tokens=8000,
        purpose="profile_parse",
    )
    return build_draft(result.parsed, resume_text, pdf_urls)


def save_draft_file(path: Path, draft: ProfileDraft) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(draft.model_dump_json(indent=2))


def load_draft(path: Path) -> ProfileDraft:
    return ProfileDraft.model_validate_json(path.read_text())


def save_profile(session: Session, profile: Profile, confirmed: bool) -> int:
    """Append a new profile version. Refuses unless the user explicitly confirmed."""
    if not confirmed:
        raise ProfileNotConfirmed("profile must be reviewed and explicitly confirmed before saving")
    row = ProfileVersion(json=profile.model_dump_json(), created_at=utcnow_iso())
    session.add(row)
    session.flush()
    return row.id


def load_latest_profile(session: Session) -> Profile | None:
    row = session.scalars(select(ProfileVersion).order_by(ProfileVersion.id.desc())).first()
    return Profile.model_validate_json(row.json) if row else None


def format_draft(draft: ProfileDraft) -> str:
    """Human-readable review text: everything that would be saved, plus what needs attention."""
    p = draft.profile
    out = [f"{p.contact.name} <{p.contact.email}>"]
    if p.contact.phone or p.contact.location:
        out.append(" | ".join(x for x in (p.contact.phone, p.contact.location) if x))
    for lk in p.links:
        out.append(f"  link: {lk.label} - {lk.url}")
    out.append("\nEXPERIENCE")
    for e in p.experiences:
        out.append(f"  [{e.id}] {e.role}, {e.company} ({e.start} - {e.end or 'present'})")
        out += [f"      {b.id}: {b.text}" for b in e.bullets]
    if p.projects:
        out.append("\nPROJECTS")
        for pr in p.projects:
            extra = "".join(
                [
                    f"  stack: {pr.stack}" if pr.stack else "",
                    f"  {pr.link_label}: {pr.link_url}" if pr.link_url else "",
                ]
            )
            out.append(f"  [{pr.id}] {pr.name}{extra}")
            out += [f"      {b.id}: {b.text}" for b in pr.bullets]
    out.append("\nEDUCATION")
    out += [
        f"  [{ed.id}] {ed.degree}, {ed.institution}" + (f" ({ed.place})" if ed.place else "")
        for ed in p.education
    ]
    if p.achievements:
        out.append("\nACHIEVEMENTS (shown as written)")
        out += [f"  - {a}" for a in p.achievements]
    if p.skill_groups:
        out.append("\nSKILL GROUPS (arrangement only)")
        out += [f"  {label}: {', '.join(names)}" for label, names in p.skill_groups.items()]
    out.append("\nSKILLS (linked to; 'listed' = in your skills section, not tied to a role)")
    for s in p.skills:
        links = ", ".join([*s.experience_ids, *s.project_ids]) or "listed"
        out.append(f"  {s.name}: {links}")
    if draft.unlinked_skills:
        out.append("\nSKILLS NOT FOUND IN THE RESUME TEXT (excluded):")
        out.append("  " + ", ".join(draft.unlinked_skills))
    if draft.warnings:
        out.append("\nWARNINGS (text the model produced that was not found in the resume):")
        out += [f"  - {w}" for w in draft.warnings]
    return "\n".join(out)

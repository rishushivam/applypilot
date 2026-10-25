"""The exact content that is rendered. Contact details, employers, titles and dates come from
the saved profile (code), never from a model; only the bullets, summary and skills are tailored."""

from __future__ import annotations

from pydantic import BaseModel

from applypilot.profile.schema import Profile
from applypilot.resume.extras import ProjectExtra, ResumeExtras
from applypilot.tailor.models import TailoredResume

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
SECTION_HEADINGS = ("Summary", "Experience", "Projects", "Skills", "Education", "Achievements")


def fmt_date(value: str | None) -> str:
    if value is None:
        return "Present"
    year, _, month = value.partition("-")
    return f"{MONTHS[int(month) - 1]} {year}" if month else year


class DocBullet(BaseModel):
    text: str
    source_id: str  # first cited source: used to report what was dropped to fit the page limit


class DocExperience(BaseModel):
    company: str
    role: str
    location: str | None
    dates: str
    bullets: list[DocBullet]


class DocProject(BaseModel):
    name: str
    bullets: list[DocBullet]
    stack: str | None = None  # from resume_extras.yaml, verbatim
    link_label: str | None = None
    link_url: str | None = None


class DocEducation(BaseModel):
    line: str
    dates: str
    institution: str = ""  # first line of the entry (bold); `degree` is the italic second line
    degree: str = ""
    place: str | None = None  # from resume_extras.yaml


class ResumeDocument(BaseModel):
    name: str
    email: str
    phone: str | None
    location: str | None
    links: list[tuple[str, str]]
    summary: str
    experiences: list[DocExperience]
    projects: list[DocProject]
    skills: list[str]
    education: list[DocEducation]
    headline: str | None = None
    skill_groups: list[tuple[str, list[str]]] = []  # an arrangement of `skills`, never more
    achievements: list[str] = []
    bold_phrases: list[str] = []

    def headings(self) -> list[str]:
        """Headings of the sections that will actually appear, in order."""
        present = {
            "Summary": bool(self.summary),
            "Experience": bool(self.experiences),
            "Projects": bool(self.projects),
            "Skills": bool(self.skills),
            "Education": bool(self.education),
            "Achievements": bool(self.achievements),
        }
        return [h for h in SECTION_HEADINGS if present[h]]

    def bullet_count(self) -> int:
        return sum(len(e.bullets) for e in self.experiences) + sum(
            len(p.bullets) for p in self.projects
        )


def group_skills(skills: list[str], groups: dict[str, list[str]]) -> list[tuple[str, list[str]]]:
    """Arrange the tailored skills under the user's group labels. Never adds a skill: a name in a
    group that the resume does not show is ignored, and a shown skill that no group names goes to
    a last "Other" group, so every skill the ATS check expects is still in the text."""
    shown = {s.lower(): s for s in skills}
    placed: set[str] = set()
    out: list[tuple[str, list[str]]] = []
    for label, names in groups.items():
        row = []
        for name in names:
            key = name.lower()
            if key in shown and key not in placed:
                row.append(shown[key])
                placed.add(key)
        if row:
            out.append((label, row))
    rest = [s for s in skills if s.lower() not in placed]
    if rest and out:
        out.append(("Other", rest))
    return out


def _extra(extras: ResumeExtras, project_name: str) -> ProjectExtra:
    return extras.projects.get(project_name, ProjectExtra())


def build_document(
    profile: Profile, tailored: TailoredResume, extras: ResumeExtras | None = None
) -> ResumeDocument:
    extras = extras or ResumeExtras()
    exp_by_id = {e.id: e for e in profile.experiences}
    proj_by_id = {p.id: p for p in profile.projects}
    experiences = [
        DocExperience(
            company=exp_by_id[te.experience_id].company,
            role=exp_by_id[te.experience_id].role,
            location=exp_by_id[te.experience_id].location,
            dates=f"{fmt_date(exp_by_id[te.experience_id].start)} – "
            f"{fmt_date(exp_by_id[te.experience_id].end)}",
            bullets=[DocBullet(text=b.text, source_id=b.source_ids[0]) for b in te.bullets],
        )
        for te in tailored.experiences
        if te.experience_id in exp_by_id and te.bullets
    ]
    projects = [
        DocProject(
            name=proj_by_id[tp.project_id].name,
            bullets=[DocBullet(text=b.text, source_id=b.source_ids[0]) for b in tp.bullets],
            stack=_extra(extras, proj_by_id[tp.project_id].name).stack
            or proj_by_id[tp.project_id].stack,
            link_label=_extra(extras, proj_by_id[tp.project_id].name).link_label
            or proj_by_id[tp.project_id].link_label,
            link_url=_extra(extras, proj_by_id[tp.project_id].name).link_url
            or proj_by_id[tp.project_id].link_url,
        )
        for tp in tailored.projects
        if tp.project_id in proj_by_id and tp.bullets
    ]
    education = [
        DocEducation(
            line=", ".join(
                x for x in (e.degree + (f" in {e.field}" if e.field else ""), e.institution) if x
            ),
            dates=" – ".join(fmt_date(d) for d in (e.start, e.end) if d),
            institution=e.institution,
            degree=e.degree + (f" in {e.field}" if e.field else ""),
            place=extras.education_places.get(e.institution) or e.place,
        )
        for e in profile.education
    ]
    c = profile.contact
    return ResumeDocument(
        name=c.name,
        email=c.email,
        phone=c.phone,
        location=c.location,
        links=(
            [(link.label, link.url) for link in extras.links]
            if extras.links
            else [(link.label, link.url) for link in profile.links]
        ),
        summary=tailored.summary,
        experiences=experiences,
        projects=projects,
        skills=list(tailored.skills),
        education=education,
        headline=extras.headline,
        skill_groups=group_skills(
            list(tailored.skills), extras.skill_groups or profile.skill_groups
        ),
        achievements=list(extras.achievements or profile.achievements),
        bold_phrases=list(extras.bold_phrases),
    )

"""Phase 2 follow-up: the parser keeps links, achievements, skill groups, project stacks and the
education place, and drops anything the resume (or its PDF link annotations) does not contain."""

from pathlib import Path
from typing import Any

import pytest
from helpers_pdf import make_text_pdf
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, FloatObject, NameObject, TextStringObject
from test_tailor import PROFILE, TODAY

from applypilot.core.config import TailorConfig
from applypilot.profile.parser import (
    ParsedResume,
    build_draft,
    format_draft,
    link_label_for,
    pdf_links,
)
from applypilot.profile.schema import Profile
from applypilot.resume.document import build_document
from applypilot.resume.extras import ProjectExtra, ResumeExtras
from applypilot.tailor.assemble import assemble

RESUME = """Jane Doe
jane@example.com | Gurugram, India
LinkedIn | GitHub
Experience
Acme Corp - Engineer (Mar 2021 - Present)
• Built the billing service in Python.
Projects
JobTrackfy - AI career platform | Live
Stack: LangGraph, FastAPI, Next.js
• Built an AI career platform; reached 480+ users.
Education
MNNIT Allahabad - B.Tech, Prayagraj, India
Skills
Languages: Python, Go
Backend: FastAPI
Achievements
• Won the 2023 national hackathon.
"""


def parsed(**over: Any) -> ParsedResume:
    base: dict[str, Any] = {
        "contact": {"name": "Jane Doe", "email": "jane@example.com"},
        "links": [{"label": "LinkedIn", "url": "https://linkedin.com/in/jane"}],
        "experiences": [
            {"company": "Acme Corp", "role": "Engineer", "start": "2021-03",
             "bullets": ["Built the billing service in Python."]},
        ],
        "projects": [
            {"name": "JobTrackfy", "stack": "LangGraph, FastAPI, Next.js",
             "link_label": "Live", "link_url": "https://jobtrackfy.com",
             "bullets": ["Built an AI career platform; reached 480+ users."]},
        ],
        "education": [{"institution": "MNNIT Allahabad", "degree": "B.Tech", "place": "Prayagraj, India"}],
        "skills": [{"name": "Python"}, {"name": "Go"}, {"name": "FastAPI"}],
        "skill_groups": [
            {"label": "Languages", "skills": ["Python", "Go"]},
            {"label": "Backend", "skills": ["FastAPI"]},
        ],
        "achievements": ["Won the 2023 national hackathon."],
    }  # fmt: skip
    base.update(over)
    return ParsedResume.model_validate(base)


URLS = ["https://linkedin.com/in/jane", "https://jobtrackfy.com", "https://github.com/jane"]


def test_everything_the_resume_states_is_kept() -> None:
    d = build_draft(parsed(), RESUME, URLS)
    p = d.profile
    assert [(x.label, x.url) for x in p.links] == [
        ("LinkedIn", "https://linkedin.com/in/jane"),
        ("GitHub", "https://github.com/jane"),  # a PDF hyperlink the model did not list
    ]  # the project's own link is not repeated in the contact links
    proj = p.projects[0]
    assert proj.stack == "LangGraph, FastAPI, Next.js"
    assert (proj.link_label, proj.link_url) == ("Live", "https://jobtrackfy.com")
    assert p.education[0].place == "Prayagraj, India"
    assert p.achievements == ["Won the 2023 national hackathon."]
    assert p.skill_groups == {"Languages": ["Python", "Go"], "Backend": ["FastAPI"]}
    assert d.warnings == []


def test_invented_stack_place_achievement_group_and_links_are_dropped_with_warnings() -> None:
    d = build_draft(
        parsed(
            projects=[{"name": "JobTrackfy", "stack": "Rust, Kubernetes", "link_label": "Live",
                       "link_url": "https://evil.example", "bullets": ["Built an AI career platform; reached 480+ users."]}],
            education=[{"institution": "MNNIT Allahabad", "degree": "B.Tech", "place": "Mars"}],
            achievements=["Won the 2023 national hackathon.", "Nobel prize"],
            skill_groups=[{"label": "Secret Sauce", "skills": ["Python"]}, {"label": "Backend", "skills": ["FastAPI", "Cobol"]}],
            links=[{"label": "LinkedIn", "url": "https://linkedin.com/in/someone-else"}],
        ),
        RESUME,
        [],
    )  # fmt: skip
    p = d.profile
    assert (
        p.projects[0].stack is None
        and p.projects[0].link_url is None
        and p.projects[0].link_label is None
    )
    assert p.education[0].place is None
    assert p.achievements == ["Won the 2023 national hackathon."]
    assert p.skill_groups == {"Backend": ["FastAPI"]}
    assert p.links == []
    joined = " | ".join(d.warnings)
    for needle in (
        "stack dropped",
        "place dropped",
        "achievement dropped",
        "'Cobol' is not a skill",
        "link 'LinkedIn' dropped",
    ):
        assert needle in joined


def test_a_link_written_out_in_the_resume_text_is_grounded_without_a_pdf() -> None:
    text = RESUME + "\nhttps://www.linkedin.com/in/jane/\n"
    d = build_draft(parsed(), text, [])
    assert [x.url for x in d.profile.links] == ["https://linkedin.com/in/jane"]


def test_pdf_links_are_deduplicated_and_non_web_schemes_are_ignored() -> None:
    d = build_draft(
        parsed(links=[]),
        RESUME,
        ["https://github.com/jane", "https://github.com/jane/", "mailto:a@b.c", "javascript:x"],
    )
    assert [x.url for x in d.profile.links] == ["https://github.com/jane"]


def test_labels_are_derived_from_the_host() -> None:
    assert link_label_for("https://www.linkedin.com/in/x") == "LinkedIn"
    assert link_label_for("https://github.com/x") == "GitHub"
    assert link_label_for("https://x.github.com/y") == "GitHub"
    assert link_label_for("https://jane.dev/") == "jane.dev"


def _pdf_with_links(tmp_path: Path, uris: list[str]) -> Path:
    base = tmp_path / "base.pdf"
    base.write_bytes(make_text_pdf([["Jane Doe", "LinkedIn | GitHub"]]))
    writer = PdfWriter(clone_from=PdfReader(base))
    for i, uri in enumerate(uris):
        annot = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Annot"),
                NameObject("/Subtype"): NameObject("/Link"),
                NameObject("/Rect"): ArrayObject(
                    [FloatObject(10 + i), FloatObject(10), FloatObject(60), FloatObject(30)]
                ),
                NameObject("/A"): DictionaryObject(
                    {
                        NameObject("/S"): NameObject("/URI"),
                        NameObject("/URI"): TextStringObject(uri),
                    }
                ),
            }
        )
        writer.add_annotation(page_number=0, annotation=annot)
    out = tmp_path / "links.pdf"
    with out.open("wb") as fh:
        writer.write(fh)
    return out


def test_pdf_links_reads_the_link_annotations_of_a_real_pdf(tmp_path: Path) -> None:
    pdf = _pdf_with_links(
        tmp_path,
        [
            "https://linkedin.com/in/jane",
            "https://github.com/jane",
            "https://github.com/jane",
            "mailto:j@x.io",
        ],
    )
    assert pdf_links(pdf) == ["https://linkedin.com/in/jane", "https://github.com/jane"]


def test_pdf_links_of_a_damaged_or_linkless_pdf_is_empty(tmp_path: Path) -> None:
    plain = tmp_path / "plain.pdf"
    plain.write_bytes(make_text_pdf([["no links here"]]))
    assert pdf_links(plain) == []
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"%PDF-1.4 not really")
    assert pdf_links(broken) == []


def test_a_skill_group_naming_a_skill_the_profile_lacks_is_rejected() -> None:
    data = PROFILE.model_dump()
    data["skill_groups"] = {"Languages": ["Python", "Brainfuck"]}
    with pytest.raises(ValueError, match="not a skill"):
        Profile.model_validate(data)


def test_a_profile_saved_before_these_fields_still_loads() -> None:
    old = PROFILE.model_dump()
    for key in ("skill_groups", "achievements"):
        old.pop(key)
    assert Profile.model_validate(old).achievements == []


def test_resume_document_uses_the_profile_fields_and_extras_win_when_set() -> None:
    data = PROFILE.model_dump()
    data["achievements"] = ["Won the 2023 national hackathon."]
    data["skill_groups"] = {"Languages": ["Python"], "Data": ["SQL", "Redis"]}
    data["projects"][0].update(
        stack="LangGraph, FastAPI", link_label="Live", link_url="https://jobtrackfy.com"
    )
    data["education"][0]["place"] = "Prayagraj, India"
    profile = Profile.model_validate(data)
    tailored = assemble(profile, {}, TailorConfig(min_relevance=0), TODAY)
    doc = build_document(profile, tailored)
    assert doc.achievements == ["Won the 2023 national hackathon."]
    assert [label for label, _ in doc.skill_groups][:2] == ["Languages", "Data"]
    assert doc.education[0].place == "Prayagraj, India"
    jt = next(p for p in doc.projects if p.name == "JobTrackfy")
    assert (jt.stack, jt.link_label, jt.link_url) == (
        "LangGraph, FastAPI",
        "Live",
        "https://jobtrackfy.com",
    )
    extras = ResumeExtras(
        achievements=["Mine"], skill_groups={"Mine": ["Python"]}, education_places={"MNNIT Allahabad": "Elsewhere"},
        projects={"JobTrackfy": ProjectExtra(stack="Mine", link_label="Demo", link_url="https://x.example")},
    )  # fmt: skip
    over = build_document(profile, tailored, extras)
    assert over.achievements == ["Mine"] and over.skill_groups[0][0] == "Mine"
    assert over.education[0].place == "Elsewhere"
    jt2 = next(p for p in over.projects if p.name == "JobTrackfy")
    assert (jt2.stack, jt2.link_label, jt2.link_url) == ("Mine", "Demo", "https://x.example")


def test_format_draft_shows_the_new_fields_for_review() -> None:
    text = format_draft(build_draft(parsed(), RESUME, URLS))
    for needle in (
        "stack: LangGraph, FastAPI, Next.js",
        "Live: https://jobtrackfy.com",
        "(Prayagraj, India)",
        "ACHIEVEMENTS",
        "Won the 2023 national hackathon.",
        "SKILL GROUPS",
        "Languages: Python, Go",
    ):
        assert needle in text

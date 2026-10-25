"""The resume look cloned from the user's LaTeX template, and the extras file that feeds it."""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from test_resume import PROFILE, doc
from test_resume import chrome_renderer as chrome_renderer  # re-export the fixture

from applypilot.resume.ats_check import ats_check, pdf_text
from applypilot.resume.document import build_document, group_skills
from applypilot.resume.extras import ResumeExtras, load_extras
from applypilot.resume.render import _bold_text, _rich, html_for

EXTRAS = ResumeExtras.model_validate(
    {
        "headline": "Open to Remote & Relocation",
        "links": [{"label": "LinkedIn", "url": "https://linkedin.com/in/janeroe"}],
        "skill_groups": {"Languages": ["Python"], "Data": ["Redis"]},
        "achievements": ["**Winner** of [Cup](https://example.com/cup) <b>2023</b>", "  "],
        "bold_phrases": ["Redis", "backend improvement number 1"],
        "projects": {
            "JobTrackfy": {"stack": "LangGraph, FastAPI", "link_label": "Live", "link_url": "https://jt.example"}
        },
        "education_places": {"MNNIT Allahabad": "Prayagraj, India"},
    }
)  # fmt: skip


def _text(html: str) -> str:
    return re.sub(r"<[^>]+>", "", html)


# ---- extras file ----------------------------------------------------------------------------------


def test_a_missing_extras_file_is_fine(tmp_path: Path) -> None:
    assert load_extras(tmp_path / "nope.yaml") == ResumeExtras()


def test_blank_values_mean_not_set_and_blank_achievement_lines_are_dropped(tmp_path: Path) -> None:
    p = tmp_path / "e.yaml"
    p.write_text('headline: ""\nlinks:\nachievements: ["", "  ", "One"]\nbold_phrases:\n')
    e = load_extras(p)
    assert (
        e.headline is None and e.links == [] and e.achievements == ["One"] and e.bold_phrases == []
    )


def test_extras_reject_unknown_keys_and_unsafe_link_schemes(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        ResumeExtras.model_validate({"colour": "red"})
    with pytest.raises(ValidationError):
        ResumeExtras.model_validate({"links": [{"label": "x", "url": "javascript:alert(1)"}]})


# ---- skill groups arrange, never add --------------------------------------------------------------


def test_groups_only_arrange_the_skills_the_resume_already_shows() -> None:
    out = group_skills(
        ["Python", "Redis", "Kafka"], {"Langs": ["Python", "Rust"], "Data": ["redis"]}
    )
    assert out == [
        ("Langs", ["Python"]),
        ("Data", ["Redis"]),
        ("Other", ["Kafka"]),
    ]  # Rust never appears
    flat = [s for _, names in out for s in names]
    assert sorted(flat) == ["Kafka", "Python", "Redis"]


def test_without_groups_the_flat_list_is_used() -> None:
    assert group_skills(["Python"], {}) == []


# ---- bold never changes a character ---------------------------------------------------------------


def test_user_bold_phrases_wrap_text_without_changing_it() -> None:
    text = "Moved to a Redis-backed pipeline with idempotency keys & retries."
    out = str(_bold_text(text, ["Redis", "idempotency keys"]))
    assert "<strong>Redis</strong>" in out and "<strong>idempotency keys</strong>" in out
    assert _text(out).replace("&amp;", "&") == text  # same characters, only markup added


def test_longest_phrase_wins_and_partial_words_are_not_bolded() -> None:
    out = str(_bold_text("Redis and Redisson, Redis cluster", ["Redis", "Redis cluster"]))
    assert (
        "<strong>Redis cluster</strong>" in out
        and "Redisson" in out
        and "<strong>Redisson" not in out
    )


def test_without_phrases_metrics_are_bold() -> None:
    out = str(_bold_text("Scaled 16x to 99.999% and 100K+ users", None))
    assert all(f"<strong>{m}</strong>" in out for m in ("16x", "99.999%", "100K+"))


def test_bold_text_still_escapes_markup() -> None:
    out = str(_bold_text("<img src=x onerror=alert(1)> Redis", ["Redis"]))
    assert "<img" not in out and "&lt;img" in out


def test_achievement_lines_allow_only_bold_and_https_links() -> None:
    out = str(
        _rich("**Winner** of [Cup](https://example.com/cup) <b>x</b> [bad](javascript:alert(1))")
    )
    assert "<strong>Winner</strong>" in out and '<a href="https://example.com/cup">Cup</a>' in out
    assert "<b>" not in out and "javascript:" not in out.replace("[bad](javascript:alert(1))", "")


# ---- the page ---------------------------------------------------------------------------------------


def test_contact_line_is_clean_text_with_clickable_labels_and_no_leaked_markup() -> None:
    html = html_for(build_document(PROFILE, _tailored(), EXTRAS))
    line = re.search(r'<p class="contact">(.*?)</p>', html, re.S)
    assert line is not None
    plain = _text(line.group(1))
    assert "&lt;" not in line.group(1) and "span class" not in plain
    assert re.sub(r"\s+", " ", plain).strip() == "+91 99999 11111|jane@roe.example|LinkedIn"
    assert '<a href="https://linkedin.com/in/janeroe">LinkedIn</a>' in html


def _tailored() -> Any:
    from test_resume import TODAY

    from applypilot.core.config import TailorConfig
    from applypilot.tailor.assemble import assemble

    return assemble(
        PROFILE,
        {f"exp:{e.id}:{b.id}": 2 for e in PROFILE.experiences for b in e.bullets},
        TailorConfig(),
        TODAY,
    )


def test_the_template_renders_every_extra_in_the_users_layout() -> None:
    d = build_document(PROFILE, _tailored(), EXTRAS)
    html = html_for(d)
    assert "Open to Remote &amp; Relocation" in html
    assert "#1F3A5F" in html and "#4A4A4A" in html and "0.6pt solid var(--accent)" in html
    assert "Charter" in html
    assert "margin: 10.2mm 13.2mm" in html  # 0.4in x 0.52in, as in the LaTeX geometry
    assert '<span class="stack">LangGraph, FastAPI</span>' in html if d.projects else True
    assert "Prayagraj, India" in html
    assert "<h2>Achievements</h2>" in html and "<strong>Winner</strong>" in html
    assert d.headings()[-1] == "Achievements"
    assert [h for h in d.headings() if h != "Achievements"] == [
        h for h in ("Summary", "Experience", "Projects", "Skills", "Education") if h in d.headings()
    ]
    assert d.skill_groups and d.skill_groups[0][0] == "Languages"


def test_no_extras_means_the_same_resume_without_the_extra_sections() -> None:
    d = build_document(PROFILE, _tailored())
    html = html_for(d)
    assert "Achievements" not in html and d.skill_groups == [] and d.headline is None
    assert "Open to Remote" not in html


# ---- real Chrome: the text layer must read in document order ---------------------------------------


def test_real_chrome_text_layer_keeps_each_employer_with_its_own_bullets(
    chrome_renderer: Any,
) -> None:  # noqa: F811
    """Regression: position:relative bullets and flex/grid header rows made Chrome write every header
    before every bullet, so an ATS could attach one employer's bullets to another."""
    d = build_document(PROFILE, _tailored(), EXTRAS)
    pdf = chrome_renderer.render(html_for(d, 1.0))
    res = ats_check(pdf, d, max_pages=2)
    assert res.ok, res.failures
    text = pdf_text(pdf)
    first, second = d.experiences[0], d.experiences[1]
    a = text.index(first.company)
    b = text.index(first.bullets[-1].text[:30], a)
    c = text.index(second.company, b)
    assert a < b < c
    if shutil.which("pdftotext"):  # the second extractor must agree
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "r.pdf"
            f.write_bytes(pdf)
            raw = subprocess.run(  # noqa: S603
                [shutil.which("pdftotext") or "pdftotext", "-raw", str(f), "-"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        i = raw.index(first.company)
        j = raw.index(first.bullets[-1].text[:30], i)
        assert j < raw.index(second.company, j)


def test_real_chrome_keeps_spaces_around_bold_text(chrome_renderer: Any) -> None:  # noqa: F811  # noqa: F811
    """Regression: flex list items glued words around <strong> ('number1for')."""
    d = build_document(PROFILE, _tailored(), EXTRAS)
    text = pdf_text(chrome_renderer.render(html_for(d, 1.0)))
    assert "improvement number 1 for" in re.sub(r"\s+", " ", text)


def test_doc_helper_still_builds() -> None:
    assert doc().experiences

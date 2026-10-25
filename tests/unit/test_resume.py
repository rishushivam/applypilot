import shutil
from datetime import date
from typing import Any

import pytest
from helpers_pdf import FakeRenderer, make_text_pdf

from applypilot.core.config import TailorConfig
from applypilot.core.paths import detect_chrome
from applypilot.profile.schema import Profile
from applypilot.resume.ats_check import ats_check, pdf_text
from applypilot.resume.document import ResumeDocument, build_document, fmt_date
from applypilot.resume.fit import render_fit
from applypilot.resume.render import PdfRenderer, RenderError, html_for, pdf_page_count
from applypilot.tailor.assemble import assemble
from applypilot.tailor.models import TailoredBullet, TailoredExperience, TailoredResume

TODAY = date(2026, 10, 25)

PROFILE = Profile.model_validate(
    {
        "contact": {"name": "Jane Roe", "email": "jane@roe.example", "phone": "+91 99999 11111", "location": "Gurugram, India"},
        "links": [{"label": "LinkedIn", "url": "https://linkedin.com/in/janeroe"}],
        "experiences": [
            {"id": "ixigo", "company": "ixigo", "role": "Software Engineer 2", "start": "2025-11", "location": "Gurugram",
             "bullets": [{"id": f"b{i}", "text": f"Delivered backend improvement number {i} for booking services with Redis and Python."} for i in range(1, 7)]},
            {"id": "pb", "company": "Policybazaar", "role": "Software Engineer 1", "start": "2024-06", "end": "2025-10",
             "bullets": [{"id": f"b{i}", "text": f"Built plan listing feature {i} in .NET Core."} for i in range(1, 5)]},
        ],
        "projects": [{"id": "jt", "name": "JobTrackfy", "bullets": [{"id": "b1", "text": "Built an AI career platform with LangGraph."}]}],
        "skills": [{"name": "Python", "experience_ids": ["ixigo"]}, {"name": "Redis", "experience_ids": ["ixigo"]}, {"name": ".NET Core", "experience_ids": ["pb"]}],
        "education": [{"id": "uni", "institution": "MNNIT Allahabad", "degree": "B.Tech", "field": "Electronics", "start": "2019", "end": "2023"}],
    }
)  # fmt: skip


def doc(levels: dict[str, int] | None = None) -> ResumeDocument:
    lv = (
        levels
        if levels is not None
        else {f"exp:ixigo:b{i}": 2 for i in range(1, 7)} | {"proj:jt:b1": 2}
    )
    return build_document(PROFILE, assemble(PROFILE, lv, TailorConfig(), TODAY))


# ---- document -------------------------------------------------------------------------------------


def test_dates_are_formatted_for_humans() -> None:
    assert (
        fmt_date("2025-11") == "Nov 2025"
        and fmt_date("2020") == "2020"
        and fmt_date(None) == "Present"
    )


def test_the_document_takes_contact_company_role_and_dates_from_the_profile_only() -> None:
    d = doc()
    assert (d.name, d.email, d.phone, d.location) == (
        "Jane Roe",
        "jane@roe.example",
        "+91 99999 11111",
        "Gurugram, India",
    )
    assert d.links == [("LinkedIn", "https://linkedin.com/in/janeroe")]
    assert [(e.company, e.role, e.dates) for e in d.experiences] == [
        ("ixigo", "Software Engineer 2", "Nov 2025 – Present"),
        ("Policybazaar", "Software Engineer 1", "Jun 2024 – Oct 2025"),
    ]
    assert (
        d.education[0].line == "B.Tech in Electronics, MNNIT Allahabad"
        and d.education[0].dates == "2019 – 2023"
    )
    assert d.headings() == ["Summary", "Experience", "Projects", "Skills", "Education"]


def test_empty_sections_are_left_out_and_unknown_ids_ignored() -> None:
    t = TailoredResume(
        summary="x", summary_source_ids=["derived:years"],
        experiences=[TailoredExperience(experience_id="ghost", bullets=[TailoredBullet(text="x", source_ids=["a"])]), TailoredExperience(experience_id="pb", bullets=[])],
        skills=[],
    )  # fmt: skip
    d = build_document(PROFILE, t).model_copy(update={"summary": ""})
    assert d.experiences == [] and d.headings() == ["Education"] and d.bullet_count() == 0


# ---- HTML -----------------------------------------------------------------------------------------


def test_html_is_single_column_with_standard_headings_and_no_tables_or_images() -> None:
    html = html_for(doc())
    for banned in ("<table", "<img", "<svg", "<canvas", "column-count", "float:"):
        assert banned not in html
    order = [
        html.index(f"<h2>{h}</h2>")
        for h in ("Summary", "Experience", "Projects", "Skills", "Education")
    ]
    assert order == sorted(order)
    assert "jane@roe.example" in html
    # links are clickable words (like the user's LaTeX resume); the URL is the href
    assert '<a href="https://linkedin.com/in/janeroe">LinkedIn</a>' in html


def test_html_escapes_text_so_nothing_can_inject_markup() -> None:
    t = TailoredResume(
        summary="<script>alert(1)</script> & done", summary_source_ids=["derived:years"],
        experiences=[TailoredExperience(experience_id="ixigo", bullets=[TailoredBullet(text="<img src=x onerror=alert(1)>", source_ids=["exp:ixigo:b1"])])],
    )  # fmt: skip
    html = html_for(build_document(PROFILE, t))
    assert "<script>alert" not in html and "<img src=x" not in html
    assert "&lt;script&gt;" in html and "&amp; done" in html


def test_scale_shrinks_font_and_margins() -> None:
    def fs(html: str) -> float:
        return float(html.split("--fs: ")[1].split("pt")[0])

    def margin(html: str) -> float:
        return float(html.split("margin: ")[1].split("mm")[0])

    full, small = html_for(doc(), 1.0), html_for(doc(), 0.85)
    assert fs(full) == 10.0 and margin(full) == 10.2
    assert fs(small) == pytest.approx(8.5, abs=0.01) and margin(small) == pytest.approx(
        8.7, abs=0.1
    )


# ---- fit ------------------------------------------------------------------------------------------


def test_a_short_resume_fits_at_full_size_in_one_render() -> None:
    r = FakeRenderer(lines_per_page=200)
    fit = render_fit(doc(), r, max_pages=2)
    assert fit.pages == 1 and fit.scale == 1.0 and fit.dropped == [] and len(r.calls) == 1


def test_it_shrinks_before_it_drops_anything() -> None:
    d = doc()
    r = FakeRenderer(
        lines_per_page=12
    )  # 25 lines: three pages at full size, two once shrunk to 0.9
    fit = render_fit(d, r, max_pages=2)
    assert fit.pages == 2 and fit.scale == 0.9 and fit.dropped == []
    assert fit.doc.bullet_count() == d.bullet_count() and len(r.calls) == 3


def test_it_drops_the_last_bullets_of_the_longest_role_and_reports_them() -> None:
    d = doc()
    r = FakeRenderer(lines_per_page=9)  # too small for 2 pages even when shrunk
    fit = render_fit(d, r, max_pages=2)
    assert fit.pages <= 2 and len(fit.dropped) >= 1
    assert fit.doc.bullet_count() == d.bullet_count() - len(fit.dropped)
    assert fit.dropped[0] == "exp:ixigo:b5"  # the last bullet of the role that had the most
    assert all(len(e.bullets) >= 1 for e in fit.doc.experiences)  # never below one bullet per role
    assert len(d.experiences[0].bullets) == 5  # the input document was not modified


def test_when_nothing_more_can_go_it_fails_clearly() -> None:
    with pytest.raises(RenderError, match="cannot fit"):
        render_fit(doc(), FakeRenderer(lines_per_page=3), max_pages=1)


# ---- ATS check ------------------------------------------------------------------------------------


def lines_of(d: ResumeDocument) -> list[str]:
    out = [d.name, " | ".join(x for x in (d.email, d.phone, d.location) if x)]
    out += ["Summary", d.summary, "Experience"]
    for e in d.experiences:
        out += [e.company, f"{e.role} | {e.dates}", *[b.text for b in e.bullets]]
    out += ["Projects"] if d.projects else []
    for p in d.projects:
        out += [p.name, *[b.text for b in p.bullets]]
    out += [
        "Skills",
        ", ".join(d.skills),
        "Education",
        *[f"{x.line} | {x.dates}" for x in d.education],
    ]
    return out


def good_pdf(d: ResumeDocument, extra_pages: int = 0) -> bytes:
    lines = lines_of(d)
    return make_text_pdf([lines[:40], lines[40:] or ["."]] + [["more"]] * extra_pages)


def test_a_clean_text_layer_passes() -> None:
    d = doc()
    res = ats_check(good_pdf(d), d, max_pages=2)
    assert res.ok, res.failures
    assert res.pages in (1, 2) and res.chars > 200 and res.failures == []


def test_pypdf_fallback_extracts_the_same_content(monkeypatch: pytest.MonkeyPatch) -> None:
    import applypilot.profile.parser as parser

    monkeypatch.setattr(parser, "_pdftotext", lambda _p: None)
    d = doc()
    assert ats_check(good_pdf(d), d).ok
    assert "jane@roe.example" in pdf_text(good_pdf(d))


def mutate(d: ResumeDocument, old: str, new: str) -> bytes:
    return make_text_pdf([[ln.replace(old, new) for ln in lines_of(d)]])


def test_each_failure_mode_is_reported() -> None:
    d = doc()
    cases = {
        "email is not literal text": mutate(d, "jane@roe.example", "jane at roe dot example"),
        "phone is not literal text": mutate(d, "+91 99999 11111", ""),
        "name is not literal text": mutate(d, "Jane Roe", "J. R."),
        "heading 'Skills' not found": mutate(d, "Skills", "Technologies"),
    }
    for expected, pdf in cases.items():
        res = ats_check(pdf, d)
        assert not res.ok and any(expected in f for f in res.failures), (expected, res.failures[:3])


@pytest.mark.parametrize(
    "junk", ["Deliv\ufffdred", "Deliv(cid:42)ered", "Deliv\ue001ered", "Deliv\x01ered"]
)
def test_garbled_text_layers_are_reported(junk: str, monkeypatch: pytest.MonkeyPatch) -> None:
    import applypilot.resume.ats_check as mod

    d = doc()
    good = pdf_text(good_pdf(d))
    monkeypatch.setattr(mod, "pdf_text", lambda _pdf: good.replace("Delivered", junk, 1))
    res = ats_check(good_pdf(d), d)
    assert not res.ok and any("garbled characters" in f for f in res.failures)


def test_the_page_separator_that_pdftotext_writes_is_not_garbage() -> None:
    d = doc()
    two_pages = make_text_pdf([lines_of(d)[:30], lines_of(d)[30:] or ["end"]])
    text = pdf_text(two_pages)
    assert ats_check(two_pages, d).ok or "\x0c" in text  # form feeds between pages are fine
    assert not any("garbled" in f for f in ats_check(two_pages, d).failures)


def test_a_skill_that_is_not_in_the_text_layer_is_reported() -> None:
    d = doc()
    claimed = d.model_copy(update={"skills": [*d.skills, "Zymurgy"]})
    res = ats_check(good_pdf(d), claimed)
    assert not res.ok and any("skill 'Zymurgy' missing" in f for f in res.failures)


def test_page_limit_empty_text_and_bullet_loss_are_reported() -> None:
    d = doc()
    assert any("pages (limit 2)" in f for f in ats_check(good_pdf(d, extra_pages=2), d).failures)
    assert any("nearly empty" in f for f in ats_check(make_text_pdf([["hi"]]), d).failures)
    lines = [ln for ln in lines_of(d) if "improvement number 3" not in ln]
    res = ats_check(make_text_pdf([lines]), d)
    assert any("bullet missing" in f and "number 3" in f for f in res.failures)


def test_heading_and_employer_order_are_enforced() -> None:
    d = doc()
    lines = lines_of(d)
    swapped = [
        ("Experience" if ln == "Skills" else "Skills" if ln == "Experience" else ln) for ln in lines
    ]
    assert any("out of order" in f for f in ats_check(make_text_pdf([swapped]), d).failures)
    a, b = lines.index("ixigo"), lines.index("Policybazaar")
    reordered = list(lines)
    reordered[a], reordered[b] = reordered[b], reordered[a]
    assert any(
        "missing or out of order" in f or "out of order" in f
        for f in ats_check(make_text_pdf([reordered]), d).failures
    )


# ---- real Chrome (skipped where there is no browser) ------------------------------------------------


def _chrome_or_skip() -> Any:
    if detect_chrome() is None or shutil.which("pdftotext") is None:
        pytest.skip("needs Google Chrome and pdftotext")
    return detect_chrome()


@pytest.fixture(scope="module")
def chrome_renderer() -> Any:
    chrome = _chrome_or_skip()
    try:
        with PdfRenderer(chrome) as r:
            yield r
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Chrome could not start: {exc}")


def test_real_chrome_renders_a_one_to_two_page_pdf_that_passes_the_ats_check(
    chrome_renderer: Any,
) -> None:
    d = doc()
    fit = render_fit(d, chrome_renderer, max_pages=2)
    assert 1 <= fit.pages <= 2 and pdf_page_count(fit.pdf) == fit.pages
    res = ats_check(fit.pdf, fit.doc, max_pages=2)
    assert res.ok, res.failures
    text = pdf_text(fit.pdf)
    assert (
        "jane@roe.example" in text and "+91 99999 11111" in text
    )  # literal text, not icons or links


def test_real_chrome_shrinks_or_drops_to_respect_the_page_limit(chrome_renderer: Any) -> None:
    big = PROFILE.model_copy(deep=True)
    for e in big.experiences:
        e.bullets = [
            type(e.bullets[0])(
                id=f"b{i}",
                text=(
                    "Delivered a large and detailed backend improvement with Redis and Python " * 6
                ).strip()
                + f" {i}",
            )
            for i in range(1, 9)
        ]
    d = build_document(
        big,
        assemble(
            big,
            {f"exp:{e.id}:{b.id}": 2 for e in big.experiences for b in e.bullets},
            TailorConfig(bullets_recent=8, bullets_other=8),
            TODAY,
        ),
    )
    fit = render_fit(d, chrome_renderer, max_pages=1)
    assert fit.pages == 1 and (fit.scale < 1.0 or fit.dropped)
    assert ats_check(fit.pdf, fit.doc, max_pages=1).ok


# ---- hyphen line-breaks must not corrupt the text layer (found on real data) ------------------------


def test_hyphenated_words_are_kept_in_one_piece_and_still_escaped() -> None:
    t = TailoredResume(
        summary="Rule-based <b>x</b> & real-time", summary_source_ids=["derived:years"],
        experiences=[TailoredExperience(experience_id="ixigo", bullets=[TailoredBullet(text="Built a config-driven, rule-based engine; 3x faster.", source_ids=["exp:ixigo:b1"])])],
    )  # fmt: skip
    html = html_for(build_document(PROFILE, t))
    assert (
        '<span class="nb">config-driven</span>' in html
        and '<span class="nb">rule-based</span>' in html
    )
    assert '<span class="nb">real-time</span>' in html
    assert "&lt;b&gt;x&lt;/b&gt;" in html and "<b>x</b>" not in html and "&amp;" in html
    assert "white-space: nowrap" in html
    assert "<strong>3x</strong> faster" in html  # metrics are bold; other words are untouched


def test_real_chrome_never_splits_hyphenated_words_at_a_line_end(chrome_renderer: Any) -> None:
    """Without the nowrap span, some of these wrap at the hyphen and pdftotext returns 'rulebased'."""
    bullets = [
        type(PROFILE.experiences[0].bullets[0])(
            id=f"b{i}",
            text=(
                "Delivered a measurable backend improvement " * 1
                + "word " * i
                + "using a rule-based and real-time pipeline."
            ).strip(),
        )
        for i in range(1, 11)
    ]
    big = PROFILE.model_copy(deep=True)
    big.experiences[0].bullets = bullets
    t = assemble(
        big, {f"exp:ixigo:{b.id}": 2 for b in bullets}, TailorConfig(bullets_recent=10), TODAY
    )
    d = build_document(big, t)
    text = pdf_text(render_fit(d, chrome_renderer, max_pages=3).pdf)
    flat = " ".join(text.split())
    assert flat.count("rule-based") == 10 and flat.count("real-time") == 10
    assert "rulebased" not in flat and "realtime" not in flat
    assert ats_check(render_fit(d, chrome_renderer, max_pages=3).pdf, d, max_pages=3).ok

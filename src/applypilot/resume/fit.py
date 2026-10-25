"""Fit the resume to the page limit: shrink a little first, then drop the least relevant bullets."""

from __future__ import annotations

from pydantic import BaseModel

from applypilot.resume.document import DocBullet, ResumeDocument
from applypilot.resume.render import Renderer, RenderError, html_for, pdf_page_count

SCALES = (1.0, 0.95, 0.9, 0.85)
MAX_DROPS = 12
MIN_BULLETS_PER_ROLE = 1


class FitResult(BaseModel):
    pdf: bytes
    doc: ResumeDocument
    pages: int
    scale: float
    dropped: list[
        str
    ]  # source ids of bullets removed to fit (they are the last, least relevant ones)


def _drop_one(doc: ResumeDocument) -> str | None:
    """Remove the last bullet of the role or project that has the most bullets."""
    groups: list[list[DocBullet]] = [e.bullets for e in doc.experiences] + [
        p.bullets for p in doc.projects
    ]
    candidates = [g for g in groups if len(g) > MIN_BULLETS_PER_ROLE]
    if not candidates:
        return None
    target = max(candidates, key=len)
    return target.pop().source_id


def render_fit(doc: ResumeDocument, renderer: Renderer, max_pages: int) -> FitResult:
    work = doc.model_copy(deep=True)
    dropped: list[str] = []
    for _ in range(MAX_DROPS + 1):
        pdf = b""
        pages = 0
        for scale in SCALES:
            pdf = renderer.render(html_for(work, scale))
            pages = pdf_page_count(pdf)
            if pages <= max_pages:
                return FitResult(pdf=pdf, doc=work, pages=pages, scale=scale, dropped=dropped)
        removed = _drop_one(work)
        if removed is None:
            break
        dropped.append(removed)
    raise RenderError(
        f"cannot fit the resume in {max_pages} page(s) ({pages} after shrinking and dropping)"
    )

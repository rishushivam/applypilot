"""HTML to PDF with Playwright (real Chrome). Single column, no tables or images for content."""

from __future__ import annotations

import io
import re
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Protocol

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup, escape
from pypdf import PdfReader

from applypilot.core.paths import detect_chrome
from applypilot.resume.document import ResumeDocument

if TYPE_CHECKING:
    from playwright.sync_api import Browser, Playwright

TEMPLATE_DIR = Path(__file__).resolve().parent


class RenderError(RuntimeError):
    pass


class Renderer(Protocol):
    def render(self, html: str) -> bytes: ...


_env = Environment(
    loader=FileSystemLoader(str(TEMPLATE_DIR)),
    autoescape=select_autoescape(["html"]),  # job-derived and profile text can never inject markup
    trim_blocks=True,
    lstrip_blocks=True,
)


_HYPHENATED = re.compile(r"\w+(?:-\w+)+")


def _no_break(text: str) -> Markup:
    """Escape, then keep hyphenated words (rule-based, real-time) in one piece.

    When a line wraps at a hyphen, PDF text extraction drops the hyphen and returns "rulebased", so
    an ATS would miss the keyword. A nowrap span moves the whole word to the next line instead."""
    safe = str(escape(text))
    return Markup(_HYPHENATED.sub(lambda m: f'<span class="nb">{m.group(0)}</span>', safe))  # noqa: S704


_env.filters["nb"] = _no_break

# Fallback bolding when the user gave no bold_phrases: metrics (16x, 99.999%, 3K, 100K+, 6,100+).
_METRIC = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?(?:[KkMm](?![A-Za-z])|x(?![A-Za-z])|%)?\+?")
_MD_BOLD = re.compile(r"\*\*(.+?)\*\*")
_MD_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_STRONG = re.compile(r"(<strong>.*?</strong>)")


def _bold_text(text: str, phrases: list[str] | None = None) -> Markup:
    """Bullet text with presentation bold, like the user's LaTeX resume.

    With `phrases` (the user's own bold_phrases) every verbatim occurrence is bold, longest first.
    Without them, metrics are bold. Only wraps text in <strong>: no character changes, so provenance
    and the ATS text check still see the exact words. Phrases come from the user's file, never from
    a model."""
    safe = str(escape(text))
    phrases = [p for p in (phrases or []) if p.strip()]
    if phrases:
        rx = re.compile(
            r"(?<!\w)("
            + "|".join(re.escape(str(escape(p))) for p in sorted(phrases, key=len, reverse=True))
            + r")(?!\w)"
        )
        safe = rx.sub(lambda m: f"<strong>{m.group(1)}</strong>", safe)
    else:
        safe = "".join(
            part
            if part.startswith("<strong>")
            else _METRIC.sub(lambda m: f"<strong>{m.group(0)}</strong>", part)
            for part in _STRONG.split(safe)
        )
    return Markup(_HYPHENATED.sub(lambda m: f'<span class="nb">{m.group(0)}</span>', safe))  # noqa: S704


def _rich(text: str) -> Markup:
    """Achievement lines: **bold** and [text](https://url) only; everything else is escaped."""
    safe = str(escape(text))
    safe = _MD_LINK.sub(lambda m: f'<a href="{m.group(2)}">{m.group(1)}</a>', safe)
    safe = _MD_BOLD.sub(lambda m: f"<strong>{m.group(1)}</strong>", safe)
    return Markup(safe)  # noqa: S704


_env.filters["bt"] = _bold_text
_env.filters["rich"] = _rich


def html_for(doc: ResumeDocument, scale: float = 1.0) -> str:
    """scale < 1 shrinks the font and margins a little to fit the page limit."""
    return _env.get_template("template.html").render(
        doc=doc,
        font_pt=round(10.0 * scale, 2),
        margin=round(10.2 * scale, 1),  # 0.4in, as in the user's LaTeX geometry
        margin_x=round(13.2 * scale, 1),  # 0.52in
    )


def pdf_page_count(pdf: bytes) -> int:
    return len(PdfReader(io.BytesIO(pdf)).pages)


class PdfRenderer:
    """Keeps one Chrome open for many renders (a cold start costs several seconds)."""

    def __init__(self, chrome_path: Path | None = None) -> None:
        self._chrome = chrome_path or detect_chrome()
        self._pw: Playwright | None = None
        self._browser: Browser | None = None

    def __enter__(self) -> PdfRenderer:
        from playwright.sync_api import sync_playwright

        if self._chrome is None:
            raise RenderError("Chrome not found: set paths.chrome_path in config.yaml")
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=True, executable_path=str(self._chrome))
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._browser is not None:
            self._browser.close()
        if self._pw is not None:
            self._pw.stop()

    def render(self, html: str) -> bytes:
        if self._browser is None:
            raise RenderError("renderer is not started: use it as a context manager")
        page = self._browser.new_page()
        try:
            page.set_content(html, wait_until="load")
            data: bytes = page.pdf(prefer_css_page_size=True, print_background=False, tagged=True)
            return data
        finally:
            page.close()

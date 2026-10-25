"""HTML to PDF with Playwright (real Chrome). Single column, no tables or images for content."""

from __future__ import annotations

import io
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Protocol

from jinja2 import Environment, FileSystemLoader, select_autoescape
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


def html_for(doc: ResumeDocument, scale: float = 1.0) -> str:
    """scale < 1 shrinks the font and margins a little to fit the page limit."""
    return _env.get_template("template.html").render(
        doc=doc, font_pt=round(10.5 * scale, 2), margin=round(14 * scale, 1)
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

"""HTML to plain text for job descriptions. Untrusted input: invisible characters are removed."""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser

_BLOCK = {
    "p",
    "div",
    "br",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "ul",
    "ol",
    "tr",
    "section",
    "table",
}
_SKIP = {"script", "style", "noscript", "template"}
# zero-width and bidi/format characters, plus C0/C1 controls except tab and newline
_INVISIBLE = re.compile(r"[​-‏‪-‮⁠-⁤﻿­\x00-\x08\x0b-\x1f\x7f-\x9f]")


class _Extractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP:
            self._skip += 1
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag in _BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP:
            self._skip = max(self._skip - 1, 0)
        elif tag in _BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def clean_text(text: str) -> str:
    text = _INVISIBLE.sub("", text.replace("\xa0", " "))
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" ?\n ?", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def html_to_text(markup: str, unescape_first: bool = False) -> str:
    """unescape_first: Greenhouse returns entity-escaped HTML ('&lt;p&gt;...')."""
    if unescape_first:
        markup = html.unescape(markup)
    parser = _Extractor()
    parser.feed(markup)
    parser.close()
    return clean_text("".join(parser.parts))

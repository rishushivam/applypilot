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
_SKIP = {"script", "style", "noscript", "template", "head", "title"}
_VOID = {
    "br",
    "hr",
    "img",
    "input",
    "meta",
    "link",
    "area",
    "base",
    "col",
    "embed",
    "source",
    "wbr",
}
# zero-width, bidi controls and isolates (202a-202e, 2066-2069), soft hyphen, Unicode TAG characters
# (U+E0000-E007F, used to smuggle hidden ASCII), variation selectors supplement, and C0/C1 controls
# other than tab and newline
INVISIBLE = re.compile(
    "[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff\u00ad"
    "\U000e0000-\U000e007f\U000e0100-\U000e01ef\x00-\x08\x0b-\x1f\x7f-\x9f]"
)
_HIDDEN_STYLE = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0(?:px|pt|em|rem|%)?\s*(?:;|$)"
    r"|opacity\s*:\s*0(?:\.0+)?\s*(?:;|$)|height\s*:\s*0(?:px)?\s*;?\s*overflow\s*:\s*hidden",
    re.IGNORECASE,
)


def _is_hidden(attrs: list[tuple[str, str | None]]) -> bool:
    for name, value in attrs:
        if name == "hidden":
            return True
        if name == "aria-hidden" and (value or "").lower() == "true":
            return True
        if name == "style" and value and _HIDDEN_STYLE.search(value):
            return True
    return False


class _Extractor(HTMLParser):
    """Text out of HTML. Anything a human cannot see (display:none, hidden, script) is dropped."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._stack: list[tuple[str, bool]] = []  # (tag, makes content invisible)

    @property
    def _invisible(self) -> bool:
        return any(flag for _t, flag in self._stack)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _VOID:
            self._stack.append((tag, tag in _SKIP or _is_hidden(attrs)))
        if self._invisible:
            return
        if tag == "li":
            self.parts.append("\n- ")
        elif tag in _BLOCK:
            self.parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if not self._invisible and tag in _BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        for k in range(len(self._stack) - 1, -1, -1):  # tolerate unbalanced markup
            if self._stack[k][0] == tag:
                del self._stack[k:]
                break
        if not self._invisible and tag in _BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._invisible:
            self.parts.append(data)


def clean_text(text: str) -> str:
    text = INVISIBLE.sub("", text.replace("\xa0", " "))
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

"""Tiny PDF writer and a fake renderer, so resume tests run without a browser."""

from __future__ import annotations

import textwrap

from applypilot.discovery.htmltext import html_to_text
from applypilot.resume.ats_check import fold_text


def make_text_pdf(pages: list[list[str]]) -> bytes:
    """A valid PDF whose pages carry the given lines of text (Helvetica, one line per row)."""
    objects: list[bytes] = []

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    catalog = add(b"")  # patched below
    pages_obj = add(b"")
    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    page_ids: list[int] = []
    for lines in pages:
        ops = ["BT", "/F1 10 Tf", "12 TL", "40 800 Td"]
        wrapped = [
            piece for line in lines for piece in (textwrap.wrap(fold_text(line), 92) or [""])
        ]
        for line in wrapped:
            safe = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            ops.append(f"({safe.encode('latin-1', 'replace').decode('latin-1')}) Tj T*")
        ops.append("ET")
        stream = "\n".join(ops).encode("latin-1")
        content = add(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        page_ids.append(
            add(
                f"<< /Type /Page /Parent {pages_obj} 0 R /MediaBox [0 0 595 842] "
                f"/Resources << /Font << /F1 {font} 0 R >> >> /Contents {content} 0 R >>".encode()
            )
        )
    objects[catalog - 1] = f"<< /Type /Catalog /Pages {pages_obj} 0 R >>".encode()
    kids = " ".join(f"{i} 0 R" for i in page_ids)
    objects[pages_obj - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode()
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for i, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root {catalog} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


class FakeRenderer:
    """Turns the HTML into text lines and paginates them; a smaller scale fits more lines."""

    def __init__(self, lines_per_page: int = 50, transform: object = None) -> None:
        self.lines_per_page = lines_per_page
        self.calls: list[str] = []
        self.transform = transform

    def render(self, html: str) -> bytes:
        self.calls.append(html)
        scale = 1.0
        marker = "--fs: "
        if marker in html:
            pt = float(html.split(marker)[1].split("pt")[0])
            scale = pt / 10.5
        text = html_to_text(html)
        lines = [ln for ln in text.splitlines() if ln.strip()]
        if callable(self.transform):
            lines = self.transform(lines)
        per_page = max(1, int(self.lines_per_page / scale))
        pages = [lines[i : i + per_page] for i in range(0, len(lines), per_page)] or [[""]]
        return make_text_pdf(pages)

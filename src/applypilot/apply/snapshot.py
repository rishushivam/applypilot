"""Saved, sanitized form snapshots: how Lever and Ashby readers are tested and kept honest.

`snapshot_live` opens a real application page in the browser (read-only), saves its rendered DOM with
scripts, tokens, e-mail addresses and phone numbers removed, and saves the schema the reader produced
next to it. `check_snapshots` serves every saved snapshot from localhost, runs the reader on it and
compares with the saved schema: run it after changing the reader, and re-record a snapshot (the refresh
process in docs/operations.md) when a site's markup changes.
"""

from __future__ import annotations

import functools
import http.server
import json
import re
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from pydantic import BaseModel

from applypilot.apply.browser import FormBrowser
from applypilot.discovery.base import FormSchema
from applypilot.profile.schema import slug

_SCRIPT = re.compile(
    r"<script\b.*?</script>|<noscript\b.*?</noscript>|<iframe\b.*?</iframe>", re.I | re.S
)
_STYLE_LINK = re.compile(r"<link\b[^>]*>", re.I)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE = re.compile(r"(?<![\w-])\+?\d[\d\s().-]{8,}\d(?![\w-])")
_HIDDEN = re.compile(r'(<input\b[^>]*type="hidden"[^>]*?)\svalue="[^"]*"', re.I)
_ATTR_TOKEN = re.compile(r'\s(nonce|integrity|data-csrf[\w-]*|authenticity_token)="[^"]*"', re.I)


def sanitize_html(markup: str) -> str:
    """Remove what must not be saved: scripts (and so tokens in them), hidden input values, nonces, e-mail
    addresses and phone numbers. Labels, names, types and options stay: they are the point."""
    out = _SCRIPT.sub("", markup)
    out = _STYLE_LINK.sub("", out)
    out = _HIDDEN.sub(r'\1 value=""', out)
    out = _ATTR_TOKEN.sub("", out)
    out = _EMAIL.sub("person@example.com", out)
    return _PHONE.sub("0000000000", out)


def snapshot_path(root: Path, ats: str, name: str) -> Path:
    return root / f"{ats}_{slug(name)}.html"


def snapshot_live(
    url: str, ats: str, name: str, out_dir: Path, profile_dir: Path
) -> tuple[Path, Path]:
    """Open `url` read-only, save the sanitized DOM and the schema the reader made from it."""
    out_dir.mkdir(parents=True, exist_ok=True)
    with FormBrowser(profile_dir) as browser:
        browser.open(url)
        schema = browser.read_form_schema(ats, name, name)
        scope = browser.scope
        html = scope.content() if hasattr(scope, "content") else browser.page.content()
    html_path = snapshot_path(out_dir, ats, name)
    html_path.write_text(sanitize_html(html), encoding="utf-8")
    json_path = html_path.with_suffix(".expected.json")
    json_path.write_text(schema.model_dump_json(indent=1), encoding="utf-8")
    return html_path, json_path


@contextmanager
def serve_dir(directory: Path) -> Iterator[str]:

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return None

    handler = functools.partial(Quiet, directory=str(directory))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


class SnapshotCheck(BaseModel):
    name: str
    ok: bool
    detail: str = ""


def check_snapshots(root: Path) -> list[SnapshotCheck]:
    """Re-read every saved snapshot and compare with its saved schema (fields, types, options, flags)."""
    results: list[SnapshotCheck] = []
    files = sorted(root.glob("*.html"))
    if not files:
        return results
    with (
        serve_dir(root) as base,
        tempfile.TemporaryDirectory() as tmp,
        FormBrowser(Path(tmp), allow_local=True) as browser,
    ):
        for html in files:
            expected_path = html.with_suffix(".expected.json")
            if not expected_path.exists():
                results.append(
                    SnapshotCheck(name=html.name, ok=False, detail="no expected schema saved")
                )
                continue
            want = FormSchema.model_validate_json(expected_path.read_text())
            try:
                browser.open(f"{base}/{html.name}")
                got = browser.read_form_schema(want.ats, want.board, want.job_id)
            except Exception as exc:  # noqa: BLE001 - a snapshot that cannot be read is a failed check
                results.append(
                    SnapshotCheck(
                        name=html.name, ok=False, detail=f"{type(exc).__name__}: {str(exc)[:120]}"
                    )
                )
                continue
            same = json.loads(got.model_dump_json()) == json.loads(want.model_dump_json())
            results.append(
                SnapshotCheck(name=html.name, ok=same, detail="" if same else _diff(want, got))
            )
    return results


def _diff(want: FormSchema, got: FormSchema) -> str:
    a = {f.name: f for f in want.fields}
    b = {f.name: f for f in got.fields}
    bits = [f"missing {n}" for n in a if n not in b] + [f"new {n}" for n in b if n not in a]
    bits += [f"changed {n}" for n in a if n in b and a[n] != b[n]]
    return "; ".join(bits[:8]) or "differs"

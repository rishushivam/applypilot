"""Local Lever-style and Ashby-style application pages with a submit endpoint (no network).

Plain HTML forms that follow each site's field naming. The server records every POST (field names and
text values) so a test can assert what was really sent and how many times."""

from __future__ import annotations

import threading
from email import message_from_bytes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import TracebackType
from typing import Any

LEVER = """<html><head><title>Backend Engineer</title></head><body><h1>Backend Engineer</h1>
<form method="POST" action="/submit" enctype="multipart/form-data">
<label for="name">Full name ✱</label><input id="name" name="name" required>
<label for="email">Email ✱</label><input id="email" name="email" type="email" required>
<label for="phone">Phone</label><input id="phone" name="phone">
<label for="org">Current company</label><input id="org" name="org">
<label for="li">LinkedIn URL</label><input id="li" name="urls[LinkedIn]">
<label for="resume-upload-input">Resume/CV ✱</label><input id="resume-upload-input" name="resume" type="file" required>
<label for="cover">Cover letter</label><input id="cover" name="cover" type="file">
<fieldset><legend>Gender</legend>
<label><input type="radio" name="eeo[gender]" value="Male">Male</label>
<label><input type="radio" name="eeo[gender]" value="Female">Female</label>
<label><input type="radio" name="eeo[gender]" value="Decline to self-identify">Decline to self-identify</label></fieldset>
<label for="q1">Why do you want to work here?</label><textarea id="q1" name="cards[x][field0]"></textarea>
<button type="submit" id="btn-submit">Submit application</button>
</form></body></html>"""

ASHBY = """<html><head><title>Platform Engineer</title></head><body><h1>Platform Engineer</h1>
<form method="POST" action="/submit" enctype="multipart/form-data">
<label for="_systemfield_name">Name *</label><input id="_systemfield_name" name="_systemfield_name" required>
<label for="_systemfield_email">Email *</label><input id="_systemfield_email" name="_systemfield_email" type="email" required>
<label for="phone">Phone number</label><input id="phone" name="phone">
<label for="_systemfield_resume">Resume *</label><input id="_systemfield_resume" name="_systemfield_resume" type="file" required>
<label for="sel">Are you legally authorized to work in India? *</label>
<select id="sel" name="auth" required><option value="">Select</option><option value="Yes">Yes</option><option value="No">No</option></select>
<button type="submit">Submit Application</button>
</form></body></html>"""

ASHBY_JS = """<html><head><title>Staff Engineer</title></head><body><h1>Staff Engineer</h1>
<div id="app">
<div class="ashby-application-form-field-entry" data-field-path="_systemfield_name"><label class="ashby-application-form-question-title _required_x" for="_systemfield_name">Name</label><input id="_systemfield_name" name="_systemfield_name" type="text"></div>
<div class="ashby-application-form-field-entry" data-field-path="_systemfield_email"><label class="ashby-application-form-question-title _required_x" for="_systemfield_email">Email</label><input id="_systemfield_email" name="_systemfield_email" type="text"></div>
<div class="ashby-application-form-field-entry" data-field-path="_systemfield_resume"><label class="ashby-application-form-question-title _required_x" for="_systemfield_resume">Resume</label><input id="_systemfield_resume" name="_systemfield_resume" type="file"></div>
<div class="ashby-application-form-field-entry" data-field-path="sp1"><label class="ashby-application-form-question-title _required_x" for="sp1">Do you require sponsorship by an employer for your right to work?</label>
<div class="ashby-application-form-input-yesno"><button aria-pressed="false" data-option="yes">Yes</button><button aria-pressed="false" data-option="no">No</button><input type="checkbox" name="sp1" tabindex="-1"></div></div>
<button type="button" id="go"><span>Submit Application</span></button>
</div>
<script>
document.querySelectorAll('.ashby-application-form-input-yesno button').forEach(b => b.addEventListener('click', () => {
  b.parentElement.querySelectorAll('button').forEach(x => x.setAttribute('aria-pressed', x === b ? 'true' : 'false'));
}));
document.getElementById('go').addEventListener('click', async () => {
  const fd = new FormData();
  for (const i of document.querySelectorAll('input[type=text]')) fd.append(i.name, i.value);
  const f = document.getElementById('_systemfield_resume').files[0]; if (f) fd.append('_systemfield_resume', f, f.name);
  for (const y of document.querySelectorAll('.ashby-application-form-input-yesno')) {
    const p = y.querySelector('button[aria-pressed=true]'); fd.append(y.parentElement.dataset.fieldPath, p ? p.dataset.option : '');
  }
  await fetch('/submit', {method: 'POST', body: fd});
  location.href = '/confirmation';
});
</script></body></html>"""

DONE = "<html><body><h2>Application submitted</h2><p>Thank you for applying.</p></body></html>"


class FakeBoard:
    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.posts: list[dict[str, Any]] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                return None

            def _send(self, body: str, code: int = 200) -> None:
                data = body.encode()
                self.send_response(code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802
                self._send(DONE if self.path.startswith("/confirmation") else outer.page())

            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                head = f"Content-Type: {self.headers['Content-Type']}\r\n\r\n".encode()
                msg = message_from_bytes(head + raw)
                fields: dict[str, str] = {}
                files: list[str] = []
                filenames: dict[str, str] = {}
                parts: Any = msg.get_payload() or []
                for part in parts:
                    name = part.get_param("name", header="content-disposition")
                    if part.get_filename():
                        files.append(str(name))
                        filenames[str(name)] = str(part.get_filename())
                    elif name:
                        payload: Any = part.get_payload(decode=True)
                        fields[str(name)] = (payload or b"").decode()
                outer.posts.append({"fields": fields, "files": files, "filenames": filenames})
                self.send_response(303)
                self.send_header("Location", "/confirmation")
                self.end_headers()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def page(self) -> str:
        return {"lever": LEVER, "ashby": ASHBY, "ashby_js": ASHBY_JS}[self.kind]

    @property
    def apply_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/apply"

    def __enter__(self) -> FakeBoard:
        self._thread.start()
        return self

    def __exit__(
        self, et: type[BaseException] | None, ev: BaseException | None, tb: TracebackType | None
    ) -> None:
        self._server.shutdown()
        self._server.server_close()

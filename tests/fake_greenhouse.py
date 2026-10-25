"""A Greenhouse-like job board on localhost for end-to-end tests.

Serves the public API shape (`/v1/boards/<board>/jobs/<id>?questions=true`) from a questions payload,
an application page generated from the same payload, and a submit endpoint that records what it
received. Behaviours that real sites show are switchable: a visible captcha, a login wall, a block
status, a slow submit, and "no confirmation after submit".

It is a simulation of the page, not a copy of Greenhouse's markup: real-page checks are a live QA
step ("go live"). Field ids equal the API field names, as on the current job-boards pages.
"""

from __future__ import annotations

import hashlib
import html
import json
import threading
import time
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import TracebackType
from typing import Any
from urllib.parse import parse_qs, urlsplit


def _field_html(
    f: dict[str, Any], label: str, required: bool, combobox: bool, group: bool = False
) -> str:
    name = html.escape(f["name"], quote=True)
    req = " required" if required else ""
    typ = f["type"]
    if typ == "input_hidden":
        return f'<input type="hidden" name="{name}" id="{name}">'
    if typ == "input_text":
        return f'<input type="text" name="{name}" id="{name}"{req}>'
    if typ == "textarea":
        return f'<textarea name="{name}" id="{name}"{req}></textarea>'
    if typ == "input_file":
        return f'<input type="file" name="{name}" id="{name}"{req}>'
    values = f.get("values") or []
    if group and typ in ("multi_value_single_select", "multi_value_multi_select"):
        kind = "radio" if typ == "multi_value_single_select" else "checkbox"
        items = "".join(
            f'<label><input type="{kind}" name="{name}" value="{html.escape(str(v["value"]), quote=True)}"'
            f"{req if i == 0 else ''}> {html.escape(v['label'])}</label>"
            for i, v in enumerate(values)
        )
        return f'<fieldset class="group">{items}</fieldset>'
    if typ == "multi_value_multi_select":
        opts = "".join(
            f'<option value="{html.escape(str(v["value"]), quote=True)}">{html.escape(v["label"])}</option>'
            for v in values
        )
        return f'<select multiple name="{name}" id="{name}"{req}>{opts}</select>'
    if typ == "multi_value_single_select" and combobox:
        items = "".join(
            f'<li role="option" data-v="{html.escape(str(v["value"]), quote=True)}">{html.escape(v["label"])}</li>'
            for v in values
        )
        return (
            f'<div class="select__container"><div class="select__control">'
            f'<div class="select__single-value" data-for="{name}"></div>'
            f'<input type="text" role="combobox" id="{name}" aria-expanded="false" autocomplete="off">'
            f'<input type="hidden" name="{name}" data-hidden-for="{name}"></div>'
            f'<ul class="select__menu" data-menu-for="{name}" style="display:none">{items}</ul></div>'
        )
    opts = '<option value="">Select...</option>' + "".join(
        f'<option value="{html.escape(str(v["value"]), quote=True)}">{html.escape(v["label"])}</option>'
        for v in values
    )
    return f'<select name="{name}" id="{name}"{req}>{opts}</select>'


_COMBO_JS = """
document.querySelectorAll('input[role=combobox]').forEach(inp => {
  const wrap = inp.closest('.select__container');
  const menu = wrap.querySelector('.select__menu');
  const single = wrap.querySelector('.select__single-value');
  const hidden = wrap.querySelector('input[type=hidden]');
  const all = Array.from(menu.querySelectorAll('li'));
  const show = () => { const q = inp.value.toLowerCase();
    all.forEach(li => li.style.display = li.textContent.toLowerCase().includes(q) ? '' : 'none');
    menu.style.display = 'block'; };
  inp.addEventListener('click', show); inp.addEventListener('input', show);
  all.forEach(li => li.addEventListener('click', () => {
    single.textContent = li.textContent; hidden.value = li.dataset.v; inp.value = '';
    menu.style.display = 'none'; }));
});
"""


_PARSER_JS = """<script>
const r = document.getElementById('resume');
if (r) r.addEventListener('change', () => {
  const name = r.files[0].name;
  setTimeout(() => {
    ['first_name', 'last_name', 'email'].forEach(i => { const e = document.getElementById(i); if (e) e.value = ''; });
    const p = document.getElementById('phone'); if (p) p.value = '063922 09865';
    const w = document.createElement('span'); w.id = 'resume-name'; w.textContent = name;
    r.replaceWith(w);
  }, 150);
});
</script>"""


class FakeGreenhouse:
    def __init__(
        self,
        payload: dict[str, Any],
        board: str = "acme",
        job_id: str = "1001",
        title: str = "Backend Engineer",
        combobox_names: tuple[str, ...] = (),
        captcha: bool = False,
        login: bool = False,
        block_status: int | None = None,
        confirm: bool = True,
        submit_delay_s: float = 0.0,
        hidden_instruction: str = "",
        status_override: int | None = None,
        description_html: str = "",
        extra_form_html: str = "",
        extra_before_form_html: str = "",
        group_names: tuple[str, ...] = (),
        embed: bool = False,
        cookie_banner: bool = False,
        location_options: tuple[str, ...] = (),
        resume_parser: bool = False,
    ) -> None:
        self.payload = dict(payload)
        self.payload.update({"id": int(job_id), "title": title, "company_name": board.title()})
        self.board, self.job_id, self.title = board, job_id, title
        self.combobox_names = set(combobox_names)
        self.group_names = set(group_names)  # rendered as radio / checkbox groups
        self.embed = embed  # the application page is a company page with the form in an iframe
        self.cookie_banner = cookie_banner
        # live behaviour: uploading a resume makes the page re-fill (wipe) name, email and phone from
        # it, and replace the file input by a widget that shows the file name
        self.resume_parser = resume_parser
        self.location_options = location_options  # the page id is `candidate-location`, as live
        self.cookie_choices: list[str] = []
        self.captcha, self.login, self.block_status = captcha, login, block_status
        self.confirm, self.submit_delay_s = confirm, submit_delay_s
        self.description_html = description_html  # raw HTML above the form (the job text)
        self.extra_form_html = extra_form_html  # raw HTML inside the form, before the button
        self.extra_before_form_html = extra_before_form_html
        self.hidden_instruction = hidden_instruction
        self.submissions: list[dict[str, Any]] = []
        self.posts_received = 0  # counted on arrival, before any delay
        self.requests: list[str] = []
        self.lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a: Any) -> None:
                return

            def _send(
                self,
                code: int,
                body: str | bytes,
                ctype: str = "text/html; charset=utf-8",
                headers: dict[str, str] | None = None,
            ) -> None:
                data = body.encode() if isinstance(body, str) else body
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802
                parts = urlsplit(self.path)
                owner.requests.append(parts.path)
                api = f"/v1/boards/{owner.board}/jobs/{owner.job_id}"
                page = f"/{owner.board}/jobs/{owner.job_id}"
                if parts.path == api:
                    q = parse_qs(parts.query)
                    data = dict(owner.payload)
                    if "questions" not in q:
                        for k in (
                            "questions",
                            "compliance",
                            "location_questions",
                            "demographic_questions",
                        ):
                            data.pop(k, None)
                    self._send(200, json.dumps(data), "application/json")
                elif parts.path == "/cookie":
                    owner.cookie_choices.append(parse_qs(parts.query).get("choice", [""])[0])
                    self._send(200, "ok", "text/plain")
                elif parts.path == f"/careers/{owner.job_id}":
                    self._send(200, owner.render_company_page())
                elif parts.path == page + "/embed" or (parts.path == page and not owner.embed):
                    if owner.block_status:
                        self._send(owner.block_status, "<html><body>Access denied</body></html>")
                    else:
                        self._send(200, owner.render_page())
                elif parts.path == page + "/confirmation":
                    self._send(
                        200,
                        "<html><head><title>Confirmation</title></head><body>"
                        "<h1>Thank you for applying!</h1><p>Your application has been submitted.</p></body></html>",
                    )
                elif parts.path == "/login":
                    self._send(
                        200, "<html><body><form><input type=password name=p></form></body></html>"
                    )
                else:
                    self._send(404, "<html><body>Not found</body></html>")

            def do_POST(self) -> None:  # noqa: N802
                parts = urlsplit(self.path)
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                if parts.path != f"/{owner.board}/jobs/{owner.job_id}/applications":
                    self._send(404, "nope")
                    return
                msg = BytesParser(policy=HTTP).parsebytes(
                    b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + body
                )
                fields: dict[str, Any] = {}
                files: dict[str, dict[str, Any]] = {}
                for part in msg.iter_parts():
                    name = part.get_param("name", header="content-disposition")
                    fname = part.get_filename()
                    got = part.get_payload(decode=True)
                    payload = got if isinstance(got, bytes) else b""
                    if fname is not None:
                        files[str(name)] = {
                            "filename": fname, "size": len(payload),
                            "sha256": hashlib.sha256(payload).hexdigest(),
                        }  # fmt: skip
                    else:
                        fields.setdefault(str(name), []).append(payload.decode())
                with owner.lock:
                    owner.posts_received += 1
                time.sleep(owner.submit_delay_s)
                with owner.lock:
                    owner.submissions.append({"fields": fields, "files": files})
                if owner.confirm:
                    self._send(
                        302,
                        "",
                        headers={"Location": f"/{owner.board}/jobs/{owner.job_id}/confirmation"},
                    )
                else:
                    self._send(200, "<html><body><form></form><p>Saved.</p></body></html>")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    # ---- addresses ---------------------------------------------------------------------------

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def api_base(self) -> str:
        return f"{self.base_url}/v1/boards"

    @property
    def apply_url(self) -> str:
        if self.embed:
            return f"{self.base_url}/careers/{self.job_id}"
        return f"{self.base_url}/{self.board}/jobs/{self.job_id}"

    def render_company_page(self) -> str:
        banner = (
            '<div id="onetrust-banner-sdk"><p>We use cookies</p>'
            '<button id="onetrust-accept-btn-handler" onclick="fetch(\'/cookie?choice=accept\')">Accept All</button>'
            '<button id="onetrust-reject-all-handler" onclick="fetch(\'/cookie?choice=reject\');this.parentNode.remove()">Reject All</button></div>'
            if self.cookie_banner
            else ""
        )
        return (
            f"<!doctype html><html><head><title>{html.escape(self.title)} - Careers</title></head><body>"
            f"{banner}<h1>{html.escape(self.title)}</h1><p>Company career page.</p>"
            f'<iframe id="grnhse_iframe" style="width:100%;height:1800px;border:0" '
            f'src="/{self.board}/jobs/{self.job_id}/embed"></iframe></body></html>'
        )

    # ---- page --------------------------------------------------------------------------------

    def render_page(self) -> str:
        blocks: list[str] = []
        sections = [
            self.payload.get("questions") or [],
            self.payload.get("location_questions") or [],
        ]
        for comp in self.payload.get("compliance") or []:
            sections.append(comp.get("questions") or [])
        demo = self.payload.get("demographic_questions")
        if isinstance(demo, dict):  # the newer survey: one field per question, option objects
            sections.append(
                [
                    {
                        "label": q["label"],
                        "required": q.get("required"),
                        "fields": [
                            {
                                "name": f"demographic_question_{q['id']}",
                                "type": q["type"],
                                "values": [
                                    {"label": o["label"], "value": o["id"]}
                                    for o in q.get("answer_options") or []
                                ],
                            }
                        ],
                    }
                    for q in demo.get("questions") or []
                    if "id" in q
                ]
            )
        for questions in sections:
            for q in questions:
                label = html.escape(q.get("label") or "")
                for f in q.get("fields") or []:
                    if f["type"] == "input_hidden":
                        blocks.append(_field_html(f, label, False, False))
                        continue
                    control = _field_html(
                        f,
                        label,
                        bool(q.get("required")),
                        f["name"] in self.combobox_names,
                        f["name"] in self.group_names,
                    )
                    if f["name"] == "location" and self.location_options:
                        # the live page: an async autocomplete whose input id is candidate-location
                        control = _field_html(
                            {
                                "name": "candidate-location",
                                "type": "multi_value_single_select",
                                "values": [{"label": o, "value": o} for o in self.location_options],
                            },
                            label,
                            bool(q.get("required")),
                            True,
                        )
                    blocks.append(
                        f'<div class="field"><label for="{html.escape(f["name"], quote=True)}">{label}</label>{control}</div>'
                    )
        hidden = (
            f'<div style="display:none">{html.escape(self.hidden_instruction)}</div>'
            if self.hidden_instruction
            else ""
        )
        captcha = (
            '<div class="g-recaptcha" style="width:304px;height:78px;border:1px solid #888">I am not a robot</div>'
            if self.captcha
            else ""
        )
        login = (
            '<form id="login"><input type="password" name="pw" placeholder="Password"></form>'
            if self.login
            else ""
        )
        return (
            f"<!doctype html><html><head><title>{html.escape(self.title)}</title></head><body>"
            f"<h1>{html.escape(self.title)}</h1>{hidden}{login}{captcha}"
            f"{self.description_html}{self.extra_before_form_html}"
            f'<form id="application_form" method="post" enctype="multipart/form-data" '
            f'action="/{self.board}/jobs/{self.job_id}/applications">'
            + "".join(blocks)
            + self.extra_form_html
            + '<button type="submit" id="submit_app">Submit application</button></form>'
            f"<script>{_COMBO_JS}</script>{_PARSER_JS if self.resume_parser else ''}</body></html>"
        )

    # ---- lifecycle ---------------------------------------------------------------------------

    def __enter__(self) -> FakeGreenhouse:
        self.thread.start()
        return self

    def __exit__(
        self, et: type[BaseException] | None, ev: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.server.shutdown()
        self.server.server_close()

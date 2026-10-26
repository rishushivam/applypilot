"""The floating panel shown inside Chrome during `handoff`.

You press the site's own Submit yourself; the panel is where the rest happens, on the same screen:
the questions still open (blank or needing you) with a box for each, "Fill" to put your answer into the
page, "Ask AI" to have a draft written from your profile facts (never for protected questions), a
re-scan when the page grows new fields (picking a country reveals more), and three buttons to say
whether the site accepted the application. The panel never clicks anything on the page and has no
submit of its own. Every value shown on it is set with textContent, never as markup.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from applypilot.apply.form_reader import schema_from_controls
from applypilot.apply.models import PlannedField

DraftFn = Callable[[PlannedField, str], str]

PANEL_JS = r"""
(() => {
  if (window.__apInstalled || window.top !== window) return;
  window.__apInstalled = true;
  const host = document.createElement('div');
  host.style.cssText = 'position:fixed;right:16px;bottom:16px;z-index:2147483647;all:initial;';
  const root = host.attachShadow({mode: 'open'});
  const css = document.createElement('style');
  css.textContent = `
    .box{position:fixed;right:16px;bottom:16px;width:400px;max-height:72vh;display:flex;flex-direction:column;
      font:13px/1.4 system-ui,sans-serif;color:#111;background:#fff;border:1px solid #888;border-radius:10px;
      box-shadow:0 8px 30px rgba(0,0,0,.3);}
    .hd{padding:8px 12px;background:#1f3a5f;color:#fff;border-radius:10px 10px 0 0;cursor:pointer;display:flex;justify-content:space-between}
    .bd{padding:8px 12px;overflow:auto;flex:1}
    .row{border-bottom:1px solid #eee;padding:8px 0}
    .lab{font-weight:600}.req{color:#c00}
    .row input,.row textarea,.row select{width:100%;box-sizing:border-box;margin-top:4px;font:inherit;padding:4px}
    .row textarea{min-height:64px}
    button{font:inherit;padding:4px 10px;margin:4px 6px 0 0;cursor:pointer}
    .ok{background:#e6f4ea}.warn{color:#a15c00}.err{color:#c00}.muted{color:#666}
    .ft{padding:8px 12px;border-top:1px solid #ddd;background:#fafafa;border-radius:0 0 10px 10px}
    .hint{background:#fff3cd;padding:6px 8px;margin-bottom:6px;border-radius:6px;display:none}
  `;
  const box = document.createElement('div'); box.className = 'box';
  const hd = document.createElement('div'); hd.className = 'hd';
  const title = document.createElement('b'); const tog = document.createElement('span'); tog.textContent = '▾';
  hd.append(title, tog);
  const bd = document.createElement('div'); bd.className = 'bd';
  const ft = document.createElement('div'); ft.className = 'ft';
  const hint = document.createElement('div'); hint.className = 'hint';
  hint.textContent = 'This looks like a confirmation page. If the site accepted it, press "I sent it".';
  const note = document.createElement('div'); note.className = 'muted';
  note.textContent = 'You press the site\'s own Submit. I never click it.';
  const mk = (t, cls, fn) => { const b = document.createElement('button'); b.textContent = t; if (cls) b.className = cls; b.onclick = fn; return b; };
  // Playwright cannot be used inside its own binding callbacks, so slow work (fill, draft, re-scan) is
  // queued here and done by the program's main loop; the panel polls for the result.
  const direct = new Set(['state', 'done']);
  const call = async (op, payload) => {
    if (direct.has(op)) return window.__apCall(op, payload || {});
    const id = await window.__apCall('enqueue', {op, payload: payload || {}});
    for (;;) {
      const r = await window.__apCall('poll', {id});
      if (!r.pending) return r;
      await new Promise(res => setTimeout(res, 150));
    }
  };
  window.__apRun = call;
  const finish = async (answer) => { await call('done', {answer}); bd.textContent = 'Recorded: ' + answer + '. You can return to the terminal.'; ft.remove(); };
  ft.append(hint, note, mk('✔ I sent it', 'ok', () => finish('yes')), mk('? Not sure', '', () => finish('unsure')),
            mk('✖ I did not send it', '', () => finish('no')), mk('↻ Re-scan page', '', () => refresh()));
  box.append(hd, bd, ft); root.append(css, box); document.documentElement.appendChild(host);
  let open = true; hd.onclick = () => { open = !open; bd.style.display = ft.style.display = open ? '' : 'none'; tog.textContent = open ? '▾' : '▸'; };

  const rowFor = (f) => {
    const r = document.createElement('div'); r.className = 'row';
    const lab = document.createElement('div'); lab.className = 'lab'; lab.textContent = f.label;
    if (f.required) { const s = document.createElement('span'); s.className = 'req'; s.textContent = ' *'; lab.append(s); }
    r.append(lab);
    const msg = document.createElement('div'); msg.className = 'muted';
    if (f.note) msg.textContent = f.note;
    let input;
    if (f.options.length && (f.type === 'single_select' || f.type === 'multi_select')) {
      input = document.createElement('select'); if (f.type === 'multi_select') input.multiple = true;
      for (const o of f.options) { const op = document.createElement('option'); op.textContent = o; input.append(op); }
    } else if (f.type === 'textarea') { input = document.createElement('textarea'); }
    else { input = document.createElement('input'); input.type = 'text'; }
    if (f.type === 'file') {
      const pick = document.createElement('input'); pick.type = 'file'; pick.accept = '.pdf,.doc,.docx,.txt,.rtf,.png,.jpg,.jpeg';
      r.append(pick, mk('Attach', '', async () => {
        const file = pick.files && pick.files[0];
        if (!file) { msg.className = 'err'; msg.textContent = 'Choose a file first.'; return; }
        if (file.size > 5000000) { msg.className = 'err'; msg.textContent = 'The file is larger than 5 MB.'; return; }
        msg.className = 'muted'; msg.textContent = 'Attaching...';
        const buf = new Uint8Array(await file.arrayBuffer()); let bin = '';
        for (let i = 0; i < buf.length; i += 32768) bin += String.fromCharCode.apply(null, buf.subarray(i, i + 32768));
        const res = await call('upload', {name: f.name, filename: file.name, b64: btoa(bin)});
        msg.className = res.ok ? 'muted' : 'err'; msg.textContent = res.ok ? (res.shown ? 'Attached: ' + res.shown : 'Attached. Check the page shows the file name.') : res.error;
        if (res.ok) r.style.background = '#e6f4ea';
      }), msg);
      return r;
    }
    r.append(input);
    const valueOf = () => input.multiple ? Array.from(input.selectedOptions).map(o => o.textContent).join('; ') : input.value;
    r.append(mk('Fill into page', '', async () => {
      const res = await call('fill', {name: f.name, value: valueOf()});
      msg.className = res.ok ? 'muted' : 'err'; msg.textContent = res.ok ? 'Filled: ' + res.shown.slice(0, 80) : res.error;
      if (res.ok) r.style.background = '#e6f4ea';
    }));
    if (f.ai) {
      const ins = document.createElement('input'); ins.type = 'text'; ins.placeholder = 'Optional: what should the AI stress? (it uses only your profile facts)'; ins.style.display = 'none';
      r.append(mk('Ask AI', '', async (e) => {
        if (ins.style.display === 'none') { ins.style.display = ''; ins.focus(); return; }
        msg.className = 'muted'; msg.textContent = 'Drafting...';
        const res = await call('draft', {name: f.name, instruction: ins.value});
        if (res.ok) { input.value = res.text; msg.textContent = 'Draft ready: edit it, then press Fill into page.'; }
        else { msg.className = 'err'; msg.textContent = res.error; }
      }), ins);
    } else if (f.sensitive) { const m = document.createElement('div'); m.className = 'warn'; m.textContent = 'Protected question: never sent to AI. Your own answer only.'; r.append(m); }
    r.append(msg); return r;
  };
  let sig = '';
  const render = async () => {
    const st = await call('state');
    title.textContent = 'ApplyPilot: ' + st.title;
    const next = JSON.stringify(st.rows);
    if (next === sig) return; sig = next;
    bd.textContent = '';
    const head = document.createElement('div'); head.className = 'muted';
    head.textContent = st.rows.length ? st.rows.length + ' question(s) still need you. ' + st.filled + ' were filled for you.' : 'Everything was filled for you (' + st.filled + ' fields). Check the page, then submit.';
    bd.append(head); for (const f of st.rows) bd.append(rowFor(f));
  };
  const refresh = async () => { await call('rescan'); sig = ''; await render(); };
  window.__apSuggest = () => { hint.style.display = 'block'; };
  let last = -1;
  setInterval(async () => {
    const n = document.querySelectorAll('input,select,textarea').length;
    if (last !== -1 && n !== last) await refresh();
    last = n;
  }, 1500);
  render();
})();
"""

_SAFE = re.compile(r"\s+")


def _askable(f: PlannedField) -> bool:
    """AI drafts are for open questions, not for a phone number or a short contact field."""
    if f.sensitive or f.type not in ("text", "textarea"):
        return False
    return f.type == "textarea" or "?" in f.label or len(f.label) > 40


class HandoffPanel:
    """Python side of the panel: the open questions, and what each button does."""

    def __init__(
        self,
        driver: Any,
        fields: list[PlannedField],
        draft: DraftFn | None,
        company: str,
        title: str,
        uploads_dir: Path | None = None,
    ) -> None:
        self._uploads = uploads_dir
        self._driver = driver
        self._draft = draft
        self.title = f"{company}: {title}"[:80]
        self.known = {f.name for f in fields}
        self.filled = sum(1 for f in fields if not f.blank and f.flag != "red")
        self.open: dict[str, PlannedField] = {
            f.name: f for f in fields if f.blank or f.flag == "red"
        }
        self.result: str | None = None
        self._queue: list[tuple[int, str, dict[str, Any]]] = []
        self._results: dict[int, dict[str, Any]] = {}
        self._next = 1

    # ---- the bridge: callbacks only queue and answer; the main loop does the work -------------
    def pump(self) -> None:
        """Run the queued requests. Called from the main loop (outside any Playwright callback)."""
        while self._queue:
            rid, op, payload = self._queue.pop(0)
            self._results[rid] = self._run(op, payload)

    # ---- what the page script may ask --------------------------------------------------------
    def call(self, _source: Any, op: str, payload: dict[str, Any] | None = None) -> Any:
        """The page's only entry point. Never touches Playwright."""
        payload = payload or {}
        if op == "enqueue":
            rid, self._next = self._next, self._next + 1
            self._queue.append((rid, str(payload.get("op", "")), dict(payload.get("payload", {}))))
            return rid
        if op == "poll":
            res = self._results.pop(int(payload.get("id", 0)), None)
            return {"pending": True} if res is None else res
        if op == "state":
            return self.state()
        if op == "done":
            answer = str(payload.get("answer", ""))
            self.result = answer if answer in ("yes", "no", "unsure") else "unsure"
            return {"ok": True}
        return {"ok": False, "error": "unknown request"}

    def _run(self, op: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            if op == "fill":
                return self.fill(str(payload.get("name", "")), str(payload.get("value", "")))
            if op == "draft":
                return self.draft(str(payload.get("name", "")), str(payload.get("instruction", "")))
            if op == "rescan":
                self.rescan()
                return self.state()
            if op == "upload":
                return self.upload(
                    str(payload.get("name", "")),
                    str(payload.get("filename", "")),
                    str(payload.get("b64", "")),
                )
        except Exception as exc:  # noqa: BLE001 - the panel shows the problem instead of dying
            return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
        return {"ok": False, "error": "unknown request"}

    def state(self) -> dict[str, Any]:
        rows = [
            {
                "name": f.name,
                "label": _SAFE.sub(" ", f.label).strip(),
                "type": f.type,
                "required": f.required,
                "sensitive": f.sensitive,
                "options": [o.label for o in f.options][:60],
                "note": f.note[:140],
                "ai": bool(self._draft) and _askable(f),
            }
            for f in self.open.values()
        ]
        return {"title": self.title, "rows": rows, "filled": self.filled}

    def fill(self, name: str, value: str) -> dict[str, Any]:
        field = self.open.get(name)
        if field is None:
            return {"ok": False, "error": "that question is not on the list"}
        if not value.strip():
            return {"ok": False, "error": "type or pick an answer first"}
        shown = self._driver.fill_one(field, value)
        return {"ok": True, "shown": shown}

    def upload(self, name: str, filename: str, b64: str) -> dict[str, Any]:
        """Attach a file you chose to an optional file field (never the tailored resume)."""
        from applypilot.apply import service

        field = self.open.get(name)
        if field is None or field.type != "file":
            return {"ok": False, "error": "that is not an open file field"}
        if self._uploads is None:
            return {"ok": False, "error": "file attachments are not available here"}
        data = base64.b64decode(b64, validate=False)
        path, digest = service.store_upload(self._uploads, self.title, filename, data)
        planned = field.model_copy(
            update={
                "value": path.name,
                "upload": str(path),
                "upload_sha256": digest,
            }
        )
        shown = self._driver.fill_one(planned, planned.value or "")
        return {"ok": True, "shown": shown}

    def draft(self, name: str, instruction: str) -> dict[str, Any]:
        field = self.open.get(name)
        if field is None or self._draft is None:
            return {"ok": False, "error": "drafts are not available for this question"}
        if field.sensitive:
            return {"ok": False, "error": "protected question: it is never sent to a model"}
        if field.type not in ("text", "textarea"):
            return {"ok": False, "error": "AI drafts are for free-text questions"}
        text = self._draft(field, instruction[:600])
        return {"ok": True, "text": text}

    def rescan(self) -> None:
        """New fields appeared (a country choice, a conditional question): list the empty ones."""
        controls = self._driver.page_controls()
        schema = schema_from_controls(controls, "page", "page", "page")
        for f in schema.fields:
            if f.name in self.known or f.name in self.open:
                continue
            self.known.add(f.name)
            self.open[f.name] = PlannedField(
                name=f.name, label=f.label, type=f.type, required=f.required, section=f.section,
                sensitive=f.sensitive, options=f.options, note="appeared on the page after the form was read",
            )  # fmt: skip


def install(panel: HandoffPanel, page: Any) -> None:
    """Make the panel's bridge and script available in this tab (and in every page it opens next)."""
    page.expose_binding("__apCall", panel.call)
    page.add_init_script(PANEL_JS)
    page.evaluate(PANEL_JS)

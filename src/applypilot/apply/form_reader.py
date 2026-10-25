"""Read an application form from the live page (Lever, Ashby: no public question API).

Deterministic code over the page's own controls (labels, types, required flags, option labels). Nothing
here types, clicks or submits. Sensitive fields are classified by code (`apply/sensitivity.py`); a model
may never clear that flag. A page the reader cannot parse is a stop (`Blocked`), never a guess.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from applypilot.apply.sensitivity import classify
from applypilot.discovery.base import FieldType, FormField, FormOption, FormSchema
from applypilot.profile.schema import slug

# One entry per control or per radio/checkbox group: label, kind, required, option labels.
READ_JS = """() => {
  const vis = (e) => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'
           && e.getAttribute('aria-hidden') !== 'true'; };
  const clean = (t) => (t || '').replace(/\\s+/g, ' ').replace(/[\\u2731*]\\s*$/, '').trim();
  const entryOf = (e) => e.closest('[data-field-path]');
  const entryTitle = (e) => { const en = entryOf(e); return en ? en.querySelector('.ashby-application-form-question-title') : null; };
  const qLab = (e) => { const q = e.closest('.application-question'); return q ? q.querySelector('.application-label') : null; };
  const labelOf = (e) => {
    const et = entryTitle(e); if (et) return et.innerText;
    const ql = qLab(e); if (ql) { const t = ql.querySelector('.text'); return (t || ql).innerText; }
    if (e.labels && e.labels[0]) return e.labels[0].innerText;
    const by = (e.getAttribute('aria-labelledby') || '').split(' ').map(id => document.getElementById(id)).filter(Boolean);
    if (by.length) return by.map(x => x.innerText).join(' ');
    if (e.getAttribute('aria-label')) return e.getAttribute('aria-label');
    const fs = e.closest('fieldset'); if (fs && fs.querySelector('legend')) return fs.querySelector('legend').innerText;
    const wrap = e.closest('label'); if (wrap) return wrap.innerText;
    return e.getAttribute('placeholder') || '';
  };
  const requiredOf = (e, label) => e.required || (entryTitle(e) && /required/i.test(entryTitle(e).className)) || (qLab(e) && !!qLab(e).querySelector('.required')) || e.getAttribute('aria-required') === 'true' || /[*\\u2731]\\s*$/.test(label);
  const out = []; const groups = {};
  const root = document.querySelector('form') || document;
  for (const yn of root.querySelectorAll('.ashby-application-form-input-yesno')) {
    const en = entryOf(yn); const ti = en ? en.querySelector('.ashby-application-form-question-title') : null;
    out.push({kind: 'yesno', name: en ? en.getAttribute('data-field-path') : '', id: '', path: en ? en.getAttribute('data-field-path') : '',
      label: clean(ti ? ti.innerText : ''), required: !!ti && /required/i.test(ti.className),
      options: [{label: 'Yes', value: 'yes'}, {label: 'No', value: 'no'}]});
  }
  for (const e of root.querySelectorAll('input, select, textarea')) {
    if (e.closest('.ashby-application-form-input-yesno')) continue;
    const t = (e.type || '').toLowerCase();
    if (['hidden', 'submit', 'button', 'image', 'reset'].includes(t)) continue;
    if (/recaptcha|hcaptcha|h-captcha|cf-turnstile/i.test(e.name + e.id + e.className)) continue;
    if (!vis(e) && t !== 'file' && t !== 'radio' && t !== 'checkbox') continue;
    const rawLabel = labelOf(e); const label = clean(rawLabel);
    const id = e.id || ''; const name = e.name || (entryOf(e) ? entryOf(e).getAttribute('data-field-path') : '') || '';
    if (t === 'radio' || t === 'checkbox') {
      const en = entryOf(e);
      const key = (en && t === 'checkbox' && en.querySelectorAll('input[type=checkbox]').length > 1) ? en.getAttribute('data-field-path') : (name || id);
      if (!key) continue;
      const lab = clean((e.labels && e.labels[0] ? e.labels[0].innerText : (e.closest('label') ? e.closest('label').innerText : e.value)));
      if (!groups[key]) { const fs = e.closest('fieldset'); const q = fs && fs.querySelector('legend') ? clean(fs.querySelector('legend').innerText) : label;
        groups[key] = {kind: t, name: key, id: '', label: q || key, required: requiredOf(e, rawLabel), options: []}; out.push(groups[key]); }
      groups[key].options.push({label: lab, value: e.value}); continue;
    }
    if (e.tagName === 'SELECT') {
      out.push({kind: e.multiple ? 'multiselect' : 'select', name: name, id: id, label: label, required: requiredOf(e, rawLabel),
        options: Array.from(e.options).filter(o => o.value !== '').map(o => ({label: clean(o.textContent), value: o.value}))});
    } else if (e.tagName === 'TEXTAREA') {
      out.push({kind: 'textarea', name: name, id: id, label: label, required: requiredOf(e, rawLabel), options: []});
    } else if (t === 'file') {
      out.push({kind: 'file', name: name, id: id, label: label, required: requiredOf(e, rawLabel), options: []});
    } else {
      out.push({kind: e.getAttribute('role') === 'combobox' ? 'combobox' : 'text', name: name, id: id, label: label,
        required: requiredOf(e, rawLabel), options: []});
    }
  }
  return out;
}"""

FINGERPRINT_JS = """() => {
  const root = document.querySelector('form') || document;
  return Array.from(root.querySelectorAll('input, select, textarea'))
    .filter(e => !['hidden', 'submit', 'button'].includes((e.type || '').toLowerCase()))
    .map(e => [e.tagName, e.type || '', e.name || '', e.id || ''].join('|'));
}"""

_SURVEY_NAME = re.compile(
    r"(eeo|surveysResponses|diversity|demographic)\b|(eeo|surveysResponses)\[", re.I
)

_KIND: dict[str, FieldType] = {
    "text": "text", "combobox": "text", "textarea": "textarea", "file": "file",
    "select": "single_select", "radio": "single_select", "yesno": "single_select",
    "multiselect": "multi_select", "checkbox": "multi_select",
}  # fmt: skip


def fingerprint(parts: list[str]) -> str:
    """A cheap, stable id of the form's shape (control types, names, ids), before any labels are read."""
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:24]


def schema_from_controls(
    controls: list[dict[str, Any]], ats: str, board: str, job_id: str
) -> FormSchema:
    """Build a FormSchema from what READ_JS found. Pure, so snapshot tests can feed it saved controls."""
    fields: list[FormField] = []
    seen: set[str] = set()
    for c in controls:
        label = re.sub(r"\s+", " ", str(c.get("label") or "")).strip()
        name = str(c.get("name") or c.get("id") or c.get("path") or "")
        if not name:
            if not label:
                continue  # an unnamed, unlabelled control cannot be addressed: skip, never guess
            name = f"label:{slug(label)}"
        if name in seen:
            continue
        seen.add(name)
        kind = _KIND.get(str(c.get("kind")), "unknown")
        options = [
            FormOption(label=str(o.get("label", "")).strip(), value=str(o.get("value", "")))
            for o in c.get("options") or []
            if str(o.get("label", "")).strip()
        ]
        sensitive, _kind = classify(label or name)
        # a self-identification survey is sensitive whatever its question says (Lever: eeo[..], surveysResponses[..])
        sensitive = sensitive or bool(_SURVEY_NAME.match(name))
        fields.append(
            FormField(
                name=name, label=label or name, type=kind, required=bool(c.get("required")),
                options=options, section="compliance" if sensitive else "application",
                sensitive=sensitive,
            )
        )  # fmt: skip
    return FormSchema(
        ats=ats,
        board=board,
        job_id=job_id,
        readable=bool(fields),
        fields=fields,
        source="browser",
        note="" if fields else "no form controls found on the page",
    )

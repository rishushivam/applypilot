// ApplyPilot scanner. Runs inside a page or an embedded form frame when you click the toolbar icon:
// it only reads field labels and values, and sets values when the panel tells it to. It never
// clicks Submit and never touches a captcha, password or consent box.
(() => {
  // ---------------------------------------------------------------- reading the page
  const SKIP_INPUT = new Set(["hidden", "submit", "button", "reset", "image", "password", "search", "file", "range", "color"]);
  const squash = (s) => (s || "").replace(/[\s ]+/g, " ").trim();
  const clean = (s) => squash((s || "").replace(/[*✱]/g, ""));
  const norm = (s) => clean(s).toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
  const MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"];
  const GENERIC = /^(month|year|day|mm|yyyy|dd|mon)$/i;
  const DATE_HINT = /^(from|to|start|end|begin|until|date|graduation|issued|expir)/i;
  const SECTION_RE = /^(work |professional )?(experience|employment( history)?|work history)\s*\d*$|^education( history)?\s*\d*$|^projects?\s*\d*$|^certifications?\s*\d*$|^(personal|contact) (information|details)$|^languages?\s*\d*$/i;

  function visible(el) {
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== "hidden" && cs.display !== "none";
  }

  function textOf(el) {
    const c = el.cloneNode(true);
    c.querySelectorAll("input,select,textarea,button,svg,script,style").forEach((n) => n.remove());
    return squash(c.textContent);
  }

  // raw label text (a "*" is kept: it means required)
  function rawLabel(el) {
    const ids = (el.getAttribute("aria-labelledby") || "").split(/\s+/).filter(Boolean);
    const fromIds = ids.map((i) => document.getElementById(i)).filter(Boolean).map(textOf).join(" ");
    if (clean(fromIds)) return fromIds;
    if (clean(el.getAttribute("aria-label"))) return el.getAttribute("aria-label");
    if (el.id) {
      const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (l && clean(textOf(l))) return textOf(l);
    }
    const wrap = el.closest("label");
    if (wrap && clean(textOf(wrap))) return textOf(wrap);
    let node = el;
    for (let i = 0; i < 4 && node.parentElement; i++) {
      node = node.parentElement;
      const head = node.querySelector(":scope > label, :scope > legend, :scope > .label, :scope > [class*=label], :scope > h3, :scope > h4, :scope > span, :scope > div > label");
      if (head && !head.contains(el) && clean(textOf(head)) && clean(textOf(head)).length < 220) return textOf(head);
    }
    return el.getAttribute("placeholder") || el.name || "";
  }

  function rawGroupLabel(radios) {
    const fs = radios[0].closest("fieldset");
    const legend = fs && fs.querySelector("legend");
    if (legend && clean(textOf(legend))) return textOf(legend);
    let node = radios[0];
    for (let i = 0; i < 6 && node.parentElement; i++) {
      node = node.parentElement;
      const head = node.querySelector(":scope > label, :scope > legend, :scope > [class*=label], :scope > [class*=question], :scope > h3, :scope > h4, :scope > p, :scope > span");
      if (head && !radios.some((r) => head.contains(r)) && clean(textOf(head))) return textOf(head);
    }
    return rawLabel(radios[0]);
  }

  // "Month" / "Year" mean nothing alone: put the "From" / "To" next to them.
  function qualify(label, el) {
    if (!GENERIC.test(clean(label))) return label;
    const scope = el.closest("fieldset,[role=group],form") || document.body;
    let found = "";
    scope.querySelectorAll("label,legend,span,div,p,strong,b,h5,h6").forEach((c) => {
      if (c.contains(el) || c.querySelector("input,select,textarea")) return;
      if (!(c.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING)) return;
      const t = clean(textOf(c));
      if (t && t.length <= 24 && DATE_HINT.test(t) && !GENERIC.test(t)) found = t;
    });
    return found ? `${found} – ${clean(label)}` : label;
  }

  function headings() {
    const list = [...document.querySelectorAll("h1,h2,h3,h4,h5,h6,[role=heading],legend,div,span,p,strong,b")].filter((h) => {
      if (h.closest("#applypilot-host")) return false;
      const t = clean(textOf(h));
      if (!t || t.length > 80) return false;
      if (h.querySelector("input,select,textarea")) return false;
      return /^H[1-6]$/.test(h.tagName) || h.getAttribute("role") === "heading" || SECTION_RE.test(t);
    });
    const leaf = list.filter((h) => !list.some((o) => o !== h && h.contains(o)));
    const seen = {};
    return leaf.map((h) => { const t = clean(textOf(h)); const n = (seen[t] = (seen[t] ?? -1) + 1); return { el: h, text: t, n }; });
  }

  function sectionOf(el, heads) {
    let best = null;
    for (const h of heads) {
      if (h.el.contains(el)) continue;
      if (h.el.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING) best = h; else break;
    }
    return best ? { text: best.text, n: best.n } : { text: "", n: 0 };
  }

  function currentValue(f) {
    const el = f.els[0];
    if (f.type === "boolean") return el.checked ? "true" : "";
    if (el.tagName === "SELECT") return [...el.selectedOptions].filter((o) => o.value !== "").map((o) => clean(o.text)).join("; ");
    if (f.type === "single_select" || f.type === "multi_select") {
      return f.els.map((e, i) => (e.checked ? f.options[i].label : "")).filter(Boolean).join("; ");
    }
    if (f.combo) {
      const shown = el.closest("[class*=select__control],[class*=Select-control],[class*=control]")?.querySelector("[class*=single-value],[class*=singleValue]");
      if (shown) return clean(shown.textContent);
    }
    return squash(el.value);
  }

  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  const COMBO_BOX = "[class*=select__control],[class*=Select-control]";
  // a text box that is really a pick-from-a-list control (React-Select style): its list is not in
  // the page until it is opened
  const isCombo = (el) => el.tagName === "INPUT" && (el.getAttribute("role") === "combobox" || /listbox/.test(el.getAttribute("aria-haspopup") || "") || !!el.closest(COMBO_BOX));
  const fire = (t, kind) => t.dispatchEvent(new MouseEvent(kind, { bubbles: true, cancelable: true, view: window, button: 0 }));
  function listOptions(el) {
    const id = el.getAttribute("aria-controls") || el.getAttribute("aria-owns");
    let box = id && document.getElementById(id);
    if (!box || !box.querySelector("[role=option]")) box = [...document.querySelectorAll("[role=listbox],[class*=select__menu-list],[class*=Select-menu]")].find(visible);
    return box ? [...box.querySelectorAll("[role=option],[class*=select__option],[class*=Select-option]")].filter(visible) : [];
  }
  async function openCombo(el) {
    const host = el.closest(COMBO_BOX) || el;
    el.focus();
    ["mousedown", "mouseup", "click"].forEach((k) => fire(host, k));
    if (!listOptions(el).length) el.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", code: "ArrowDown", keyCode: 40, bubbles: true }));
    await wait(220);
    return listOptions(el);
  }
  const closeCombo = (el) => { el.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", code: "Escape", keyCode: 27, bubbles: true })); el.blur(); };
  // a search-as-you-type box (Lever's "Location (City)"): the site only accepts one of the
  // suggestions it lists, so type the city, wait for them, and click the one that matches
  const LOCATION_LABEL = /\b(location|city)\b/i;
  const SUGGESTION = ".dropdown-location,[role=option],.pac-item,[class*=suggestion] li,[class*=autocomplete] li,[class*=typeahead] li";
  const words = (t) => norm(t).split(" ").filter(Boolean);
  function typeChar(el, value, ch) {
    el.dispatchEvent(new KeyboardEvent("keydown", { key: ch, bubbles: true }));
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(el, value);
    el.dispatchEvent(new InputEvent("input", { bubbles: true, data: ch, inputType: "insertText" }));
    el.dispatchEvent(new KeyboardEvent("keyup", { key: ch, bubbles: true }));
  }
  async function fillTypeahead(f, value) {
    const el = f.els[0];
    const city = value.split(",")[0].trim().slice(0, 40);
    el.focus(); fire(el, "click");
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(el, "");
    el.dispatchEvent(new Event("input", { bubbles: true }));
    let typed = "";
    for (const ch of city) { typed += ch; typeChar(el, typed, ch); await wait(35); }
    let opts = [];
    for (let i = 0; i < 14 && !opts.length; i++) { await wait(250); opts = [...document.querySelectorAll(SUGGESTION)].filter(visible); }
    if (!opts.length) {
      // no suggestions came: a real typeahead needs one picked (leave the city for you to finish);
      // a plain text box just takes the text
      const looksLikeList = el.getAttribute("role") === "combobox" || el.hasAttribute("aria-autocomplete") || el.getAttribute("autocomplete") === "off" || /location|autocomplete|typeahead|search/i.test(el.className || "");
      if (looksLikeList) return false;
      setNative(el, value);
      return true;
    }
    const want = words(value).filter((w) => w !== "india" && w !== "in");
    const key = want.length ? want : words(value);
    const hit = opts.find((o) => { const g = words(textOf(o)); return g[0] === key[0] && key.every((w) => g.includes(w)); });
    if (!hit) { closeCombo(el); return false; } // only a suggestion that matches is ever picked
    ["mousedown", "mouseup", "click"].forEach((k) => fire(hit, k));
    await wait(300);
    return true;
  }

  async function fillCombo(f, value) {
    const el = f.els[0];
    const opts = await openCombo(el);
    const want = norm(value);
    const hit = opts.find((o) => norm(textOf(o)) === want);
    if (!hit) { closeCombo(el); return false; } // only a listed choice is ever picked
    ["mousedown", "mouseup", "click"].forEach((k) => fire(hit, k));
    await wait(150);
    return true;
  }

  const baseline = (window.__apBaseline ??= new WeakMap());
  const filledByUs = (window.__apFilled ??= new WeakMap());

  async function scan() {
    const heads = headings();
    const fields = [];
    const combos = [];
    const seen = new Set();
    const add = (f, el) => {
      const sec = sectionOf(el, heads);
      Object.assign(f, { id: "f" + fields.length, section: sec.text, section_n: sec.n });
      f.label = clean(qualify(f.rawLabel, el));
      f.required = f.required || /[*✱]/.test(f.rawLabel);
      f.current = currentValue(f);
      // what a field held when we first saw it, and what we put there, outlive a Re-scan: otherwise
      // everything typed before the Re-scan would look like the page's own value
      const el0 = f.els[0];
      if (!baseline.has(el0)) baseline.set(el0, f.current);
      f.initial = baseline.get(el0);
      f.ours = filledByUs.get(el0);
      fields.push(f);
      return f;
    };
    document.querySelectorAll("input,textarea,select").forEach((el) => {
      if (seen.has(el) || el.disabled || el.readOnly) return;
      if (el.closest("#applypilot-host")) return;
      if (/captcha/i.test(el.name + el.id + (el.className || "")) || el.closest("[class*=captcha],[id*=captcha]")) return;
      const tag = el.tagName.toLowerCase();
      const type = (el.type || "").toLowerCase();
      if (tag === "input" && SKIP_INPUT.has(type)) return;
      if (/^(cc-|one-time-code|current-password|new-password)/.test(el.getAttribute("autocomplete") || "")) return;
      const hints = { input_type: type, placeholder: el.getAttribute("placeholder") || "" };
      if (tag === "input" && (type === "radio" || type === "checkbox")) {
        const group = el.name ? [...document.querySelectorAll(`input[type=${type}][name="${CSS.escape(el.name)}"]`)] : [el];
        group.forEach((g) => seen.add(g));
        if (!group.some((g) => g.closest("label,div,li") && visible(g.closest("label,div,li")))) return;
        if (type === "checkbox" && group.length === 1) {
          add({ els: group, rawLabel: rawLabel(el), type: "boolean", required: el.required, options: [], ...hints }, el);
        } else {
          add({
            els: group, rawLabel: rawGroupLabel(group), type: type === "radio" ? "single_select" : "multi_select",
            required: group.some((g) => g.required || g.getAttribute("aria-required") === "true"),
            options: group.map((g) => ({ label: clean(rawLabel(g)) || g.value, value: g.value })), ...hints,
          }, el);
        }
        return;
      }
      if (!visible(el)) return;
      seen.add(el);
      const required = el.required || el.getAttribute("aria-required") === "true";
      const label = rawLabel(el);
      if (!clean(label)) return;
      if (tag === "textarea") return add({ els: [el], rawLabel: label, type: "textarea", required, options: [], ...hints }, el);
      if (tag === "select") {
        const opts = [...el.options].filter((o) => o.value !== "" && !/^(select|choose|please|--)/i.test(o.text.trim()));
        return add({ els: [el], rawLabel: label, type: el.multiple ? "multi_select" : "single_select", required, options: opts.map((o) => ({ label: clean(o.text), value: o.value })), ...hints }, el);
      }
      const f = add({ els: [el], rawLabel: label, type: "text", required, options: [], ...hints }, el);
      if (isCombo(el)) combos.push(f);
      if (tag === "input" && LOCATION_LABEL.test(f.label)) f.typeahead = true;
    });
    // open each pick-from-a-list control once, read its choices, close it again
    for (const f of combos) {
      const el = f.els[0];
      let labels = [];
      try { labels = [...new Set((await openCombo(el)).map((o) => clean(textOf(o))).filter(Boolean))]; } finally { closeCombo(el); }
      if (!labels.length) f.typeahead = true; // opens to nothing: its list appears as you type
      if (labels.length) {
        f.typeahead = false;
        f.combo = true; f.type = "single_select";
        f.options = labels.slice(0, 300).map((l) => ({ label: l, value: l }));
        f.current = currentValue(f);
      }
    }
    return fields.filter((f) => f.label);
  }

  // ---------------------------------------------------------------- filling (like a user would)
  function setNative(el, value) {
    const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, "value").set.call(el, value);
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
    el.dispatchEvent(new Event("blur", { bubbles: true }));
  }

  const monthName = (n) => MONTHS[n - 1] || "";
  function formatDate(iso, el) {
    const [y, m] = iso.split("-");
    const hint = `${el.getAttribute("placeholder") || ""} ${el.getAttribute("pattern") || ""} ${el.getAttribute("aria-label") || ""}`.toLowerCase();
    if (el.type === "month") return m ? `${y}-${m}` : `${y}-01`;
    if (el.type === "date") return m ? `${y}-${m}-01` : `${y}-01-01`;
    if (!m) return y;
    if (/yyyy[-/]mm/.test(hint)) return `${y}-${m}`;
    if (/month\s*yyyy|mmmm/.test(hint)) return `${monthName(+m)[0].toUpperCase()}${monthName(+m).slice(1)} ${y}`;
    if (/mmm\s/.test(hint)) return `${monthName(+m).slice(0, 3)} ${y}`;
    return `${m.padStart(2, "0")}/${y}`;
  }

  function pickByMonth(sel, n) {
    return [...sel.options].find((o) => {
      const t = norm(o.text), v = norm(o.value);
      return parseInt(t) === n || parseInt(v) === n || (isNaN(parseInt(t)) && monthName(n).startsWith(t.slice(0, 3)) && t.length >= 3);
    });
  }

  function fillField(f, value, kind) {
    if (value === "" || value == null) return false;
    try {
      const el0 = f.els[0];
      if (f.type === "boolean") {
        const want = value === "true";
        if (el0.checked !== want) el0.click();
        return true;
      }
      if (el0.tagName === "SELECT") {
        if (kind === "month_part") {
          const o = pickByMonth(el0, +value);
          if (!o) return false;
          el0.value = o.value;
        } else {
          const wanted = f.type === "multi_select" ? value.split(/;\s*/) : [value];
          let hit = false;
          [...el0.options].forEach((o) => {
            const on = wanted.some((w) => norm(o.text) === norm(w) || norm(o.value) === norm(w) || (kind === "year_part" && norm(o.text) === norm(w)));
            if (on) { o.selected = true; hit = true; } else if (f.type === "multi_select") o.selected = false;
          });
          if (!hit) return false;
        }
        el0.dispatchEvent(new Event("input", { bubbles: true }));
        el0.dispatchEvent(new Event("change", { bubbles: true }));
        return true;
      }
      if (f.type === "text" || f.type === "textarea") {
        let v = value;
        if (kind === "date") v = formatDate(value, el0);
        else if (kind === "month_part") v = String(+value).padStart(2, "0");
        setNative(el0, v);
        return true;
      }
      const wanted = value.split(/;\s*/);
      let hit = false;
      f.els.forEach((el, i) => {
        const on = wanted.some((w) => norm(f.options[i].label) === norm(w) || norm(f.options[i].value) === norm(w));
        if (on && !el.checked) { el.click(); hit = true; } else if (on) hit = true;
      });
      return hit;
    } catch { return false; }
  }

  const mark = (f, color) => { const t = f.els[0]; t.style.outline = `2px solid ${color}`; t.style.outlineOffset = "2px"; };
  function showOnPage(f) {
    const t = f.els[0];
    t.scrollIntoView({ block: "center", behavior: "smooth" });
    const old = t.style.outline;
    t.style.outline = "3px solid #4f46e5"; t.style.outlineOffset = "3px";
    setTimeout(() => { t.style.outline = old; }, 1600);
    try { t.focus({ preventScroll: true }); } catch { /* not focusable */ }
  }

  // big visible iframes from another site: a form there cannot be read without its own permission
  const IGNORED_FRAME = /recaptcha|hcaptcha|doubleclick|googletagmanager|facebook|youtube|vimeo|analytics|trustarc|onetrust|intercom|drift|zendesk|calendly/i;
  function bigFrames() {
    return [...document.querySelectorAll("iframe")].filter((i) => {
      const r = i.getBoundingClientRect();
      return /^https?:/.test(i.src) && r.width >= 300 && r.height >= 200 && !IGNORED_FRAME.test(i.src);
    }).map((i) => i.src);
  }

  const store = new Map();
  function typedAnswers() {
    const out = [];
    for (const f of store.values()) {
      if (f.type === "boolean" || f.input_type === "file") continue;
      const now = currentValue(f);
      if (!now || now === f.ours || now === f.initial) continue;
      out.push({ label: f.label.slice(0, 500), type: f.type, value: now.slice(0, 2000), options: f.options.slice(0, 300).map((o) => ({ label: o.label.slice(0, 300), value: String(o.value || "").slice(0, 300) })) });
    }
    return out;
  }
  // when you press Submit, hand what you typed to the panel's app to be remembered (it only reads
  // values; it never presses anything)
  const st = (window.__apState ??= { lastSent: "", applied: false });
  const company = () => location.hostname.replace(/^www\./, "").slice(0, 200);
  function onSubmitIntent(e) {
    // only a real gesture of yours counts: the page's own scripts can click buttons and submit forms
    // (and the browser then marks that submit "trusted"), but they cannot fake user activation
    if (e && !(e.isTrusted && navigator.userActivation && navigator.userActivation.isActive)) return;
    const page = { url: location.href.slice(0, 2000), title: document.title.slice(0, 300), company: company() };
    try {
      // one record per page: you pressed Submit, which is not proof the site accepted it, so the app
      // keeps it as "unconfirmed" until you say it went through
      if (!st.applied) { st.applied = true; chrome.runtime.sendMessage({ type: "applied", payload: page }); }
      const items = typedAnswers();
      const key = JSON.stringify(items);
      if (!items.length || key === st.lastSent) return;
      st.lastSent = key;
      chrome.runtime.sendMessage({ type: "harvest", payload: { ...page, items } });
    } catch { /* extension reloaded: nothing to send */ }
  }
  // the listeners are installed once, but always call the newest scan's handler (and its fields)
  window.__apSubmit = onSubmitIntent;
  if (!window.__apHooked) {
    window.__apHooked = true;
    document.addEventListener("submit", (e) => window.__apSubmit(e), true);
    document.addEventListener("click", (e) => {
      const b = e.target.closest && e.target.closest("button,input[type=submit],input[type=button],a[role=button]");
      if (b && /submit|send application/i.test(b.innerText || b.value || "")) window.__apSubmit(e);
    }, true);
  }
  window.__apFrame = {
    typed() { return typedAnswers(); },
    // what this frame holds: plain data only (the elements stay here)
    async scan() {
      store.clear();
      const out = (await scan()).map((f) => {
        store.set(f.id, f);
        const t = f.els[0];
        return {
          id: f.id, label: f.label, type: f.type, required: f.required, options: f.options, section: f.section,
          section_n: f.section_n, current: f.current, input_type: f.input_type, placeholder: f.placeholder, typeahead: !!f.typeahead,
          dom: `${t.tagName.toLowerCase()}#${t.id || ""}.${(t.className || "").toString().split(" ")[0]}`,
        };
      });
      return { origin: location.origin, url: location.href, fields: out, frames: bigFrames() };
    },
    async fill(items) {
      const done = [], missed = [];
      for (const it of items) {
        const f = store.get(it.id);
        const ok = f && (f.typeahead ? await fillTypeahead(f, it.value) : f.combo ? await fillCombo(f, it.value) : fillField(f, it.value, it.kind));
        if (ok) { f.ours = it.value; filledByUs.set(f.els[0], it.value); mark(f, it.color); done.push(it.id); } else missed.push(it.id);
      }
      return { done, missed };
    },
    show(id) { const f = store.get(id); if (f) showOnPage(f); return !!f; },
  };

})();

// ApplyPilot panel. Injected only when you click the toolbar icon, on that tab only.
// It reads the form (also inside embedded forms), asks your local app what to put in each field,
// shows the answers, and fills only after you press "Fill". It never clicks Submit.
(() => {
  if (window.__applypilot) {
    window.__applypilot.toggle();
    return;
  }
  const squash = (s) => (s || "").replace(/[\s\u00a0]+/g, " ").trim();
  const clean = (s) => squash((s || "").replace(/[*✱]/g, ""));
  const norm = (s) => clean(s).toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();

  // ---------------------------------------------------------------- talking to the app
  // a reloaded extension orphans this panel: say so instead of hanging on a spinner
  const send = async (type, payload, extra = {}) => {
    try { return await chrome.runtime.sendMessage({ type, payload, ...extra }); }
    catch { return { ok: false, error: "reload", message: "ApplyPilot was reloaded. Reload this page, then click the ApplyPilot icon again." }; }
  };
  const ago = (origin) => { try { return new URL(origin).hostname; } catch { return origin; } };
  const pageInfo = () => ({
    url: location.href.slice(0, 2000),
    title: document.title.slice(0, 300),
    company: (document.querySelector('meta[property="og:site_name"]')?.content || location.hostname.replace(/^www\./, "")).slice(0, 200),
  });
  const jobText = () => (document.querySelector("main,[role=main],body")?.innerText || "").slice(0, 6000);

  // ---------------------------------------------------------------- panel
  const host = document.createElement("div");
  host.id = "applypilot-host";
  host.style.cssText = "all:initial;position:fixed;top:16px;right:16px;z-index:2147483647;";
  const root = host.attachShadow({ mode: "closed" });
  root.innerHTML = `
  <style>
    :host{all:initial}
    *{box-sizing:border-box;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,sans-serif}
    .card{--bg:#fff;--fg:#0f172a;--mut:#64748b;--line:#e2e8f0;--soft:#f8fafc;--acc:#4f46e5;--accfg:#fff;
      --ok:#059669;--okbg:#ecfdf5;--warn:#b45309;--warnbg:#fffbeb;--bad:#be123c;--badbg:#fff1f2;
      width:392px;max-height:calc(100vh - 32px);display:flex;flex-direction:column;background:var(--bg);color:var(--fg);
      border:1px solid var(--line);border-radius:16px;box-shadow:0 24px 60px -12px rgba(15,23,42,.35);font-size:13px;line-height:1.4;overflow:hidden}
    @media (prefers-color-scheme:dark){.card{--bg:#0f172a;--fg:#e2e8f0;--mut:#94a3b8;--line:#1e293b;--soft:#111c33;--acc:#818cf8;--accfg:#0b1020;
      --ok:#34d399;--okbg:#052e22;--warn:#fbbf24;--warnbg:#2b2106;--bad:#fb7185;--badbg:#2d0d16}}
    header{display:flex;align-items:center;gap:10px;padding:14px 16px;border-bottom:1px solid var(--line)}
    .logo{width:28px;height:28px;border-radius:8px;background:var(--acc);display:grid;place-items:center;color:var(--accfg);font-weight:700}
    h1{font-size:14px;margin:0;font-weight:650} .sub{color:var(--mut);font-size:12px;margin-top:1px}
    .x{margin-left:auto;border:0;background:none;color:var(--mut);font-size:18px;cursor:pointer;border-radius:8px;width:28px;height:28px}
    .x:hover{background:var(--soft)}
    .body{padding:14px 16px;overflow:auto;display:flex;flex-direction:column;gap:10px}
    .chips{display:flex;gap:8px} .chip{flex:1;border-radius:10px;padding:8px 10px;text-align:center}
    .chip b{display:block;font-size:18px;line-height:1.1} .chip span{font-size:11px}
    .c-ok{background:var(--okbg);color:var(--ok)} .c-warn{background:var(--warnbg);color:var(--warn)} .c-bad{background:var(--badbg);color:var(--bad)}
    details.sec{border:1px solid var(--line);border-radius:12px;background:var(--bg)}
    details.sec>summary{list-style:none;cursor:pointer;display:flex;align-items:center;gap:8px;padding:10px 12px;font-weight:650;font-size:12.5px}
    details.sec>summary::-webkit-details-marker{display:none}
    details.sec>summary::after{content:"›";margin-left:auto;color:var(--mut);transition:transform .15s} details.sec[open]>summary::after{transform:rotate(90deg)}
    .badge{font-size:11px;font-weight:600;border-radius:99px;padding:1px 8px} .badge.ok{background:var(--okbg);color:var(--ok)} .badge.warn{background:var(--warnbg);color:var(--warn)} .badge.bad{background:var(--badbg);color:var(--bad)}
    .rows{display:flex;flex-direction:column;gap:8px;padding:0 10px 10px}
    .row{border:1px solid var(--line);border-radius:10px;padding:8px 10px;background:var(--soft)}
    .row.warn{border-color:var(--warn)} .row.bad{border-color:var(--bad)} .row.opt{opacity:.85}
    .row.ok{display:grid;grid-template-columns:minmax(0,.9fr) minmax(0,1.3fr);gap:4px 10px;align-items:start;padding:6px 10px}
    .row.ok:has(.multi){display:block}
    .row.ok .lab{padding-top:7px} .row.ok input,.row.ok select,.row.ok textarea{margin-top:0}
    .row.ok .note,.row.ok .acts{grid-column:1/-1}
    .lab{display:flex;gap:6px;align-items:flex-start;font-weight:560;font-size:12px}
    .lab .t{all:unset;cursor:pointer;font-weight:560;font-size:12px;color:inherit} .lab .t:hover{text-decoration:underline}
    button:focus-visible,summary:focus-visible,input:focus-visible,select:focus-visible,textarea:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
    .dot{flex:none;width:8px;height:8px;border-radius:50%;margin-top:4px;background:var(--ok)} .dot.warn{background:var(--warn)} .dot.bad{background:var(--bad)} .dot.opt{background:var(--mut)}
    .conf{margin-left:auto;color:var(--mut);font-weight:500;font-size:11px;white-space:nowrap}
    .note{color:var(--mut);font-size:11px;margin-top:3px}
    .val{margin-top:6px;padding:7px 9px;border:1px dashed var(--line);border-radius:8px;color:var(--fg)}
    input,select,textarea{width:100%;margin-top:6px;padding:7px 9px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--fg);font-size:13px;outline:none}
    input:focus,select:focus,textarea:focus{border-color:var(--acc);box-shadow:0 0 0 3px color-mix(in srgb,var(--acc) 22%,transparent)}
    textarea{min-height:56px;resize:vertical}
    .multi{display:flex;flex-direction:column;gap:4px;margin-top:6px;max-height:140px;overflow:auto}
    .acts{display:flex;gap:12px;flex-wrap:wrap}
    .mini{margin-top:6px;border:0;background:none;color:var(--acc);font-size:12px;font-weight:600;cursor:pointer;padding:2px 0}
    footer{padding:12px 16px;border-top:1px solid var(--line);display:flex;flex-direction:column;gap:8px;background:var(--bg)}
    .btn{border:0;border-radius:10px;padding:10px 14px;font-size:13px;font-weight:650;cursor:pointer;background:var(--acc);color:var(--accfg)}
    .btn:disabled{opacity:.5;cursor:default} .btn.ghost{background:var(--soft);color:var(--fg);border:1px solid var(--line)}
    .hint{color:var(--mut);font-size:11px;text-align:center} .hint button{border:0;background:none;color:var(--mut);text-decoration:underline;cursor:pointer;font-size:11px}
    .msg{padding:10px 12px;border-radius:10px;background:var(--soft);border:1px solid var(--line)}
    .msg.err{background:var(--badbg);color:var(--bad);border-color:transparent}
    .msg.good{background:var(--okbg);color:var(--ok);border-color:transparent}
    label.chk{display:flex;gap:8px;align-items:center;color:var(--mut);font-size:12px}
    label.chk input{width:auto;margin:0}
    .spin{width:18px;height:18px;border:2px solid var(--line);border-top-color:var(--acc);border-radius:50%;animation:s .8s linear infinite;display:inline-block;vertical-align:middle;margin-right:8px}
    @keyframes s{to{transform:rotate(360deg)}}
  </style>
  <div class="card" role="dialog" aria-label="ApplyPilot">
    <header><div class="logo">A</div><div><h1>ApplyPilot</h1><div class="sub" id="sub" role="status" aria-live="polite">Fill this application</div></div>
      <button class="x" id="close" aria-label="Close">×</button></header>
    <div class="body" id="body"></div>
    <footer id="foot"></footer>
  </div>`;
  document.documentElement.appendChild(host);

  const $ = (id) => root.getElementById(id);
  const body = $("body"), foot = $("foot"), sub = $("sub");
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  let fields = [];

  const api = {
    toggle() { host.style.display = host.style.display === "none" ? "" : "none"; },
    close() { document.removeEventListener("keydown", onKey); host.remove(); delete window.__applypilot; },
  };
  const onKey = (e) => { if (e.key === "Escape" && e.isTrusted) api.close(); }; // a real key, not the scanner closing a dropdown
  document.addEventListener("keydown", onKey);
  $("close").onclick = () => api.close();
  window.__applypilot = api;

  function view(html, footHtml = "", subText = "") {
    body.innerHTML = html; foot.innerHTML = footHtml; if (subText) sub.textContent = subText;
  }

  async function start() {
    view(`<div class="msg"><span class="spin"></span>Checking your ApplyPilot app…</div>`);
    const res = await send("ping");
    if (res && res.ok) return begin();
    if (res && (res.error === "offline" || res.error === "reload")) return fail(res.message);
    setup(res && res.error === "token" ? res.message : "");
  }

  function setup(problem) {
    view(`<div class="msg">One-time setup. In your terminal run <b>uv run applypilot ext-token</b>, then paste the result on the ApplyPilot settings page (it opens in its own tab, so this website cannot see it).</div>
      ${problem ? `<div class="msg err">${esc(problem)}</div>` : ""}`,
      `<button class="btn" data-act="options">Open ApplyPilot settings</button><button class="btn ghost" data-act="retry">I saved it: continue</button>`, "Connect");
  }

  function fail(message) {
    view(`<div class="msg err">${esc(message)}</div>`, `<button class="btn" id="retry">Try again</button>`, "Not connected");
    $("retry").onclick = start;
  }

  let blocked = [];
  let learnOn = true;
  try { chrome.storage.local.get({ learn: true }).then((v) => { learnOn = v.learn !== false; }); } catch { /* storage unavailable */ }
  root.addEventListener("change", (e) => {
    if (e.target.id === "learn") { learnOn = e.target.checked; try { chrome.storage.local.set({ learn: learnOn }); } catch { /* ignore */ } }
  });

  async function begin() {
    view(`<div class="msg"><span class="spin"></span>Reading the form on this page…</div>`, "", "Scanning");
    const scanned = await send("scan");
    if (!scanned || !scanned.ok) return fail((scanned && (scanned.message || scanned.error)) || "Could not read this page.");
    blocked = scanned.blocked || [];
    fields = scanned.frames.flatMap((fr) => fr.fields.map((f) => ({ ...f, frameId: fr.frameId, uid: `${fr.frameId}:${f.id}` })));
    if (!fields.length) {
      return view(`<div class="msg">No form fields found here. Open the application form (some sites need you to click Apply first), then press Re-scan.</div>${blockedHtml()}`,
        `<button class="btn" data-act="rescan">Re-scan</button>`, "Nothing to fill");
    }
    sub.textContent = `Found ${fields.length} questions. Choosing answers…`;
    view(`<div class="msg"><span class="spin"></span>Matching ${fields.length} questions to your profile…</div>`);
    const res = await send("plan", {
      ...pageInfo(),
      fields: fields.map((f) => ({
        id: f.uid, label: f.label.slice(0, 500), type: f.type, required: f.required,
        options: f.options.slice(0, 300).map((o) => ({ label: o.label.slice(0, 300), value: String(o.value || "").slice(0, 300) })),
        section: f.section.slice(0, 200), section_n: Math.min(f.section_n, 50), current: f.current.slice(0, 2000),
        input_type: f.input_type.slice(0, 40), placeholder: f.placeholder.slice(0, 120),
      })),
    });
    if (!res || !res.ok) return fail((res && (res.message || res.error)) || "No answer from the app.");
    const byId = new Map(res.fields.map((p) => [p.id, p]));
    fields.forEach((f) => {
      const p = byId.get(f.uid) || {};
      Object.assign(f, {
        value: p.value || "", confidence: p.confidence || 0, flag: p.flag || "red", note: p.note || "", source: p.source || "none",
        sensitive: !!p.sensitive, kind: p.kind || "text", na: !!p.na, suggestion: p.suggestion || "", edited: false,
      });
    });
    review();
  }

  // ---------------------------------------------------------------- the review screen
  const MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  function pretty(f, v = f.value) {
    if (!v) return "";
    if (f.source === "page" && v === f.value) return v; // the page's own text, shown as the page has it
    if (f.kind === "bool") return v === "true" ? "Yes (ticked)" : "No (unticked)";
    if (f.kind === "month_part") return MON[+v - 1] || v;
    if (f.kind === "date") { const [y, m] = v.split("-"); return m ? `${MON[+m - 1]} ${y}` : y; }
    return v;
  }
  const readOnlyKind = (f) => f.kind !== "text" || f.type === "boolean";

  const bucket = (f) => {
    if (f.na) return "ok";
    if (f.type === "boolean" && !f.value) return f.required ? "bad" : "opt";
    if (f.value) return f.confidence >= 80 ? "ok" : "warn";
    return f.required ? "bad" : "opt";
  };

  function controlHtml(f) {
    if (f.na) return `<div class="val">Not needed</div>`;
    if (f.type === "boolean" && !f.value) return `<div class="note">Tick this one yourself: consent is always your choice.</div>`;
    if (readOnlyKind(f)) return `<div class="val">${esc(pretty(f))}</div>`;
    const v = esc(f.value);
    if (f.type === "textarea") return `<textarea data-id="${f.uid}" aria-label="${esc(f.label)}" rows="2">${v}</textarea>`;
    if (f.type === "single_select") return `<select data-id="${f.uid}" aria-label="${esc(f.label)}"><option value="">Choose…</option>${f.options.map((o) => `<option ${norm(o.label) === norm(f.value) ? "selected" : ""}>${esc(o.label)}</option>`).join("")}</select>`;
    if (f.type === "multi_select" && f.options.length) {
      const on = f.value.split(/;\s*/).map(norm);
      return `<div class="multi" role="group" aria-label="${esc(f.label)}" data-multi="${f.uid}">${f.options.map((o, i) => `<label class="chk"><input type="checkbox" data-i="${i}" ${on.includes(norm(o.label)) ? "checked" : ""}>${esc(o.label)}</label>`).join("")}</div>`;
    }
    if (f.type === "multi_select") return `<input data-id="${f.uid}" aria-label="${esc(f.label)}" value="${v}" placeholder="a; b">`;
    return `<input data-id="${f.uid}" aria-label="${esc(f.label)}" value="${v}">`;
  }

  function rowHtml(f) {
    const b = bucket(f);
    const confText = f.na ? "" : f.value ? (f.source === "page" ? "on page" : `${f.confidence}%`) : f.required ? "required" : "optional";
    const showAsk = (f.type === "textarea" || (f.type === "text" && !f.value && f.label.length > 40)) && !f.sensitive && !f.na && f.source !== "page" && !f.value;
    const acts = [
      showAsk ? `<button class="mini" data-act="ask" data-id="${f.uid}">Draft with AI</button>` : "",
      f.suggestion ? `<button class="mini" data-act="use" data-id="${f.uid}">Use ours: ${esc(pretty(f, f.suggestion)).slice(0, 40)}</button>` : "",
      !f.value && !f.na ? `<button class="mini" data-act="show" data-id="${f.uid}">Show on page</button>` : "",
    ].join("");
    return `<div class="row ${b}"><div class="lab"><span class="dot ${b}"></span><button type="button" class="t" data-act="show" data-id="${f.uid}" title="Show on the page">${esc(f.label)}${f.required ? " *" : ""}</button><span class="conf">${confText}</span></div>
      ${controlHtml(f)}${f.note ? `<div class="note">${esc(f.note)}</div>` : f.typeahead && f.value ? `<div class="note">Picks the matching suggestion from the site's own list.</div>` : ""}${acts ? `<div class="acts">${acts}</div>` : ""}</div>`;
  }

  function sectionHtml(title, list) {
    const n = (name) => list.filter((f) => bucket(f) === name).length;
    const needs = n("bad"), check = n("warn"), blank = n("opt");
    const order = ["bad", "warn", "opt", "ok"];
    const rows = [...list].sort((a, b) => order.indexOf(bucket(a)) - order.indexOf(bucket(b)));
    const badge = needs ? `<span class="badge bad">${needs} for you</span>` : check ? `<span class="badge warn">${check} to check</span>`
      : blank ? `<span class="badge opt">${blank} blank</span>` : `<span class="badge ok">Ready</span>`;
    return `<details class="sec" ${needs || check || blank ? "open" : ""}><summary>${esc(title || "This page")}${badge}</summary><div class="rows">${rows.map(rowHtml).join("")}</div></details>`;
  }

  const needsFill = (f) => {
    if (!f.value || f.value === f.current) return false;
    if (f.type === "boolean") return (f.value === "true") !== (f.current === "true");
    return true;
  };

  function review() {
    const order = [];
    fields.forEach((f) => { const k = f.section || "This page"; if (!order.includes(k)) order.push(k); });
    const count = (name) => fields.filter((f) => bucket(f) === name).length;
    const n = fields.filter(needsFill).length;
    view(`<div class="chips"><div class="chip c-ok"><b>${count("ok")}</b><span>Ready</span></div><div class="chip c-warn"><b>${count("warn")}</b><span>Check</span></div><div class="chip c-bad"><b>${count("bad")}</b><span>Yours</span></div></div>
      ${count("opt") ? `<div class="note" style="margin:0">${count("opt")} optional question${count("opt") > 1 ? "s are" : " is"} blank. Answer them if they matter for this job.</div>` : ""}
      ${order.map((k) => sectionHtml(k === "This page" ? "" : k, fields.filter((f) => (f.section || "This page") === k))).join("")}${blockedHtml()}`,
      `<label class="chk"><input type="checkbox" id="learn" ${learnOn ? "checked" : ""}>Learn from answers I type (kept on this computer)</label>
       <button class="btn" data-act="fill" id="fill" ${n ? "" : "disabled"}>${n ? `Fill ${n} field${n > 1 ? "s" : ""} on this page` : "Nothing left to fill"}</button>
       <div class="hint">Nothing is sent to the site. You attach your resume, solve any captcha and press Submit yourself.<br>
       <button data-act="rescan">Re-scan page</button> · <button data-act="harvest">Save my typed answers</button> · <button data-act="report">Copy scan report</button></div>`,
      "Review, then fill");
    body.querySelectorAll("[data-multi]").forEach((box) => {
      box.addEventListener("change", () => {
        const f = fields.find((x) => x.uid === box.dataset.multi);
        f.value = [...box.querySelectorAll("input:checked")].map((c) => f.options[+c.dataset.i].label).join("; ");
        f.edited = true; f.confidence = 100;
        const m = fields.filter(needsFill).length;
        $("fill").disabled = !m; $("fill").textContent = m ? `Fill ${m} field${m > 1 ? "s" : ""} on this page` : "Nothing left to fill";
      });
    });
    body.querySelectorAll("[data-id]").forEach((el) => {
      if (!/^(INPUT|SELECT|TEXTAREA)$/.test(el.tagName)) return;
      el.addEventListener("input", () => {
        const f = fields.find((x) => x.uid === el.dataset.id);
        f.value = el.value; f.edited = true; f.confidence = 100; f.suggestion = "";
        const m = fields.filter(needsFill).length;
        $("fill").disabled = !m; $("fill").textContent = m ? `Fill ${m} field${m > 1 ? "s" : ""} on this page` : "Nothing left to fill";
      });
    });
  }

  async function ask(id, btn) {
    const f = fields.find((x) => x.uid === id);
    btn.disabled = true; btn.textContent = "Drafting… (a few seconds, up to 30)";
    const res = await send("ai", { ...pageInfo(), question: f.label.slice(0, 500), instruction: "", description: jobText() });
    if (res && res.ok && res.text) { f.value = res.text; f.confidence = 70; f.note = "Written by AI from your profile. Read it before you submit."; return review(); }
    btn.disabled = false; btn.textContent = "Draft with AI";
    const n = document.createElement("div"); n.className = "note"; n.textContent = (res && (res.message || res.error)) || "No draft."; btn.after(n);
  }

  async function doFill() {
    let done = 0; const missed = [];
    const byFrame = new Map();
    for (const f of fields.filter(needsFill)) {
      const it = { id: f.id, value: f.value, kind: f.kind, color: f.confidence >= 80 ? "#059669" : "#d97706" };
      byFrame.set(f.frameId, [...(byFrame.get(f.frameId) || []), it]);
    }
    for (const [frameId, items] of byFrame) {
      const res = await send("fill", { frameId, items });
      const r = (res && res.ok && res.result) || { done: [], missed: items.map((i) => i.id) };
      done += r.done.length;
      r.missed.forEach((id) => missed.push(fields.find((f) => f.frameId === frameId && f.id === id)?.label || id));
    }
    const learn = root.getElementById("learn")?.checked ? fields.filter((f) => f.edited && f.value && f.type !== "textarea" && f.kind === "text") : [];
    for (const f of learn) send("learn", { ...pageInfo(), label: f.label.slice(0, 500), type: f.type, value: f.value.slice(0, 2000), options: f.options.slice(0, 300) });
    const todo = fields.filter((f) => bucket(f) === "bad").length;
    view(`<div class="msg good"><b>Filled ${done} field${done === 1 ? "" : "s"}.</b> Amber outlines mean check that answer.</div>
      ${missed.length ? `<div class="msg err">Could not set: ${esc(missed.slice(0, 5).join(", "))}. Fill them by hand.</div>` : ""}
      <div class="msg">${todo ? `${todo} still need you.` : "Nothing else is required."} Attach your resume, solve any captcha and press the site's own Submit button. If the form opened a new section, press Re-scan.</div>
      <div class="msg">Questions you answer yourself are remembered for next time when you submit${learnOn ? "" : " (learning is off)"}. See or delete them with <b>uv run applypilot learned</b>.</div>${blockedHtml()}`,
      `<button class="btn ghost" data-act="rescan">Re-scan (next step of the form)</button>`, "Filled");
  }

  // a form embedded from another site: Chrome only lets us read it when it is the page itself
  function blockedHtml() {
    if (!blocked.length) return "";
    return blocked.map((b) => `<div class="msg">The form on this page is embedded from <b>${esc(ago(b.origin))}</b>, which Chrome keeps separate.
      <button class="mini" data-act="open" data-src="${esc(b.src)}">Open the form on its own page</button>, then click the ApplyPilot icon again.</div>`).join("");
  }

  async function saveTyped() {
    sub.textContent = "Saving what you typed…";
    const res = await send("harvest-now");
    sub.textContent = !res || !res.ok ? "Could not save" : res.stored ? `Saved ${res.stored} new answer${res.stored > 1 ? "s" : ""} for next time` : "Nothing new to save";
  }

  function report() {
    const rows = fields.map((f) => ({ label: f.label, type: f.type, kind: f.kind, section: f.section, section_n: f.section_n, required: f.required, input_type: f.input_type, placeholder: f.placeholder, options: f.options.length, had_value: !!f.current, answered: !!f.value, confidence: f.confidence, source: f.source, dom: f.dom, frame: f.frameId }));
    navigator.clipboard.writeText(JSON.stringify({ host: location.hostname, fields: rows }, null, 1)).then(() => { sub.textContent = "Scan report copied (no answers included)"; });
  }

  root.addEventListener("click", (e) => {
    const t = e.target.closest("[data-act]");
    if (!t) return;
    const f = t.dataset.id ? fields.find((x) => x.uid === t.dataset.id) : null;
    switch (t.dataset.act) {
      case "rescan": begin(); break;
      case "fill": doFill(); break;
      case "ask": ask(t.dataset.id, t); break;
      case "show": if (f) send("show", { frameId: f.frameId, id: f.id }); break;
      case "open": if (/^https?:/.test(t.dataset.src)) location.href = t.dataset.src; break;
      case "use": if (f) { f.value = f.suggestion; f.suggestion = ""; f.source = "profile"; f.edited = false; f.confidence = 90; f.flag = "green"; f.note = "Using our answer instead of the page's."; review(); } break;
      case "report": report(); break;
      case "options": send("open-options"); break;
      case "retry": start(); break;
      case "harvest": saveTyped(); break;
    }
  });
  start();
})();

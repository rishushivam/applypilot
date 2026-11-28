// The only part that talks to your local ApplyPilot app, and the only part that reaches into
// frames. Nothing runs until you click the toolbar icon; then the panel opens on that tab only.
const DEFAULT_SERVER = "http://127.0.0.1:8787";

chrome.action.onClicked.addListener(async (tab) => {
  if (!tab.id || !/^https?:/.test(tab.url || "")) return;
  try {
    await chrome.scripting.executeScript({ target: { tabId: tab.id }, files: ["panel.js"] });
  } catch (e) {
    console.warn("ApplyPilot: cannot open on this page", e);
  }
});

async function call(path, body) {
  const { server, token } = await chrome.storage.local.get({ server: DEFAULT_SERVER, token: "" });
  if (!token) return { ok: false, error: "setup", message: "Paste your extension token first." };
  try {
    const res = await fetch(server + path, {
      method: body ? "POST" : "GET",
      headers: { Authorization: "Bearer " + token, ...(body ? { "Content-Type": "application/json" } : {}) },
      body: body ? JSON.stringify(body) : undefined,
    });
    if (res.status === 401) return { ok: false, error: "token", message: "The token was not accepted." };
    return await res.json();
  } catch {
    return { ok: false, error: "offline", message: "ApplyPilot is not running. Start it with: uv run applypilot run" };
  }
}

const origin = (u) => { try { return new URL(u).origin; } catch { return ""; } };

// Read the page and every frame we may enter. Frames from other sites that we have no permission
// for are reported as `blocked`, so the panel can offer to open that form on its own page.
async function scanTab(tabId) {
  try {
    await chrome.scripting.executeScript({ target: { tabId, allFrames: true }, files: ["scanner.js"] });
  } catch (e) {
    return { ok: false, error: "scan", message: "Chrome did not let ApplyPilot read this page." };
  }
  let results = [];
  try {
    results = await chrome.scripting.executeScript({
      target: { tabId, allFrames: true },
      func: () => (window.__apFrame ? window.__apFrame.scan() : null),
    });
  } catch (e) {
    return { ok: false, error: "scan", message: "Chrome did not let ApplyPilot read this page." };
  }
  const frames = results.filter((r) => r.result).map((r) => ({ frameId: r.frameId, ...r.result }));
  const readable = new Set(frames.map((f) => f.origin));
  const seen = new Set();
  const blocked = [];
  for (const fr of frames) {
    for (const src of fr.frames || []) {
      const o = origin(src);
      if (o && !readable.has(o) && !seen.has(o)) { seen.add(o); blocked.push({ src, origin: o }); }
    }
  }
  return { ok: true, frames, blocked };
}

// "Save my typed answers": read what you typed in every frame and keep it
async function harvestNow(tabId) {
  let results = [];
  try {
    results = await chrome.scripting.executeScript({ target: { tabId, allFrames: true }, func: () => (window.__apFrame ? window.__apFrame.typed() : []) });
  } catch { return { ok: false, error: "scan", message: "Chrome did not let ApplyPilot read this page." }; }
  const items = results.flatMap((r) => r.result || []);
  if (!items.length) return { ok: true, stored: 0, skipped: 0 };
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  const url = (tab && tab.url) || "";
  return call("/ext/harvest", { url: url.slice(0, 2000), title: ((tab && tab.title) || "").slice(0, 300), company: origin(url).replace(/^https?:\/\/(www\.)?/, "").slice(0, 200), items });
}

async function inFrame(tabId, frameId, func, args) {
  const [r] = await chrome.scripting.executeScript({ target: { tabId, frameIds: [frameId] }, func, args });
  return r ? r.result : null;
}

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  if (sender.id !== chrome.runtime.id) return false;
  const tabId = sender.tab && sender.tab.id;
  if (msg.type === "open-options") {
    chrome.runtime.openOptionsPage().then(() => reply({ ok: true }));
    return true;
  }
  if (msg.type === "harvest") {  // from a page you submitted: only if learning is on
    chrome.storage.local.get({ learn: true }).then(async ({ learn }) => {
      reply(learn ? await call("/ext/harvest", msg.payload) : { ok: true, stored: 0, off: true });
    });
    return true;
  }
  if (msg.type === "applied") {  // the user pressed Submit on a page they opened the panel on
    call("/ext/applied", msg.payload).then(reply);
    return true;
  }
  const routes = {
    ping: () => call("/ext/ping"),
    plan: () => call("/ext/plan", msg.payload),
    ai: () => call("/ext/ai", msg.payload),
    learn: () => call("/ext/learn", msg.payload),
    scan: () => scanTab(tabId),
    "harvest-now": () => harvestNow(tabId),
    fill: async () => ({ ok: true, result: await inFrame(tabId, msg.payload.frameId, (items) => window.__apFrame.fill(items), [msg.payload.items]) }),
    show: async () => ({ ok: true, shown: await inFrame(tabId, msg.payload.frameId, (id) => window.__apFrame.show(id), [msg.payload.id]) }),
  };
  if (!routes[msg.type] || (["scan", "fill", "show"].includes(msg.type) && !tabId)) return false;
  routes[msg.type]().then(reply).catch(() => reply({ ok: false, error: "frame", message: "That part of the page is no longer available." }));
  return true;
});

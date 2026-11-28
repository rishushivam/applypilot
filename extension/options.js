const $ = (id) => document.getElementById(id);
const say = (text, ok) => { $("msg").textContent = text; $("msg").className = ok ? "ok" : "bad"; };

chrome.storage.local.get({ token: "" }).then(({ token }) => { if (token) say("A token is saved. Paste a new one to replace it.", true); });

$("save").addEventListener("click", async () => {
  const token = $("token").value.trim();
  if (!token) return say("Paste the token first.", false);
  await chrome.storage.local.set({ token });
  say("Testing the connection…", true);
  const res = await chrome.runtime.sendMessage({ type: "ping" });
  if (res && res.ok) { $("token").value = ""; say("Connected. You can close this tab and click the ApplyPilot icon on a job form.", true); }
  else say((res && res.message) || "Could not reach ApplyPilot.", false);
});

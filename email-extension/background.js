// Self-update: the tracker serves a hash of email-extension/. When the files on disk change,
// reload so Chrome picks them up (an unpacked extension reloads from disk).
// storage.session survives service-worker restarts but is cleared by a reload.
const API = "http://127.0.0.1:8765";
// The tracker's per-install token (local_token.js, written by `jobs serve` on every start; not in git).
try {
  importScripts("local_token.js");
} catch {
  // handled below
}
if (!self.JOBS_API_TOKEN) {
  console.error("Outreach Email: local_token.js is missing. Run `uv run jobs serve` once, then reload this extension in chrome://extensions.");
}

async function checkForUpdate() {
  let version;
  try {
    version = (await (await fetch(`${API}/email-extension/version`, { headers: { "X-Jobs-Token": self.JOBS_API_TOKEN || "" } })).json()).version;
  } catch {
    return; // tracker offline
  }
  const { loadedVersion } = await chrome.storage.session.get("loadedVersion");
  if (!loadedVersion) await chrome.storage.session.set({ loadedVersion: version });
  else if (version !== loadedVersion) chrome.runtime.reload();
}

chrome.alarms.onAlarm.addListener((a) => a.name === "update" && checkForUpdate());
const schedule = () => chrome.alarms.create("update", { periodInMinutes: 1 });
chrome.runtime.onInstalled.addListener(schedule);
chrome.runtime.onStartup.addListener(schedule);
checkForUpdate();

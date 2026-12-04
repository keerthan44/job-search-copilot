// Delivers applications to the local tracker; queues them if it's offline.
// Also hosts the job runner (runner.js) and relays the filler's calls to the tracker.
const API = "http://127.0.0.1:8765";
// The tracker's per-install token (local_token.js, written by `jobs serve` on every start; not in git).
// Every call to the tracker sends it as X-Jobs-Token, or the tracker answers 401.
try {
  importScripts("local_token.js");
} catch {
  // handled below: JOBS_API_TOKEN stays unset
}
if (!self.JOBS_API_TOKEN) {
  console.error("Job Tracker: local_token.js is missing. Run `uv run jobs serve` once, then reload this extension in chrome://extensions.");
}

// Every fetch to the tracker goes through here: it adds the token, and JSON's content type to a body.
function trackerFetch(path, init = {}) {
  const headers = new Headers(init.headers || {});
  headers.set("X-Jobs-Token", self.JOBS_API_TOKEN || "");
  if (init.body != null && !headers.has("content-type")) headers.set("content-type", "application/json");
  return fetch(`${API}${path}`, { ...init, headers });
}
importScripts("runner.js", "pilot_budget.js", "profiles.js", "linkedin_send.js");
const QUEUE = "jsQueue";

async function post(data) {
  const r = await trackerFetch("/applications", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(data),
  });
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return r.json();
}

// Chrome stops an idle service worker after ~30 s, and a pending fetch doesn't count as
// activity. Answering a form takes Claude ~40 s or more, so ping an extension API meanwhile.
async function api(path, init) {
  const ping = setInterval(() => chrome.runtime.getPlatformInfo(), 20000);
  try {
    const r = await trackerFetch(path, init);
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    return r;
  } finally {
    clearInterval(ping);
  }
}

// A file for an upload field (only the cover letter for now), as base64 for the content script.
async function fileForPage(name) {
  if (name !== "cover_letter") throw new Error(`unknown file ${name}`);
  const r = await api("/files/cover_letter");
  const bytes = new Uint8Array(await r.arrayBuffer());
  let bin = "";
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  const filename = (r.headers.get("content-disposition") || "").match(/filename="?([^";]+)"?/)?.[1] || "cover_letter.pdf";
  return { ok: true, base64: btoa(bin), filename, mime: r.headers.get("content-type") || "application/pdf" };
}

// A form the runner opened (its own tab, or Easy Apply on the LinkedIn search) carries the search's
// location (India / United States), so salary answers follow where the role is based.
async function answersHint(data, tab) {
  const linkedin = /^https:\/\/www\.linkedin\.com\/jobs\//.test(tab?.url || "");
  const runner = tab?.id != null && (await runnerTabs())[tab.id];
  if (!linkedin && !runner) return data;
  return { ...data, search_location: (await searchFilters()).location };
}

async function pilotStep(data, tab) {
  // The per-job budget (pilot_budget.js): a bot check, an unchanged screen or a used-up budget is
  // answered here without asking the model.
  const job = tab?.id != null ? (await runnerTabs())[tab.id] : null;
  const key = `${tab?.id}:${job?.id || new URL(data.url || "about:blank").host}`;
  const gate = pilotGate((await pilotBudgets())[key], data, Date.now());
  if (!gate.call) {
    await savePilotBudget(key, gate.budget);
    return { ok: true, ...gate.answer };
  }
  await savePilotBudget(key, gate.budget);
  let screenshot = null;
  if (tab?.active) {
    screenshot = await chrome.tabs.captureVisibleTab(tab.windowId, { format: "jpeg", quality: 60 }).catch(() => null);
  }
  let out;
  try {
    const r = await api("/pilot/step", {
      method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ ...data, screenshot }),
    });
    out = await r.json();
  } catch (err) {
    await savePilotBudget(key, pilotAnswered(gate.budget, data, { action: "error", reason: String(err) }, Date.now()));
    throw err;
  }
  await savePilotBudget(key, pilotAnswered(gate.budget, data, out, Date.now()));
  return { ok: true, ...out };
}

// The Workday account step and its Slack pings (filler.js). The tracker refuses non-Workday hosts.
const WORKDAY_HOST_RE = /(^|\.)(myworkdayjobs|myworkdaysite|myworkday)\.com$/i;
async function workday(msg, sender) {
  const host = new URL(sender.url || sender.tab?.url || "about:blank").hostname;
  if (!WORKDAY_HOST_RE.test(host) && msg.type !== "workdayNotify") return { ok: false, error: "not a Workday site" };
  const json = (data) => ({ method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(data) });
  if (msg.type === "workdayPassword") {
    const r = await trackerFetch(`/workday/password?host=${encodeURIComponent(host)}`);
    return r.ok ? { ok: true, ...(await r.json()) } : { ok: false };
  }
  if (msg.type === "workdayVerifyLink") {
    const r = await api(`/workday/verify-link?host=${encodeURIComponent(host)}`);
    return { ok: true, ...(await r.json()) };
  }
  if (msg.type === "workdayAccount") await api("/workday/account", json({ host, ...msg.data }));
  if (msg.type === "workdayNotify") await api("/workday/notify", json({ host, ...msg.data }));
  if (msg.type === "workdayStep") await api("/workday/step", json({ host, ...msg.data }));
  return { ok: true };
}

function notify(title, message) {
  chrome.notifications.create({ type: "basic", iconUrl: "icon128.png", title, message });
}

async function enqueue(data) {
  const { [QUEUE]: queue = [] } = await chrome.storage.local.get(QUEUE);
  // Storage is capped at 10 MB, so queued reports keep the corrections but not the page HTML.
  const { html, ...rest } = data;
  queue.push(rest);
  await chrome.storage.local.set({ [QUEUE]: queue });
}

async function deliver(data) {
  try {
    const res = await post(data);
    notify(res.created ? "Application logged" : res.corrected ? "Application updated" : "Already tracked", `${res.company}${res.role ? " · " + res.role : ""}`);
    return { ok: true, ...res };
  } catch (err) {
    await enqueue(data);
    notify("Tracker offline", "Saved. It will be logged when the tracker is running.");
    return { ok: false, queued: true, error: String(err) };
  }
}

async function flush() {
  const { [QUEUE]: queue = [] } = await chrome.storage.local.get(QUEUE);
  if (!queue.length) return;
  const left = [];
  for (const item of queue) {
    try {
      await post(item);
    } catch {
      left.push(item);
    }
  }
  await chrome.storage.local.set({ [QUEUE]: left });
  if (left.length < queue.length) notify("Queued applications logged", `${queue.length - left.length} sent to the tracker`);
}

// A form the runner opened from a LinkedIn post: LinkedIn's company and
// role beat what the page parser finds, which often fails on a company's own site. Null for
// other tabs. {company, role, linkedin_url}
async function linkedInJob(tabId) {
  if (tabId == null) return null;
  const job = (await runnerTabs())[tabId];
  if (!job || !/^https:\/\/www\.linkedin\.com\/jobs\/view\/\d+/.test(job.url || "")) return null;
  return { company: job.company || null, role: job.role || null, linkedin_url: job.url };
}

function withLinkedIn(data, job) {
  if (!job || !data) return data;
  return { ...data, company: job.company || data.company, role: job.role || data.role, linkedin_url: job.linkedin_url };
}

// A detected submit waits here until the user says yes or not now in the popup.
// storage.session: it survives service-worker restarts but not a browser restart.
const DETECTED = "jsDetected";

async function onDetected(data, tabId) {
  await chrome.storage.session.set({ [DETECTED]: { ...data, tabId } });
  chrome.action.setBadgeText({ text: "1" });
  chrome.action.setBadgeBackgroundColor({ color: "#0b57d0" });
  try {
    await chrome.action.openPopup();
  } catch {
    // Chrome only opens it in a focused window; otherwise point the user at the icon.
    notify("Did you just apply?", `${data.company || "This job"}: click the Job Tracker icon to log it.`);
  }
}

// The popup's "Fill empty fields": add the filler to the tab (any site, not only the manifest's) and
// have every frame answer its empty fields now. {ok, fields, filled, asked, offline}
async function fillNow(tabId) {
  await chrome.scripting.executeScript({ target: { tabId }, func: () => 1 }); // throws on pages Chrome keeps extensions out of
  await injectFiller(tabId);
  const frames = await chrome.scripting.executeScript({
    target: { tabId, allFrames: true },
    func: () => globalThis.jsFiller?.fillNow?.() ?? null,
  });
  const out = { ok: true, fields: 0, filled: 0, asked: 0, offline: false };
  for (const { result } of frames) {
    if (!result) continue;
    out.fields += result.fields || 0;
    out.filled += result.filled || 0;
    out.asked += result.asked || 0;
    out.offline ||= !!result.offline;
  }
  return out;
}

async function clearDetected() {
  await chrome.storage.session.remove(DETECTED);
  chrome.action.setBadgeText({ text: "" });
}

// Messages only the popup sends. A content script (sender.url is the page, not this extension) could name any tab, or log or
// dismiss an application, so these are ignored when one comes from a page.
const POPUP_ONLY = new Set(["linkedInJob", "dismiss", "applied", "fillNow"]);

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (sender.id !== chrome.runtime.id) return;
  if (POPUP_ONLY.has(msg?.type) && !(sender.url || "").startsWith(chrome.runtime.getURL(""))) {
    console.warn(`Job Tracker: ignored "${msg.type}" from a page (${sender.url || "unknown"}); only the popup sends it`);
    return;
  }
  if (msg.type === "detected") {
    const tabId = sender.tab?.id;
    linkedInJob(tabId).then((job) => {
      const data = withLinkedIn(msg.data, job);
      // An Easy Apply submit is logged straight away, without asking.
      if (data?.auto) deliver(data);
      else onDetected(data, tabId);
      runnerApplied(tabId);
    });
    return;
  }
  if (msg.type === "linkedInJob") {
    linkedInJob(msg.tabId).then(sendResponse, () => sendResponse(null));
    return true;
  }
  if (["runner", "runnerWhoAmI", "runnerResult", "runnerFilled", "runnerApplying"].includes(msg.type)) {
    runnerMessage(msg, sender).then(sendResponse, (err) => sendResponse({ error: String(err) }));
    return true;
  }
  if (msg.type === "issue") {
    api("/issues", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(msg.data) })
      .then(() => sendResponse({ ok: true }), () => sendResponse({ ok: false }));
    return true;
  }
  if (msg.type === "dismiss") {
    clearDetected().then(() => sendResponse({ ok: true }));
    return true;
  }
  if (msg.type === "applied") {
    if (msg.fromDetected) clearDetected();
    deliver(msg.data).then(sendResponse);
    return true;
  }
  if (msg.type === "answers") {
    answersHint(msg.data, sender.tab)
      .then((data) => api("/answers", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(data) }))
      .then(async (r) => sendResponse({ ok: true, ...(await r.json()) }))
      .catch((err) => sendResponse({ ok: false, error: String(err) }));
    return true;
  }
  if (msg.type === "fillNow") {
    fillNow(msg.tabId).then(sendResponse, (err) => sendResponse({ ok: false, error: String(err) }));
    return true;
  }
  if (msg.type === "pilotStep") {
    // Claude's next step from a job page to its form (jobsearch/page_pilot.py), with a screenshot
    // when the tab is the one showing in its window (a runner tab in its own window always is).
    pilotStep(msg.data, sender.tab).then(sendResponse, (err) => sendResponse({ ok: false, error: String(err) }));
    return true;
  }
  if (msg.type === "simplify") {
    // Simplify's panel lives in the top frame; a form in an iframe asks it through here.
    chrome.tabs.sendMessage(sender.tab.id, msg, { frameId: 0 })
      .then((res) => sendResponse(res || { state: "absent" }), () => sendResponse({ state: "absent" }));
    return true;
  }
  if (["workdayPassword", "workdayAccount", "workdayVerifyLink", "workdayNotify", "workdayStep"].includes(msg.type)) {
    // The Workday host is the sender tab's, not the page's say: the password only goes to a Workday site.
    workday(msg, sender).then(sendResponse, (err) => sendResponse({ ok: false, error: String(err) }));
    return true;
  }
  if (msg.type === "slackAnswers") {
    api(`/answers/slack?url=${encodeURIComponent(msg.url)}`)
      .then(async (r) => sendResponse({ ok: true, ...(await r.json()) }))
      .catch(() => sendResponse({ ok: false }));
    return true;
  }
  if (msg.type === "file") {
    fileForPage(msg.name).then(sendResponse, (err) => sendResponse({ ok: false, error: String(err) }));
    return true;
  }
  if (msg.type === "saveLater") { // the popup's "Save for later"
    trackerFetch("/saved", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(msg.data) })
      .then(async (r) => {
        const out = await r.json().catch(() => ({}));
        sendResponse(r.ok ? { ok: true, ...out } : { ok: false, error: typeof out.detail === "string" ? out.detail : `HTTP ${r.status}` });
      })
      .catch(() => sendResponse({ ok: false }));
    return true;
  }
  if (msg.type === "today") { // the popup's "Applied today" line
    trackerFetch("/applications/today")
      .then(async (r) => sendResponse(r.ok ? { ok: true, ...(await r.json()) } : { ok: false }))
      .catch(() => sendResponse({ ok: false }));
    return true;
  }
  if (msg.type === "health") {
    trackerFetch("/health")
      .then((r) => sendResponse({ ok: r.ok }))
      .catch(() => sendResponse({ ok: false }));
    chrome.storage.local.get(QUEUE).then(({ [QUEUE]: q = [] }) => q.length && flush());
    return true;
  }
});

// Self-update: the tracker serves a hash of extension/. When the files on disk change,
// reload so Chrome picks them up (an unpacked extension reloads from disk).
// storage.session survives service-worker restarts but is cleared by a reload.
async function checkForUpdate() {
  let version;
  try {
    version = (await (await trackerFetch("/extension/version")).json()).version;
  } catch {
    return; // tracker offline
  }
  const { loadedVersion } = await chrome.storage.session.get("loadedVersion");
  if (!loadedVersion) await chrome.storage.session.set({ loadedVersion: version });
  else if (version !== loadedVersion) chrome.runtime.reload();
}

chrome.alarms.onAlarm.addListener((a) => {
  if (a.name !== "flush") return;
  flush();
  checkForUpdate();
});
const schedule = () => chrome.alarms.create("flush", { periodInMinutes: 1 });
chrome.runtime.onInstalled.addListener(schedule);
chrome.runtime.onStartup.addListener(schedule);
checkForUpdate();

// Manual fallback: log the current tab as an application (for sites the content script misses).
const $ = (id) => document.getElementById(id);
let page = { url: "", ats: null, tabId: null, seen: {} };
let detected = false; // the popup was opened for a submit the content script detected
let busy = false;

// Clear first so a repeated message is still announced by screen readers.
function setStatus(msg, kind, id = "status") {
  const el = $(id);
  el.textContent = "";
  el.className = `status ${kind || ""}`;
  setTimeout(() => (el.textContent = msg), 50);
}
// The runner's messages: in the tabbed layout #status is on This page, hidden while Runner is open.
const runnerStatusId = () => ($("runner-status") ? "runner-status" : "status");

// Add or remove one id in Company's aria-describedby, keeping the others.
function describeCompany(id, on) {
  const company = $("company");
  const ids = new Set((company.getAttribute("aria-describedby") || "").split(" ").filter(Boolean));
  on ? ids.add(id) : ids.delete(id);
  if (ids.size) company.setAttribute("aria-describedby", [...ids].join(" "));
  else company.removeAttribute("aria-describedby");
}

function setCompanyError(show) {
  $("company").setAttribute("aria-invalid", String(show));
  $("company-error").hidden = !show;
  // Only reference the error while it is shown, so it isn't read as a description beforehand.
  describeCompany("company-error", show);
}

// The LinkedIn post this tab's form came from (the runner opened it): its company and role are
// in the fields, and the post is linked under them. Hidden for other tabs.
function showLinkedIn(job) {
  page.linkedin_url = job?.linkedin_url || null;
  $("linkedin").hidden = !page.linkedin_url;
  if (!page.linkedin_url) return;
  const link = $("linkedin-link");
  link.href = page.linkedin_url;
  link.textContent = [job.role, job.company].filter(Boolean).join(" at ") || "the LinkedIn post";
}

// LinkedIn's {company, role, linkedin_url} for a tab the runner opened from a LinkedIn post, else null.
async function linkedInJob(tabId) {
  try {
    return (await chrome.runtime.sendMessage({ type: "linkedInJob", tabId })) || null;
  } catch {
    return null;
  }
}

// A detected submit has the posting's details from before submitting, which beat
// whatever the thank-you page shows now.
function showDetected(d) {
  detected = true;
  page = {
    url: d.url, ats: d.ats, tabId: d.tabId, seen: { company: d.company || null, role: d.role || null },
    answers: d.answers || [], fields: d.fields || [], description: d.description || null,
  };
  $("company").value = d.company || "";
  $("role").value = d.role || "";
  $("url").textContent = d.url;
  showLinkedIn(d.linkedin_url ? d : null);
  $("detected").textContent = `You just applied${d.company ? ` to ${d.company}` : ""}. Add it to your tracker? Check the company and role below before adding.`;
  $("detected").hidden = false;
  $("dismiss-btn").hidden = false;
  globalThis.jsShowTab?.("page"); // the tabbed layout: the question is on This page
  // Focus starts on Company, so it carries the reason the popup opened.
  describeCompany("detected", true);
}

// {company, role, ats} from a tab as it is now; a page still loading gets one more look.
async function readTab(tab, retry = true) {
  try {
    await chrome.scripting.executeScript({ target: { tabId: tab.id }, files: ["extract.js"] });
    const [{ result }] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: () => globalThis.jsExtract() });
    if (!result?.company && retry) {
      await new Promise((r) => setTimeout(r, 1500));
      return readTab(tab, false);
    }
    return result || {};
  } catch {
    // Restricted page (chrome://, web store): fall back to the tab title.
    return { role: tab.title };
  }
}

// The filler's record of the form in a tab (every frame; the form may be in an iframe):
// {answers, fields, description}, or nothing where the filler isn't running.
async function formRecord(tabId) {
  try {
    const frames = await chrome.scripting.executeScript({
      target: { tabId, allFrames: true },
      func: () => globalThis.jsFiller && {
        answers: globalThis.jsFiller.answers(), fields: globalThis.jsFiller.fields(), description: globalThis.jsFiller.description(),
      },
    });
    const out = { answers: [], fields: [], description: null };
    for (const { result } of frames) {
      if (!result) continue;
      out.answers.push(...result.answers);
      out.fields.push(...result.fields);
      if (!out.description || (result.description || "").length > out.description.length) out.description = result.description;
    }
    return out;
  } catch {
    return {};
  }
}

async function readActiveTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  page = { url: tab.url, ats: null, tabId: tab.id, seen: {} };
  const [read, job] = await Promise.all([readTab(tab), linkedInJob(tab.id)]);
  // A form opened from a LinkedIn post: LinkedIn's company and role beat the page parser's.
  const found = job ? { ...read, company: job.company || read.company, role: job.role || read.role } : read;
  showLinkedIn(job);
  page.ats = found.ats || null;
  page.seen = { company: found.company || null, role: found.role || null };
  $("company").value = found.company || "";
  $("role").value = found.role || "";
  $("url").textContent = page.url;
  return found;
}

async function loadPage() {
  const { jsDetected } = await chrome.storage.session.get("jsDetected");
  if (jsDetected) return showDetected(jsDetected);
  await readActiveTab();
}

// Re-read the open tab: for a page that finished loading after the popup opened, or a submit
// detected earlier that isn't the job on screen now (it stays queued; the badge still shows it).
$("refresh-btn").addEventListener("click", async () => {
  if (busy) return;
  if (detected) {
    detected = false;
    $("detected").hidden = true;
    $("dismiss-btn").hidden = true;
    describeCompany("detected", false);
  }
  setCompanyError(false);
  setStatus("Reading this page again…");
  const found = await readActiveTab();
  setStatus(found.company
    ? `Updated from ${page.linkedin_url ? "the LinkedIn post" : "this page"}. Company: ${found.company}. Role: ${found.role || "not found"}.`
    : "Error: couldn't find the company on this page. Type it in.", found.company ? "ok" : "err");
});

function checkServer() {
  chrome.runtime.sendMessage({ type: "health" }, (res) => {
    $("server").textContent = res?.ok ? "Tracker is running." : "Tracker is offline. Entries will be queued.";
  });
}

// Applied today, Easy Apply and company sites counted apart. Hidden while the tracker is offline.
function loadToday() {
  const el = $("applied-today");
  if (!el) return;
  chrome.runtime.sendMessage({ type: "today" }, (res) => {
    if (chrome.runtime.lastError || !res?.ok) return void (el.hidden = true);
    el.textContent = `Applied today: ${res.easy} Easy Apply, ${res.other} company site${res.other === 1 ? "" : "s"}.`;
    el.hidden = false;
  });
}

$("company").addEventListener("input", (e) => {
  if (e.target.value.trim()) setCompanyError(false);
});

// The page as it is now, for the nightly fix review. Null on restricted pages.
async function pageHtml() {
  try {
    const [{ result }] = await chrome.scripting.executeScript({
      target: { tabId: page.tabId },
      func: () => document.documentElement.outerHTML,
    });
    return result;
  } catch {
    return null;
  }
}

$("log-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (busy) return;
  const company = $("company");
  if (!company.value.trim()) {
    setCompanyError(true);
    // Focus may already be on the field, so announce the error through the live region too.
    setStatus("Error: enter the company name.", "err");
    company.focus();
    return;
  }
  setCompanyError(false);

  // aria-disabled instead of disabled keeps focus on the button while logging.
  const btn = $("log-btn");
  busy = true;
  btn.setAttribute("aria-disabled", "true");
  btn.textContent = "Logging…";
  setStatus("Logging…");
  const data = {
    url: page.url,
    ats: page.ats,
    company: company.value.trim(),
    role: $("role").value.trim() || null,
    submitted_at: new Date().toISOString(),
    manual: true,
    report: $("report").checked,
    seen: page.seen,
    answers: page.answers || [],
    fields: page.fields || [],
    description: page.description || null,
    linkedin_url: page.linkedin_url || null,
  };
  // Logged by hand (no submit detected): read the form's record from the tab now.
  if (!detected && !data.fields.length) Object.assign(data, await formRecord(page.tabId));
  if (data.report) data.html = await pageHtml();
  chrome.runtime.sendMessage({ type: "applied", data, fromDetected: detected }, (res) => {
    busy = false;
    btn.removeAttribute("aria-disabled");
    btn.textContent = "Log this application";
    const fix = data.report ? " Saved for a fix." : "";
    const kind = res?.ok ? "ok" : "err";
    const msg = res?.ok
      ? (res.created ? `Added ${res.company} to your tracker.`
        : res.corrected ? `Updated it in your tracker to ${res.company}${res.role ? `, ${res.role}` : ""}.`
        : `${res.company} is already in your tracker.`) + fix
      : "Tracker offline. Saved, and it will be added later.";
    setStatus(`${msg} Closing in ${CLOSE_SECONDS} seconds. Press any key or click to keep it open.`, kind);
    autoClose(msg, kind);
    if (res?.ok) $("report").checked = false;
    if (res?.ok) loadToday();
    // Logged or queued either way, so the "did you just apply" prompt is answered.
    if (detected) {
      detected = false;
      $("detected").hidden = true;
      $("dismiss-btn").hidden = true;
      describeCompany("detected", false);
    }
  });
});

// Save for later: keep this job on the tracker's /saved list to apply to by hand. Company
// is optional here (the link is what's saved). The popup stays open; the result is announced.
const saveLaterBtn = $("save-later-btn");
if (saveLaterBtn) saveLaterBtn.addEventListener("click", () => {
  if (busy) return;
  if (!/^https?:/i.test(page.url || "")) {
    setStatus("Error: this tab isn't a web page, so there's no job link to save.", "err");
    return;
  }
  busy = true;
  saveLaterBtn.setAttribute("aria-disabled", "true");
  saveLaterBtn.textContent = "Saving…";
  setStatus("Saving for later…");
  const data = {
    url: page.url,
    company: $("company").value.trim() || null,
    role: $("role").value.trim() || null,
  };
  chrome.runtime.sendMessage({ type: "saveLater", data }, (res) => {
    busy = false;
    saveLaterBtn.removeAttribute("aria-disabled");
    saveLaterBtn.textContent = "Save for later";
    if (chrome.runtime.lastError || !res?.ok) {
      setStatus(`Error: couldn't save it${res?.error ? ` (${res.error})` : ""}. Is the tracker running?`, "err");
      return;
    }
    const job = res.job || {};
    const name = [job.role, job.company].filter(Boolean).join(" at ") || "this job";
    setStatus(res.outcome === "already_applied" ? `You've already applied to ${name}.`
      : res.outcome === "updated" ? `${name} was already saved. Updated it.`
      : `Saved ${name} for later. It's on the tracker's Saved page.`, res.outcome === "already_applied" ? "" : "ok");
  });
});

// After logging, close by itself. Any key or click in the popup keeps it open,
// so the timeout never cuts off someone still reading or working in it.
// 20s: enough to hear the result with a screen reader and to act on it (WCAG 2.2.1).
const CLOSE_SECONDS = 20;
let closeTimer = null;
let doneStatus = null; // the result message, re-shown without the countdown if kept open

function autoClose(msg, kind) {
  doneStatus = [msg, kind];
  closeTimer = setTimeout(() => window.close(), CLOSE_SECONDS * 1000);
}

function keepOpen() {
  if (!closeTimer) return;
  clearTimeout(closeTimer);
  closeTimer = null;
  setStatus(`${doneStatus[0]} Staying open.`, doneStatus[1]);
}
document.addEventListener("keydown", keepOpen);
document.addEventListener("pointerdown", keepOpen);
// Screen readers in browse mode send a click with no key or pointer event.
document.addEventListener("click", keepOpen);
document.addEventListener("focusin", keepOpen);

$("dismiss-btn").addEventListener("click", () => {
  chrome.runtime.sendMessage({ type: "dismiss" }, () => window.close());
});

// ---- the LinkedIn runner -----------------------------------------------------------------
let runnerRunning = null; // unknown until the first state arrives
let runnerBusy = false;

function showRunner(st) {
  runnerRunning = !!st.running;
  const btn = $("runner-btn");
  btn.textContent = st.running ? "Stop finding jobs" : "Start finding jobs";
  btn.removeAttribute("aria-disabled");
  const today = `${st.openedToday || 0} opened today${st.filling ? `, ${st.filling} filling` : ""}.`;
  let info = st.running ? `Running. ${today}` : `Stopped. ${today}`;
  if (st.note && st.note !== "Stopped.") info += ` ${st.note}`;
  // A clock time doesn't go stale while the popup stays open, unlike "in N seconds".
  if (st.running && st.nextAt) {
    info += ` Next step at ${new Date(st.nextAt).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}.`;
  }
  $("runner-info").textContent = info;
  globalThis.jsRunnerShown?.(st); // the tabbed layout's Runner dot (popup-ui.js)
}

function runnerUnreachable() {
  $("runner-info").textContent =
    "Couldn't get the runner's status. Reload the extension at chrome://extensions, then open this again.";
}

function loadRunner() {
  // A broken background worker never answers: don't sit on "Checking…" forever.
  const timer = setTimeout(() => runnerRunning === null && runnerUnreachable(), 5000);
  chrome.runtime.sendMessage({ type: "runner", action: "state" }, (st) => {
    clearTimeout(timer);
    if (chrome.runtime.lastError || !st || st.error) return runnerUnreachable();
    showRunner(st);
  });
}

$("runner-btn").addEventListener("click", () => {
  if (runnerBusy) return;
  if (runnerRunning === null) return loadRunner(); // status unknown: ask again rather than ignore the click
  const start = !runnerRunning;
  runnerBusy = true;
  $("runner-btn").setAttribute("aria-disabled", "true");
  chrome.runtime.sendMessage({ type: "runner", action: start ? "start" : "stop" }, (st) => {
    runnerBusy = false;
    $("runner-btn").removeAttribute("aria-disabled");
    if (chrome.runtime.lastError || !st || st.error) {
      runnerUnreachable();
      return setStatus("Error: couldn't reach the runner. Is the tracker running?", "err", runnerStatusId());
    }
    showRunner(st);
    const started = $("easy-only").checked
      ? "Started, Easy Apply only. Company-site jobs are saved for when you untick it."
      : 'Started. Easy Apply jobs are applied to in the search tab. Company-site jobs open in the "Jobs" tab group, filled in for you to check and submit.';
    setStatus(start ? started : "Stopped. No more jobs will open.", "ok", runnerStatusId());
  });
});
loadRunner();

// ---- what the runner searches for: words, location, workplace and job types --------------------------
// Saved in the extension; the runner reads them at each search. Only change events (leaving the
// box, picking an option) speak, so typing and arrowing through the list aren't announced.
const WORKPLACE = ["wt-remote", "wt-hybrid", "wt-in-person"];
let searchDefaults = [];
let saveTimer = null;
let locationTimer = null;

const searchLines = () => $("searches").value.split("\n").map((t) => t.trim()).filter(Boolean);
const runnerAsk = (msg) => new Promise((resolve) => chrome.runtime.sendMessage({ type: "runner", ...msg }, (r) => resolve(chrome.runtime.lastError ? null : r)));
// Cleared first, so the same message said twice is still announced.
const say = (text) => {
  const el = $("searches-status");
  el.textContent = "";
  setTimeout(() => (el.textContent = text), 50);
};

function filtersText() {
  const kinds = WORKPLACE.filter((id) => $(id).checked).map((id) => $(id).value);
  const type = $("jt-contract").checked ? ", contract jobs only" : "";
  const mode = $("easy-only").checked ? ", Easy Apply only" : "";
  const ats = $("ats-queue").checked ? " ATS queue jobs open too." : " ATS queue jobs are not opened.";
  return `Searching ${$("location").value}, ${kinds.length ? kinds.join(", ") : "every workplace type"}${type}${mode}.${ats}`;
}

async function saveSearches() {
  clearTimeout(saveTimer);
  return runnerAsk({ action: "setSearches", searches: searchLines() });
}

function saveFilters() {
  const workplace = WORKPLACE.filter((id) => $(id).checked).map((id) => $(id).value);
  return runnerAsk({ action: "setFilters", location: $("location").value, workplace, contract: $("jt-contract").checked, easyOnly: $("easy-only").checked, atsQueue: $("ats-queue").checked });
}

$("searches").addEventListener("input", () => {
  say("");
  clearTimeout(saveTimer);
  saveTimer = setTimeout(saveSearches, 600);
});
$("searches").addEventListener("change", async () => {
  // The popup closes when it loses focus, so save now rather than after the pause.
  await saveSearches();
  const n = searchLines().length;
  if (!n) {
    $("searches").value = searchDefaults.join("\n");
    return say("No searches left. The default ones are back in the box.");
  }
  say(`Saved ${n} search${n === 1 ? "" : "es"}.`);
});
$("location").addEventListener("change", () => {
  saveFilters();
  clearTimeout(locationTimer);
  locationTimer = setTimeout(() => say(filtersText()), 500);
});
for (const id of [...WORKPLACE, "jt-contract", "easy-only", "ats-queue"]) {
  $(id).addEventListener("change", () => {
    saveFilters();
    say(filtersText());
  });
}

runnerAsk({ action: "searches" }).then((r) => {
  if (!r || r.error) return;
  searchDefaults = r.defaults || [];
  if (document.activeElement !== $("searches")) $("searches").value = (r.searches || []).join("\n");
  $("location").value = r.location;
  for (const id of WORKPLACE) $(id).checked = (r.workplace || []).includes($(id).value);
  $("jt-contract").checked = !!r.contract;
  $("easy-only").checked = !!r.easyOnly;
  $("ats-queue").checked = r.atsQueue !== false;
  globalThis.jsSearchLoaded?.();
});

// Start on Company so the pre-filled values are checked before logging.
loadPage()
  .catch(() => {})
  .finally(() => (globalThis.jsStartFocus ? globalThis.jsStartFocus() : $("company").focus()));
checkServer();
loadToday();

// ---- "Fill empty fields": answer what Simplify (or the automatic fill) left empty on this page ----
let fillBusy = false;
$("fill-btn").addEventListener("click", async () => {
  if (fillBusy) return; // aria-disabled keeps focus on the button, so the guard is here
  const btn = $("fill-btn");
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab) return;
  fillBusy = true;
  btn.setAttribute("aria-disabled", "true");
  btn.textContent = "Filling…";
  setStatus("Filling the empty fields. Simplify gets to finish first.");
  chrome.runtime.sendMessage({ type: "fillNow", tabId: tab.id }, (res) => {
    fillBusy = false;
    btn.removeAttribute("aria-disabled");
    btn.textContent = "Fill empty fields";
    if (!res?.ok) return setStatus("Error: Chrome doesn't let extensions fill this page.", "err");
    if (res.offline) return setStatus("Error: the tracker isn't running, so nothing was filled. Start it with jobs serve.", "err");
    if (!res.fields) return setStatus("No empty fields on this page.", "ok");
    const asked = res.asked ? ` Asked you ${res.asked} in Slack.` : "";
    setStatus(`Filled ${res.filled} of ${res.fields} empty fields.${asked} Check the answers marked "Filled by Job Tracker".`, "ok");
  });
});

// ---- scheduled start: a date and time, a random delay, optionally every day (runner.js) -------
const two = (n) => String(n).padStart(2, "0");
const toLocalInput = (ms) => {
  const d = new Date(ms);
  return `${d.getFullYear()}-${two(d.getMonth() + 1)}-${two(d.getDate())}T${two(d.getHours())}:${two(d.getMinutes())}`;
};
const whenText = (ms) => new Date(ms).toLocaleString([], { weekday: "short", day: "numeric", month: "short", hour: "numeric", minute: "2-digit" });

function scheduleStatus(text, kind) {
  const el = $("schedule-status");
  el.textContent = "";
  el.className = `hint schedule-status${kind === "err" ? " err" : ""}`;
  setTimeout(() => (el.textContent = text), 50); // cleared first, so a repeated message is announced again
}

function scheduleError(id, text) {
  const input = $(id);
  const err = $(`${id}-error`);
  if (text) {
    input.setAttribute("aria-invalid", "true");
    err.textContent = text;
    err.hidden = false;
  } else {
    input.removeAttribute("aria-invalid");
    err.textContent = "";
    err.hidden = true;
  }
}

function showSchedule(sched) {
  $("schedule-clear").hidden = !sched;
  if (!sched) return scheduleStatus("No automatic start set.");
  $("schedule-at").value = toLocalInput(sched.at);
  $("schedule-jitter").value = String(sched.jitter ?? 0);
  $("schedule-daily").checked = !!sched.daily;
  const last = sched.last ? ` Last time: ${sched.last.result}` : "";
  if (!sched.nextAt) return scheduleStatus(`No start planned.${last}`);
  const repeat = sched.daily ? " Repeats every day at about this time." : "";
  scheduleStatus(`Next automatic start: ${whenText(sched.nextAt)}.${repeat}${last}`);
}

runnerAsk({ action: "getSchedule" }).then((r) => (r ? showSchedule(r.schedule) : scheduleStatus("Couldn't read the schedule.", "err")));

$("schedule-save").addEventListener("click", async () => {
  const atValue = $("schedule-at").value;
  const jitterValue = $("schedule-jitter").value.trim();
  const jitter = Number(jitterValue === "" ? 0 : jitterValue);
  const atError = atValue ? "" : "Enter the date and time to start.";
  const jitterError = Number.isInteger(jitter) && jitter >= 0 && jitter <= 120 ? "" : "Enter whole minutes from 0 to 120.";
  scheduleError("schedule-at", atError);
  scheduleError("schedule-jitter", jitterError);
  if (atError || jitterError) {
    scheduleStatus("The schedule wasn't saved. Fix the field marked above.", "err");
    return $(atError ? "schedule-at" : "schedule-jitter").focus();
  }
  const r = await runnerAsk({ action: "setSchedule", at: new Date(atValue).getTime(), jitter, daily: $("schedule-daily").checked });
  if (!r) return scheduleStatus("Error: couldn't reach the runner. Reload the extension and try again.", "err");
  if (r.error) {
    scheduleError("schedule-at", r.error);
    scheduleStatus("The schedule wasn't saved. Fix the field marked above.", "err");
    return $("schedule-at").focus();
  }
  showSchedule(r.schedule);
});

$("schedule-clear").addEventListener("click", async () => {
  const r = await runnerAsk({ action: "clearSchedule" });
  if (!r) return scheduleStatus("Error: couldn't reach the runner. Reload the extension and try again.", "err");
  showSchedule(null);
  scheduleStatus("Schedule cleared. It won't start automatically.");
  $("schedule-save").focus(); // the Clear button is gone
});

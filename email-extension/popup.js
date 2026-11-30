// Outreach Email: insert the first email (an A/B version and a subject) into the Gmail email being
// written; the tracker finds it in Sent once you send it and saves the follow-ups as Gmail drafts
// (jobsearch/outreach.py). "Log" logs any other sent email by hand. Nothing here sends email.
const API = "http://127.0.0.1:8765";
const $ = (id) => document.getElementById(id);
let tabId = null;
let onGmail = false;
let versions = []; // Email Templates rows of kind "first"
let subjects = []; // [{subject, sent, rate}] from the Subjects tab, least used first
let myName = "";
let busy = false;

// Clear first so a repeated message is still announced by screen readers.
function setStatus(msg, kind) {
  const el = $("status");
  el.textContent = "";
  el.className = `status ${kind || ""}`;
  setTimeout(() => (el.textContent = msg), 50);
}

// The tracker's per-install token, from local_token.js (written by `jobs serve`; not in git). Read as
// text rather than run, so popup.html needs no extra script tag.
let tokenPromise = null;
function apiToken() {
  tokenPromise ||= fetch(chrome.runtime.getURL("local_token.js"))
    .then((r) => (r.ok ? r.text() : ""))
    .then((js) => js.match(/JOBS_API_TOKEN\s*=\s*"([^"]+)"/)?.[1] || "")
    .catch(() => "")
    .then((token) => {
      if (!token) console.error("Outreach Email: local_token.js is missing. Run `uv run jobs serve` once, then reload this extension in chrome://extensions.");
      return token;
    });
  return tokenPromise;
}

async function tracker(path, body) {
  try {
    const headers = { "X-Jobs-Token": await apiToken() };
    if (body) headers["content-type"] = "application/json";
    const r = await fetch(`${API}${path}`, body
      ? { method: "POST", headers, body: JSON.stringify(body) } : { headers });
    return { ok: r.ok, status: r.status, data: await r.json().catch(() => null) };
  } catch {
    return { ok: false, status: 0, data: null };
  }
}
const trackerError = (res) =>
  res.status === 0 ? "the tracker isn't running (jobs serve)" : (res.data && res.data.detail) || `error ${res.status}`;

// ---- run inside the Gmail tab -------------------------------------------------------------------
// The first recipient of the email being written: {email, name}, or null.
function recipientInGmail() {
  // Gmail marks a compose body with g_editable. The one last clicked in, else the last one open.
  // (Each function here is injected on its own, so this is repeated rather than shared.)
  const BODY = '[g_editable="true"], div[aria-label="Message Body"][contenteditable="true"]';
  const bodies = [...document.querySelectorAll(BODY)].filter((el) => el.offsetParent !== null);
  const box = document.activeElement?.closest?.(BODY) || bodies[bodies.length - 1];
  let compose = box;
  while (compose?.parentElement && !compose.querySelector('input[name="subjectbox"]')) compose = compose.parentElement;
  const chip = compose?.querySelector("[data-hovercard-id], span[email]");
  if (!chip) return null;
  return {
    email: chip.getAttribute("data-hovercard-id") || chip.getAttribute("email") || "",
    name: (chip.getAttribute("data-name") || chip.getAttribute("name") || "").trim(),
  };
}

// Puts the subject (not on a reply, which keeps its "Re: …") and body in, without HTML strings
// (Gmail enforces Trusted Types). One line per <div>, the way Gmail writes the body.
function insertInGmail(subject, body) {
  // Gmail marks a compose body with g_editable. The one last clicked in, else the last one open.
  // (Each function here is injected on its own, so this is repeated rather than shared.)
  const BODY = '[g_editable="true"], div[aria-label="Message Body"][contenteditable="true"]';
  const bodies = [...document.querySelectorAll(BODY)].filter((el) => el.offsetParent !== null);
  const box = document.activeElement?.closest?.(BODY) || bodies[bodies.length - 1];
  let compose = box;
  while (compose?.parentElement && !compose.querySelector('input[name="subjectbox"]')) compose = compose.parentElement;
  if (!box) return { ok: false };
  const subjectBox = compose.querySelector('input[name="subjectbox"]');
  let subjectSet = false;
  if (subjectBox && subjectBox.offsetParent !== null && subject) {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(subjectBox, subject);
    subjectBox.dispatchEvent(new Event("input", { bubbles: true }));
    subjectBox.dispatchEvent(new Event("change", { bubbles: true }));
    subjectSet = true;
  }
  const lines = body.split(/\r?\n/).map((line) => {
    const div = document.createElement("div");
    if (line) div.textContent = line;
    else div.append(document.createElement("br"));
    return div;
  });
  const quote = box.querySelector(".gmail_quote, .gmail_extra"); // keep the quoted thread in a reply
  if (quote) lines.forEach((d) => quote.before(d));
  else box.replaceChildren(...lines);
  box.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText" }));
  box.focus();
  return { ok: true, subject: subjectSet ? subject : (document.querySelector("h2.hP")?.textContent || "").trim() };
}

// The open message's Gmail API id and the thread's subject, or null.
function openMessageInGmail() {
  const open = [...document.querySelectorAll("[data-legacy-message-id]")].filter((m) => m.querySelector(".a3s")?.offsetParent);
  const msg = open[open.length - 1];
  return msg ? { id: msg.getAttribute("data-legacy-message-id"), subject: (document.querySelector("h2.hP")?.textContent || "").trim() } : null;
}

async function inGmail(func, ...args) {
  const [{ result }] = await chrome.scripting.executeScript({ target: { tabId }, func, args });
  return result;
}

// ---- the popup ----------------------------------------------------------------------------------
function firstNameFrom(rec) {
  const first = rec.name.split(/\s+/)[0];
  if (first && !first.includes("@")) return first;
  const local = rec.email.split("@")[0].split(/[._-]/)[0];
  return /^[a-z]{2,}$/i.test(local) && !/^(hr|jobs|careers|hiring|talent|recruiting|info|hello|team|contact)$/i.test(local)
    ? local[0].toUpperCase() + local.slice(1).toLowerCase() : "";
}

function subjectText(s) {
  return s.sent ? `${s.subject} (${s.sent} sent, ${s.rate ?? 0}% replied)` : `${s.subject} (not used yet)`;
}

async function loadTemplates() {
  const res = await tracker("/email/templates");
  const version = $("version");
  const subject = $("subject");
  if (!res.ok) {
    version.replaceChildren(new Option("Couldn't load versions", ""));
    subject.replaceChildren(new Option("Couldn't load subjects", ""));
    return setStatus(`Couldn't load templates: ${trackerError(res)}.`, "err");
  }
  versions = (res.data.templates || []).filter((t) => t.kind === "first");
  subjects = res.data.subjects || [];
  myName = res.data.my_name || "";
  version.replaceChildren(...(versions.length
    ? versions.map((t, i) => new Option(t.name, String(i), false, t.name === res.data.variant))
    : [new Option('No versions yet: add rows of Kind "first" to the Email Templates tab', "")]));
  subject.replaceChildren(...(subjects.length
    ? subjects.map((s, i) => new Option(subjectText(s), String(i)))
    : [new Option("The version's own subject (the Subjects tab is empty)", "")]));
}

async function start() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  tabId = tab?.id;
  onGmail = (tab?.url || "").startsWith("https://mail.google.com/");
  $("where").textContent = onGmail ? "Gmail is open in this tab." : "Open Gmail in this tab to insert or log an email.";
  const loading = loadTemplates();
  if (onGmail) {
    try {
      const rec = await inGmail(recipientInGmail);
      if (rec) $("first-name").value ||= firstNameFrom(rec);
    } catch {
      // Gmail opened before the extension was installed: insert explains when pressed.
    }
  }
  await loading;
}

$("insert-btn").addEventListener("click", async () => {
  if (!onGmail) return setStatus("Open Gmail in this tab first.", "err");
  const t = versions[Number($("version").value)];
  if ($("version").value === "" || !t) {
    setStatus('Add a first-email version (Kind "first") to the Email Templates tab first.', "err");
    return $("version").focus();
  }
  const pick = subjects[Number($("subject").value)];
  const values = { first_name: $("first-name").value.trim(), role: $("role").value.trim(), my_name: myName };
  // {company} / {companyName} stay for you to type; the tracker reads what you typed there.
  const fill = (text) => (text || "").replace(/\{(first_name|role|my_name)\}/g, (m, k) => values[k] || m);
  const subject = fill(pick ? pick.subject : t.subject);
  const body = fill(t.body);
  let rec = null;
  let result;
  try {
    rec = await inGmail(recipientInGmail);
    result = await inGmail(insertInGmail, subject, body);
  } catch (err) {
    return setStatus(`Couldn't reach Gmail: ${err.message}. Reload Gmail and try again.`, "err");
  }
  if (!result?.ok) return setStatus("No email is being written. Click Compose in Gmail, then insert again.", "err");
  // So "Log" on the sent email knows the person and version, if it's ever pressed.
  if (result.subject) {
    const { outreachInserted: map = {} } = await chrome.storage.local.get("outreachInserted");
    const cutoff = Date.now() - 30 * 864e5;
    for (const [k, v] of Object.entries(map)) if (v.at < cutoff) delete map[k];
    map[result.subject.toLowerCase()] = { name: values.first_name, template: t.name, at: Date.now() };
    await chrome.storage.local.set({ outreachInserted: map });
  }
  const told = await tracker("/outreach/inserted", {
    address: rec?.email || null, name: values.first_name || null, subject, body, variant: t.name,
    subject_pick: pick ? pick.subject : null,
  });
  const left = [...new Set((subject + body).match(/\{\w+\}/g) || [])].filter((p) => !/^\{company(Name)?\}$/.test(p));
  const company = /\{company(Name)?\}/.test(subject + body) ? "Type the company name where it says {company}, then send." : "Check it, then send.";
  const more = left.length ? ` Also fill in: ${left.join(", ")}.` : "";
  const track = told.ok ? " Follow-ups start once it's sent." :
    ` The tracker didn't get it (${trackerError(told)}), so after sending, open the email and press Log this email.`;
  setStatus(`Inserted ${t.name}. ${company}${more}${track}`, told.ok ? "ok" : "err");
});

$("log-btn").addEventListener("click", async () => {
  if (busy) return;
  if (!onGmail) return setStatus("Open Gmail in this tab first.", "err");
  let msg;
  try {
    msg = await inGmail(openMessageInGmail);
  } catch (err) {
    return setStatus(`Couldn't reach Gmail: ${err.message}. Reload Gmail and try again.`, "err");
  }
  if (!msg?.id) return setStatus("No email is open. Open the email you sent, then press Log again.", "err");
  const { outreachInserted: map = {} } = await chrome.storage.local.get("outreachInserted");
  const subject = msg.subject.toLowerCase();
  // Inserted subjects keep {company}, which you then typed over: it matches anything there.
  const bare = subject.replace(/^(re|fwd?):\s*/, "");
  const like = (key) => new RegExp(`^${key.split(/\{company(?:name)?\}/).map((p) => p.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join(".+")}$`);
  const hint = map[subject] || map[bare] || Object.entries(map).find(([k]) => like(k).test(bare))?.[1] || {};
  busy = true;
  $("log-btn").setAttribute("aria-disabled", "true");
  setStatus("Logging…");
  const res = await tracker("/email/log", {
    message_id: msg.id,
    company: hint.company || null,
    name: $("first-name").value.trim() || hint.name || null,
    template: hint.template || null,
  });
  busy = false;
  $("log-btn").removeAttribute("aria-disabled");
  if (!res.ok) return setStatus(`Couldn't log it: ${trackerError(res)}.`, "err");
  const d = res.data;
  setStatus(`${d.duplicate ? "Already logged" : "Logged"} as interaction ${d.interaction} with ${d.address}` +
            `${d.company ? ` (${d.company})` : ""} in Cold Outreach.` +
            `${d.template ? ` Template: ${d.template}${d.template_source === "llm" ? " (matched)" : ""}.` : " No template matched."}`, "ok");
});

start().finally(() => $("version").focus());

// How often Claude looks at a runner job's page (the pilot, filler.js -> background.js pilotStep).
// The count lives here in the service worker, per job, so a page that reloads itself doesn't reset it.
// (a Cloudflare "Just a moment..." page reloaded about once a minute and got 419 Claude calls
// in 8 hours, because the filler's own per-page count started over on every load.)
//
// Rules, before any call:
// - A bot check page (Cloudflare and the like) never goes to the model: wait, and give up after PILOT_BOT_CHECK_MS.
// - The same screen as when the model last said "wait": don't ask again; give up after PILOT_UNCHANGED_MS.
// - At most PILOT_MAX_CALLS model calls per job.
// Each look is kept as a step on the budget; when the job reaches a form or comes back without one
// (runner.js), pilotReport sends them to the tracker's /pilot/outcome (failures: data/pilot_failures.jsonl).
const PILOT_MAX_CALLS = 6;
const PILOT_UNCHANGED_MS = 90000;
const PILOT_BOT_CHECK_MS = 120000;
const PILOT_BUDGETS = "jsPilotBudgets";
const PILOT_BUDGET_TTL_MS = 24 * 3600 * 1000;
const PILOT_MAX_KEPT_STEPS = 30;

const BOT_CHECK_TITLE = /^\s*(just a moment|attention required|please wait|one moment|verifying you are human|checking your browser|security check|pardon our interruption|are you a robot|access denied)\b/i;
const BOT_CHECK_HTML = /(challenges\.cloudflare\.com|cf-challenge|cf-turnstile|cf_chl_|verify(ing)? you are (a )?human|checking (if the site connection is secure|your browser)|captcha-delivery\.com|px-captcha|perimeterx)/i;

function isBotCheck(data) {
  return BOT_CHECK_TITLE.test(data.title || "") || BOT_CHECK_HTML.test((data.html || "").slice(0, 20000));
}

// What's on screen, as far as the pilot can tell: the address, title and the clickable elements.
function pageFingerprint(data) {
  const s = [data.url || "", data.title || "", ...(data.candidates || []).map((c) => `${c.tag}|${c.text}|${c.href || ""}`)].join("\n");
  let h = 0x811c9dc5;
  for (let i = 0; i < s.length; i++) h = Math.imul(h ^ s.charCodeAt(i), 0x01000193) >>> 0;
  return h.toString(16);
}

// Returns { call: true, budget } when the model (Claude or the local one) should be asked, else { answer, budget } to send back as is.
function pilotGate(budget, data, now) {
  const b = { calls: 0, firstAt: now, botSince: null, lastPrint: null, lastAction: null, waitSince: null, gaveUp: null, ...budget, seenAt: now };
  const local = (answer) => (pilotKeepStep(b, data, answer, true, now), { answer: { ...answer, local: true }, budget: b });
  const giveUp = (reason) => ((b.gaveUp = reason), local({ action: "none", reason }));
  if (b.gaveUp) return local({ action: "none", reason: b.gaveUp });
  if (isBotCheck(data)) {
    b.botSince ??= now;
    if (now - b.botSince > PILOT_BOT_CHECK_MS) return giveUp(`The site's bot check didn't clear in ${Math.round(PILOT_BOT_CHECK_MS / 60000)} minutes, so the pilot stopped here.`);
    return local({ action: "wait", reason: "The site is running a bot check; waiting for it to clear (the model isn't asked)." });
  }
  const print = pageFingerprint(data);
  if (print === b.lastPrint && b.lastAction === "wait") {
    if (now - b.waitSince > PILOT_UNCHANGED_MS) return giveUp(`The page didn't change for ${Math.round(PILOT_UNCHANGED_MS / 1000)} seconds after the model said to wait, so the pilot stopped here.`);
    return local({ action: "wait", reason: "The page hasn't changed since the last look; still waiting." });
  }
  if (b.calls >= PILOT_MAX_CALLS) return giveUp(`The model looked at this job's pages ${b.calls} times without reaching the form, so the pilot stopped here.`);
  b.calls++;
  b.lastPrint = print;
  return { call: true, budget: b };
}

function pilotKeepStep(b, data, out, local, now) {
  const text = (data.candidates || []).find((c) => c.i === out.index)?.text || "";
  b.steps = [...(b.steps || []), { at: now, url: data.url, title: (data.title || "").slice(0, 80), action: out.action,
    ...(out.action === "click" ? { index: out.index, text: text.slice(0, 80) } : {}), reason: out.reason || "", local }].slice(-PILOT_MAX_KEPT_STEPS);
}

function pilotAnswered(budget, data, out, now) {
  pilotKeepStep(budget, data, out, false, now);
  const action = out.action;
  if (action === "wait") budget.waitSince = now; // a real call only happens on a new screen, so the clock starts over
  budget.lastAction = action;
  return budget;
}

async function pilotBudgets() {
  const { [PILOT_BUDGETS]: all = {} } = await chrome.storage.session.get(PILOT_BUDGETS);
  return all;
}

async function savePilotBudget(key, budget) {
  const all = await pilotBudgets();
  all[key] = budget;
  const now = Date.now();
  for (const [k, v] of Object.entries(all)) if (now - (v.seenAt || 0) > PILOT_BUDGET_TTL_MS) delete all[k];
  await chrome.storage.session.set({ [PILOT_BUDGETS]: all });
}

// The job ended: it reached a form (reachedForm) or came back without one. Sends its steps once.
async function pilotReport(jobId, reachedForm) {
  if (!jobId) return;
  const all = await pilotBudgets();
  const keys = Object.keys(all).filter((k) => k.endsWith(`:${jobId}`) && !all[k].reported && all[k].steps?.length);
  if (!keys.length) return;
  const steps = keys.flatMap((k) => all[k].steps).sort((a, b) => a.at - b.at);
  const reason = reachedForm ? "" : keys.map((k) => all[k].gaveUp).find(Boolean) || steps[steps.length - 1].reason || "no form";
  for (const k of keys) all[k].reported = true;
  await chrome.storage.session.set({ [PILOT_BUDGETS]: all });
  const body = { job_id: jobId, url: steps[steps.length - 1].url, reached_form: reachedForm, reason,
    steps: steps.map((st) => ({ ...st, at: new Date(st.at).toISOString() })) };
  await api("/pilot/outcome", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) }).catch(() => {});
}

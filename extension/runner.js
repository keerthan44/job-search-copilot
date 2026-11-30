// The job runner (loaded into background.js). Between Start and Stop it reads LinkedIn
// searches: Easy Apply jobs go to Slack (the tracker posts them) unless runner.easy_apply is "fill",
// when they're opened and filled like the rest; for the rest it reads
// the "Apply on company website" link on the search page, one job at a time as each one's
// turn comes, and opens the company's form in its own small window, in randomized bursts. The
// LinkedIn job page is opened only for Easy Apply in fill mode.
// Each form fills itself in that window (filler.js; Simplify fills only a page that's visible),
// then moves into the "Jobs" tab group in the window where Start was pressed, and waits there for
// the user to press Submit.
// It never waits for unsubmitted tabs; only Stop or the daily cap stop it.
const RUNNER = "jsRunner"; // chrome.storage.local: survives service-worker restarts
const RUNNER_TABS = "jsRunnerTabs"; // tabId -> job, for tabs the runner opened
const RUNNER_ALARM = "runner";
const FILL_ALARM = "runnerFill"; // brings back forms that never said they were done
const ATS_ALARM = "runnerAts"; // ATS board jobs: their own loop, no bursts, not paused by LinkedIn's breaks
const FILL_TIMEOUT_MS = 6 * 60000;
const APPLY_FOLLOW_MS = 15000; // a tab opened this soon after a posting's Apply press is its form
const GROUP_TITLE = "Jobs";

const randInt = (a, b) => Math.floor(a + Math.random() * (b - a + 1));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms * (globalThis.jsRunnerPace ?? 1))); // tests shorten it
const localDay = () => new Date().toLocaleDateString("en-CA");

async function runnerState() {
  const { [RUNNER]: st } = await chrome.storage.local.get(RUNNER);
  return { running: false, day: localDay(), openedToday: 0, burstLeft: 0, queue: [], pending: [], searchIdx: 0, nextAt: null, note: "", parentWindowId: null, ...st };
}
const saveRunner = (st) => chrome.storage.local.set({ [RUNNER]: st });

async function runnerTabs() {
  const { [RUNNER_TABS]: tabs = {} } = await chrome.storage.local.get(RUNNER_TABS);
  return tabs;
}
const saveRunnerTabs = (tabs) => chrome.storage.local.set({ [RUNNER_TABS]: tabs });

async function runnerConfig() {
  const r = await api("/runner/config");
  return r.json();
}

// Just before any job opens: the tracker refuses one already applied to, or the same job
// already open under another id (LinkedIn and an ATS board, or twice in one queue).
async function claimJob(job) {
  try {
    const r = await api("/jobs/claim", {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ id: job.id, apply_url: job.apply_url || null }),
    });
    const res = await r.json();
    return { ...res, ok: res.ok !== false }; // only a clear refusal stops it (an older tracker has no /jobs/claim)
  } catch {
    return { ok: true }; // the tracker isn't running: open it as before
  }
}

// The LinkedIn tick and the ATS loop both add tabs: one at a time, so neither overwrites the other's.
let tabsChain = Promise.resolve();
function addRunnerTab(tabId, entry) {
  tabsChain = tabsChain.then(async () => {
    const tabs = await runnerTabs();
    tabs[tabId] = entry;
    await saveRunnerTabs(tabs);
  }).catch((err) => console.error("[job tracker] saving a runner tab failed", err));
  return tabsChain;
}

function jobStatus(id, status, reason = null) {
  return api("/jobs/status", {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ id, status, reason }),
  }).catch(() => {});
}

function waitForLoad(tabId, ms = 30000) {
  return new Promise((resolve) => {
    const done = () => {
      chrome.tabs.onUpdated.removeListener(listener);
      clearTimeout(timer);
      resolve();
    };
    const listener = (id, info) => id === tabId && info.status === "complete" && done();
    const timer = setTimeout(done, ms);
    chrome.tabs.onUpdated.addListener(listener);
  });
}

// ---- the tab group ----------------------------------------------------------------------
async function groupTab(tabId, st) {
  if (st.groupId != null) {
    try {
      await chrome.tabGroups.get(st.groupId);
      await chrome.tabs.group({ groupId: st.groupId, tabIds: [tabId] });
      return;
    } catch {
      // The user closed the group (or the browser restarted): start a new one.
    }
  }
  st.groupId = await chrome.tabs.group({ tabIds: [tabId] });
  await chrome.tabGroups.update(st.groupId, { title: GROUP_TITLE, color: "purple" });
}

async function groupWindow(st) {
  try {
    return (await chrome.tabGroups.get(st.groupId)).windowId;
  } catch {
    return undefined;
  }
}

// The window the group lives in (where Start was pressed), if it's still open.
async function parentWindow(st) {
  const id = (await groupWindow(st)) ?? st.parentWindowId;
  if (id == null) return undefined;
  try {
    await chrome.windows.get(id);
    return (st.parentWindowId = id);
  } catch {
    return undefined;
  }
}

async function openInGroup(url, st, active = false) {
  const tab = await chrome.tabs.create({ url, active, windowId: await parentWindow(st) });
  await groupTab(tab.id, st);
  return tab;
}

// ---- one window per job, while it fills -------------------------------------------------
// Simplify pauses on a tab you can't see, so each form fills in its own window, left unfocused.
async function openInChildWindow(url) {
  const win = await chrome.windows.create({ url, focused: false, width: 1100, height: 900 });
  return win.tabs[0];
}

// The child windows still filling: one per job (a company-site hand-off stays in its window).
async function fillingWindows() {
  const tabs = await runnerTabs();
  return new Set(Object.values(tabs).filter((j) => j.child != null && !j.handedOff).map((j) => j.child));
}

// Cap on open job tabs (the machine ran out of RAM without one). max_fill_windows counts
// only forms still filling, so filled tabs waiting for Submit piled up. This counts every open job tab,
// LinkedIn and ATS. An entry whose tab is gone (closed, or lost in a Chrome crash) doesn't count.
async function openJobTabs() {
  const live = new Set((await chrome.tabs.query({})).map((t) => t.id));
  return Object.keys(await runnerTabs()).filter((id) => live.has(Number(id))).length;
}

// At the cap no job opens, and Slack hears about it once, again only after it frees up.
const TABS_FULL = "jsRunnerTabsFull";
async function openCapReached(cfg) {
  const cap = cfg.max_open_jobs ?? 30;
  const open = await openJobTabs();
  const { [TABS_FULL]: told = false } = await chrome.storage.local.get(TABS_FULL);
  if (open < cap) {
    if (told) await chrome.storage.local.set({ [TABS_FULL]: false });
    return false;
  }
  if (!told) {
    await chrome.storage.local.set({ [TABS_FULL]: true });
    await runnerPost("/runner/tabs_full", { open, cap });
  }
  return true;
}

// A filled form (or one that took too long) moves into the group, behind the tab in front;
// its emptied window closes by itself.
const pulling = new Set(); // two frames can say "done" at once
async function pullBack(tabId) {
  if (pulling.has(tabId)) return;
  pulling.add(tabId);
  try {
    await movePulled(tabId);
  } finally {
    pulling.delete(tabId);
  }
}

async function movePulled(tabId) {
  const tabs = await runnerTabs();
  const job = tabs[tabId];
  if (job?.child == null) return; // not a runner tab, or already back
  const { child, openedAt, formSeen, ...rest } = job;
  tabs[tabId] = rest;
  await saveRunnerTabs(tabs);
  if (!formSeen) pilotReport(job.id, false); // the pilot's steps for it, if it had any (pilot_budget.js)
  const st = await runnerState();
  try {
    let parent = await parentWindow(st);
    if (parent == null) {
      // The parent window was closed: this tab's window becomes the parent, with a new group.
      parent = st.parentWindowId = (await chrome.tabs.get(tabId)).windowId;
    }
    const [front] = await chrome.tabs.query({ active: true, windowId: parent });
    await chrome.tabs.move(tabId, { windowId: parent, index: -1 });
    await groupTab(tabId, st);
    if (front && front.id !== tabId) await chrome.tabs.update(front.id, { active: true }).catch(() => {});
    // The "Filling · " title prefix is for a window manager rule; it's back now.
    chrome.scripting.executeScript({
      target: { tabId }, func: () => (document.title = document.title.replace(/^Filling · /, "")),
    }).catch(() => {});
  } catch (err) {
    console.warn("[job tracker] couldn't move tab", tabId, "back into the group", err);
  }
  await saveRunner({ ...(await runnerState()), groupId: st.groupId, parentWindowId: st.parentWindowId });
  if (!(await fillingWindows()).size) chrome.alarms.clear(FILL_ALARM);
}

// Forms still in a child window 6 minutes after opening come back regardless.
async function pullBackStale() {
  const tabs = await runnerTabs();
  for (const [tabId, job] of Object.entries(tabs)) {
    if (job.child != null && !job.handedOff && Date.now() - (job.openedAt || 0) >= FILL_TIMEOUT_MS) await pullBack(+tabId);
  }
}

// ---- searching --------------------------------------------------------------------------
// The searches are the ones typed in the popup (one per line), or config.yaml's until you type
// some, with the popup's location and workplace types (United States and Remote by default),
// newest first (the last 24 hours first, then any date: STAGES below). Each is paged through (25 jobs a page) in the
// runner's own search tab.
const PAGE_SIZE = 25;
const LAST_START = 975; // LinkedIn shows at most 40 pages
const SEARCHES = "jsSearches"; // chrome.storage.local: the popup's list
const FILTERS = "jsSearchFilters"; // chrome.storage.local: the popup's location and workplace types
const GEO_IDS = { "United States": "103644278", "United Kingdom": "101165590", India: "102713980" }; // LinkedIn's
const WORKPLACE_CODES = { "In person": "1", Remote: "2", Hybrid: "3" }; // LinkedIn's f_WT
// easyOnly: Easy Apply only mode; company-site jobs are deferred (kept with their link) instead of opened.
// atsQueue: the popup's "Open ATS queue jobs" box; unticked, atsTick opens nothing and the jobs stay queued.
const DEFAULT_FILTERS = { location: "United States", workplace: ["Remote"], contract: false, easyOnly: false, atsQueue: true };
// Contract only: f_JT=C is the classic layout's job type; the newer one keeps filters out of
// the link, so the runner also ticks Contract in All filters (linkedin.js allFilters).
const CONTRACT = "f_JT";

// "Under 10 applicants": every search runs with it first, then without, so
// jobs few people have applied to come first. Jobs seen in the first pass are skipped by the tracker.
// Once LinkedIn says "We found more results related to your search…" the filter's matches are used
// up: that pass ends there and the same search goes on without the filter.
//
// When every search has been gone through and nothing new turned up, the runner widens:
// stage 0 is each search with Under 10 applicants, then without, posted in the last 24
// hours; stage 1 drops "past 24 hours" (any date, still newest first). After a stage that found
// something it starts over from stage 0. If stage 1 finds nothing new either, it posts "jobs
// exhausted" on Slack and stops.
const STAGES = ["last 24 hours", "any date"];
// The link carries f_EA=true, and on load the filter is also clicked on in All filters (linkedin.js
// fewApplicants), since the link setting alone didn't hold.
const FEW_APPLICANTS = "f_EA"; // LinkedIn's "Under 10 applicants" filter (checked in the live UI)

function searchUrl(keywords, filters, few = false, anyDate = false) {
  const location = GEO_IDS[filters.location] ? filters.location : DEFAULT_FILTERS.location;
  const q = new URLSearchParams({ keywords, location, geoId: GEO_IDS[location] });
  const wt = filters.workplace.map((w) => WORKPLACE_CODES[w]).filter(Boolean);
  if (wt.length) q.set("f_WT", wt.join(",")); // none ticked: every workplace type
  // The newer layout ignores f_WT and reads f_SAL (filter 225001 = workplace). Only the Remote
  // value (272001) is known, so it's sent only when Remote alone is ticked; other mixes rely on f_WT
  // and on unwanted() dropping cards with an unticked workplace.
  if (filters.workplace.length === 1 && filters.workplace[0] === "Remote") q.set("f_SAL", "f_SA_id_225001:272001");
  if (few) q.set(FEW_APPLICANTS, "true");
  if (filters.contract) q.set(CONTRACT, "C");
  if (!anyDate) q.set("f_TPR", "r86400");
  q.set("sortBy", "DD");
  // /jobs/search-results/ is LinkedIn's newer layout, whose Apply button is a real link to the
  // company's site. /jobs/search/ serves the classic one, whose Apply button has no URL in the page.
  return `https://www.linkedin.com/jobs/search-results/?${q}`;
}

async function savedSearches() {
  const { [SEARCHES]: list } = await chrome.storage.local.get(SEARCHES);
  return Array.isArray(list) && list.length ? list : null;
}

async function searchFilters() {
  const { [FILTERS]: f } = await chrome.storage.local.get(FILTERS);
  return { ...DEFAULT_FILTERS, ...f };
}

// A card LinkedIn shows anyway (promoted jobs ignore the filter) whose workplace wasn't ticked.
function unwanted(card, filters) {
  if (SKIP_COMPANY_RE.test(card.company || "")) return true; // never posted or opened
  return filters.workplace.length > 0 && card.workplace && !filters.workplace.includes(card.workplace);
}

async function searchList(st, cfg) {
  const words = (await savedSearches()) || cfg.searches;
  const filters = await searchFilters();
  const urls = (st.stage || 0) === 0
    ? words.flatMap((w) => [searchUrl(w, filters, true), searchUrl(w, filters)]) // each with the filter, then without
    : words.map((w) => searchUrl(w, filters, false, true));
  return { urls, words, yours: words !== cfg.searches, filters };
}

function pageUrl(base, start) {
  const u = new URL(base);
  if (start) u.searchParams.set("start", String(start));
  return u.toString();
}

async function searchTab(st) {
  if (st.searchTabId != null) {
    try {
      await chrome.tabs.get(st.searchTabId);
      return st.searchTabId;
    } catch {}
  }
  const tab = await openInGroup("about:blank", st);
  st.searchTabId = tab.id;
  return tab.id;
}

// One message to the LinkedIn script in the tab, adding the script first if the page beat it.
async function askTab(tabId, msg) {
  try {
    return await chrome.tabs.sendMessage(tabId, msg);
  } catch {
    try {
      await chrome.scripting.executeScript({ target: { tabId }, files: ["sources/linkedin.js"] });
      return await chrome.tabs.sendMessage(tabId, msg);
    } catch {
      return null;
    }
  }
}

async function readCardsIn(tabId) {
  try {
    return await chrome.tabs.sendMessage(tabId, { type: "readCards" });
  } catch {
    // The page loaded before the extension did: add the reader, then ask again.
    try {
      await chrome.scripting.executeScript({ target: { tabId }, files: ["sources/linkedin.js"] });
      return await chrome.tabs.sendMessage(tabId, { type: "readCards" });
    } catch {
      return { cards: [] };
    }
  }
}

const runnerPost = (path, body) =>
  api(path, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) }).catch(() => {});

// One search is done (st.pages[base] already reset): on to the next one, and at the end of the list
// on to the next stage (STAGES). Returns true when even the last stage found nothing new.
function nextSearch(st, urls) {
  st.searchIdx = (st.searchIdx || 0) + 1;
  if (st.searchIdx < urls.length) return false;
  st.searchIdx = 0;
  const found = st.stageFound;
  st.stageFound = false;
  if (found) st.stage = 0; // something new: start over with the narrowest searches
  else if ((st.stage || 0) + 1 < STAGES.length) st.stage = (st.stage || 0) + 1;
  else {
    st.stage = 0;
    return true;
  }
  return false;
}

// Reads search pages until one yields new jobs, at most a dozen pages per call. They wait in
// st.pending; each tick reads links from there until it has one to open.
async function search(st, cfg) {
  st.pages = st.pages || {}; // search url -> next page's start offset
  for (let tries = 0; tries < 12 && !st.pending.length; tries++) {
    if (!(await runnerState()).running) return;
    const { urls, words, yours, filters } = await searchList(st, cfg); // each page: the stage may change
    st.searchingYours = yours;
    if ((st.searchIdx || 0) >= urls.length) st.searchIdx = 0; // the list got shorter
    const base = urls[st.searchIdx];
    const exhausted = () => nextSearch(st, urls) && jobsExhausted(st, words, filters);
    const start = st.pages[base] || 0;
    const tabId = await searchTab(st);
    st.searchPageUrl = pageUrl(base, start); // where the cards in st.pending are (Easy Apply breaks come back here)
    await chrome.tabs.update(tabId, { url: st.searchPageUrl });
    await waitForLoad(tabId);
    let lastPage = false;
    const wantFew = !!new URL(base).searchParams.get(FEW_APPLICANTS);
    const wantContract = new URL(base).searchParams.get(CONTRACT) === "C";
    if (wantFew || wantContract) {
      // The link settings alone don't hold: click the filters on in LinkedIn's All filters.
      const few = await askTab(tabId, { type: "allFilters", few: wantFew, contract: wantContract });
      if (!few?.on && !few?.signedOut) {
        st.pages[base] = 0; // couldn't turn it on (reported with the page): on to the next search
        if (await exhausted()) return;
        continue;
      }
      // Applying it takes the list back to page 1, so a later page can't be reached: this is the last.
      if (few?.clicked && start > 0) lastPage = true;
    }
    const res = await readCardsIn(tabId);
    if (res?.signedOut) {
      await stopRunner("Sign in to LinkedIn, then press Start again.");
      notify("Job runner stopped", "LinkedIn signed you out. Sign in, then press Start again.");
      return;
    }
    const found = res?.cards || [];
    const cards = found.filter((c) => !c.applied && !unwanted(c, filters));
    if (cards.length) {
      const r = await api("/jobs/candidates", {
        method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ source: "linkedin", jobs: cards }),
      });
      // Easy Apply jobs went to Slack; the rest need their company link.
      const got = await r.json();
      st.pending.push(...got.jobs);
      if (got.jobs.length || got.shared) st.stageFound = true;
    }
    // res.related: LinkedIn's "more results related to your search" line, so no more matches.
    if (!found.length || start >= LAST_START || lastPage || res?.related) {
      // The end of this search: start it over from page 1 next time, and move to the next one.
      st.pages[base] = 0;
      if (await exhausted()) return;
    } else {
      st.pages[base] = start + PAGE_SIZE;
    }
    if (!st.pending.length) await sleep(randInt(8, 20) * 1000); // between pages
  }
}

// Every stage gone through with nothing new: tell the user on Slack and stop.
async function jobsExhausted(st, words, filters) {
  const where = [filters.location, filters.workplace.join("/") || "any workplace", filters.contract && "contract only"].filter(Boolean).join(", ");
  await runnerPost("/runner/exhausted", { searches: words, where });
  Object.assign(st, { running: false, nextAt: null, note: "Jobs exhausted: no new jobs in any search, even without Under 10 applicants and Past 24 hours. Told you on Slack." });
  await chrome.alarms.clear(RUNNER_ALARM);
  await saveRunner(st);
  return true;
}

// Sites never wanted: skipped before opening, and closed if a company link redirects there.
// adzuna / thebigjobsite list for US residents only; joblet (joblet.ai, and its LinkedIn posts as
// "Joblet-AI") and afterquery (experts.afterquery.com) aren't job applications.
const SKIP_SITES = { adzuna: "US-only job board", thebigjobsite: "US-only job board", joblet: "Joblet, skipped by you", afterquery: "AfterQuery, skipped by you" }; // matched anywhere in the link
const SKIP_URL_RE = new RegExp(Object.keys(SKIP_SITES).join("|"), "i");
const SKIP_COMPANY_RE = /\b(joblet|afterquery)\b/i;
const skipReason = (url) => {
  const site = (String(url).match(SKIP_URL_RE) || ["job board"])[0].toLowerCase();
  return `${site} link (${SKIP_SITES[site] || "skipped site"})`;
};

// ---- Easy Apply, inline ------------------------------------------------------------
// easy_apply: fill. The job is applied to right in the runner's search tab (no new window):
// linkedin.js fills every step and submits only when every tool-written answer is Claude's,
// otherwise it saves the draft (posted to Slack with the reason). At most easy_apply_daily_cap
// submits a day; past that, Easy Apply jobs are left "found" for the next day.
const easyCapReached = (st, cfg) => (st.easySubmittedToday || 0) >= (cfg.easy_apply_daily_cap ?? 30);

async function applyEasyInline(tabId, job, st, cfg, { open = false } = {}) {
  if (easyCapReached(st, cfg)) return false;
  if (open) {
    // A job whose card isn't on this page (an older one, or the list moved on): the same search
    // list, with that job opened in its side pane (LinkedIn's currentJobId), never its own page.
    await chrome.tabs.update(tabId, { url: listUrlFor(job, st) });
    await waitForLoad(tabId);
  }
  jobStatus(job.id, "opened");
  // The tab you watch: it comes to the front of its window while it applies (and Chrome doesn't
  // slow a visible tab's timers the way it does a hidden one's).
  await chrome.tabs.update(tabId, { active: true }).catch(() => {});
  st.note = `Applying to ${job.role || "a job"}${job.company ? ` at ${job.company}` : ""} (Easy Apply).`;
  await saveRunner(st);
  const ping = setInterval(() => chrome.runtime.getPlatformInfo(), 20000); // a fill can take minutes
  let res;
  try {
    res = await chrome.tabs.sendMessage(tabId, { type: "applyInline", job, config: cfg });
  } catch {
    try {
      await chrome.scripting.executeScript({ target: { tabId }, files: ["sources/linkedin.js"] });
      res = await chrome.tabs.sendMessage(tabId, { type: "applyInline", job, config: cfg });
    } catch {
      res = { status: "unread" };
    }
  } finally {
    clearInterval(ping);
  }
  res = res || { status: "unread" };
  if (res.status === "unread" && !open) return applyEasyInline(tabId, job, st, cfg, { open: true }); // its card is gone: its own page
  if (open) st.searchTabMoved = true;
  if (res.status === "submitted") {
    st.easySubmittedToday = (st.easySubmittedToday || 0) + 1;
    st.openedToday++;
    jobStatus(job.id, "applied"); // the tracker also marks it when content.js logs the application
  } else if (res.status === "saved") {
    st.openedToday++;
    runnerPost("/jobs/share", { id: job.id, kind: "saved", reason: res.reason || null });
  } else if (res.status === "skipped") {
    jobStatus(job.id, "skipped", res.reason);
  } else if (res.status === "unread") {
    jobStatus(job.id, "found"); // the pane didn't load it: it comes back in a later search
  } else {
    jobStatus(job.id, "ready", res.reason); // left open in the search tab for you
  }
  await saveRunner(st);
  if (res.status === "submitted" || res.status === "saved") await sleep(randInt(...(cfg.gap_seconds || [30, 60])) * 1000);
  return true;
}

function listUrlFor(job, st) {
  const u = new URL(st.searchPageUrl || "https://www.linkedin.com/jobs/search/");
  u.searchParams.set("currentJobId", String(job.id).replace(/^linkedin:/, ""));
  return u.toString();
}

// Easy Apply jobs found while reading cards wait here; they're applied to in the break after a burst.
function setAside(st, job) {
  st.easyQueue = st.easyQueue || [];
  if (!st.easyQueue.some((j) => j.id === job.id)) st.easyQueue.push({ ...job, easy_apply: true });
}

// The break after a burst: company-site jobs keep the pace they had
// before Easy Apply (bursts, gaps, the same break). The break is spent on Easy Apply in the search
// tab: first the jobs set aside while searching, then older ones (the backlog), a new one only
// while at least EASY_MIN_LEFT_MS of the break is left. Then the tab goes back to its search page.
const EASY_MIN_LEFT_MS = 2 * 60000;

async function easyBreak(st, cfg) {
  const ping = setInterval(() => chrome.runtime.getPlatformInfo(), 20000); // a break can be 15 minutes
  try {
    const tabId = await searchTab(st);
    const tried = new Set();
    while ((await runnerState()).running && !easyCapReached(st, cfg) && st.breakUntil - Date.now() >= EASY_MIN_LEFT_MS) {
      let job = (st.easyQueue || []).shift();
      if (!job) {
        try {
          // Not one this break already tried (one the list wouldn't show stays "found").
          const jobs = (await (await api("/jobs/backlog?limit=20")).json()).jobs || [];
          job = jobs.find((j) => !tried.has(j.id));
        } catch {} // the tracker isn't running
        if (!job) break;
        job = { ...job, backlog: true };
      }
      tried.add(job.id);
      await applyEasyInline(tabId, job, st, cfg, { open: !!job.backlog });
      await saveRunner(st);
    }
    await backToSearchPage(st, tabId);
  } finally {
    clearInterval(ping);
  }
}

// Back to the search page after applying to an older job on its own list, so the cards still
// waiting their turn are where the runner left them.
async function backToSearchPage(st, tabId) {
  if (st.searchTabMoved && st.searchPageUrl) {
    await chrome.tabs.update(tabId, { url: st.searchPageUrl });
    await waitForLoad(tabId);
    await readCardsIn(tabId);
  }
  st.searchTabMoved = false;
}

async function withCompanyLink(tabId, job, st, cfg = {}) {
  if (cfg.easy_apply === "fill" && job.easy_apply) return setAside(st, job);
  let res = {};
  try {
    res = (await chrome.tabs.sendMessage(tabId, { type: "companyLink", id: job.id.replace(/^linkedin:/, "") })) || {};
  } catch {}
  if (res.url && SKIP_URL_RE.test(res.url)) jobStatus(job.id, "skipped", skipReason(res.url));
  else if (res.url && cfg.easyOnly) await runnerPost("/jobs/defer", { id: job.id, apply_url: res.url }); // opened once the mode is off
  else if (res.url) st.queue.push({ ...job, apply_url: res.url });
  else if (res.easyApply && cfg.easy_apply === "fill") setAside(st, job); // the pane said Easy Apply
  else if (res.easyApply) runnerPost("/jobs/share", { id: job.id }); // the card didn't say Easy Apply; the pane did
  // Otherwise (no link read, the pane didn't load it, or the card is gone) it stays "found" and
  // comes back in a later search. It's never sent to Slack as "apply by hand": every such post
  // so far was a misread. linkedin.js logs an issue with the page when a pane has no link.
}

// The next job to open: company links are read from the search page, card by card, until one has
// one. Easy Apply and link-less jobs go to Slack on the way.
async function nextJob(st, cfg) {
  st.pending = st.pending || [];
  // Company-site jobs kept during Easy Apply only mode go first (too-old ones the tracker discards).
  if (!st.queue.length) st.queue.push(...(await deferredJobs()));
  let searched = false;
  while (!st.queue.length) {
    if (!(await runnerState()).running) return { searched };
    if (!st.pending.length) {
      if (searched) break;
      await search(st, cfg);
      searched = true;
      continue;
    }
    await withCompanyLink(await searchTab(st), st.pending.shift(), st, cfg);
    if (!st.queue.length) await sleep(randInt(2, 5) * 1000); // between cards, like reading them
  }
  return { job: st.queue.shift(), searched };
}

async function deferredJobs() {
  try {
    return ((await (await api("/jobs/deferred?limit=10")).json()).jobs || []).filter((j) => j.apply_url);
  } catch {
    return []; // the tracker isn't running
  }
}

// ---- Easy Apply only mode --------------------------------------------------------
// Only Easy Apply jobs are applied to, back to back in the search tab, in the same bursts and
// breaks as company-site jobs. Company-site cards are still read; their links are kept (deferred)
// for when the mode is turned off. Searched jobs first, then older Easy Apply ones (the backlog).
async function nextEasyJob(st, cfg) {
  st.pending = st.pending || [];
  st.easyQueue = st.easyQueue || [];
  let searched = false;
  while (!st.easyQueue.length) {
    if (!(await runnerState()).running) return null;
    if (!st.pending.length) {
      if (searched) break;
      await search(st, cfg);
      searched = true;
      continue;
    }
    await withCompanyLink(await searchTab(st), st.pending.shift(), st, cfg);
    if (!st.easyQueue.length) await sleep(randInt(2, 5) * 1000); // between cards, like reading them
  }
  const job = st.easyQueue.shift();
  if (job) return job;
  try {
    const old = (await (await api("/jobs/backlog?limit=1")).json()).jobs || [];
    if (old.length) return { ...old[0], backlog: true };
  } catch {} // the tracker isn't running
  return null;
}

async function easyOnlyTick(st, cfg) {
  st.easyBreak = false;
  if (easyCapReached(st, cfg)) {
    scheduleNext(st, 30 * 60, `Easy Apply only: the daily cap of ${cfg.easy_apply_daily_cap ?? 30} submits is reached.`);
    return commit(st);
  }
  const job = await nextEasyJob(st, cfg);
  if (!(await runnerState()).running) return commit(st);
  if (!job) {
    scheduleNext(st, randInt(10, 20) * 60, "Easy Apply only: no new Easy Apply jobs yet. Searching again later.");
    return commit(st);
  }
  const tabId = await searchTab(st);
  await applyEasyInline(tabId, job, st, cfg, { open: !!job.backlog });
  await backToSearchPage(st, tabId);
  if (!(await runnerState()).running) return commit(st);
  if (st.burstLeft <= 0) st.burstLeft = randInt(...cfg.burst);
  st.burstLeft--;
  // applyEasyInline already waited the gap after a submit or a saved draft.
  if (st.burstLeft > 0) scheduleNext(st, randInt(5, 15), "Easy Apply only: next job soon.");
  else scheduleNext(st, randInt(cfg.break_minutes[0] * 60, cfg.break_minutes[1] * 60), "Easy Apply only: taking a break between bursts.");
  return commit(st);
}

// ---- the loop ---------------------------------------------------------------------------
function scheduleNext(st, seconds, note) {
  st.nextAt = Date.now() + seconds * 1000;
  st.note = note;
  chrome.alarms.create(RUNNER_ALARM, { when: st.nextAt });
}

// Save the tick's work, unless Stop was pressed meanwhile: then stay stopped.
async function commit(st) {
  const now = await runnerState();
  if (!now.running) {
    Object.assign(st, { running: false, nextAt: null, note: now.note });
    await chrome.alarms.clear(RUNNER_ALARM);
  }
  return saveRunner(st);
}

let ticking = false;
async function tick() {
  if (ticking) return;
  ticking = true;
  try {
    await pullBackStale(); // before reading the state: it may change the group
    const st = await runnerState();
    if (!st.running) return;
    // If Chrome stops the worker mid-tick, this brings the runner back.
    chrome.alarms.create(RUNNER_ALARM, { when: Date.now() + 5 * 60000 });
    if (!(await chrome.alarms.get(ATS_ALARM))) atsTick(); // its loop was lost (an update, a restart): start it again
    const cfg = await runnerConfig();
    if (st.day !== localDay()) Object.assign(st, { day: localDay(), openedToday: 0, easySubmittedToday: 0 });
    if (st.openedToday >= cfg.daily_cap) {
      scheduleNext(st, 30 * 60, `Daily cap of ${cfg.daily_cap} reached.`);
      return commit(st);
    }
    if ((await searchFilters()).easyOnly) return easyOnlyTick(st, { ...cfg, easy_apply: "fill", easyOnly: true });
    if (st.easyBreak) {
      st.easyBreak = false;
      if (cfg.easy_apply === "fill") await easyBreak(st, cfg);
      if (!(await runnerState()).running) return commit(st);
      scheduleNext(st, Math.max(5, Math.round((st.breakUntil - Date.now()) / 1000)), "Taking a break between bursts.");
      return commit(st);
    }
    if (await openCapReached(cfg)) {
      scheduleNext(st, 60, `${cfg.max_open_jobs ?? 30} job tabs are open: submit or close some and the runner goes on.`);
      return commit(st);
    }
    // No more than this many forms filling at once. No job is used up.
    if ((await fillingWindows()).size >= (cfg.max_fill_windows ?? 5)) {
      scheduleNext(st, 30, "Waiting for forms to finish filling.");
      return commit(st);
    }
    // Jobs queued by 0.10/0.11 may have no link yet: read theirs like the rest.
    st.pending = [...(st.pending || []), ...st.queue.filter((j) => !j.apply_url)];
    st.queue = st.queue.filter((j) => j.apply_url);
    const { job } = await nextJob(st, cfg);
    if (!(await runnerState()).running) return commit(st); // stopped while searching
    if (!job) {
      const where = st.searchingYours ? "for your searches" : "for the default searches (type yours in this popup)";
      // With no company-site job, the wait before the next search is spent on
      // Easy Apply like a break. Before, Easy Apply ran only after a company-site burst, so set-aside
      // jobs sat waiting while the popup said "No new jobs".
      st.breakUntil = Date.now() + randInt(10, 20) * 60000;
      if (cfg.easy_apply === "fill" && !easyCapReached(st, cfg)) {
        st.note = "No company-site jobs right now: applying to Easy Apply jobs meanwhile.";
        await saveRunner(st);
        await easyBreak(st, cfg);
        if (!(await runnerState()).running) return commit(st);
      }
      scheduleNext(st, Math.max(5, Math.round((st.breakUntil - Date.now()) / 1000)), `No new company-site jobs ${where} yet. Searching again later.`);
      return commit(st);
    }
    // The company's form, opened straight away in its own window: Simplify fills only a page you
    // could see. It moves into the group when it's filled (pullBack).
    const claimed = await claimJob(job);
    if (!claimed.ok) {
      scheduleNext(st, 3, `Skipped ${job.company || "a job"}: ${claimed.reason}.`);
      return commit(st);
    }
    const tab = await openInChildWindow(job.apply_url);
    await addRunnerTab(tab.id, { ...job, child: tab.windowId, openedAt: Date.now() });
    chrome.alarms.create(FILL_ALARM, { periodInMinutes: 1 });
    addFiller(tab.id); // not awaited: it waits for the page to load
    jobStatus(job.id, "opened");
    st.openedToday++;
    if (st.burstLeft <= 0) st.burstLeft = randInt(...cfg.burst);
    st.burstLeft--;
    if (st.burstLeft > 0) scheduleNext(st, randInt(...cfg.gap_seconds), "Next job soon.");
    else {
      // The same break as before Easy Apply; its time is used for Easy Apply jobs (easyBreak).
      st.breakUntil = Date.now() + randInt(cfg.break_minutes[0] * 60, cfg.break_minutes[1] * 60) * 1000;
      st.easyBreak = true;
      scheduleNext(st, 5, "Burst done. Easy Apply jobs during the break.");
    }
    await commit(st);
  } catch (err) {
    console.error("[job tracker] runner tick failed", err);
    const st = await runnerState();
    if (st.running) {
      scheduleNext(st, 120, "Something went wrong (is the tracker running?). Trying again in 2 minutes.");
      await saveRunner(st);
    }
  } finally {
    ticking = false;
  }
}

// ---- ATS board jobs ------------------------
// Jobs the tracker found on company boards (Ashby, Greenhouse, Lever, ...) and scored 8+ open one
// after another as fill windows free up, a few seconds apart, with their own daily cap. They don't
// wait for LinkedIn's breaks and don't count toward LinkedIn's cap.
let atsTicking = false;
async function atsTick() {
  if (atsTicking) return;
  atsTicking = true;
  const later = (seconds) => chrome.alarms.create(ATS_ALARM, { when: Date.now() + seconds * 1000 });
  try {
    if (!(await runnerState()).running) return;
    const cfg = await runnerConfig();
    const ats = cfg.ats || {};
    if (!ats.enabled) return later(15 * 60); // switched on in config.yaml: look again later
    if (!(await searchFilters()).atsQueue) return later(60); // unticked in the popup: look again in a minute
    if (await openCapReached(cfg)) return later(60);
    if ((await fillingWindows()).size >= (cfg.max_fill_windows ?? 5)) return later(20);
    const next = await (await api("/jobs/ats/next?limit=1")).json();
    if ((next.opened_today || 0) >= (ats.daily_cap ?? 150)) return later(30 * 60);
    const job = (next.jobs || [])[0];
    if (!job) return later(5 * 60);
    const claimed = await claimJob(job);
    if (!claimed.ok) return later(2); // a duplicate: the next one straight away
    if (!(await runnerState()).running) return;
    const tab = await openInChildWindow(job.apply_url || job.url);
    await addRunnerTab(tab.id, { ...job, apply_url: job.apply_url || job.url, child: tab.windowId, openedAt: Date.now(), ats: true });
    chrome.alarms.create(FILL_ALARM, { periodInMinutes: 1 });
    addFiller(tab.id); // not awaited: it waits for the page to load
    const [lo, hi] = ats.gap_seconds || [5, 15];
    later(randInt(lo, hi));
  } catch (err) {
    console.error("[job tracker] ATS tick failed", err);
    later(120);
  } finally {
    atsTicking = false;
  }
}

async function startRunner() {
  const st = await runnerState();
  // Filled forms come back to the group's window, or else to the window Start was pressed in.
  let parent = await groupWindow(st);
  if (parent == null) parent = (await chrome.windows.getLastFocused({ windowTypes: ["normal"] }).catch(() => null))?.id ?? null;
  Object.assign(st, { running: true, note: "Starting…", nextAt: Date.now(), parentWindowId: parent });
  await saveRunner(st);
  tick();
  atsTick();
  return st;
}

async function stopRunner(note = "Stopped.") {
  const st = await runnerState();
  Object.assign(st, { running: false, nextAt: null, note });
  await chrome.alarms.clear(RUNNER_ALARM);
  await chrome.alarms.clear(ATS_ALARM);
  await saveRunner(st);
  return st;
}

chrome.alarms.onAlarm.addListener((a) => {
  if (a.name === RUNNER_ALARM) tick();
  else if (a.name === ATS_ALARM) atsTick();
  else if (a.name === FILL_ALARM) pullBackStale();
  else if (a.name === SCHEDULE_ALARM) scheduledStart();
});

// ---- scheduled start ----------------------------------------------
// The popup sets a date and time, an optional random delay (start up to N minutes later), and
// "Repeat every day". At that time the runner starts as if Start were pressed. A daily schedule
// then plans the next day (a new random delay each day); a one-time one is cleared.
// Chrome may drop alarms on a browser restart or an extension reload (the self-update), so the
// alarm is put back from storage every time the worker starts. Chrome fires a missed alarm when
// it next can (after sleep); a start more than SCHEDULE_LATE_MS late is skipped instead.
const SCHEDULE = "jsRunnerSchedule"; // chrome.storage.local: { at, daily, jitter, nextAt, last }
const SCHEDULE_ALARM = "runnerSchedule";
const SCHEDULE_LATE_MS = 2 * 3600 * 1000;
const DAY_MS = 24 * 3600 * 1000;

// The next start from a schedule: `at` itself (one-time), or `at`'s time of day on the first day
// it's still ahead (daily); plus a random 0..jitter minutes.
function planStart(sched, now = Date.now()) {
  let base = sched.at;
  if (sched.daily) while (base <= now) base += DAY_MS;
  if (base <= now) return null;
  return base + Math.floor(Math.random() * ((sched.jitter || 0) * 60000 + 1));
}

async function runnerSchedule() {
  const { [SCHEDULE]: sched = null } = await chrome.storage.local.get(SCHEDULE);
  return sched;
}

async function setSchedule({ at, daily, jitter }) {
  at = Number(at);
  jitter = Math.max(0, Math.min(120, Math.round(Number(jitter) || 0)));
  if (!Number.isFinite(at)) return { error: "Pick a date and time." };
  const sched = { at, daily: !!daily, jitter };
  sched.nextAt = planStart(sched);
  if (sched.nextAt == null) return { error: "That time has already passed. Pick a time in the future, or tick Repeat every day." };
  await chrome.storage.local.set({ [SCHEDULE]: sched });
  await chrome.alarms.create(SCHEDULE_ALARM, { when: sched.nextAt });
  return { schedule: sched };
}

async function clearSchedule() {
  await chrome.storage.local.remove(SCHEDULE);
  await chrome.alarms.clear(SCHEDULE_ALARM);
  return { schedule: null };
}

async function scheduledStart() {
  const sched = await runnerSchedule();
  if (!sched?.nextAt) return;
  const late = Date.now() - sched.nextAt;
  let last;
  if (late > SCHEDULE_LATE_MS) {
    last = { at: Date.now(), result: `Skipped the ${new Date(sched.nextAt).toLocaleString()} start: Chrome wasn't awake until ${Math.round(late / 60000)} minutes later.` };
  } else if ((await runnerState()).running) {
    last = { at: Date.now(), result: "It was already running at the scheduled time." };
  } else {
    await startRunner();
    last = { at: Date.now(), result: "Started on schedule." };
  }
  if (sched.daily) {
    const next = { ...sched, nextAt: planStart(sched), last };
    await chrome.storage.local.set({ [SCHEDULE]: next });
    await chrome.alarms.create(SCHEDULE_ALARM, { when: next.nextAt });
  } else {
    await chrome.storage.local.set({ [SCHEDULE]: { ...sched, nextAt: null, last } });
    await chrome.alarms.clear(SCHEDULE_ALARM);
  }
}

// Every worker start: the alarm back from storage (a missed time fires straight away).
(async () => {
  const sched = await runnerSchedule();
  if (!sched?.nextAt || (await chrome.alarms.get(SCHEDULE_ALARM))) return;
  if (sched.nextAt <= Date.now()) scheduledStart();
  else chrome.alarms.create(SCHEDULE_ALARM, { when: sched.nextAt });
})().catch((err) => console.error("[job tracker] restoring the schedule failed", err));

// ---- the tabs it opened -----------------------------------------------------------------
// The manifest adds the filler only on known job sites; this adds it on any company's site.
async function addFiller(tabId) {
  await waitForLoad(tabId);
  await injectFiller(tabId);
}

async function injectFiller(tabId) {
  try {
    await chrome.scripting.executeScript({ target: { tabId, allFrames: true }, files: ["extract.js", "simplify.js", "workday.js", "filler.js", "content.js"] });
  } catch (err) {
    console.warn("[job tracker] couldn't add the filler to tab", tabId, err);
  }
}

async function adoptTab(tab, job, st) {
  // A company-site tab opened from a runner tab: group it and make sure the filler runs. One
  // opened from a child window stays there to fill, and comes back like the rest (pullBack).
  if (job.child == null) {
    await groupTab(tab.id, st);
    await saveRunner(st);
  }
  await addFiller(tab.id);
}

// A tab opened by a runner tab's Apply becomes the job's tab: LinkedIn's Apply to the company
// site (external), or a posting's Apply (or Simplify's Start Application) that opens the form in
// a new tab, just after the filler said it pressed it (runnerApplying). Other new tabs (a link
// you click on a form) are left alone. The page that opened it is closed: it did its part.
chrome.tabs.onCreated.addListener(async (created) => {
  // The event can come before Chrome sets the opener; the tab itself has it by then.
  const tab = created.openerTabId != null ? created : await chrome.tabs.get(created.id).catch(() => created);
  if (tab.openerTabId == null) return;
  const tabs = await runnerTabs();
  const job = tabs[tab.openerTabId];
  if (!job || job.handedOff || job.applied) return;
  if (!job.external && !(Date.now() - (job.applyingAt || 0) < APPLY_FOLLOW_MS)) return;
  const { applyingAt, formSeen, ...rest } = job;
  const filling = job.child != null ? { child: tab.windowId, openedAt: Date.now() } : {};
  tabs[tab.id] = { ...rest, external: false, handedOff: false, ...filling };
  tabs[tab.openerTabId] = { ...job, handedOff: true };
  await saveRunnerTabs(tabs);
  await adoptTab(tab, job, await runnerState());
  chrome.tabs.remove(tab.openerTabId).catch(() => {});
});

// Apply can also load the form in the same tab, on another site: add the filler to every page a
// runner tab loads (the manifest only covers known job sites). It runs once per page.
chrome.tabs.onUpdated.addListener(async (tabId, info, tab) => {
  if (info.status !== "complete" && !info.url) return;
  const tabs = await runnerTabs();
  const job = tabs[tabId];
  if (!job || job.handedOff) return;
  if (SKIP_URL_RE.test(info.url || tab?.url || "")) {
    tabs[tabId] = { ...job, handedOff: true }; // closing it isn't the user's skip
    await saveRunnerTabs(tabs);
    jobStatus(job.id, "skipped", skipReason(info.url || tab?.url));
    chrome.tabs.remove(tabId).catch(() => {});
    return;
  }
  if (info.status === "complete") injectFiller(tabId);
});

chrome.tabs.onRemoved.addListener(async (tabId) => {
  const tabs = await runnerTabs();
  const job = tabs[tabId];
  if (!job) return;
  delete tabs[tabId];
  await saveRunnerTabs(tabs);
  if (!job.handedOff && !job.applied) jobStatus(job.id, "skipped", "closed without submitting");
  const st = await runnerState();
  if (tabId === st.searchTabId) {
    st.searchTabId = null;
    await saveRunner(st);
  }
});

// Called from background.js's message listener.
async function runnerMessage(msg, sender) {
  const tabId = sender.tab?.id;
  if (msg.type === "runnerWhoAmI") {
    const job = (await runnerTabs())[tabId];
    return job ? { job, config: await runnerConfig(), filling: job.child != null } : {};
  }
  if (msg.type === "runnerApplying") {
    // The filler is about to press a posting's Apply: a tab it opens now is the form (onCreated).
    const tabs = await runnerTabs();
    if (tabs[tabId]) {
      tabs[tabId] = { ...tabs[tabId], applyingAt: Date.now() };
      await saveRunnerTabs(tabs);
    }
    return {};
  }
  if (msg.type === "runnerFilled") {
    // From filler.js, any frame. stage "form": a form was seen, so a frame without one saying
    // "noForm" later doesn't bring the tab back early. "step": still going. Anything else: done, move it back.
    const tabs = await runnerTabs();
    const job = tabs[tabId];
    if (job?.child == null) return {};
    if (msg.stage === "form") {
      tabs[tabId] = { ...job, formSeen: true };
      await saveRunnerTabs(tabs);
      pilotReport(job.id, true);
    } else if (msg.stage === "step") {
      // A multi-step form (Workday) moved on a step: it stays in its window (visible, so Simplify
      // keeps filling), and the 6-minute fallback counts from now.
      tabs[tabId] = { ...job, formSeen: true, openedAt: Date.now() };
      await saveRunnerTabs(tabs);
    } else if (msg.stage !== "noForm" || !job.formSeen) {
      await pullBack(tabId);
    }
    return {};
  }
  if (msg.type === "runnerResult") {
    const tabs = await runnerTabs();
    const job = tabs[tabId];
    if (!job) return {};
    if (msg.status === "share") {
      tabs[tabId] = { ...job, handedOff: true };
      await saveRunnerTabs(tabs);
      api("/jobs/share", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ id: job.id }) }).catch(() => {});
      chrome.tabs.remove(tabId).catch(() => {});
    } else if (msg.status === "skipped") {
      tabs[tabId] = { ...job, handedOff: true }; // closing it isn't the user's skip
      await saveRunnerTabs(tabs);
      jobStatus(job.id, "skipped", msg.reason);
      chrome.tabs.remove(tabId).catch(() => {});
    } else if (msg.status === "external") {
      tabs[tabId] = { ...job, external: true };
      await saveRunnerTabs(tabs);
    } else {
      jobStatus(job.id, "ready", msg.reason);
      // Easy Apply filled up to its review step (or stopped on one it couldn't finish): into the
      // Jobs group, with the dialog still open, for you to check and submit.
      await pullBack(tabId);
    }
    return {};
  }
  if (msg.type === "runner") {
    if (msg.action === "searches") {
      const saved = await savedSearches();
      let defaults = [];
      try {
        defaults = (await runnerConfig()).searches;
      } catch {} // the tracker isn't running: no defaults to show
      return { searches: saved || defaults, saved: !!saved, defaults, ...(await searchFilters()) };
    }
    if (msg.action === "setFilters") {
      const f = {
        location: GEO_IDS[msg.location] ? msg.location : DEFAULT_FILTERS.location,
        workplace: (msg.workplace || []).filter((w) => WORKPLACE_CODES[w]),
        contract: !!msg.contract,
        easyOnly: !!msg.easyOnly,
        atsQueue: msg.atsQueue !== false,
      };
      await chrome.storage.local.set({ [FILTERS]: f });
      return f;
    }
    if (msg.action === "setSearches") {
      const list = [...new Set((msg.searches || []).map((t) => t.trim()).filter(Boolean))];
      if (list.length) await chrome.storage.local.set({ [SEARCHES]: list });
      else await chrome.storage.local.remove(SEARCHES);
      return { searches: list, saved: !!list.length };
    }
    // For the popup's status line: how many forms are filling in their own windows.
    const withFilling = async (st) => ({ ...st, filling: (await fillingWindows()).size });
    if (msg.action === "getSchedule") return { schedule: await runnerSchedule() };
    if (msg.action === "setSchedule") return setSchedule(msg);
    if (msg.action === "clearSchedule") return clearSchedule();
    if (msg.action === "start") return withFilling(await startRunner());
    if (msg.action === "stop") return withFilling(await stopRunner());
    return withFilling(await runnerState());
  }
  return null;
}

// A submit detected in a runner tab: that job is applied.
async function runnerApplied(tabId) {
  const tabs = await runnerTabs();
  const job = tabs[tabId];
  if (!job) return;
  tabs[tabId] = { ...job, applied: true };
  await saveRunnerTabs(tabs);
  jobStatus(job.id, "applied");
}

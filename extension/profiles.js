// Founders' X and LinkedIn profiles for the startup leads (loaded into background.js).
// The tracker decides which: X first, then LinkedIn, one shared daily cap.
// The tracker hands out one profile at a time (GET /leads/linkedin/next, which also enforces the
// daily cap). Each is opened in a background tab, read like a person would (About, then the
// Contact info overlay), and closed; what was read goes to POST /leads/linkedin/result.
// Pace: bursts of 3-7 profiles, 30-60 s apart, 5-15 min breaks, the same shape as the job runner.
// X: bursts of 2-3, 2-5 min apart.
// It takes turns with the runner: never while a runner tick is working or about to start.
const PROFILES = "jsProfiles";
const PROFILE_ALARM = "leadsProfiles";
const PROFILE_BURST = [3, 7];
const PROFILE_GAP_S = [30, 60];
const PROFILE_BREAK_MIN = [5, 15];
const X_BURST = [2, 3];    // X asked "are you a bot?"; X reads go slower: 2-5 min apart, 2-3 then a break
const X_GAP_S = [120, 300];
const PROFILE_IDLE_MIN = 30; // nothing to read (or the cap is reached): ask again after this

async function profileState() {
  const { [PROFILES]: st } = await chrome.storage.local.get(PROFILES);
  return { burstLeft: 0, nextAt: 0, readToday: 0, day: localDay(), note: "", ...st };
}
const saveProfiles = (st) => chrome.storage.local.set({ [PROFILES]: st });

function profileLater(st, seconds, note) {
  st.nextAt = Date.now() + seconds * 1000;
  st.note = note;
  chrome.alarms.create(PROFILE_ALARM, { when: st.nextAt });
}

// Runs inside the profile page. Self-contained: executeScript sends only this function.
function readProfilePage(step) {
  const clean = (s) => (s || "").replace(/\s+\n/g, "\n").replace(/[ \t]+/g, " ").trim();
  const missing = /page doesn.t exist|profile is not available|this page isn.t available/i.test(document.body?.innerText || "");
  const wall = /join linkedin|sign in to see|authwall/i.test(location.href + " " + (document.title || ""));
  if (step === "main") {
    let about = "";
    const anchor = document.getElementById("about");
    const section = anchor ? anchor.closest("section") : null;
    if (section) {
      const block = section.querySelector(".inline-show-more-text");
      const parts = block ? [block.innerText]
        : [...section.querySelectorAll("span[aria-hidden='true']")].filter((n) => !n.closest("h2, h3")).map((n) => n.innerText);
      about = clean([...new Set(parts.map((t) => t.trim()))].join("\n") || section.innerText).replace(/^About\s*/i, "");
    }
    return { missing, wall, about: about.slice(0, 2000), html: missing || wall ? "" : document.documentElement.outerHTML.slice(0, 400000) };
  }
  // The Contact info overlay (opened by its URL: <profile>/overlay/contact-info/).
  const dialog = document.querySelector("[role='dialog'], .artdeco-modal, .pv-contact-info");
  if (!dialog) return { dialog: false, missing, wall, html: document.documentElement.outerHTML.slice(0, 400000) };
  const unwrap = (href) => {
    try {
      const u = new URL(href, location.href);
      if (/linkedin\.com$/.test(u.hostname.replace(/^www\./, "")) && u.pathname.startsWith("/redir")) {
        return u.searchParams.get("url") || href;
      }
      return u.href;
    } catch { return href; }
  };
  const links = [...dialog.querySelectorAll("a[href]")].map((a) => unwrap(a.getAttribute("href")));
  const emails = links.filter((h) => h.startsWith("mailto:")).map((h) => decodeURIComponent(h.slice(7).split("?")[0]));
  const phones = [];
  for (const sec of dialog.querySelectorAll("section, li")) {
    const head = sec.querySelector("h3, header");
    if (head && /phone/i.test(head.innerText)) {
      for (const span of sec.querySelectorAll("span, li")) {
        const t = span.innerText.trim();
        if (/^\+?[\d\s().-]{8,}$/.test(t) && !phones.includes(t)) phones.push(t);
      }
    }
  }
  const websites = links.filter((h) => /^https?:/.test(h) && !/linkedin\.com\//.test(h));
  return { dialog: true, emails, phones, websites };
}

async function profileIssue(kind, url, note, html) {
  try {
    await api("/issues", {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ area: "leads", kind, url, note, html: html || null }),
    });
  } catch {}
}

async function readInTab(tabId, step) {
  const [res] = await chrome.scripting.executeScript({ target: { tabId }, func: readProfilePage, args: [step] });
  return res?.result || {};
}

async function readProfile(job) {
  const base = job.url.replace(/\/+$/, "") + "/";
  const tab = await chrome.tabs.create({ url: "about:blank", active: false });
  const out = { person_id: job.person_id, ok: true, about: "", emails: [], phones: [], websites: [] };
  try {
    await chrome.tabs.update(tab.id, { url: base });
    await waitForLoad(tab.id);
    await sleep(randInt(3, 7) * 1000); // reading the page
    const main = await readInTab(tab.id, "main");
    if (main.missing || main.wall) {
      out.ok = false;
      out.error = main.wall ? "LinkedIn asked to sign in" : "profile not found";
      return out;
    }
    out.about = main.about || "";
    if (job.follow) out.followed = await followIn(tab.id, followLinkedInPage);
    await chrome.tabs.update(tab.id, { url: base + "overlay/contact-info/" });
    await waitForLoad(tab.id);
    await sleep(randInt(2, 4) * 1000);
    const contact = await readInTab(tab.id, "contact");
    if (!contact.dialog) {
      profileIssue("linkedin_profile_no_contact_dialog", base, "the Contact info overlay didn't open", contact.html);
    } else {
      Object.assign(out, { emails: contact.emails, phones: contact.phones, websites: contact.websites });
    }
    if (!out.about && !main.html?.includes('id="about"')) {
      // Many profiles have no About; only worth a look if the overlay failed too.
      if (!contact.dialog) profileIssue("linkedin_profile_unreadable", base, "no About and no Contact info", main.html);
    }
    return out;
  } catch (e) {
    out.ok = false;
    out.error = String(e?.message || e);
    return out;
  } finally {
    chrome.tabs.remove(tab.id).catch(() => {});
  }
}

// X: the bio, the profile's website and links in the bio. Runs inside the page.
function readXPage() {
  const text = document.body?.innerText || "";
  const wall = /\/(i\/flow\/)?login/.test(location.pathname);
  const missing = /This account doesn.t exist|Account suspended|Hmm\.\.\.this page doesn.t exist/i.test(text);
  const name = document.querySelector("[data-testid='UserName']");
  if (!name) return { ready: false, wall, missing };
  const bioEl = document.querySelector("[data-testid='UserDescription']");
  const about = (bioEl?.innerText || "").replace(/\s*\n\s*/g, " ").trim();  // @mentions sit on their own lines
  const full = (a) => {
    const shown = (a.innerText || "").trim();
    // X shows the address without https:// and cuts long ones with "…"; then only t.co knows it.
    return shown && !shown.endsWith("…") && /^[\w.-]+\.[a-z]{2,}(\/\S*)?$/i.test(shown) ? `https://${shown}` : a.href;
  };
  const urlEl = document.querySelector("[data-testid='UserUrl']");
  const links = [urlEl, ...(bioEl ? bioEl.querySelectorAll("a[href]") : [])].filter(Boolean)
    .filter((a) => !/^\/(?!\/)/.test(a.getAttribute("href") || "") || a === urlEl)  // not @mentions or #tags
    .map(full);
  const emails = [...bioEl?.querySelectorAll("a[href^='mailto:']") || []].map((a) => a.getAttribute("href").slice(7));
  return { ready: true, wall, missing, about: about.slice(0, 2000), websites: [...new Set(links)], emails };
}

async function readX(job) {
  const tab = await chrome.tabs.create({ url: "about:blank", active: false });
  const out = { person_id: job.person_id, site: "x", ok: true, about: "", emails: [], phones: [], websites: [] };
  try {
    await chrome.tabs.update(tab.id, { url: job.url });
    await waitForLoad(tab.id);
    let page = {};
    for (let i = 0; i < 4; i++) {  // X draws the profile after load
      await sleep(randInt(3, 6) * 1000);
      const [res] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: readXPage });
      page = res?.result || {};
      if (page.ready || page.wall || page.missing) break;
    }
    if (page.wall || page.missing || !page.ready) {
      out.ok = false;
      out.error = page.wall ? "X asked to sign in" : page.missing ? "account not found" : "profile didn't load";
      if (page.wall) profileIssue("x_signed_out", job.url, "X asked to sign in: sign in to X in this Chrome");
      return out;
    }
    Object.assign(out, { about: page.about, websites: page.websites, emails: page.emails });
    if (job.follow) out.followed = await followIn(tab.id, followXPage, [new URL(job.url).pathname.split("/")[1]]);
    return out;
  } catch (e) {
    out.ok = false;
    out.error = String(e?.message || e);
    return out;
  } finally {
    chrome.tabs.remove(tab.id).catch(() => {});
  }
}

// Follows: only the profile's own button, matched by its handle or name. The pages
// also show "Follow" and "Connect" buttons for suggested people; those are never touched, and
// Connect or Message never is. Run inside the page; returns done | already | failed.
async function followXPage(handle) {
  const h = String(handle).toLowerCase();
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  const label = (b) => (b.getAttribute("aria-label") || "").toLowerCase();
  const following = () => [...document.querySelectorAll("[data-testid$='-unfollow']")].some((b) => label(b).endsWith(`@${h}`));
  if (following()) return "already";
  const btn = [...document.querySelectorAll("[data-testid$='-follow']")].find((b) => label(b) === `follow @${h}`);
  if (!btn) return "failed";
  btn.click();
  for (let i = 0; i < 8; i++) {
    await wait(500);
    if (following()) return "done";
  }
  return "failed";
}

async function followLinkedInPage() {
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  // The name: from the title ("Bek A. | LinkedIn"); LinkedIn moved it from an h1 to an h2.
  const fromTitle = (document.title || "").replace(/^\(\d+\)\s*/, "").split(" | ")[0].trim();
  const heading = [...document.querySelectorAll("main h1, main h2")].find((h) => h.innerText.trim() === fromTitle)
    || document.querySelector("main h1, main h2");
  const name = fromTitle || (heading?.innerText || "").trim();
  if (!name) return "failed";
  const vis = (e) => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
  const all = () => [...document.querySelectorAll("main button, main [role='button']")];
  const done = () => all().some((b) => [`Following ${name}`, `Unfollow ${name}`].includes(b.getAttribute("aria-label")));
  const followBtn = () => all().find((b) => b.getAttribute("aria-label") === `Follow ${name}` && vis(b));
  if (done()) return "already";
  let btn = followBtn();
  if (!btn) {  // Follow sits under "More" when Connect is the main button
    const top = heading?.closest("section") || document.querySelector("main");
    const more = [...top.querySelectorAll("button")].find((b) => /^More( actions)?$/.test(b.getAttribute("aria-label") || "") && vis(b));
    if (!more) return "failed";
    more.click();
    await wait(1200);
    if (done()) {
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      return "already";
    }
    btn = followBtn();
    if (!btn) {
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      return "failed";
    }
  }
  btn.click();
  for (let i = 0; i < 8; i++) {
    await wait(500);
    if (done() || !all().some((b) => b.getAttribute("aria-label") === `Follow ${name}`)) return "done";
  }
  return "failed";
}

async function followIn(tabId, func, args = []) {
  await sleep(randInt(2, 5) * 1000);  // a person reads before clicking
  const [res] = await chrome.scripting.executeScript({ target: { tabId }, func, args });
  return res?.result || "failed";
}

// A LinkedIn profile read earlier, opened again only to follow.
async function followOnly(job) {
  const tab = await chrome.tabs.create({ url: "about:blank", active: false });
  const out = { person_id: job.person_id, site: "linkedin", mode: "follow", ok: true };
  try {
    await chrome.tabs.update(tab.id, { url: job.url });
    await waitForLoad(tab.id);
    await sleep(randInt(3, 6) * 1000);
    const main = await readInTab(tab.id, "main");
    if (main.missing || main.wall) {
      out.followed = "failed";
      return out;
    }
    out.followed = await followIn(tab.id, followLinkedInPage);
    return out;
  } catch (e) {
    out.followed = "failed";
    out.error = String(e?.message || e);
    return out;
  } finally {
    chrome.tabs.remove(tab.id).catch(() => {});
  }
}

let profileBusy = false;
async function profileTick() {
  if (profileBusy) return;
  profileBusy = true;
  try {
    const st = await profileState();
    if (st.day !== localDay()) Object.assign(st, { day: localDay(), readToday: 0 });
    // Take turns with the job runner: not while it works, nor right before its next step.
    const run = await runnerState();
    if (ticking || (run.running && run.nextAt && run.nextAt - Date.now() < 45000)) {
      profileLater(st, randInt(60, 120), "Waiting for the job runner's turn to pass.");
      return saveProfiles(st);
    }
    let job;
    try {
      job = await (await api("/leads/linkedin/next")).json();
    } catch {
      profileLater(st, PROFILE_IDLE_MIN * 60, "Tracker offline.");
      return saveProfiles(st);
    }
    if (!job?.person_id && !job?.draft_id) {
      // a LinkedIn message from /outreach due sooner than the idle wait: ask again then
      const idle = Math.min(PROFILE_IDLE_MIN * 60, job?.wait_s || Infinity);
      profileLater(st, idle, "No founder profiles to read now (or today's cap is reached).");
      return saveProfiles(st);
    }
    if (job.mode === "message") {
      const sent = await sendLinkedIn(job);
      try {
        await api("/outreach/linkedin/result", {
          method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(sent),
        });
      } catch {} // unanswered for 30 min: the tracker marks it failed and asks you to check LinkedIn
    } else {
      const result = job.site === "x" ? await readX(job) : job.mode === "follow" ? await followOnly(job) : await readProfile(job);
      try {
        await api("/leads/linkedin/result", {
          method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(result),
        });
      } catch {} // the profile goes back in the queue after 30 min
    }
    st.readToday++;
    const isX = job.site === "x";
    if (st.burstLeft <= 0) st.burstLeft = randInt(...(isX ? X_BURST : PROFILE_BURST));
    if (isX) st.burstLeft = Math.min(st.burstLeft, X_BURST[1]);
    st.burstLeft--;
    const did = job.mode === "message" ? "Messaged" : "Read";
    if (st.burstLeft > 0) profileLater(st, randInt(...(isX ? X_GAP_S : PROFILE_GAP_S)), `${did} ${job.name} (${job.company}).`);
    else profileLater(st, randInt(PROFILE_BREAK_MIN[0] * 60, PROFILE_BREAK_MIN[1] * 60), "Break between profile bursts.");
    await saveProfiles(st);
  } catch (err) {
    console.error("[job tracker] profile tick failed", err);
    const st = await profileState();
    profileLater(st, 300, "Something went wrong; trying again in 5 minutes.");
    await saveProfiles(st);
  } finally {
    profileBusy = false;
  }
}

chrome.alarms.onAlarm.addListener((a) => {
  if (a.name === PROFILE_ALARM) profileTick();
});
// After a worker restart or reload: make sure the next profile tick is scheduled.
(async () => {
  if (await chrome.alarms.get(PROFILE_ALARM)) return;
  const st = await profileState();
  chrome.alarms.create(PROFILE_ALARM, { when: Math.max(Date.now() + 60000, st.nextAt || 0) });
})();

// LinkedIn job source for the runner (runner.js). Three jobs:
//  - on a search page: read the job cards
//  - on a search page: select a card and read its "Apply on company website" link
//  - on a job page opened by the runner: skip onsite/hybrid, then click the external Apply
//    link so the company's form opens in a new tab.
//  - Easy Apply, inline in the runner's own search tab (applyInline): select the card
//    (or use an older job's /jobs/view/ page), fill every step, then on the review step press
//    "Submit application" only when every tool-written answer is Claude's and nothing is
//    missing; otherwise close and press LinkedIn's "Save" so it stays a draft. The one place the
//    tracker sends an application (the user's exception to never-submit; pressSubmit).
// Selectors break when LinkedIn changes its markup; failures are reported as issues with
// the page HTML, for the nightly review.
(() => {
  if (globalThis.jsLinkedIn) return;
  globalThis.jsLinkedIn = true;

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const rand = (a, b) => a + Math.random() * (b - a);
  const pause = (a, b) => sleep(rand(a, b) * (globalThis.jsLinkedInPace ?? 1)); // tests shorten every pause
  const clean = (t) => (t || "").replace(/\s+/g, " ").trim();
  const send = (msg) => new Promise((resolve) => chrome.runtime.sendMessage(msg, resolve));

  // The runner may click only these, and never anything that submits.
  const ALLOWED_RE = /^(easy apply|apply|next|continue|continue to next step|review|review your application|continue applying)\b/i;
  const FORBIDDEN_RE = /submit|send application/i;

  function runnerClick(el) {
    const text = clean(el?.innerText || el?.getAttribute("aria-label"));
    if (!el || FORBIDDEN_RE.test(text) || !ALLOWED_RE.test(text)) {
      console.debug("[job tracker] refused to click", text, el);
      return false;
    }
    el.click();
    return true;
  }

  async function waitFor(fn, ms = 15000, every = 300) {
    const end = Date.now() + ms;
    while (Date.now() < end) {
      const v = fn();
      if (v) return v;
      await sleep(every);
    }
    return null;
  }

  const issue = (kind, note) =>
    send({ type: "issue", data: { area: "applying", kind, url: location.href, note, html: document.documentElement.outerHTML } });

  // ---- search page ----------------------------------------------------------------------
  // Two layouts: the classic /jobs/search/ list (cards with data-job-id and a /jobs/view/
  // link), and the newer /jobs/search-results/ one (cards keyed "job-card-component-ref-<id>",
  // with no link: the id is in the key).
  const NEW_CARD = '[componentkey^="job-card-component-ref-"]';
  const CARD = `[data-occludable-job-id], [data-job-id], ${NEW_CARD}`;

  function classicCard(card) {
    const id = card.getAttribute("data-occludable-job-id") || card.getAttribute("data-job-id");
    const link = card.querySelector('a[href*="/jobs/view/"]');
    const title = card.querySelector(".job-card-list__title--link, .job-card-list__title, .job-card-container__link") || link;
    const company = card.querySelector(".artdeco-entity-lockup__subtitle, .job-card-container__primary-description, .job-card-container__company-name");
    return {
      id,
      // The visible title; the link's label repeats it with extras like "with verification".
      role: clean(title?.querySelector('strong, span[aria-hidden="true"]')?.innerText || title?.getAttribute("aria-label") || title?.innerText),
      company: clean(company?.innerText),
    };
  }

  function newCard(card) {
    const id = card.getAttribute("componentkey").replace("job-card-component-ref-", "");
    // Title, company and location are the first three blocks of the card's text column.
    const titleSpan = card.querySelector('p span[aria-hidden="true"]');
    let block = titleSpan?.closest("p");
    while (block && block.parentElement && !block.nextElementSibling) block = block.parentElement;
    const company = block?.nextElementSibling;
    return { id, role: clean(titleSpan?.innerText), company: clean(company?.innerText) };
  }

  function cardInfo(card) {
    const info = card.matches(NEW_CARD) ? newCard(card) : classicCard(card);
    const text = card.innerText || "";
    return {
      id: info.id,
      url: `https://www.linkedin.com/jobs/view/${info.id}/`,
      role: (info.role || "").replace(/ with verification$/i, "") || null,
      company: info.company || null,
      easy_apply: /easy apply/i.test(text),
      applied: /\bApplied\b/.test(text),
      onsite: /\b(on-?site|hybrid)\b/i.test(text) && !/\bremote\b/i.test(text),
      workplace: /\bremote\b/i.test(text) ? "Remote" : /\bhybrid\b/i.test(text) ? "Hybrid" : /\bon-?site\b/i.test(text) ? "In person" : null,
    };
  }

  // The element that scrolls the card list (its class names change; its behaviour doesn't).
  function scroller(card) {
    for (let el = card?.parentElement; el && el !== document.body; el = el.parentElement) {
      const y = getComputedStyle(el).overflowY;
      if ((y === "auto" || y === "scroll") && el.scrollHeight > el.clientHeight) return el;
    }
    return document.scrollingElement;
  }

  const noResults = () =>
    document.querySelector(".jobs-search-no-results-banner") || /no matching jobs found/i.test(document.body?.innerText || "");

  // The line LinkedIn puts in the list once the exact matches run out (seen live):
  // the cards after it are "related" jobs, not matches. With Under 10 applicants on, it means that
  // filter is used up, so the runner goes on with the same search without it.
  const RELATED_RE = /^we found more results related to your search/i;
  const relatedLine = () => [...document.querySelectorAll("p, h2, h3, div")].find((e) => e.children.length === 0 && RELATED_RE.test(clean(e.innerText)));

  async function readCards() {
    if (/\/(login|authwall|checkpoint)/.test(location.pathname)) return { signedOut: true, cards: [] };
    await waitFor(() => document.querySelector(CARD) || noResults(), 20000);
    const list = scroller(document.querySelector(CARD));
    // Cards render as they scroll into view: scroll like a person reading the list.
    for (let i = 0; i < 10 && list && list.scrollTop + list.clientHeight < list.scrollHeight - 2; i++) {
      list.scrollBy(0, rand(400, 800));
      await pause(300, 900);
    }
    const seen = new Map();
    const related = relatedLine();
    for (const card of document.querySelectorAll(CARD)) {
      if (card.parentElement?.closest(NEW_CARD)) continue; // the new layout nests a copy of the key
      if (related && related.compareDocumentPosition(card) & Node.DOCUMENT_POSITION_FOLLOWING) continue; // not a match
      const info = cardInfo(card);
      if (info.id && /^\d+$/.test(info.id) && !seen.has(info.id)) seen.set(info.id, info);
    }
    const cards = [...seen.values()];
    if (!cards.length && !noResults() && !related) {
      issue("linkedin_no_cards", "search page had no job cards the runner could read");
    }
    return related ? { cards, related: true } : { cards };
  }

  // Selects a card on the search page and reads the job's "Apply on company website" link
  // from the details pane, so the company's form can be opened without the LinkedIn job page.
  // Returns {url}, {easyApply: true}, or {} when the pane shows neither.
  // Only the pane's Apply button counts: links in the description also go through
  // /safety/go/, and the filter bar has its own "Easy Apply".

  function externalHref(a) {
    const u = new URL(a.href, location.href);
    if (/\/safety\/go\/?$/.test(u.pathname)) return u.searchParams.get("url");
    if (!/(^|\.)linkedin\.com$/.test(u.hostname)) return u.href;
    return u.searchParams.get("url") || null;
  }

  // The job's company URL, asked from the API LinkedIn's own page uses, as the signed-in page does.
  async function applyUrlFromApi(id) {
    const csrf = (document.cookie.match(/JSESSIONID="?([^";]+)/) || [])[1];
    const headers = { "x-restli-protocol-version": "2.0.0", accept: "application/vnd.linkedin.normalized+json+2.1" };
    if (csrf) headers["csrf-token"] = csrf;
    for (const q of ["", "?decorationId=com.linkedin.voyager.deco.jobs.web.shared.WebFullJobPosting-65"]) {
      try {
        const r = await fetch(`/voyager/api/jobs/jobPostings/${id}${q}`, { credentials: "include", headers });
        if (!r.ok) continue;
        const m = (await r.text()).match(/"companyApplyUrl"\s*:\s*("(?:[^"\\]|\\.)*")/);
        if (m) return JSON.parse(m[1]);
      } catch {}
    }
    return null;
  }

  const paneJobId = () => new URLSearchParams(location.search).get("currentJobId");
  const shown = (sel) => [...document.querySelectorAll(sel)].filter((b) => b.offsetParent);
  const labelOf = (b) => clean(b.getAttribute("aria-label") || b.innerText);
  const isFilter = (b) =>
    /filter/i.test(b.getAttribute("aria-label") || "") ||
    b.closest('[role="radio"], [role="checkbox"], [aria-checked], [aria-pressed], [aria-label*="filter" i], .search-reusables__filters-bar');

  const siteLinks = () =>
    shown("a[href]").filter((a) => /company website/i.test(labelOf(a)) || (/^apply$/i.test(clean(a.innerText)) && /\/safety\/go\/|externalApply/.test(a.href)));
  // The classic layout's Apply is <button role="link" aria-label="Apply to … on company website">,
  // with no URL in the page: LinkedIn's page asks its API for it when the button is pressed.
  const siteButtons = () => shown("button").filter((b) => !isFilter(b) && /on company website/i.test(b.getAttribute("aria-label") || ""));
  const easyButtons = () =>
    shown("a, button").filter((b) => !isFilter(b) && (b.hasAttribute("aria-label") ? /^easy apply to\b/i.test(clean(b.getAttribute("aria-label"))) : /^easy apply$/i.test(clean(b.innerText))));


  // What the pane's Apply buttons say: it changes with the job even when LinkedIn reuses the button.
  const applySig = () => [...siteLinks(), ...siteButtons(), ...easyButtons()].map((b) => b.href || labelOf(b)).join("|");

  // Shows a card's job in the side pane. {missing}, {unread} (the pane didn't load it), or {}.
  async function selectCard(id) {
    const card = document.querySelector(`[componentkey="job-card-component-ref-${id}"], [data-occludable-job-id="${id}"], [data-job-id="${id}"]`);
    if (!card && paneJobId() !== id) return { missing: true };
    if (paneJobId() !== id) {
      const before = applySig();
      card.scrollIntoView({ block: "center" });
      await pause(400, 900);
      // A card is a job selector, not an action: this click can't submit anything.
      (card.querySelector('a[href*="/jobs/view/"]') || card).click();
      if (!(await waitFor(() => paneJobId() === id, 8000))) return { unread: true };
      // The pane swaps its contents a moment after the URL changes.
      await waitFor(() => applySig() && applySig() !== before, 4000);
    }
    // No Apply button of any kind yet: the pane hasn't loaded this job. Not the same as "no link".
    const anyApply = () => applySig() || shown(".jobs-apply-button, .jobs-s-apply button").length;
    if (!(await waitFor(anyApply, 8000))) return { unread: true };
    return {};
  }

  async function companyLink(id) {
    const sel = await selectCard(id);
    if (sel.missing || sel.unread) return sel;
    await pause(800, 1800); // glance at the posting
    for (const a of siteLinks()) {
      const url = externalHref(a);
      if (url && /^https?:/.test(url)) return { url };
    }
    if (easyButtons().length) return { easyApply: true };
    if (siteButtons().length) {
      const raw = await applyUrlFromApi(id);
      const url = raw && externalHref({ href: raw });
      if (url && /^https?:/.test(url)) return { url };
    }
    // Some jobs show a plain Apply button with no link to read: keep the page for the nightly review.
    const applies = shown("a, button").filter((b) => !isFilter(b) && /apply/i.test(labelOf(b))).map((b) => `${b.tagName} "${labelOf(b)}"`);
    issue("linkedin_no_company_link", `no company link or Easy Apply in the pane; apply buttons: ${applies.join(", ") || "none"}`);
    return {};
  }

  // ---- job page -------------------------------------------------------------------------
  // The job's details. LinkedIn's newer job page has no named classes at all, only
  // generated ones: there, the page's <main> counts once it shows an Apply button or says it's closed.
  function topCard() {
    const classic = document.querySelector(
      ".job-details-jobs-unified-top-card__container--two-pane, .jobs-unified-top-card, .job-details-jobs-unified-top-card__primary-description-container, .jobs-details__main-content",
    );
    if (classic) return classic;
    const main = document.querySelector("main") || document.body;
    const ready = easyButtons().length || applyButton() || /no longer accepting applications/i.test(main?.innerText || "");
    return ready ? main : null;
  }

  function applyButton() {
    const buttons = [...document.querySelectorAll(".jobs-apply-button, .jobs-s-apply button, button[aria-label*='Apply' i], a[aria-label*='Apply' i]")];
    return buttons.find((b) => b.offsetParent && /apply/i.test(clean(b.innerText || b.getAttribute("aria-label"))));
  }

  // The Easy Apply dialog: the classic modal, or the newer layout's native <dialog data-testid="dialog">.
  // LinkedIn may show two at once: the application, and "Save this application?" on top of it.
  const DIALOGS = ".jobs-easy-apply-modal, [data-test-modal][role='dialog'], div[role='dialog'], dialog[open], [data-testid='dialog'][open]";
  const dialogs = () => [...document.querySelectorAll(DIALOGS)].filter((d) => d.offsetParent || d.open);
  const isSavePrompt = (d) => /save this application/i.test(clean(d.innerText));
  const dialog = () => dialogs().find((d) => !isSavePrompt(d)) || null;
  const savePrompt = () => dialogs().find(isSavePrompt) || null;
  // A step that has finished loading: it shows the button that moves on (or the review step's Submit).
  const STEP_BUTTON = /^(next|continue|review|review your application|continue to next step|submit application)\b/i;
  const buttonIn = (root, re) => [...root.querySelectorAll("button")].find((b) => b.offsetParent && re.test(clean(b.innerText || b.getAttribute("aria-label"))));

  // auto (the runner inline): on the review step, submit only when every answer the tracker
  // wrote is Claude's (or yours: a Slack reply, the cover letter) and nothing is missing; otherwise,
  // and wherever it stops early, save the application as a LinkedIn draft. Without auto it stops on
  // the review step for you, as before.
  async function easyApply(btn, auto = false) {
    runnerClick(btn);
    const stop = (reason) => (auto ? saveDraft(reason) : { status: "ready", reason });
    for (let step = 0; step < 15; step++) {
      // Wait for the step's contents, not just the dialog: it opens empty ("Apply to X") and fills in a moment later.
      const dlg = await waitFor(() => {
        const d = dialog();
        return d && buttonIn(d, STEP_BUTTON) && d;
      }, 20000);
      if (!dlg) {
        issue("linkedin_easy_apply_no_modal", "Easy Apply didn't open a dialog");
        return { status: auto ? "unread" : "ready", reason: "Easy Apply didn't open; finish it by hand" };
      }
      await sleep(rand(800, 1600));
      const stillEmpty = await globalThis.jsFiller.fillWithin(dlg);
      if (buttonIn(dlg, /submit application/i)) {
        if (auto) return finish(dlg);
        globalThis.jsFiller.status('ready. Check the answers, then press "Submit application" yourself.', { important: true });
        return { status: "ready", reason: stillEmpty ? `${stillEmpty} required fields need you` : null };
      }
      if (stillEmpty) {
        globalThis.jsFiller.status(`${stillEmpty} required field(s) need you on this step.`, { important: true });
        return stop(missingReason(dlg) || `${stillEmpty} required fields need you`);
      }
      const moved = await nextStep(dlg, step);
      if (moved !== true) return stop(moved);
      await pause(800, 1600);
    }
    issue("linkedin_easy_apply_too_many_steps", "15 steps without reaching Submit application");
    return stop("more steps than expected");
  }

  // ---- moving on a step --------------------------------------------------------
  // 52 of 141 drafts said "more steps than expected": LinkedIn refused a step (an answer like
  // "80000 INR/yr" in a number box) and the old error check only knew the classic layout's classes,
  // so Next was pressed on the same step 15 times. Now each Next must change the step; if it
  // doesn't, LinkedIn's message is read, and a "number" complaint gets one retry with the tracker's
  // answers as bare numbers.
  const STEP_MARKS = "h1, h2, h3, [role=progressbar], progress";
  function stepSig(d) {
    if (!d) return "closed";
    const labels = globalThis.jsFiller.controls(d).map((c) => c.label);
    const marks = [...d.querySelectorAll(STEP_MARKS)].map((e) => clean(e.innerText) || e.getAttribute("aria-valuenow") || e.value);
    const buttons = [...d.querySelectorAll("button")].filter((b) => b.offsetParent).map((b) => clean(b.innerText || b.getAttribute("aria-label")));
    return JSON.stringify([labels, marks, buttons]);
  }

  // LinkedIn's complaint about the step, or "": its error markup (classic), role=alert, what an
  // invalid field points to, else any short line that reads like a form error. Never the tracker's notes.
  const ERROR_RE = /enter a (valid |whole |decimal )?number|(whole|decimal) number|please (enter|make|select|provide|answer)|is required|must be|(larger|greater|less|smaller) than|between -?\d+(\.\d+)? and|invalid/i;
  function stepError(d) {
    if (!d) return "";
    const els = [...d.querySelectorAll(".artdeco-inline-feedback--error, [data-test-form-element-error-messages], [role=alert]")];
    for (const f of d.querySelectorAll('[aria-invalid="true"]')) {
      for (const id of `${f.getAttribute("aria-describedby") || ""} ${f.getAttribute("aria-errormessage") || ""}`.split(/\s+/)) {
        const e = id && document.getElementById(id);
        if (e) els.push(e);
      }
    }
    const labels = new Set(globalThis.jsFiller.controls(d).map((c) => clean(c.label).toLowerCase()));
    for (const e of d.querySelectorAll("span, div, p, li")) {
      const t = clean(e.innerText);
      if (t && t.length < 160 && !e.children.length && ERROR_RE.test(t) && !e.closest("label, legend")
          && !labels.has(t.toLowerCase())) els.push(e);
    }
    const texts = els.filter((e) => e.offsetParent && !e.closest("[data-js-filler]")).map((e) => clean(e.innerText)).filter(Boolean);
    return [...new Set(texts)].join("; ").slice(0, 300);
  }

  // Presses Next (or Review) and waits for the step to change. true, or the reason to stop.
  async function nextStep(dlg, step) {
    for (let attempt = 0; ; attempt++) {
      const before = stepSig(dialog() || dlg);
      const next = buttonIn(dialog() || dlg, /^(next|continue|review|review your application|continue to next step)\b/i);
      if (!next || !runnerClick(next)) {
        issue("linkedin_easy_apply_stuck", `no Next/Review button on step ${step + 1}`);
        return "stopped on a step it couldn't move past";
      }
      const scale = globalThis.jsLinkedInPace ?? 1; // tests shorten the waits too
      if (await waitFor(() => stepSig(dialog()) !== before, Math.max(800, 8000 * scale), 100)) return true;
      const d = dialog() || dlg;
      const err = await waitFor(() => stepError(d), Math.max(400, 2000 * scale), 100) || "";
      if (attempt === 0 && /number/i.test(err) && (await globalThis.jsFiller.numbersOnly(d, /whole/i.test(err)))) {
        await pause(600, 1200);
        continue; // the same step again, with bare numbers
      }
      issue("linkedin_easy_apply_not_accepted", `step ${step + 1}: Next didn't move on. ${err || "LinkedIn showed no error"}`);
      globalThis.jsFiller.status(`LinkedIn didn't accept this step${err ? `: ${err}` : ""}. Please fix it.`, { important: true });
      return err ? `LinkedIn didn't accept an answer: ${err}` : "Next didn't move on (LinkedIn showed no error)";
    }
  }

  // ---- submit or save (auto only) ------------------------------------------------------
  function missingReason(dlg) {
    const empty = globalThis.jsFiller.fields(dlg).filter((f) => f.required && !f.final).map((f) => f.label);
    const slack = globalThis.jsFiller.waitingOnSlack?.() || [];
    const names = [...new Set([...slack, ...empty])];
    return names.length ? `not answered: ${names.slice(0, 3).join("; ")}${names.length > 3 ? ` and ${names.length - 3} more` : ""}` : null;
  }

  // Why this application can't be submitted automatically, or null: an answer not Claude's (or
  // yours), or one that looks injected (a secret, a link or email that isn't yours, a wall of text
  // in a short field; filler.js trustHold), or a required field left empty.
  function holdReason(dlg) {
    return globalThis.jsFiller.trustHold(dlg) || missingReason(dlg);
  }

  // The only button the runner presses that sends an application. Exactly this text, inside the
  // Easy Apply dialog, after holdReason found nothing.
  function pressSubmit(dlg) {
    const btn = [...dlg.querySelectorAll("button")].find((b) => b.offsetParent && /^submit application$/i.test(clean(b.innerText || b.getAttribute("aria-label"))));
    if (!btn || btn.disabled) return false;
    btn.click();
    return true;
  }

  // A US-only sign in the job: flagged, never skipped, so an application the runner would
  // submit by itself is saved as a draft for you instead. A weak sign only shows on the form.
  const usOnlyReason = () => globalThis.jsFiller.usOnlyHold();

  async function finish(dlg) {
    const hold = holdReason(dlg) || (await usOnlyReason());
    if (hold) return saveDraft(hold);
    await pause(1500, 3500); // read the review step like a person would
    if (!pressSubmit(dlg)) return saveDraft("couldn't press Submit application");
    const sent = await waitFor(() => /application (was )?sent|you applied|application submitted/i.test(clean(dialog()?.innerText)) || !dialog(), 20000);
    if (!sent) {
      issue("linkedin_easy_apply_no_confirmation", "pressed Submit application, no confirmation showed");
      return { status: "ready", reason: "submitted? LinkedIn showed no confirmation; check it" };
    }
    await pause(1000, 2500);
    closeDialog(); // the "application sent" dialog (its Done or Dismiss)
    return { status: "submitted" };
  }

  function closeDialog() {
    const d = dialog();
    if (!d) return false;
    const btn = d.querySelector('button[aria-label="Dismiss"], button[data-test-modal-close-btn], button.artdeco-modal__dismiss') ||
      buttonIn(d, /^(done|not now)$/i);
    if (!btn) return false;
    btn.click(); // closes a dialog: never a submit (Dismiss, Done, Not now)
    return true;
  }

  // Closes the application with LinkedIn's "Save this application?" → Save (never Discard).
  async function saveDraft(reason) {
    if (!closeDialog()) {
      issue("linkedin_easy_apply_no_dismiss", "couldn't find the dialog's Dismiss to save the application");
      return { status: "ready", reason: `${reason}; couldn't save it, it's still open` };
    }
    const confirm = await waitFor(() => {
      const d = savePrompt();
      return d && buttonIn(d, /^save$/i);
    }, 6000);
    if (!confirm) {
      // No question asked (nothing was filled yet, or LinkedIn changed): the draft may be lost.
      issue("linkedin_easy_apply_no_save_prompt", `closed without a "Save this application?" prompt (${reason})`);
      return { status: "saved", reason: `${reason} (LinkedIn didn't offer to save it)` };
    }
    confirm.click(); // "Save": keeps the draft, sends nothing
    await waitFor(() => !savePrompt() && !dialog(), 6000);
    return { status: "saved", reason };
  }

  // The runner, inline: apply to an Easy Apply job right here, in the search tab. On a
  // search page the card is selected so the job shows in the side pane; on a /jobs/view/ page (an
  // older job from the backlog) the page itself is used. Returns {status: submitted | saved |
  // skipped | unread | ready, reason}.
  async function applyInline(job, cfg) {
    const id = String(job.id).replace(/^linkedin:/, "");
    globalThis.jsEasyJob = { url: `https://www.linkedin.com/jobs/view/${id}/`, company: job.company || null, role: job.role || null };
    let btn;
    if (/^\/jobs\/view\//.test(location.pathname)) {
      const skip = await jobPageSkip(cfg);
      if (skip) return skip;
      btn = await waitFor(() => easyButtons()[0] || applyButton(), 10000);
      if (!btn || !/easy apply/i.test(clean(btn.innerText || btn.getAttribute("aria-label")))) {
        return { status: "skipped", reason: "not Easy Apply any more" };
      }
    } else {
      const sel = await selectCard(id);
      if (sel.missing || sel.unread) return { status: "unread" };
      if (/no longer accepting applications/i.test(clean(topCard()?.innerText || ""))) return { status: "skipped", reason: "closed" };
      btn = easyButtons()[0];
      if (!btn) return { status: "unread" };
      await pause(800, 1800); // glance at the posting
    }
    globalThis.jsFiller.reset?.();
    try {
      return await easyApply(btn, true);
    } finally {
      globalThis.jsEasyJob = null;
    }
  }

  // A job page to leave alone: {status: skipped | ready, reason}, or null to go on.
  async function jobPageSkip(cfg) {
    const top = await waitFor(() => topCard()?.innerText && topCard(), 20000);
    if (!top) {
      issue("linkedin_no_top_card", "job page had no top card");
      return { status: "ready", reason: "page didn't look like a job; check it" };
    }
    await sleep(rand(1500, 4000)); // read the posting like a person would
    const text = clean(top.innerText);
    const workplace = (cfg.skip_workplace || []).find((w) => new RegExp(`\\b${w.replace("-", "[- ]?")}\\b`, "i").test(text));
    if (workplace && !/\bRemote\b/i.test(text)) return { status: "skipped", reason: workplace };
    if (/\bApplied \d+ \w+ ago\b|Application submitted/i.test(text)) return { status: "skipped", reason: "already applied on LinkedIn" };
    if (/no longer accepting applications/i.test(clean(document.body.innerText))) return { status: "skipped", reason: "closed" };
    return null;
  }

  async function prepareJob(job, cfg) {
    const skip = await jobPageSkip(cfg);
    if (skip) return skip;

    const btn = await waitFor(applyButton, 10000);
    if (!btn) {
      issue("linkedin_no_apply_button", "no Apply button found");
      return { status: "skipped", reason: "no apply button" };
    }
    if (/easy apply/i.test(clean(btn.innerText || btn.getAttribute("aria-label")))) {
      // runner.easy_apply: "fill" (the default) fills it up to review; "slack" sends it to Slack instead.
      return cfg.easy_apply === "fill" ? easyApply(btn) : { status: "share" };
    }

    // Company site: the form opens in a new tab, which the runner adopts.
    runnerClick(btn);
    // Sometimes LinkedIn asks first whether to share the profile; carry on.
    const cont = await waitFor(() => {
      const d = dialog();
      return d && buttonIn(d, /^continue\b/i);
    }, 4000);
    if (cont) runnerClick(cont);
    return { status: "external" };
  }

  // ---- "Under 10 applicants" ----------------------------------------------------
  // The f_EA=true link setting alone doesn't hold on the new layout, so the filter is turned on the
  // way a person does: pointer to "All filters", click, find the "Under 10 applicants" toggle, click
  // it if it's off, then "Show results". These clicks never submit anything (no runnerClick needed).
  const FEW_RE = /^under 10 applicants$/i;

  function pointClick(el) {
    el.scrollIntoView({ block: "center" });
    const r = el.getBoundingClientRect();
    const at = { bubbles: true, cancelable: true, view: window, clientX: r.left + r.width * rand(0.3, 0.7), clientY: r.top + r.height * rand(0.3, 0.7) };
    for (const t of ["pointerover", "mouseover", "pointermove", "mousemove", "pointerdown", "mousedown"]) {
      el.dispatchEvent(new (t.startsWith("pointer") ? PointerEvent : MouseEvent)(t, at));
    }
    for (const t of ["pointerup", "mouseup"]) el.dispatchEvent(new (t.startsWith("pointer") ? PointerEvent : MouseEvent)(t, at));
    el.click();
  }

  const label = (el) => clean(el?.innerText || el?.getAttribute("aria-label") || el?.value);
  const allFiltersButton = () => [...document.querySelectorAll("button, a[role=button]")].find((b) => /^(show )?all filters\b/i.test(label(b)));

  // The toggle that goes with a filter's text (Under 10 applicants, Contract): an input, switch or
  // pressed-button near it, or the element itself. Contract is looked for only inside the All
  // filters panel: job cards can say "Contract" too.
  const CONTRACT_RE = /^contract\b/i;
  // The live panel is an <aside> headed "Jobs filters", not a dialog; older
  // layouts used a modal.
  const FILTERS_HEAD_RE = /^(jobs |all )?filters$/i;
  const panelShown = (el) => !!el && el.getClientRects().length > 0 && el.getAttribute("aria-hidden") !== "true";
  const filterPanel = () =>
    [...document.querySelectorAll("h2, h3")].filter(panelShown).find((h) => FILTERS_HEAD_RE.test(clean(h.innerText)))?.closest("aside, [role=dialog], .artdeco-modal, section") ||
    [...document.querySelectorAll("[role=dialog], .artdeco-modal")].find(panelShown) || null;
  const fewToggle = () => (filterPanel() && filterToggle(FEW_RE, filterPanel())) || filterToggle(FEW_RE, document);
  const contractToggle = () => (filterPanel() ? filterToggle(CONTRACT_RE, filterPanel()) : null);
  const SHOW_RE = /^show( [\d,]+\+?)? results?\b|^apply\b|^done\b/i;
  const showResultsButton = () => [...(filterPanel() || document).querySelectorAll("button, a, [role=button]")].find((b) => SHOW_RE.test(label(b)));

  // Closes the panel the way a person does: its Close (X) button. Escape doesn't close the live one.
  async function closeFilters() {
    const panel = filterPanel();
    const x = panel && [...panel.querySelectorAll("button")].find((b) => /^(close|dismiss)$/i.test(clean(b.getAttribute("aria-label") || b.innerText)));
    if (x) {
      await pause(300, 900);
      pointClick(x);
    } else document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    await waitFor(() => !filterPanel(), 3000);
  }

  function filterToggle(re, root) {
    const texts = [...root.querySelectorAll("input, label, span, p, div, button, h3, h4")].filter((e) => re.test(clean(e.innerText)) || re.test(clean(e.getAttribute("aria-label"))));
    for (const t of texts) {
      if (t.matches("input, [role=switch], [role=checkbox], button[aria-pressed], button[aria-checked]")) return t;
      const forId = t.closest("label")?.getAttribute("for");
      const byFor = forId && document.getElementById(forId);
      if (byFor) return byFor;
      for (let box = t, i = 0; box && i < 5; box = box.parentElement, i++) {
        const sw = box.querySelector("input[type=checkbox], [role=switch], [role=checkbox], button[aria-pressed], button[aria-checked]");
        if (sw) return sw;
      }
    }
    // A plain button or label whose own text is the filter (a pill).
    return texts.find((t) => t.matches("button, label")) || null;
  }

  const isOn = (el) =>
    el.checked === true || el.getAttribute("aria-checked") === "true" || el.getAttribute("aria-pressed") === "true" ||
    !!el.closest("label")?.querySelector("input:checked");

  // Turns on the wanted filters in one visit to All filters: few (Under 10 applicants) and/or
  // contract (Job type: Contract). { on } only when every wanted one is on; { clicked } when
  // any had to be clicked (the list goes back to page 1).
  async function allFilters({ few = false, contract = false } = {}) {
    if (/\/(login|authwall|checkpoint)/.test(location.pathname)) return { signedOut: true };
    const kind = contract && !few ? "linkedin_contract" : "linkedin_few_applicants";
    await waitFor(() => document.querySelector(CARD) || noResults() || allFiltersButton(), 20000);
    const open = await waitFor(allFiltersButton, 8000);
    if (!open) {
      issue(kind, 'no "All filters" button on the search page');
      return { missing: true };
    }
    await pause(400, 1200);
    pointClick(open);
    const wanted = [few && ["Under 10 applicants", fewToggle], contract && ["Contract", contractToggle]].filter(Boolean);
    let clicked = false;
    for (const [name, find] of wanted) {
      const toggle = await waitFor(find, 10000);
      if (!toggle) {
        issue(name === "Contract" ? "linkedin_contract" : "linkedin_few_applicants", `no "${name}" option in All filters`);
        await closeFilters();
        return { missing: true };
      }
      if (!isOn(toggle)) {
        await pause(500, 1500);
        pointClick(toggle);
        clicked = true;
        await waitFor(() => isOn(toggle) || isOn(find() || toggle), 4000);
      }
    }
    await pause(400, 1200);
    const show = await waitFor(showResultsButton, 6000);
    if (show) pointClick(show);
    else await closeFilters();
    await pause(1500, 3000); // the list reloads
    return { on: true, clicked, url: location.href };
  }

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg.type === "readCards") {
      readCards().then(sendResponse);
      return true;
    }
    if (msg.type === "fewApplicants" || msg.type === "allFilters") {
      allFilters(msg.type === "fewApplicants" ? { few: true } : msg).then(sendResponse, () => sendResponse({ missing: true }));
      return true;
    }
    if (msg.type === "companyLink") {
      companyLink(msg.id).then(sendResponse, () => sendResponse({}));
      return true;
    }
    if (msg.type === "applyInline") {
      applyInline(msg.job, msg.config || {}).then(sendResponse, (err) => sendResponse({ status: "ready", reason: `error: ${err}` }));
      return true;
    }
  });

  // A tab the runner opened asks what it's for, then reports back when it's done.
  if (/^\/jobs\/view\//.test(location.pathname)) {
    send({ type: "runnerWhoAmI" }).then(async (res) => {
      if (!res?.job) return;
      let result;
      try {
        result = await prepareJob(res.job, res.config);
      } catch (err) {
        result = { status: "ready", reason: `error: ${err}` };
      }
      send({ type: "runnerResult", id: res.job.id, ...result });
    });
  }

  globalThis.jsLinkedInTest = { fewApplicants: () => allFilters({ few: true }), allFilters, runnerClick, holdReason, cardInfo, readCards, prepareJob, companyLink, applyInline, topCard, dialog, easyButtons, stepError };
})();

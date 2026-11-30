// Detects a successful application submit and hands it to the background worker, which
// asks the user (through the popup) whether to log it. Nothing is logged without a yes.
// Flow: a submit click "arms" with the job details; success is a confirmation URL or
// thank-you text that appears after arming (same page for SPAs, next page for redirects).
(() => {
  if (globalThis.jsContent) return; // the runner may inject it again into a tab
  globalThis.jsContent = true;
  const PENDING = "jsPending";
  const MAX_AGE_MS = 3 * 60 * 1000;
  const WATCH_MS = 90 * 1000;
  const SUBMIT_RE = /^(submit( your)?( application)?|send application|apply|apply now|submit & apply)$/i;
  const SUCCESS_RE =
    /thank(s| you) for (applying|your application|submitting)|application (has been |was )?(submitted|received|sent)|your application was sent|we('ve| have) received your application/i;
  const SUCCESS_URL_RE = /\/(thanks|thank-you|confirmation|submitted|application_confirmation)\/?(\?|$)/i;

  let armed = null;
  let sent = false;
  let observer = null;

  const pageText = () => document.body?.innerText || "";
  const looksDone = () => SUCCESS_URL_RE.test(location.pathname) || SUCCESS_RE.test(pageText());

  function report(data) {
    if (sent) return;
    sent = true;
    chrome.storage.local.remove(PENDING);
    chrome.runtime.sendMessage({ type: "detected", data: { ...data, submitted_at: new Date().toISOString() } });
  }

  // A LinkedIn Easy Apply submit (from its dialog): logged automatically, flagged.
  const easyDialog = (el) =>
    /(^|\.)linkedin\.com$/.test(location.hostname) && el?.closest?.('.jobs-easy-apply-modal, [data-test-modal][role="dialog"], div[role="dialog"], dialog[open]');

  function arm(easy = null) { // easy: the Easy Apply dialog the submit was pressed in
    // After the extension is reloaded, copies left in open tabs are cut off from it (and may
    // be missing extract.js): they stay quiet; reloading the tab brings a working copy.
    if (!chrome.runtime?.id || typeof globalThis.jsExtract !== "function") return;
    // An Easy Apply the runner is applying to: the card's company and role beat the pane's markup.
    const data = { ...globalThis.jsExtract(), ...(easy && globalThis.jsEasyJob ? globalThis.jsEasyJob : {}) };
    // The tool-written answers as they are at submit, so the user's edits can be learned from.
    const answers = globalThis.jsFiller?.answers?.() || [];
    // Every field as submitted, with who filled it, and the job text: the record new models are tested on.
    const fields = globalThis.jsFiller?.fields?.(easy || undefined) || [];
    const description = globalThis.jsFiller?.description?.() || null;
    armed = { ...data, answers, fields, description, armedAt: Date.now(), baseline: SUCCESS_RE.test(pageText()) };
    if (easy) Object.assign(armed, { easy_apply: true, auto: true, baseline: false }); // the dialog is new; any old "sent" text isn't
    if (globalThis.jsAutoSubmit) Object.assign(armed, { auto: true }); // Workday, submitted by filler.js
    sent = false;
    chrome.storage.local.set({ [PENDING]: armed });
    watch();
  }

  function check() {
    if (!armed || sent) return;
    const urlDone = SUCCESS_URL_RE.test(location.pathname);
    // Ignore thank-you text that was already on the page before submitting.
    const textDone = !armed.baseline && SUCCESS_RE.test(pageText());
    if (urlDone || textDone) report(armed);
  }

  function watch() {
    observer?.disconnect();
    observer = new MutationObserver(check);
    observer.observe(document.body, { childList: true, subtree: true, characterData: true });
    setTimeout(() => observer?.disconnect(), WATCH_MS);
    check();
  }

  document.addEventListener("submit", () => arm(), true);
  document.addEventListener(
    "click",
    (e) => {
      const el = e.target.closest?.('button, input[type="submit"], [role="button"], a');
      if (!el) return;
      const label = (el.innerText || el.value || el.getAttribute("aria-label") || "").trim();
      if (SUBMIT_RE.test(label)) arm(easyDialog(el) || null);
    },
    true,
  );

  // After a redirect (e.g. Lever /thanks, Greenhouse /confirmation), finish the pending submit.
  chrome.storage.local.get(PENDING, ({ [PENDING]: pending }) => {
    if (!pending || Date.now() - pending.armedAt > MAX_AGE_MS) return;
    if (typeof globalThis.jsExtract !== "function" || pending.ats !== globalThis.jsExtract().ats) return;
    if (looksDone()) report(pending);
  });
})();

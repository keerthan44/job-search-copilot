// Workday's application flow, for filler.js. Workday applies in one page that changes step by step
// (account, My Information, My Experience, Application Questions, Voluntary Disclosures, Self
// Identify, Review), with its own widgets instead of plain selects:
//   - dropdowns are button[aria-haspopup="listbox"] that open a ul[role="listbox"] of [role="option"]
//   - skills / school / "How did you hear" are multiselect prompts: a search box in
//     [data-automation-id="multiSelectContainer"], typed into, then a [data-automation-id="promptOption"]
//     picked; each pick shows as [data-automation-id="selectedItem"]
//   - dates are month / year spinbuttons ([data-automation-id="dateSectionMonth-input"], …Year-input)
// Elements are found by data-automation-id (stable across companies; checked against open Workday
// automation code, raghuboosetty/workday).
//
// next() returns the page's Next / Save and Continue only (never on Review, never a Submit), and
// accountSubmit() the account page's Create Account / Sign In. submitButton() is the Review step's
// Submit: filler.js presses it (Workday sessions time out, so a form
// left at Review can't be finished later).
(() => {
  if (globalThis.jsWorkday) return;
  const clean = (t) => (t || "").replace(/\s+/g, " ").replace(/\s*\*\s*$/, "").trim();
  const visible = (el) => !!(el && el.getClientRects().length && getComputedStyle(el).visibility !== "hidden");
  const auto = (id, root = document) => root.querySelector(`[data-automation-id="${id}"]`);
  const autos = (id, root = document) => [...root.querySelectorAll(`[data-automation-id="${id}"]`)];
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const HOST_RE = /(^|\.)(myworkdayjobs|myworkdaysite|myworkday)\.com$/i;
  const MARKS = '[data-automation-id="applyFlowPage"], [data-automation-id^="progressBar"], ' +
    '[data-automation-id="bottom-navigation-next-button"], [data-automation-id="createAccountSubmitButton"], ' +
    '[data-automation-id="signInSubmitButton"]';

  const isWorkday = () => HOST_RE.test(location.hostname) || !!document.querySelector(MARKS);

  // In the application flow (not the job posting): its progress bar or page footer is showing.
  const inFlow = () => !!document.querySelector('[data-automation-id="applyFlowPage"], [data-automation-id^="progressBar"], [data-automation-id="bottom-navigation-next-button"]');

  // Which step is showing: the progress bar's current step, else the page's heading.
  function step() {
    const current = document.querySelector('[data-automation-id="progressBarActiveStep"], [data-automation-id^="progressBar"] [aria-current="step"]');
    const heading = [...document.querySelectorAll('[data-automation-id="applyFlowPage"] h2, main h2, h2')].find(visible);
    return clean(current?.innerText || "") + "|" + clean(heading?.innerText || "");
  }

  const isReview = () => /review/i.test(step()) || !!submitButton();

  function submitButton() {
    const b = auto("bottom-navigation-next-button") || auto("pageFooterNextButton");
    return b && visible(b) && /^submit/i.test(clean(b.innerText || b.textContent)) ? b : null;
  }

  // The account page: a password field is showing.
  const accountPage = () => [...document.querySelectorAll('input[type="password"]')].some(visible);
  const passwordFields = () => [...document.querySelectorAll('input[type="password"]')].filter(visible);
  const accountKind = () =>
    passwordFields().length >= 2 || auto("verifyPassword") || auto("createAccountSubmitButton") ? "create" : "signin";

  // The page's Create Account / Sign In. Workday lays a click_filter div over its buttons; the
  // click has to land on that.
  function accountSubmit() {
    const b = [auto("createAccountSubmitButton"), auto("signInSubmitButton"),
      ...document.querySelectorAll('button, [role="button"]')].find((e) => e && visible(e) && /^(create account|sign in)$/i.test(clean(e.innerText || e.getAttribute("aria-label") || "")));
    if (!b) return null;
    return b.parentElement?.querySelector(':scope > [data-automation-id="click_filter"]') || b;
  }

  // "Already have an account? Sign In" on the Create Account page.
  function signInLink() {
    return [auto("signInLink"), ...document.querySelectorAll('a, button, [role="button"]')].find(
      (e) => e && visible(e) && /^sign in$/i.test(clean(e.innerText)) && e !== accountSubmit() && !e.closest("form [data-automation-id='signInSubmitButton']"));
  }

  const accountExists = () => /already (exists|in use|registered)|account with this email/i.test(document.body.innerText);
  const needsVerification = () => /verify your (email|account)|verification email|activate your account/i.test(document.body.innerText);

  // The page's Next / Continue / Save and Continue, never on Review and never a Submit.
  function next() {
    if (isReview()) return null;
    const b = auto("bottom-navigation-next-button") || auto("pageFooterNextButton");
    if (!b || !visible(b) || b.disabled || b.getAttribute("aria-disabled") === "true") return null;
    return /^(next|continue|save and continue)$/i.test(clean(b.innerText || b.textContent)) ? b : null;
  }

  // Errors after pressing Next.
  function errors() {
    const banner = [auto("errorBanner"), ...autos("errorMessage"), ...document.querySelectorAll('[data-automation-id="inputAlert"]')]
      .filter((e) => e && visible(e));
    return banner.map((e) => clean(e.innerText)).filter(Boolean);
  }

  // ---- widgets -------------------------------------------------------------------------
  // Inputs these widgets cover; filler.js leaves them out of its own controls.
  function covered(el) {
    return !!(el.closest('[data-automation-id="multiSelectContainer"]') ||
      /^dateSection(Month|Day|Year)-input$/.test(el.getAttribute("data-automation-id") || ""));
  }

  const PLACEHOLDER_RE = /^(select one|select\.{0,3}|choose one|)$/i;

  // Workday's own controls under root, as filler.js controls: {el, type, required, options, empty(), labelEl}
  function controls(root = document) {
    const out = [];
    for (const el of root.querySelectorAll('button[aria-haspopup="listbox"]')) {
      if (!visible(el) || el.closest("[data-js-filler]")) continue;
      out.push({ el, type: "listbox", options: [], required: el.getAttribute("aria-required") === "true" || starred(el) });
    }
    for (const box of root.querySelectorAll('[data-automation-id="multiSelectContainer"]')) {
      const el = box.querySelector('input:not([type="hidden"])');
      if (!el || !visible(box)) continue;
      out.push({ el, type: "multiselect", box, options: [], required: el.getAttribute("aria-required") === "true" || starred(box) });
    }
    const dateWrap = (el) => el.closest('[data-automation-id^="formField"], [data-automation-id^="dateInputWrapper"], [role="group"]') || el.parentElement?.parentElement;
    for (const month of root.querySelectorAll('[data-automation-id="dateSectionMonth-input"]')) {
      if (!visible(month)) continue;
      const wrap = dateWrap(month);
      const year = wrap?.querySelector('[data-automation-id="dateSectionYear-input"]');
      out.push({ el: month, year, type: "date", options: [], required: month.getAttribute("aria-required") === "true" || starred(wrap || month) });
    }
    // Year-only dates (education From / To): a year section with no month beside it.
    for (const year of root.querySelectorAll('[data-automation-id="dateSectionYear-input"]')) {
      if (!visible(year) || dateWrap(year)?.querySelector('[data-automation-id="dateSectionMonth-input"]')) continue;
      out.push({ el: year, year: null, yearOnly: true, type: "date", options: [], required: year.getAttribute("aria-required") === "true" || starred(dateWrap(year) || year) });
    }
    return out;
  }

  // Workday marks required fields with a * in the label.
  function starred(el) {
    const field = el.closest('[data-automation-id^="formField"]') || el.parentElement;
    const label = field?.querySelector("label, legend");
    return !!label && /\*/.test(label.textContent || "");
  }

  function isEmpty(c) {
    if (c.type === "listbox") return PLACEHOLDER_RE.test(clean(c.el.innerText || c.el.textContent));
    if (c.type === "multiselect") return !c.box.querySelector('[data-automation-id="selectedItem"]');
    if (c.type === "date") return !c.el.value.trim() || (c.year && !c.year.value.trim());
    return true;
  }

  const optionsShown = () =>
    [...document.querySelectorAll('[role="listbox"] [role="option"], [data-automation-id="promptOption"]')].filter(visible);
  const optText = (o) => clean(o.innerText || o.getAttribute("data-automation-label") || o.textContent);

  function best(opts, answer) {
    const a = clean(answer).toLowerCase();
    const t = (o) => optText(o).toLowerCase();
    return opts.find((o) => t(o) === a) || opts.find((o) => t(o).startsWith(a)) || opts.find((o) => a && t(o).includes(a)) ||
      opts.find((o) => a.startsWith(t(o)) && t(o).length > 1);
  }

  // ---- how Workday wants its widgets touched (learned on live forms) ------------------
  // A date section keeps what's typed only if it was clicked first and then clicked away from.
  // A search prompt (school, skills…) loads its options from Workday's server only after the
  // text is typed and Enter pressed; then the right option is picked.
  function clickOn(el) {
    for (const t of ["pointerdown", "mousedown", "pointerup", "mouseup", "click"]) {
      el.dispatchEvent(new MouseEvent(t, { bubbles: true, cancelable: true, view: window, button: 0 }));
    }
  }
  // Clicking away: on the step's heading (plain text, nothing to trigger), else the page body.
  function clickAway(el) {
    // One focus-out only: the browser's own when it really had focus (a second one can clear it).
    if (document.activeElement === el) el.blur();
    else el.dispatchEvent(new FocusEvent("focusout", { bubbles: true }));
    const spot = [...document.querySelectorAll('[data-automation-id="applyFlowPage"] h2, main h2, h2')].find(visible) || document.body;
    clickOn(spot);
  }
  // Typed into a focused input, without leaving it (leaving clears a search prompt).
  function typeIn(el, text) {
    el.focus();
    el.select?.();
    const ok = text ? document.execCommand("insertText", false, text) : document.execCommand("delete");
    if (!ok || el.value !== text) {
      const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      Object.getOwnPropertyDescriptor(proto, "value").set.call(el, text);
      el.dispatchEvent(new Event("input", { bubbles: true }));
    }
  }
  const press = (el, key) => {
    const o = { key, code: key, keyCode: key === "Enter" ? 13 : 0, which: key === "Enter" ? 13 : 0, bubbles: true, cancelable: true };
    for (const t of ["keydown", "keypress", "keyup"]) el.dispatchEvent(new KeyboardEvent(t, o));
  };
  // A date section: click it (or the display Workday lays over it), type, click away.
  async function datePart(input, digits) {
    const display = input.parentElement?.querySelector('[data-automation-id$="-display"]');
    clickOn(display && visible(display) ? display : input);
    await sleep(250);
    typeIn(input, digits);
    await sleep(250);
    clickAway(input);
    await sleep(400);
  }
  // A search prompt: click, type, Enter, wait for the options to load (up to 10 s), pick one.
  async function promptPick(c, query, want, h) {
    clickOn(c.el);
    await sleep(250);
    typeIn(c.el, query);
    await sleep(300);
    press(c.el, "Enter");
    for (let t = 0; t < 34; t++) {
      await sleep(300);
      const hit = best(optionsShown(), want);
      if (hit) return hit;
      if (t > 6 && /no (items|results|matches)/i.test(clean(document.body.innerText).slice(-4000))) break;
    }
    return null;
  }

  const escape = (el) => el.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", code: "Escape", bubbles: true }));

  // A dropdown's options, so the answer can be one of them: open it, read them, close it.
  async function readOptions(c, h) {
    if (c.type !== "listbox") return;
    h.press(c.el);
    await sleep(500);
    c.options = optionsShown().map(optText).filter((t) => t && !PLACEHOLDER_RE.test(t)).slice(0, 200);
    escape(c.el);
    await sleep(200);
    if (optionsShown().length) h.press(c.el); // still open: a second press closes it
  }

  // Fill one widget; returns a reader of what it now shows. h: {press, setValue, typeText}
  async function fill(c, answer, h) {
    if (c.type === "listbox") {
      h.press(c.el);
      await sleep(500);
      const hit = best(optionsShown(), answer);
      if (hit) {
        hit.scrollIntoView({ block: "nearest" });
        h.press(hit);
      } else {
        escape(c.el);
      }
      await sleep(300);
      return () => (PLACEHOLDER_RE.test(clean(c.el.innerText)) ? "" : clean(c.el.innerText));
    }
    if (c.type === "multiselect") {
      // Several picks (skills: "Python, Go") are split on commas, but a school is one name even
      // with a comma in it. A school's full name may find nothing ("PES University, Bangalore"):
      // then the part before the comma, then its first two words.
      const school = /universit|college|institute|school|academy/i.test(answer);
      const picks = school ? [clean(answer)] : String(answer).split(/\s*[,;]\s*/).filter(Boolean);
      for (const one of picks.slice(0, 5)) {
        let hit = await promptPick(c, one, one, h);
        const tries = [one.split(",")[0].trim(), one.split(/\s+/).slice(0, 2).join(" ")].filter((q, i, a) => q && q !== one && a.indexOf(q) === i);
        for (const q of tries) if (!hit) hit = await promptPick(c, q, one, h);
        if (hit) h.press(hit.querySelector('[data-automation-id="promptLeafNode"], input[type="checkbox"], [role="checkbox"]') || hit);
        else typeIn(c.el, "");
        await sleep(600);
      }
      clickAway(c.el);
      return () => [...c.box.querySelectorAll('[data-automation-id="selectedItem"]')].map((e) => clean(e.innerText)).join(", ");
    }
    if (c.type === "date") {
      if (c.yearOnly) {
        const y = String(answer).match(/\d{4}/);
        if (y) await datePart(c.el, y[0]);
        return () => c.el.value;
      }
      const m = String(answer).match(/(\d{1,2})\D+(\d{4})/) || String(answer).match(/(\d{4})-(\d{1,2})/);
      if (m) {
        const [month, year] = m[1].length === 4 ? [m[2], m[1]] : [m[1], m[2]];
        await datePart(c.el, month.padStart(2, "0"));
        if (c.year) await datePart(c.year, year);
      }
      return () => `${c.el.value}/${c.year?.value || ""}`;
    }
    return () => "";
  }

  globalThis.jsWorkday = {
    isWorkday, inFlow, step, isReview, submitButton, accountPage, accountKind, passwordFields, accountSubmit, signInLink,
    accountExists, needsVerification, next, errors, covered, controls, isEmpty, readOptions, fill,
  };
})();

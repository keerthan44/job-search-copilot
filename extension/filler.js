// Fills the application questions Simplify left empty, with answers from the local tracker.
// It doesn't submit forms: no form.submit(), no requestSubmit(), and its clicks on fields go through
// safeClick(), which refuses buttons, links and anything labelled like submit or apply. Exceptions:
// - In the runner's tabs, while the page has no form, Claude looks at the page (its HTML and a
//   screenshot) and picks what to click to open the form (pilot). Nothing that could send a form,
//   and no link to another site, is clicked (pilotAllowed).
// - Workday: it presses Next through the steps (and Create Account / Sign In). On Review it presses
//   Submit only in a tab the runner opened, and only when trustHold() and usOnlyHold() find no
//   reason to hold; otherwise it stops at Review for the user (stopAtReview).
// - LinkedIn Easy Apply submits are sources/linkedin.js's (finish), behind the same trustHold().
// Each field it fills is outlined and gets a note, so the user checks it before submitting.
(() => {
  if (globalThis.jsFiller) return;
  // On LinkedIn the runner drives Easy Apply step by step and calls fillWithin() itself.
  const onLinkedIn = /(^|\.)linkedin\.com$/.test(location.hostname);

  const timing = globalThis.jsFillerTiming || {}; // tests shorten these
  const STABLE_MS = timing.stableMs ?? 8000; // after Simplify: values unchanged this long = the user is done typing
  const SIMPLIFY_LOOK_MS = timing.simplifyLookMs ?? 15000; // its panel shows up within this, or it isn't on this page
  const SIMPLIFY_START_MS = timing.simplifyStartMs ?? 20000; // after the press, it starts within this, or it won't
  const SIMPLIFY_WAIT_MS = timing.simplifyWaitMs ?? 180000; // its AI answers can take a while
  const MAX_WAIT_MS = SIMPLIFY_WAIT_MS + (timing.maxWaitMs ?? 45000);
  const TICK_MS = timing.tickMs ?? 1000;
  const SLACK_POLL_MS = timing.slackPollMs ?? 60000;
  const SLACK_POLL_FOR_MS = 30 * 60000;
  const NO_FORM_MS = timing.noFormMs ?? 90000; // no form by then: the runner's window gives the tab back anyway
  const PILOT_DELAY_MS = timing.pilotDelayMs ?? 5000; // Simplify's Start Application gets the first go
  const PILOT_SETTLE_MS = timing.pilotSettleMs ?? 8000; // after a click, the page gets this long to change
  const PILOT_STEPS = timing.pilotSteps ?? 4; // Claude's clicks per page at most
  const STEP_GRACE_MS = timing.stepGraceMs ?? 6000; // a new step: Simplify gets this long to start on it
  const ADVANCE_SETTLE_MS = timing.advanceSettleMs ?? 8000; // after Continue, the next step gets this long to show
  const ACCOUNT_SETTLE_MS = timing.accountSettleMs ?? 8000; // after Create Account / Sign In
  const VERIFY_POLL_MS = timing.verifyPollMs ?? 20000; // looking for Workday's verification email
  const VERIFY_FOR_MS = 5 * 60000;
  const NEVER_CLICK_RE = /submit|send|apply|finish|complete|confirm|next|continue|review/i;

  const handled = new WeakSet(); // controls already sent to the tracker
  const filled = []; // {label, tool, read} for edit tracking at submit time
  const waiting = new Map(); // label -> control, answered later on Slack
  let lastSig = "";
  let stableSince = Date.now();
  let firstSeen = 0;
  let stepStartedAt = 0; // when the current step of a multi-step form (Workday) showed; 0 for the first
  let busy = false;

  // Zero-width characters go too: talent.fullstack.com's <label>s hold only U+200B.
  const clean = (t) => (t || "").replace(/[\u200b-\u200d\u2060\ufeff]/g, "").replace(/\s+/g, " ").replace(/\s*\*\s*$/, "").trim();
  const visible = (el) => !!(el && el.getClientRects().length && getComputedStyle(el).visibility !== "hidden");

  // ---- the never-submit guard -------------------------------------------------------
  function allowed(el) {
    const tag = el.tagName;
    const type = (el.getAttribute("type") || "").toLowerCase();
    const text = clean(el.innerText || el.value || el.getAttribute("aria-label") || "");
    const isControl = tag === "INPUT" && (type === "radio" || type === "checkbox");
    // A dropdown's own button only opens its list (Workday): allowed when it can't send its form.
    if (tag === "BUTTON" && el.getAttribute("aria-haspopup") === "listbox" && (type === "button" || !el.form)) return true;
    // An option in an open list (whatever its text says, e.g. "Completed a degree").
    if (tag !== "BUTTON" && tag !== "A" && type !== "submit" && el.closest('[role="option"], [data-automation-id="promptOption"]')) return true;
    if (!isControl && (tag === "BUTTON" || tag === "A" || type === "submit" || type === "button" || NEVER_CLICK_RE.test(text))) {
      console.debug("[job tracker] refused to click", el);
      return false;
    }
    return true;
  }

  function safeClick(el) {
    if (!allowed(el)) return false;
    el.click();
    return true;
  }

  // Custom dropdowns (react-select and the like) act on the whole pointer sequence, not click().
  function safePress(el) {
    if (!allowed(el)) return false;
    for (const t of ["pointerdown", "mousedown", "pointerup", "mouseup", "click"]) {
      el.dispatchEvent(new MouseEvent(t, { bubbles: true, cancelable: true, view: window, button: 0 }));
    }
    return true;
  }

  // ---- reading the form -------------------------------------------------------------
  function textOf(ids) {
    return clean(ids.split(/\s+/).map((id) => document.getElementById(id)?.innerText || "").join(" "));
  }

  function containerText(el, stopAt) {
    // The nearest ancestor with some text of its own: usually the question wrapper.
    let node = el.parentElement;
    for (let i = 0; node && i < 4; i++, node = node.parentElement) {
      if (node === stopAt) break;
      // A wrapper around other fields too holds their questions, not this one's.
      if ([...node.querySelectorAll("input, textarea, select")].some((o) => o !== el && o.type !== "hidden")) break;
      const t = clean(node.innerText);
      if (t && t.length < 400) return t;
    }
    return "";
  }

  // Upload widgets label the input with their button ("Attach"); the question is a few levels up.
  const UPLOAD_WORDS_RE = /^(attach|upload|choose file|browse|select file|enter manually|dropbox|google drive|or|accepted file types.*)$/i;
  function fileLabel(el) {
    let node = el.parentElement;
    for (let i = 0; node && i < 7; i++, node = node.parentElement) {
      const line = (node.innerText || "").split("\n").map(clean).find((t) => t && !UPLOAD_WORDS_RE.test(t));
      if (line) return line;
    }
    return "";
  }

  function labelOf(el) {
    if (el.type === "file") {
      const own = el.labels?.length ? clean([...el.labels].map((l) => l.innerText).join(" ")) : "";
      if (!own || UPLOAD_WORDS_RE.test(own)) return fileLabel(el) || own;
    }
    // Each source only counts when it has text: an empty <label> falls through to the next.
    const own = el.labels?.length ? clean([...el.labels].map((l) => l.innerText).join(" ")) : "";
    if (own) return own;
    const by = el.getAttribute("aria-labelledby");
    if (by && textOf(by)) return textOf(by);
    if (clean(el.getAttribute("aria-label"))) return clean(el.getAttribute("aria-label"));
    return containerText(el) || clean(el.placeholder) || clean(el.name);
  }

  function groupLabel(inputs) {
    const group = inputs[0].closest('fieldset, [role="radiogroup"], [role="group"]');
    if (group) {
      const legend = group.querySelector("legend");
      if (legend) return clean(legend.innerText);
      const by = group.getAttribute("aria-labelledby");
      if (by && textOf(by)) return textOf(by);
      if (group.getAttribute("aria-label")) return clean(group.getAttribute("aria-label"));
    }
    // Walk up until one ancestor holds every option, then take its text minus the options'.
    let node = inputs[0].parentElement;
    while (node && !inputs.every((i) => node.contains(i))) node = node.parentElement;
    for (let i = 0; node && i < 3; i++, node = node.parentElement) {
      let t = clean(node.innerText);
      for (const inp of inputs) t = t.replace(optionLabel(inp), "");
      if (clean(t)) return clean(t).slice(0, 300);
    }
    return clean(inputs[0].name);
  }

  const optionLabel = (inp) => clean(inp.labels?.[0]?.innerText || inp.getAttribute("aria-label") || inp.value);

  // One entry per question: {id, el, inputs?, label, type, required, options, max_len}.
  const WD = () => globalThis.jsWorkday;
  const WIDGETS = new Set(["listbox", "multiselect", "date"]); // Workday's own (workday.js)

  // A Workday field's question: its formField's label or legend.
  function workdayLabel(el) {
    const field = el.closest('[data-automation-id^="formField"]') || el.closest('[role="group"]');
    const own = field?.querySelector("label, legend");
    return clean(own?.innerText || "") || labelOf(el).replace(/\s*(select one|required)\s*/gi, " ").trim();
  }

  function controls(root = document) {
    const out = [];
    const groups = new Map();
    const workday = WD()?.isWorkday();
    for (const el of root.querySelectorAll("input, textarea, select")) {
      if (el.disabled || el.readOnly || el.closest("[data-js-filler]")) continue;
      if (workday && WD().covered(el)) continue; // a Workday widget's own input, read below
      if ((el.getAttribute("type") || "").toLowerCase() === "password") continue; // the account step's, never asked about
      // Hidden helpers of custom widgets (e.g. react-select's required-input), not questions.
      if (el.getAttribute("aria-hidden") === "true" || (el.tabIndex < 0 && el.type !== "file")) continue;
      const type = el.tagName === "INPUT" ? (el.getAttribute("type") || "text").toLowerCase() : el.tagName.toLowerCase();
      if (type === "radio" || type === "checkbox") {
        const key = `${type}:${el.name || el.id}`;
        if (!groups.has(key)) groups.set(key, { type, inputs: [] });
        groups.get(key).inputs.push(el);
        continue;
      }
      if (!["text", "email", "tel", "url", "number", "textarea", "select", "file"].includes(type)) continue;
      if (type === "file" ? !visible(el.closest("label, div") || el) : !visible(el)) continue;
      // A text box that takes only a number: LinkedIn's classic Easy Apply ids end "-numeric";
      // inputmode says it elsewhere. Sent as "number" so the tracker answers with the number alone.
      const numeric = type === "text" && (/^(numeric|decimal)$/i.test(el.inputMode || "") || /numeric$/i.test(el.id));
      const kind = el.getAttribute("role") === "combobox" ? "combobox" : numeric ? "number" : type;
      out.push({
        el, label: labelOf(el), type: kind, required: el.required || el.getAttribute("aria-required") === "true",
        options: type === "select" ? [...el.options].filter((o) => o.value).map((o) => clean(o.text)) : [],
        max_len: el.maxLength > 0 ? el.maxLength : null,
      });
    }
    for (const { type, inputs } of groups.values()) {
      if (!inputs.some((i) => visible(i) || visible(i.labels?.[0]))) continue;
      const single = type === "checkbox" && inputs.length === 1;
      out.push({
        el: inputs[0], inputs, type: single || type === "radio" ? "radio" : "checkbox",
        label: single ? labelOf(inputs[0]) : groupLabel(inputs),
        required: inputs.some((i) => i.required),
        options: single ? ["Yes", "No"] : inputs.map(optionLabel),
      });
    }
    if (workday) {
      for (const c of WD().controls(root)) out.push({ ...c, label: workdayLabel(c.el) });
    }
    return out.filter((c) => c.label);
  }

  function isEmpty(c) {
    if (WIDGETS.has(c.type)) return WD().isEmpty(c);
    if (c.inputs) return !c.inputs.some((i) => i.checked);
    if (c.type === "select") return !c.el.value;
    if (c.type === "file") return !c.el.files?.length;
    return !c.el.value.trim();
  }

  // ---- the field record: who filled each field, and what was submitted ------------------
  // Every field on the form gets an entry, kept by its label, with its value at three points:
  // when the form first showed (the site's own prefill), once Simplify finished (or before the
  // tracker answered, where Simplify doesn't run), and at submit. The tracker's answers are added
  // as they're written. Fields of earlier steps (Workday, Easy Apply) keep their last value seen.
  // Password fields are never in controls(), so never here.
  const record = new Map();
  const recordKey = (c) => `${c.type}:${clean(c.label).toLowerCase()}`;

  function valueOf(c) {
    try {
      if (c.type !== "combobox" && isEmpty(c)) return ""; // a combobox's typed input is empty once picked
      if (c.inputs) {
        if (c.type === "radio" && c.inputs.length === 1) return c.el.checked ? "Yes" : "";
        return c.inputs.filter((i) => i.checked).map(optionLabel).join(", ");
      }
      if (c.type === "select") return clean(c.el.selectedOptions[0]?.text);
      if (c.type === "file") return c.el.files?.[0]?.name || "";
      if (c.type === "combobox") {
        return clean(widgetRoot(c.el).querySelector('[class*="single-value" i], [class*="singleValue" i]')?.innerText || c.el.value);
      }
      if (c.type === "listbox") return clean(c.el.innerText);
      if (c.type === "multiselect") {
        return [...c.box.querySelectorAll('[data-automation-id="selectedItem"]')].map((e) => clean(e.innerText)).join(", ");
      }
      if (c.type === "date") return [c.el.value, c.year?.value].filter(Boolean).join("/");
      return (c.el.value || "").trim();
    } catch {
      return "";
    }
  }

  // stage: "page" (first sight), "simplify" (Simplify finished / before the tracker answers)
  function note(cs, stage) {
    for (const c of cs) {
      const key = recordKey(c);
      let e = record.get(key);
      if (!e) {
        e = { label: c.label, type: c.type, required: !!c.required, options: c.options || [], max_len: c.max_len ?? null };
        record.set(key, e);
      }
      e.c = c;
      e.last = valueOf(c);
      if (stage === "page" && !("page" in e)) e.page = e.last;
      if (stage === "simplify" && !("simplify" in e)) e.simplify = e.last;
      if (c.options?.length) e.options = c.options;
    }
  }

  function noteTool(c, value, by) {
    note([c], "page");
    const e = record.get(recordKey(c));
    if (!("simplify" in e)) e.simplify = "";
    e.tool = value;
    e.by = by;
  }

  // Every field with its values, the final one read now (or the last seen, for a step gone by).
  function fieldRecord(root) {
    try {
      note(controls(root || document), "final");
    } catch {}
    return [...record.values()].map(({ c, last, ...e }) => ({
      ...e, final: c && c.el?.isConnected ? valueOf(c) : last ?? "",
    }));
  }

  function signature(cs) {
    return cs.map((c) => (c.inputs ? c.inputs.map((i) => +i.checked).join("")
      : c.type === "file" ? c.el.files?.length
      : c.type === "listbox" ? c.el.innerText
      : c.type === "multiselect" ? c.box.querySelectorAll('[data-automation-id="selectedItem"]').length
      : c.type === "date" ? `${c.el.value}/${c.year?.value}` : c.el.value)).join("|");
  }

  // An application form, not a search box: several fields plus a long-answer or upload field.
  // On Workday, any step of its application flow with a field (most steps have neither).
  function looksLikeApplication(cs) {
    if (WD()?.isWorkday() && WD().inFlow()) return cs.length >= 1;
    return cs.length >= 3 && cs.some((c) => c.type === "textarea" || c.type === "file");
  }

  // ---- filling ------------------------------------------------------------------------
  function setValue(el, value) {
    const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, "value").set.call(el, value);
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
  }

  const same = (a, b) => clean(a).toLowerCase() === clean(b).toLowerCase();

  async function fill(c, answer) {
    if (c.inputs) {
      if (c.type === "radio" && c.inputs.length === 1) {
        if (/^yes$/i.test(answer) && !c.el.checked) safeClick(c.el);
        return () => (c.el.checked ? "Yes" : "No");
      }
      const target = c.inputs.find((i) => same(optionLabel(i), answer));
      if (target && !target.checked) safeClick(target);
      return () => c.inputs.filter((i) => i.checked).map(optionLabel).join(", ");
    }
    if (c.type === "select") {
      const opt = [...c.el.options].find((o) => same(o.text, answer));
      if (opt) {
        c.el.value = opt.value;
        c.el.dispatchEvent(new Event("change", { bubbles: true }));
      }
      return () => clean(c.el.selectedOptions[0]?.text);
    }
    if (c.type === "file") {
      const res = await send({ type: "file", name: answer.replace(/^file:/, "") });
      if (res?.ok) {
        const bytes = Uint8Array.from(atob(res.base64), (ch) => ch.charCodeAt(0));
        const dt = new DataTransfer();
        dt.items.add(new File([bytes], res.filename, { type: res.mime }));
        c.el.files = dt.files;
        c.el.dispatchEvent(new Event("change", { bubbles: true }));
      }
      return () => c.el.files?.[0]?.name || "";
    }
    if (c.type === "combobox") return fillCombobox(c, answer);
    if (WIDGETS.has(c.type)) return WD().fill(c, answer, { press: safePress, typeText });
    if (globalThis.jsEasyJob && typable(c.el)) await humanType(c.el, answer); // LinkedIn Easy Apply
    else setValue(c.el, answer);
    if (WD()?.isWorkday()) {
      // Workday's inputs keep a value only after a real edit and a blur; retry once like typing.
      c.el.dispatchEvent(new FocusEvent("blur"));
      c.el.dispatchEvent(new FocusEvent("focusout", { bubbles: true }));
      await sleep(400);
      if (c.el.value !== answer) await typeText(c.el, answer);
    }
    return () => c.el.value;
  }

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  // The first number in an answer, separators and units dropped: "$100,000 a year" -> "100000",
  // "90k" -> "90000", "0 – I can join now" -> "0". whole: rounded. null when it has no number.
  function firstNumber(text, whole = false) {
    const m = String(text).match(/-?\d[\d,]*(\.\d+)?\s*(k\b)?/i);
    if (!m) return null;
    let n = Number(m[0].replace(/[,\sk]/gi, "")) * (m[2] ? 1000 : 1);
    if (whole) n = Math.round(n);
    return Number.isFinite(n) ? String(n) : null;
  }

  // LinkedIn refused a step for "enter a number": rewrite the tracker's own one-line answers
  // that aren't a bare number ("80000 INR/yr", "$100,000") as their number, keeping who wrote them.
  // Only the fields LinkedIn marked invalid when it marks any; never yours or a phone, email or link.
  // Returns how many were changed.
  async function numbersOnly(root, whole = false) {
    const NOT_A_NUMBER = /phone|mobile|zip|postal|e-?mail|url|website|linkedin|github|portfolio|name|address|city/i;
    const cs = controls(root).filter((c) => {
      if (c.inputs || !(c.el instanceof HTMLInputElement) || !/^(text|number|)$/.test(c.el.type)) return false;
      const e = record.get(recordKey(c));
      const v = c.el.value.trim();
      return e?.tool && v === String(e.tool).trim() && !NOT_A_NUMBER.test(c.label) && !/^-?\d+(\.\d+)?$/.test(v)
        && firstNumber(v, whole) != null;
    });
    const flagged = cs.filter((c) => c.el.getAttribute("aria-invalid") === "true");
    let n = 0;
    for (const c of flagged.length ? flagged : cs) {
      const num = firstNumber(c.el.value, whole);
      await humanType(c.el, num);
      noteTool(c, c.el.value, record.get(recordKey(c)).by);
      for (const f of filled) if (f.label === c.label) f.tool = c.el.value; // not learned as your edit
      n++;
    }
    return n;
  }

  // As if typed: the browser's own insertText fires the input events React listens for.
  async function typeText(el, text) {
    el.focus();
    el.select?.();
    const ok = text ? document.execCommand("insertText", false, text) : document.execCommand("delete");
    if (!ok || el.value !== text) setValue(el, text);
    el.dispatchEvent(new Event("change", { bubbles: true }));
    await sleep(100);
    el.blur();
    el.dispatchEvent(new FocusEvent("focusout", { bubbles: true }));
  }

  // ---- typing like a person (LinkedIn Easy Apply) ------------------------------
  // Key by key with uneven gaps, now and then a neighbouring key by mistake, a pause, Backspace
  // and the right key. Each key goes through the browser's insertText/delete, so the page sees
  // the same input events as typing. Long answers type faster: at most TYPE_BUDGET_MS a field.
  const TYPE_BUDGET_MS = 40000;
  const NEIGHBOURS = (() => {
    const rows = ["1234567890", "qwertyuiop", "asdfghjkl", "zxcvbnm"];
    const at = {};
    rows.forEach((r, y) => [...r].forEach((ch, x) => (at[ch] = [x, y])));
    const out = {};
    for (const [ch, [x, y]] of Object.entries(at)) {
      out[ch] = Object.entries(at).filter(([o, [ox, oy]]) => o !== ch && Math.abs(ox - x) <= 1 && Math.abs(oy - y) <= 1
        && /\d/.test(o) === /\d/.test(ch)).map(([o]) => o);
    }
    return out;
  })();
  const randMs = (a, b) => a + Math.random() * (b - a);
  const typable = (el) => el instanceof HTMLTextAreaElement
    || (el instanceof HTMLInputElement && /^(text|search|tel|url|email|number|)$/.test(el.type));

  function key(el, ch) {
    const opts = { key: ch === null ? "Backspace" : ch, bubbles: true, cancelable: true };
    el.dispatchEvent(new KeyboardEvent("keydown", opts));
    const ok = ch === null ? document.execCommand("delete") : document.execCommand("insertText", false, ch);
    if (!ok) setValue(el, ch === null ? el.value.slice(0, -1) : el.value + ch);
    el.dispatchEvent(new KeyboardEvent("keyup", opts));
  }

  async function humanType(el, text) {
    text = String(text ?? "");
    el.focus();
    if (el.value) {
      el.select?.();
      if (!document.execCommand("delete") || el.value) setValue(el, "");
    }
    const slots = Math.max(text.length, 1);
    const scale = Math.min(1, TYPE_BUDGET_MS / (slots * 110)); // 110 ms: a key plus the odd fix, on average
    const numeric = el.type === "number" || el.type === "tel";
    let sinceTypo = 0;
    for (const ch of text) {
      const lower = ch.toLowerCase();
      sinceTypo++;
      // About one slip per 40-odd letters, never two close together, never in numbers.
      if (!numeric && NEIGHBOURS[lower]?.length && sinceTypo > 15 && Math.random() < 0.035) {
        const wrong = NEIGHBOURS[lower][Math.floor(Math.random() * NEIGHBOURS[lower].length)];
        key(el, ch === lower ? wrong : wrong.toUpperCase());
        await sleep(randMs(180, 450) * scale); // noticing it
        key(el, null);
        await sleep(randMs(80, 200) * scale);
        sinceTypo = 0;
      }
      key(el, ch);
      await sleep((/[ .,]/.test(ch) ? randMs(70, 220) : randMs(35, 130)) * scale);
    }
    if (el.value !== text) setValue(el, text); // whatever the page did to the keys, the answer is right
    el.dispatchEvent(new Event("change", { bubbles: true }));
    await sleep(randMs(150, 400));
    el.blur();
    el.dispatchEvent(new FocusEvent("focusout", { bubbles: true }));
  }

  // The whole dropdown widget around its text input (the input itself is only a few px wide).
  function widgetRoot(el) {
    let root = el, node = el;
    for (let i = 0; i < 6 && node.parentElement; i++) {
      node = node.parentElement;
      const cls = String(node.className || "");
      if (/container|shell|select|combobox/i.test(cls) && !/input-container|value-container/i.test(cls)) root = node;
    }
    return root;
  }

  async function fillCombobox(c, answer) {
    const el = c.el;
    const a = clean(answer).toLowerCase();
    const find = () => {
      const list = el.getAttribute("aria-controls") && document.getElementById(el.getAttribute("aria-controls"));
      const opts = [...(list || document).querySelectorAll('[role="option"]')];
      const t = (o) => clean(o.innerText).toLowerCase();
      return opts.find((o) => t(o) === a) || opts.find((o) => t(o).startsWith(a)) || opts.find((o) => t(o).includes(a));
    };
    safePress(el.closest('[class*="control" i]') || el);
    await sleep(500);
    let hit = find();
    if (!hit) {
      // Long or remote lists only show matches after typing.
      setValue(el, answer);
      await sleep(1200);
      hit = find();
    }
    if (hit) {
      hit.scrollIntoView({ block: "nearest" });
      safePress(hit);
    } else {
      setValue(el, ""); // leave nothing half-typed
    }
    await sleep(300);
    el.blur();
    const root = widgetRoot(el);
    return () => clean(root.querySelector('[class*="single-value" i], [class*="singleValue" i]')?.innerText || el.value);
  }

  // ---- what the user sees -------------------------------------------------------------
  // The marker is a stylesheet rule, not an inline style, so the site's own focus ring still
  // shows on a focused field. Two rings keep it visible on dark pages too.
  const style = document.createElement("style");
  style.dataset.jsFiller = "";
  style.textContent =
    "[data-js-filled]:not(:focus-visible){outline:3px solid #2c4a96!important;outline-offset:2px!important;" +
    "box-shadow:0 0 0 5px #fff!important}";
  (document.head || document.documentElement).append(style);

  let noteCount = 0;
  // A box the note shouldn't go in: narrow, inline, a grid, or a row (Ashby wraps each radio and
  // checkbox in a 30px grid box, and a note there came out one letter per line).
  function cramped(el) {
    const cs = getComputedStyle(el);
    return el.getBoundingClientRect().width < 240 || cs.display.startsWith("inline") || cs.display.endsWith("grid") ||
      (cs.display.endsWith("flex") && !cs.flexDirection.startsWith("column"));
  }

  // Where the note goes: inside a group, after its last option; otherwise right after the field,
  // stepping out of cramped wrappers but never past this question (its group, or another field).
  function noteSpot(c, last, group) {
    if (group && group !== c.el.parentElement && !cramped(group)) return [group, "beforeend"];
    const own = new Set(c.inputs || [c.el]);
    const QUESTION_EDGE = 'fieldset, [role="radiogroup"], [role="group"], form';
    // After the wrapping label, if any: a note inside a label would become part of the field's name.
    let at = (group && group !== c.el.parentElement && group) || last.closest("label") || last;
    for (let i = 0; i < 6; i++) {
      const up = at.parentElement;
      if (!up || up === document.body || !cramped(up) || !up.getBoundingClientRect().width) break;
      if (at.matches(QUESTION_EDGE) || up.matches(QUESTION_EDGE)) break;
      if ([...up.querySelectorAll("input, select, textarea")].some((f) => !own.has(f) && f.type !== "hidden")) break;
      at = up;
    }
    return [at, "afterend"];
  }

  function mark(c, text) {
    const last = c.inputs ? c.inputs[c.inputs.length - 1] : c.type === "combobox" ? widgetRoot(c.el) : c.el;
    const group = c.inputs && (c.el.closest('fieldset, [role="radiogroup"], [role="group"]') || c.el.parentElement);
    const outlined = group || (c.type === "combobox" ? c.el.closest('[class*="control" i]') || widgetRoot(c.el) : c.el);
    outlined.dataset.jsFilled = "";
    let note = c.note;
    if (!note) {
      note = document.createElement("div");
      note.id = `js-filler-note-${++noteCount}`;
      note.dataset.jsFiller = "";
      note.style.cssText =
        "margin:4px 0 8px;padding:4px 8px;border-left:4px solid #2c4a96;background:#eef1f8;color:#1f3263;" +
        "font:13px/1.4 -apple-system,'Segoe UI',Ubuntu,'Noto Sans','DejaVu Sans',Arial,sans-serif;max-width:40em;overflow-wrap:anywhere";
      const [at, where] = noteSpot(c, last, group);
      at.insertAdjacentElement(where, note);
      // Groups: describe the group once, not every option.
      const describe = group && group !== c.el.parentElement ? [group] : c.inputs ? [c.inputs[0]] : [c.el];
      for (const el of describe) {
        el.setAttribute("aria-describedby", [el.getAttribute("aria-describedby"), note.id].filter(Boolean).join(" "));
      }
      c.note = note;
    }
    note.textContent = text;
  }

  // The status chip lives in a shadow root so page CSS can't restyle or hide it. Its live
  // region exists (empty) before any message, so the first message is announced too.
  // The chip also holds a lasting "Heads-up" line (a job that may be US-only). It isn't a
  // live region itself: it's announced once through the status line, then stays on screen.
  let chip, box, live, warnP, warnText, dismissed = false, returnFocus = null, pendingText = null;
  let queue = [], flushTimer = null, holdUntil = 0, shownWarning = null, usOnly = null;
  const HOLD_MS = 2500; // a heads-up stays in the live region this long before a status replaces it
  const FOCUSABLE = 'input:not([type=hidden]),select,textarea,button,[tabindex]:not([tabindex="-1"]),[contenteditable="true"]';
  const focusable = (el) => (el?.matches?.(FOCUSABLE) ? el : el?.querySelector?.(FOCUSABLE) || null);
  function deepActive() {
    let el = document.activeElement;
    while (el?.shadowRoot?.activeElement) el = el.shadowRoot.activeElement;
    return el === document.body ? null : el;
  }
  function buildChip() {
    chip = document.createElement("div");
    chip.dataset.jsFiller = "";
    const root = chip.attachShadow({ mode: "open" });
    root.innerHTML = `<style>
      .chip{position:fixed;left:16px;bottom:16px;z-index:2147483647;display:flex;gap:8px;align-items:flex-start;
        max-width:min(28em,calc(100vw - 32px));padding:8px 12px;border-radius:8px;background:#1c1d1f;color:#fff;
        border:1px solid transparent;font:14px/1.4 -apple-system,"Segoe UI",Ubuntu,"Noto Sans","DejaVu Sans",Arial,sans-serif;box-shadow:0 2px 8px rgba(0,0,0,.3)}
      .chip.right{left:auto;right:16px}
      .chip.top{bottom:auto;top:16px}
      .chip.hidden{display:none}
      .text{flex:1 1 auto;min-width:0;display:flex;flex-direction:column;gap:4px}
      .warn{margin:0;padding:2px 0 2px 10px;border-left:3px solid #ffd166;overflow-wrap:anywhere}
      .warn[hidden]{display:none}
      button{font:inherit;color:#1c1d1f;background:#fff;border:0;border-radius:4px;padding:2px 8px;cursor:pointer;min-height:24px;flex-shrink:0;white-space:nowrap}
      button:focus-visible{outline:2px solid #fff;outline-offset:2px}
    </style><div class="chip hidden"><div class="text"><p class="warn" hidden><strong>Heads-up:</strong> <span></span></p><span role="status"></span></div><button type="button">Dismiss</button></div>`;
    live = root.querySelector("[role=status]");
    box = root.querySelector(".chip");
    warnP = root.querySelector(".warn");
    warnText = warnP.querySelector("span");
    const btn = root.querySelector("button");
    btn.addEventListener("pointerdown", () => (returnFocus = document.activeElement));
    btn.addEventListener("focus", (e) => (returnFocus = e.relatedTarget || returnFocus));
    btn.addEventListener("blur", () => setTimeout(() => (returnFocus = null), 0)); // after click has read it
    btn.addEventListener("click", () => {
      dismissed = true;
      box.classList.add("hidden");
      // Back where you were; else the first field the tracker filled (the control, not its wrapper); else the dialog.
      const back = returnFocus && returnFocus !== chip && document.contains(returnFocus) ? returnFocus : null;
      for (const el of [back, focusable(document.querySelector("[data-js-filled]")), document.querySelector('dialog[open], [aria-modal="true"]')]) {
        if (!el) continue;
        el.focus?.({ preventScroll: !!back });
        if (deepActive() === el) break;
      }
      returnFocus = null;
    });
    // Keep the chip off the focused control (WCAG 2.4.11): on focus, and when the chip shows or grows.
    document.addEventListener("focusin", (e) => keepClear(e.target));
    if (globalThis.ResizeObserver) new ResizeObserver(() => keepClear(deepActive())).observe(box);
    place();
  }

  // Tries each corner until the chip doesn't cover the focused control; stays put if none is clear.
  function keepClear(t) {
    if (!t || t === chip || chip.shadowRoot.contains(t) || box.classList.contains("hidden")) return;
    const a = t.getBoundingClientRect();
    const covers = () => {
      const b = box.getBoundingClientRect();
      return a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;
    };
    if (!covers()) return;
    const was = box.className;
    for (const spot of ["", "right", "top", "right top"]) {
      box.className = `chip ${spot}`.trim();
      if (!covers()) return;
    }
    box.className = was;
  }

  // Inside an open modal if there is one: content outside a modal is inert for keyboard and screen reader users.
  function place() {
    const host = document.querySelector('dialog[open], [aria-modal="true"]') || document.body;
    if (chip.parentNode === host) return;
    const had = chip.shadowRoot.activeElement; // moving the chip would drop focus from Dismiss
    host.append(chip);
    had?.focus({ preventScroll: true });
  }

  function status(text, { important = false } = {}) {
    if (!chip) buildChip();
    if (dismissed && !important) return;
    // The same message again (a step waiting each tick): don't make screen readers repeat it.
    if (!important && (live.textContent === `Job Tracker: ${text}` || pendingText === text || queue.some((q) => q.text === text))) return;
    pendingText = text;
    setTimeout(() => (pendingText = null), 150);
    place();
    box.classList.remove("hidden");
    // A message waiting with an important one joins it, so neither is lost before it's read;
    // otherwise the newest replaces it. A heads-up just read out is held a moment first.
    queue = queue.some((q) => q.important) ? [...queue, { text, important }] : [{ text, important }];
    clearTimeout(flushTimer);
    const wait = Math.max(100, holdUntil - Date.now());
    if (wait <= 100) live.textContent = "";
    flushTimer = setTimeout(() => {
      const said = queue.map((q) => q.text).join(" ");
      const heldNow = queue.some((q) => q.hold);
      queue = [];
      live.textContent = "";
      live.textContent = `Job Tracker: ${said}`;
      holdUntil = heldNow ? Date.now() + HOLD_MS : 0;
      // While the status line repeats the heads-up, the lasting line is hidden from screen readers: read once.
      if (shownWarning && said.includes(shownWarning)) warnP.setAttribute("aria-hidden", "true");
      else warnP.removeAttribute("aria-hidden");
    }, wait);
    if (important && text.startsWith("Heads-up:")) queue[queue.length - 1].hold = true;
  }

  // A US-only sign from the tracker: shown on the chip until the next job, announced once.
  // Flag only: nothing is skipped. The quote is page text: textContent only.
  function warnUsOnly(flag) {
    if (!flag?.quote) return;
    const q = flag.quote.length > 160 ? `${flag.quote.slice(0, 160)}…` : flag.quote;
    if (q === shownWarning) return;
    if (!chip) buildChip();
    shownWarning = q;
    warnText.textContent = `this job may be US-only: “${q}”`;
    warnP.hidden = false;
    dismissed = false; // a new warning brings the chip back
    status(`Heads-up: this job may be US-only: “${q}”`, { important: true });
  }

  function clearWarning() {
    shownWarning = null;
    usOnly = null;
    if (warnP) {
      warnP.hidden = true;
      warnText.textContent = "";
    }
  }

  // ---- talking to the tracker (through the background worker) ---------------------------
  const send = (msg) => new Promise((resolve) => chrome.runtime.sendMessage(msg, resolve));

  function jobDescription() {
    const el = document.querySelector('[class*="description" i], [id*="description" i], [class*="posting" i], main');
    return clean((el || document.body).innerText).slice(0, 8000);
  }

  async function answerEmpty(cs) {
    note(cs, "page");
    note(cs, "simplify"); // what's there before the tracker answers: Simplify's (or the site's, or yours)
    const todo = cs.filter((c) => isEmpty(c) && !handled.has(c.el) && document.activeElement !== c.el);
    if (!todo.length) return { filled: 0, asked: 0 };
    todo.forEach((c, i) => {
      handled.add(c.el);
      c.id = String(i);
    });
    busy = true;
    status(`answering ${todo.length} question${todo.length > 1 ? "s" : ""}…`);
    // A Workday dropdown's options show only when it's open: read them, so the answer is one.
    for (const c of todo) if (c.type === "listbox") await WD().readOptions(c, { press: safePress });
    const wire = (c) => (c.type === "listbox" ? "select" : c.type === "multiselect" || c.type === "date" ? "text" : c.type);
    const job = globalThis.jsExtract();
    const res = await send({
      type: "answers",
      data: {
        url: job.url, company: job.company, role: job.role, description: jobDescription(),
        fields: todo.map((c) => ({
          id: c.id, label: c.type === "date" ? `${c.label} (MM/YYYY)` : c.label, type: wire(c),
          required: c.required, options: c.options, max_len: c.max_len ?? null,
        })),
      },
    });
    busy = false;
    if (!res?.ok) {
      status("the tracker isn't running, so nothing was filled.", { important: true });
      todo.forEach((c) => handled.delete(c.el));
      return { offline: true };
    }
    if (res.eligibility) warnUsOnly((usOnly = res.eligibility));
    let n = 0;
    for (const c of todo) {
      const answer = res.answers[c.id];
      // Simplify started again meanwhile (a new step): leave the rest to it, try again after.
      if (answer != null && !onLinkedIn && SIMPLIFY_BUSY.has((await simplifyNow())?.state)) {
        handled.delete(c.el);
        continue;
      }
      if (answer != null && isEmpty(c)) { // still empty right before writing: never over Simplify or you
        const read = await fill(c, answer);
        filled.push({ label: c.label, tool: read(), read });
        noteTool(c, read(), res.sources?.[c.id] || "tracker");
        // Qwen answers when Claude is out of usage: weaker, so it says so.
        mark(c, res.sources?.[c.id] === "qwen"
          ? "Filled by Qwen (Claude was unavailable). Check it carefully."
          : "Filled by Job Tracker. Please check.");
        n++;
      } else if (res.ask[c.id]) {
        waiting.set(c.label, c);
        mark(c, "Job Tracker asked you about this in Slack. Your reply will fill it in.");
      }
    }
    const asked = todo.filter((c) => res.ask[c.id]).length;
    status(`filled ${n} question${n === 1 ? "" : "s"}${asked ? `, asked you ${asked} in Slack` : ""}. Check the answers marked "Filled by Job Tracker", then submit when ready.`);
    if (asked) pollSlack(job.url);
    return { filled: n, asked };
  }

  // The popup's "Fill empty fields": answer every empty field now, whatever the page looks like and
  // whatever the main loop is waiting on (a page it didn't count as a form, or Simplify that never
  // said it was done). Fields tried before are tried again. Still never over Simplify: if it's
  // filling, this waits for it (up to a minute), and each field is checked empty right before writing.
  async function fillNow() {
    const root = onLinkedIn ? document.querySelector('[role="dialog"]') : document;
    if (!root || !visible(root === document ? document.body : root)) return { fields: 0 };
    const empty = () => controls(root).filter((c) => isEmpty(c));
    if (!empty().length) return { fields: 0 };
    if (!onLinkedIn) {
      const until = Date.now() + 60000;
      while (SIMPLIFY_BUSY.has((await simplifyNow())?.state) && Date.now() < until) {
        status("waiting for Simplify to finish, then filling…");
        await sleep(2000);
      }
    }
    for (let i = 0; busy && i < 30; i++) await sleep(500); // a tick asking the tracker right now
    const asking = new Set([...waiting.values()].map((c) => c.el)); // already asked in Slack
    const cs = empty();
    for (const c of cs) if (!asking.has(c.el)) handled.delete(c.el);
    const res = await answerEmpty(cs);
    return { fields: cs.length, ...res };
  }

  let polling = false;
  function pollSlack(url) {
    if (polling) return;
    polling = true;
    const until = Date.now() + SLACK_POLL_FOR_MS;
    const timer = setInterval(async () => {
      if (!waiting.size || Date.now() > until) return clearInterval(timer);
      const res = await send({ type: "slackAnswers", url });
      for (const [label, answer] of Object.entries(res?.answers || {})) {
        const c = waiting.get(label);
        if (!c || !isEmpty(c)) continue;
        waiting.delete(label);
        const read = await fill(c, answer);
        filled.push({ label, tool: read(), read });
        noteTool(c, read(), "slack");
        mark(c, "Filled by Job Tracker from your Slack answer. Please check.");
        status(`filled "${label.slice(0, 60)}" from your Slack answer.`);
      }
    }, SLACK_POLL_MS);
  }

  // ---- Simplify first (simplify.js): press its Autofill, wait until it says it's complete -----
  const simplify = (action, what) =>
    window === window.top && globalThis.jsSimplify
      ? Promise.resolve(action === "press" ? globalThis.jsSimplify.press(what) : globalThis.jsSimplify[action]())
      : send({ type: "simplify", action, what });
  // Its state, or absent if nothing answers within a second (a write isn't held up by it).
  const simplifyNow = () => Promise.race([simplify("state"), sleep(1000).then(() => ({ state: "absent" }))]);
  // While Simplify is in one of these, nothing is written: it's still filling (or making the account).
  const SIMPLIFY_BUSY = new Set(["filling", "account-busy"]);
  let simplifyDone = false;
  let pressedAt = 0; // Autofill This Page
  let openedAt = 0; // Start Application

  // The fields Simplify filled but wants checked keep its value and get its reason as a note.
  function flagReviews(cs, rows) {
    const norm = (t) => clean(t).toLowerCase();
    for (const row of rows || []) {
      if (row.state !== "review") continue;
      const c = cs.find((c) => norm(c.label) === norm(row.name)) || cs.find((c) => norm(c.label).startsWith(norm(row.name)));
      if (c && !isEmpty(c) && !handled.has(c.el)) {
        handled.add(c.el);
        mark(c, `Simplify asks you to check this${row.message ? `: ${row.message}` : "."}`);
      }
    }
  }

  // True once Simplify is finished with the page, or isn't going to fill it.
  async function simplifyFinished(cs) {
    if (simplifyDone) return true;
    const s = (await simplify("state")) || { state: "absent" };
    const since = Date.now() - firstSeen;
    if (s.state === "unsupported") {
      status("Simplify doesn't support this site, so filling what it can now.");
      return (simplifyDone = true);
    }
    // Its continuous autofill starts on a new step a moment after it shows: until then its panel
    // can still say "complete" from the step before.
    if (stepStartedAt && Date.now() - stepStartedAt < STEP_GRACE_MS) return false;
    // Its account panel from the step before, until its form panel shows.
    if (/^(account|password-needed)/.test(s.state) && since < SIMPLIFY_WAIT_MS) return false;
    if (s.state === "paused") {
      if (since < SIMPLIFY_LOOK_MS) return false; // you may have paused it to edit
      status("Simplify's autofill is paused, so filling what's still empty.");
      return (simplifyDone = true);
    }
    if (s.state === "done") {
      flagReviews(cs, s.rows);
      const review = (s.rows || []).filter((r) => r.state === "review").length;
      status(`Simplify is done${review ? ` and wants ${review} field${review > 1 ? "s" : ""} checked` : ""}. Filling the rest…`);
      return (simplifyDone = true);
    }
    if (s.state === "start" && !openedAt) {
      openedAt = Date.now();
      if ((await simplify("start"))?.opened) status("pressed Simplify's Start Application to open the form…");
      return false;
    }
    if (s.state === "ready" && !pressedAt) {
      pressedAt = Date.now();
      if ((await simplify("start"))?.started) status("pressed Simplify's Autofill. Waiting for it to finish…");
      return false;
    }
    if (SIMPLIFY_BUSY.has(s.state) || (s.state === "ready" && Date.now() - pressedAt < SIMPLIFY_START_MS)) {
      if (since < SIMPLIFY_WAIT_MS) return false;
      status("Simplify is taking too long, so filling the rest now.");
      return (simplifyDone = true);
    }
    if (s.state === "login" && since < SIMPLIFY_LOOK_MS) status("Simplify needs you to log in to it.", { important: true });
    // No Simplify on this page (or it wouldn't start): give it a moment to appear, then go on.
    if (since < SIMPLIFY_LOOK_MS) return false;
    return (simplifyDone = true);
  }

  // A page with no form yet: let Simplify's Start Application open it, once. In the runner's tabs,
  // without that, Claude takes over (pilot). The runner hears before each click, so a form that
  // opens in a new tab is followed there (runner.js, onCreated).
  const loadedAt = Date.now();
  let runnerTab = false; // set by runnerWhoAmI below
  let pilotSteps = 0;
  let pilotAt = 0;
  let pilotGaveUp = false;
  const pilotHistory = [];

  // Tell the runner before clicking; a click isn't held up for long if it doesn't answer.
  const sayApplying = () => Promise.race([send({ type: "runnerApplying" }), new Promise((r) => setTimeout(r, 1000))]);

  // The page for Claude: every visible clickable element numbered (data-js-pilot), and the body's
  // HTML without scripts, styles, images or most attributes.
  const PILOT_KEEP = new Set(["href", "type", "role", "aria-label", "aria-expanded", "name", "title", "alt", "disabled", "data-js-pilot"]);
  function pageForPilot() {
    const els = [...document.querySelectorAll('a[href], button, [role="button"], [role="tab"], [role="link"], input[type="button"], input[type="submit"], summary')]
      .filter(visible).slice(0, 200);
    els.forEach((el, i) => el.setAttribute("data-js-pilot", String(i)));
    const clone = document.body.cloneNode(true);
    els.forEach((el) => el.removeAttribute("data-js-pilot"));
    clone.querySelectorAll("script, style, noscript, svg, canvas, iframe, template, link, meta, img, picture, video, [data-js-filler], .simplify-jobs-shadow-root")
      .forEach((e) => e.remove());
    for (const el of clone.querySelectorAll("*")) {
      for (const a of [...el.attributes]) if (!PILOT_KEEP.has(a.name)) el.removeAttribute(a.name);
    }
    const candidates = els.map((el, i) => ({
      i, tag: el.tagName.toLowerCase(), text: clean(el.innerText || el.value || el.getAttribute("aria-label") || el.title || ""),
      ...(el.getAttribute("href") ? { href: el.href } : {}), ...(el.getAttribute("type") ? { type: el.getAttribute("type") } : {}),
    }));
    return { els, candidates, html: clone.innerHTML.replace(/\s+/g, " ") };
  }

  // A host's registrable domain, near enough without the public suffix list: the last two labels,
  // or three under a country's second level (jobs.acme.co.uk → acme.co.uk).
  function siteOf(host) {
    const p = host.toLowerCase().replace(/\.$/, "").split(".");
    const n = p.length > 2 && /^(co|com|org|net|ac|gov|edu)$/.test(p[p.length - 2]) && p[p.length - 1].length === 2 ? 3 : 2;
    return p.slice(-n).join(".");
  }

  // A link Claude may follow: one on this same site (or a javascript: one, which is a button).
  function sameSiteLink(a) {
    let u;
    try {
      u = new URL(a.getAttribute("href"), location.href);
    } catch {
      return false;
    }
    if (u.protocol === "javascript:") return true;
    const web = (p) => /^https?:$/.test(p);
    const sameKind = u.protocol === location.protocol || (web(u.protocol) && web(location.protocol));
    return sameKind && siteOf(u.hostname) === siteOf(location.hostname);
  }

  // Claude only opens the form: never a submit button, nor any button of a form with fields in it,
  // nor a link to another site (a posting's text could point it anywhere).
  function pilotAllowed(el) {
    if ((el.getAttribute("type") || "").toLowerCase() === "submit" || /^(submit|send)\b/i.test(clean(el.innerText || el.value || ""))) return false;
    const link = el.closest("a[href]");
    if (link && !sameSiteLink(link)) return false;
    const form = el.closest("form");
    return !(form && el.tagName !== "A" && form.querySelector('input:not([type="hidden"]):not([type="search"]), textarea, select'));
  }

  async function pilot() {
    if (!runnerTab || pilotGaveUp || pilotSteps >= PILOT_STEPS || Date.now() - loadedAt < PILOT_DELAY_MS) return;
    if (Date.now() - Math.max(pilotAt, openedAt) < PILOT_SETTLE_MS) return; // the last click may still be opening it
    pilotSteps++;
    const { els, candidates, html } = pageForPilot();
    status("Looking at the page to open the application form…");
    const res = await send({ type: "pilotStep", data: { url: location.href, title: document.title, html, candidates, history: pilotHistory } });
    pilotAt = Date.now();
    // Answered by the background's budget (pilot_budget.js), not Claude: doesn't use up this load's steps.
    if (res?.local) pilotSteps--;
    if (looksLikeApplication(controls())) return; // the form showed up meanwhile
    if (!res?.ok) {
      pilotGaveUp = true;
      return status(`The pilot couldn't look at the page${res?.error ? ` (${res.error})` : ""}.`, { important: true });
    }
    if (res.action === "none") {
      pilotGaveUp = true;
      status(res.local ? res.reason : `The pilot found no way to apply here: ${res.reason}`, { important: true });
      return sayFilled("noForm");
    }
    if (res.action !== "click") return status(res.local ? res.reason : `Pilot: ${res.reason}`);
    const el = els[res.index];
    const text = candidates[res.index]?.text || "";
    if (!el?.isConnected || !pilotAllowed(el)) {
      pilotHistory.push({ text, reason: "refused: it could send a form or leaves this site, so it wasn't clicked" });
      return status(`Didn't click "${text}": it could send a form or leaves this site.`);
    }
    pilotHistory.push({ text, reason: res.reason });
    await sayApplying();
    status(`Pilot: ${res.reason}`);
    // A same-site link that opens a new tab (Himalayas' "I'm ready to apply", target=_blank) would leave
    // this runner tab behind, and the new tab isn't the runner's; open it here instead. pilotAllowed has already
    // made sure it stays on this site (a redirect from there, e.g. to the employer's ATS, is the site's own).
    const link = el.closest("a[href]");
    if (link && (link.getAttribute("target") || "").toLowerCase() === "_blank" && !/^javascript:/i.test(link.getAttribute("href"))) {
      location.assign(link.href);
      return;
    }
    el.click();
  }

  async function openApplication() {
    if (window !== window.top) return;
    if (!openedAt && globalThis.jsSimplify?.state().state === "start") {
      openedAt = Date.now();
      await sayApplying();
      if (globalThis.jsSimplify.start().opened) status("pressed Simplify's Start Application to open the form…");
      return;
    }
    await pilot();
  }

  // ---- the runner's window (runner.js): say when the form is filled, so the tab moves back -----
  // Any frame may say it; the runner acts once per tab. Not on LinkedIn: the runner drives that.
  // Fields waiting on Slack don't hold it up: they keep polling in the background tab.
  const FILLING = "Filling · "; // a title prefix, for a window manager rule on these windows
  let saidForm = false;
  let saidFilled = false;
  let answering = 0;
  function sayFilled(stage) {
    if (onLinkedIn || saidFilled || (stage === "form" && saidForm)) return;
    if (stage === "form") saidForm = true;
    else saidFilled = true;
    chrome.runtime.sendMessage({ type: "runnerFilled", ...(stage ? { stage } : {}) }, () => void chrome.runtime.lastError);
    if (saidFilled && document.title.startsWith(FILLING)) document.title = document.title.slice(FILLING.length);
  }

  async function answerThenSay(cs) {
    answering++;
    try {
      await answerEmpty(cs);
    } finally {
      answering--;
    }
    // An earlier call still filling says it when it's done. A Workday flow says it at Review.
    if (!answering && !workdayFlow()) sayFilled();
  }

  // ---- multi-step forms (Workday): one page that changes step without a reload ----------------
  // Each step runs the same order again: Simplify first, then the fields settle, then what's
  // still empty is answered. Then Continue Application, until Review, where it submits.
  const workdayFlow = () => window === window.top && !!WD()?.isWorkday() && (WD().inFlow() || WD().accountPage());
  let stepKey = "";
  let stepLabels = new Set();
  let advancedAt = 0;
  let advanceTries = 0;
  let stopped = false; // reached Review, or gave up: nothing more is pressed
  let stepping = false; // answering and pressing Continue on a step
  const told = new Set(); // Slack pings already sent from this page

  // The tracker posts to Slack (kind: review | stuck | password), once per kind per page.
  function tell(kind, detail) {
    if (told.has(kind)) return;
    told.add(kind);
    const job = globalThis.jsExtract?.() || {};
    send({ type: "workdayNotify", data: { kind, detail: detail || null, url: location.href, company: job.company || null, role: job.role || null } });
  }

  // A step changed: the progress bar's step on Workday; elsewhere, mostly different questions.
  function newStep(cs) {
    const key = WD()?.isWorkday() ? WD().step() : location.pathname;
    const labels = new Set(cs.map((c) => c.label));
    if (!stepKey) {
      stepKey = key;
      stepLabels = labels;
      if (WD()?.isWorkday()) learnStep(cs);
      return false;
    }
    const overlap = [...labels].filter((l) => stepLabels.has(l)).length;
    const changed = key !== stepKey || (labels.size >= 2 && overlap < Math.min(labels.size, stepLabels.size) / 2);
    if (!changed) {
      labels.forEach((l) => stepLabels.add(l)); // repeating sections Simplify adds
      return false;
    }
    stepKey = key;
    stepLabels = labels;
    firstSeen = Date.now();
    stepStartedAt = Date.now();
    simplifyDone = false;
    pressedAt = 0;
    lastSig = "";
    stableSince = Date.now();
    advanceTries = 0;
    if (WD()?.isWorkday()) {
      sendStep();
      learnStep(cs);
    }
    return true;
  }

  // What a Workday step asks, for checking the selectors against real pages: labels, widget types
  // and Workday's ids, never values. Kept with the page snapshots (deleted after 7 days).
  function learnStep(cs) {
    const fields = cs.map((c) => ({
      label: c.label, type: c.type, required: !!c.required,
      automation_id: (c.el.closest("[data-automation-id]") || c.el).getAttribute("data-automation-id"),
    }));
    send({ type: "workdayStep", data: { step: WD().step(), fields } });
  }

  // Keeps the runner from bringing the tab back while it's still moving through the steps.
  const sendStep = () => chrome.runtime.sendMessage({ type: "runnerFilled", stage: "step" }, () => void chrome.runtime.lastError);

  // The one place that presses a page's Next or an account button: only what workday.js returns
  // (Next / Continue / Save and Continue, never on Review; Create Account / Sign In; the Sign In link).
  function pressPage(el) {
    for (const t of ["pointerdown", "mousedown", "pointerup", "mouseup", "click"]) {
      el.dispatchEvent(new MouseEvent(t, { bubbles: true, cancelable: true, view: window, button: 0 }));
    }
  }

  // ---- may an application be submitted without the user? (LinkedIn Easy Apply and Workday) ----
  // Only when every tool-written answer is Claude's (or the user's own: a Slack reply, the cover
  // letter) and none looks injected: job-page text reaches Claude, so a posting could ask it to
  // paste a secret, a link or an email of its choosing, or a wall of text into a short field.
  const TRUSTED = new Set(["claude", "slack", "cover_letter"]);
  const SOURCE_NAMES = { qwen: "Qwen", earlier: "reused" };
  const SECRET_RE = /ya29\.|1\/\/0|xox[abprs]-|GOCSPX-|sk-ant-|-----BEGIN|AIza|ghp_/;
  const URL_RE = /\bhttps?:\/\/[^\s<>"')\]]+|\bwww\.[^\s<>"')\]]+|\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|io|ai|dev|org|net|co|me|app|so|xyz|in|us|ly|gg|sh)\/[^\s<>"')\]]*/gi;
  const EMAIL_RE = /[\w.+-]+@[\w-]+(?:\.[\w-]+)+/g;
  const SHORT_MAX = 1000; // longer than this in a one-line field: not an answer
  const bareUrl = (u) => u.toLowerCase().replace(/^https?:\/\//, "").replace(/^www\./, "").replace(/[/.,;:!?]+$/, "");

  function trustHold(root) {
    const rec = fieldRecord(root);
    const untrusted = rec.filter((f) => f.tool && !TRUSTED.has(f.by));
    if (untrusted.length) {
      const by = {};
      for (const f of untrusted) by[f.by] = (by[f.by] || 0) + 1;
      return Object.entries(by).map(([k, n]) => `${n} answer${n > 1 ? "s" : ""} by ${SOURCE_NAMES[k] || k}`).join(", ");
    }
    // Links and emails the user's own data put on the form (Simplify's profile, LinkedIn's
    // prefill, Slack replies, the cover letter) are known; one only Claude wrote is not.
    const known = rec.filter((f) => f.by !== "claude").flatMap((f) => [f.page, f.simplify, f.final])
      .filter((v) => typeof v === "string").map(bareUrl).join("\n");
    for (const f of rec.filter((f) => f.tool)) {
      const v = String(f.final ?? f.tool);
      if (SECRET_RE.test(v)) return `"${f.label}" looks like it holds a secret`;
      const strange = [...(v.match(URL_RE) || []), ...(v.match(EMAIL_RE) || [])].find((u) => !known.includes(bareUrl(u)));
      if (strange) return `"${f.label}" has a link or email that isn't yours: ${strange.slice(0, 80)}`;
      if (v.length > SHORT_MAX && !["textarea", "file"].includes(f.type)) return `"${f.label}" is unusually long for its field`;
    }
    return null;
  }

  // The job's US-only sign: flagged, never skipped, but not submitted by itself.
  async function usOnlyHold() {
    const flag = await eligibility().catch(() => null);
    if (!flag || !["strong", "form"].includes(flag.level)) return null;
    const quote = flag.quote.length > 120 ? `${flag.quote.slice(0, 120)}…` : flag.quote;
    return `may be US-only: "${quote}"`;
  }

  async function eligibility() {
    if (usOnly) return usOnly;
    const job = globalThis.jsExtract();
    const res = await send({ type: "answers", data: { url: job.url, company: job.company, role: job.role, description: jobDescription(), fields: [] } });
    if (res?.ok && res.eligibility) warnUsOnly((usOnly = res.eligibility));
    return usOnly;
  }

  // Review: Workday's session times out, so a form left here can't be
  // finished later. In a tab the runner opened, and only when trustHold and usOnlyHold find
  // nothing, press Submit and wait for Workday's confirmation; content.js logs it to the tracker
  // on its own (jsAutoSubmit), and Slack hears either way. Anywhere else (a Workday form you
  // opened yourself) or with a reason to hold, it stops here and Submit is yours.
  const SUBMIT_WAIT_MS = 60000;
  const SUBMITTED_RE = /application (has been |was )?(submitted|received)|thank(s| you) for (applying|your application)|congratulations/i;

  async function stopAtReview() {
    if (stopped) return;
    stopped = true;
    const btn = WD().submitButton?.();
    if (!btn || btn.disabled || btn.getAttribute("aria-disabled") === "true") {
      status("This is the Review step, but its Submit button isn't there. Please submit it yourself.", { important: true });
      tell("stuck", "Review step without a Submit button");
      return sayFilled();
    }
    const hold = !runnerTab ? "this tab wasn't opened by the job runner" : trustHold() || (await usOnlyHold());
    if (hold) {
      status(`Everything is filled. Not submitting it by itself (${hold}): check it and press Submit yourself.`, { important: true });
      tell("review", hold);
      return sayFilled();
    }
    status("Everything is filled. Submitting…");
    await sleep(1500 + Math.random() * 2500); // a look over the Review page
    globalThis.jsAutoSubmit = true; // content.js: log it without asking
    pressPage(btn);
    const t0 = Date.now();
    let outcome = null;
    while (!outcome && Date.now() - t0 < SUBMIT_WAIT_MS) {
      await sleep(500);
      const errs = WD().errors();
      if (SUBMITTED_RE.test(document.body.innerText)) outcome = "submitted";
      else if (errs.length) outcome = `Workday wouldn't submit: ${errs[0]}`;
    }
    if (outcome === "submitted") {
      status("Submitted. It's logged in your tracker.", { important: true });
      tell("submitted");
    } else {
      globalThis.jsAutoSubmit = false;
      const why = outcome || "Pressed Submit but Workday didn't confirm it within a minute";
      status(`${why}. Please check this tab.`, { important: true });
      tell("stuck", why);
    }
    sayFilled();
  }

  function giveUp(why) {
    if (stopped) return;
    stopped = true;
    status(why, { important: true });
    tell("stuck", why);
    sayFilled();
  }

  // The step is filled: press Simplify's Continue Application (else the page's Next).
  async function maybeAdvance(cs) {
    const onSlack = [...waiting.values()].some((c) => c.required && c.el.isConnected && isEmpty(c));
    if (stopped || !workdayFlow() || answering || onSlack) {
      if (onSlack && !stopped) status("Waiting for your Slack answer before going to the next step.");
      return;
    }
    if (WD().isReview()) return stopAtReview();
    if (advancedAt && Date.now() - advancedAt < ADVANCE_SETTLE_MS) return; // the next step may still be coming
    const s = (await simplify("state")) || {};
    if (s.cta === "submit") return stopAtReview();
    const empty = cs.filter((c) => c.required && isEmpty(c));
    const errs = WD().errors();
    if (advanceTries >= 2) {
      return giveUp(`Couldn't get past this step${errs.length ? `: ${errs[0]}` : ""}. Please finish it and press Next yourself.`);
    }
    if (empty.length && advanceTries >= 1) {
      return giveUp(`${empty.length} required field${empty.length > 1 ? "s" : ""} couldn't be filled (${empty.map((c) => c.label).slice(0, 3).join(", ")}). Please fill ${empty.length > 1 ? "them" : "it"} and press Next.`);
    }
    advanceTries++;
    advancedAt = Date.now();
    if (s.cta === "continue" && s.ctaEnabled && (await simplify("press", "continue"))?.pressed) {
      status("Step filled. Pressed Simplify's Continue Application…");
    } else if (WD().next()) {
      pressPage(WD().next());
      status("Step filled. Pressed Next…");
    } else {
      advanceTries--;
      advancedAt = 0;
      return;
    }
    sendStep();
  }

  // ---- the account step (Workday): one password for every company, from .env --------------
  const account = { pressedSimplify: 0, submittedAt: 0, tries: 0, switched: false, verifyUntil: 0, verifyAt: 0 };

  async function accountStep() {
    if (window !== window.top || stopped) return;
    if (!firstSeen) {
      firstSeen = Date.now();
      sayFilled("form");
    }
    stepKey = "account"; // the step after it is a new step: Simplify goes first there
    if (WD().needsVerification()) return verifyEmail();
    if (account.submittedAt && Date.now() - account.submittedAt < ACCOUNT_SETTLE_MS) return;
    if (account.submittedAt && WD().accountExists() && !account.switched) {
      account.switched = true; // Create Account said you have one: sign in instead
      const link = WD().signInLink();
      if (link) {
        pressPage(link);
        account.submittedAt = Date.now();
        status("You already have an account with this company. Signing in instead…");
        return;
      }
    }
    if (account.tries >= 3) return giveUp("Couldn't create the account or sign in. Please do this step yourself.");
    const s = (await simplify("state")) || {};
    if (s.state === "account" && !account.pressedSimplify) {
      account.pressedSimplify = Date.now();
      await simplify("press", "account");
      status(`pressed Simplify's ${s.kind === "signin" ? "Sign In" : "Create Account"} & Autofill…`);
      return;
    }
    if (s.state === "account-busy" && Date.now() - account.pressedSimplify < 30000) return;
    // The email: Simplify's, else the tracker's answer for "Email".
    const email = [...document.querySelectorAll('input[type="email"], input[data-automation-id="email"]')].find(visible);
    if (email && !email.value.trim()) {
      if (Date.now() - firstSeen < SIMPLIFY_LOOK_MS) return;
      await answerEmpty(controls().filter((c) => c.el === email));
      if (!email.value.trim()) return giveUp("No email to sign in with. Please do this step yourself.");
    }
    const res = await send({ type: "workdayPassword" });
    if (!res?.ok || !res.password) {
      status("Set WORKDAY_PASSWORD in the tracker's .env to create Workday accounts for you. Please do this step yourself.", { important: true });
      tell("password");
      stopped = true;
      return sayFilled();
    }
    for (const el of WD().passwordFields()) if (el.value !== res.password) await typeText(el, res.password);
    const agree = document.querySelector('input[type="checkbox"][data-automation-id="createAccountCheckbox"], [data-automation-id="createAccountCheckbox"] input[type="checkbox"]');
    if (agree && !agree.checked) safeClick(agree);
    await sleep(300);
    const kind = WD().accountKind();
    const after = (await simplify("state")) || {};
    if (after.state === "account-submit" && (await simplify("press", "accountSubmit"))?.pressed) {
      status(`pressed Simplify's ${after.kind === "signin" ? "Sign In" : "Create Account"}…`);
    } else if (WD().accountSubmit()) {
      pressPage(WD().accountSubmit());
      status(kind === "signin" ? "Signing in…" : "Creating your account…");
    } else {
      return giveUp("Couldn't find the Create Account or Sign In button. Please do this step yourself.");
    }
    account.tries++;
    account.submittedAt = Date.now();
    send({ type: "workdayAccount", data: { kind } });
  }

  // Some companies send a link to verify the new account: the tracker finds it in Gmail and the
  // tab opens it (only a link to this same Workday site).
  async function verifyEmail() {
    if (!account.verifyUntil) {
      account.verifyUntil = Date.now() + VERIFY_FOR_MS;
      status("Waiting for Workday's verification email…");
    }
    if (Date.now() > account.verifyUntil) return giveUp("No verification email came. Please verify the account from your inbox.");
    if (Date.now() - account.verifyAt < VERIFY_POLL_MS) return;
    account.verifyAt = Date.now();
    const res = await send({ type: "workdayVerifyLink" });
    if (res?.ok && res.link) {
      status("Opening the verification link from your email…");
      location.href = res.link;
    }
  }

  if (window === window.top && !onLinkedIn) {
    // Only runner tabs filling in their own window get the prefix. The runner records the tab just
    // after the window opens, so a page that loads first asks again.
    const askWho = (tries) =>
      send({ type: "runnerWhoAmI" }).then((res) => {
        if (res?.job) runnerTab = true;
        if (res?.filling && !saidFilled && !document.title.startsWith(FILLING)) document.title = FILLING + document.title;
        else if (!res?.job && tries > 1) setTimeout(() => askWho(tries - 1), 3000);
      });
    askWho(3);
    // No form by then: the tab goes back, unless Claude is still working on opening it.
    const noForm = () => {
      if (firstSeen || workdayFlow()) return;
      if (runnerTab && !pilotGaveUp && pilotSteps < PILOT_STEPS) return setTimeout(noForm, 10000);
      sayFilled("noForm");
    };
    setTimeout(noForm, NO_FORM_MS);
  }

  // ---- main loop: Simplify, then the form settling, then answer what's still empty ----------
  const timer = setInterval(async () => {
    if (busy || onLinkedIn) return;
    // Simplify can't fill this site: give the tab back to the Jobs group straight away (the filler
    // still answers what it can there). Simplify's panel doesn't open on these sites.
    if (!saidFilled && window === window.top && globalThis.jsSimplify?.state().state === "unsupported") {
      status("Simplify doesn't support this site. Moving it to your Jobs tabs.");
      sayFilled();
    }
    if (stopped) return;
    if (window === window.top && WD()?.isWorkday() && WD().accountPage()) {
      busy = true;
      return accountStep().finally(() => (busy = false));
    }
    if (workdayFlow() && WD().isReview() && firstSeen) return stopAtReview(); // nothing to fill there
    const cs = controls();
    if (!looksLikeApplication(cs)) {
      busy = true;
      return openApplication().finally(() => (busy = false));
    }
    if (!firstSeen) {
      firstSeen = Date.now();
      sayFilled("form");
    }
    note(cs, "page"); // a new field's value when it first shows (later ticks only update its last value)
    newStep(cs);
    busy = true;
    const ready = await simplifyFinished(cs).finally(() => (busy = false));
    if (!ready) return;
    const sig = signature(cs);
    if (sig !== lastSig) {
      lastSig = sig;
      stableSince = Date.now();
    }
    const settled = Date.now() - stableSince >= STABLE_MS || Date.now() - firstSeen >= MAX_WAIT_MS;
    if (!settled) return;
    if (!workdayFlow()) return answerThenSay(cs);
    if (stepping) return; // answerEmpty frees `busy` while it waits on the tracker
    stepping = true;
    try {
      await answerThenSay(cs);
      await maybeAdvance(controls());
    } finally {
      stepping = false;
    }
  }, TICK_MS);
  setTimeout(() => clearInterval(timer), 60 * 60000);

  globalThis.jsFiller = {
    humanType,
    // [{label, tool, final}] for content.js to send with the application, for edit tracking.
    answers: () => filled.map(({ label, tool, read }) => ({ label, tool, final: read() })),
    // Every field on the form, for the full record: [{label, type, options, page, simplify, tool, by, final}]
    fields: fieldRecord,
    // Easy Apply runs many applications on one search page: start each one's record afresh.
    reset: () => {
      record.clear();
      filled.length = 0;
      waiting.clear();
      clearWarning();
    },
    // The job's US-only sign ({level, quote, source} or null): from the last answers, else asked
    // for on its own (an Easy Apply review step with nothing left to answer).
    eligibility,
    // Why the answers in root mustn't be submitted without the user (untrusted or odd-looking), or null.
    trustHold,
    usOnlyHold,
    waitingOnSlack: () => [...waiting.keys()],
    description: jobDescription,
    numbersOnly,
    // Answer and fill the empty fields inside one element (an Easy Apply step). Resolves when done,
    // with how many required fields are still empty (waiting on Slack, or unanswerable).
    fillWithin: async (root) => {
      await answerEmpty(controls(root));
      return controls(root).filter((c) => c.required && isEmpty(c)).length;
    },
    safeClick, controls, labelOf, isEmpty, looksLikeApplication, status, fillNow,
  };
})();

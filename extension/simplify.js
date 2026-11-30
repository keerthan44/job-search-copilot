// Simplify's panel, read and pressed from outside (checked against Simplify Copilot 3.1.11 to 3.1.13).
// Simplify draws its UI in open shadow roots on div.simplify-jobs-shadow-root. What it shows:
//   - on a posting page, "Start Application" (#start-application-button): presses the site's Apply
//   - on a form, "Autofill This Page" (#fill-button); "Autofilling…" while it works; when done
//     "Autofill complete!" (or "Run Autofill Again") and one row per field (check icon = filled,
//     warning icon = a required field to review, plus its reason)
//   - on an account page (Workday and the like), "Create Account & Autofill" / "Sign In & Autofill"
//     (#account-fill-button), then "Action Needed! Create a password to continue", then its own
//     "Create Account" / "Sign In" (#account-submit-button), which presses the page's button
//   - on a multi-page form, "Continue Application" (#proxy-continue-button), which presses the
//     page's Next; disabled with a reason in #panel-cta-reason ("Complete 2 required fields to
//     continue"). On the last page it shows "Submit Application" (#proxy-submit-button).
//   - "Continue filling" when its autofill is paused
//   - "Autofill isn’t supported on this site" on sites it can't fill
// Only the top frame has the panel; the filler in a form's iframe asks through the background.
//
// press() can press Start Application, Autofill, the account buttons, Continue filling and
// Continue Application. It has no way to press Submit Application.
(() => {
  if (globalThis.jsSimplify) return;
  const HOST = ".simplify-jobs-shadow-root";
  const clean = (t) => (t || "").replace(/\s+/g, " ").trim();

  function roots() {
    const out = [];
    const walk = (node) => {
      for (const host of node.querySelectorAll(HOST)) {
        if (host.shadowRoot && !out.includes(host.shadowRoot)) {
          out.push(host.shadowRoot);
          walk(host.shadowRoot);
        }
      }
    };
    walk(document);
    return out;
  }

  const find = (rs, sel) => rs.map((r) => r.querySelector(sel)).find(Boolean);
  const label = (b) => clean(b?.getAttribute("aria-label") || b?.textContent);
  const enabled = (b) => !!b && !b.disabled && b.getAttribute("aria-disabled") !== "true";

  function rows(rs) {
    const out = [];
    for (const r of rs) {
      for (const b of r.querySelectorAll('[role="group"][aria-label$=" fields"] > button')) {
        const spans = [...b.children].filter((e) => e.tagName === "SPAN");
        const icon = b.querySelector("svg g[id], svg circle");
        const id = icon?.id || "";
        out.push({
          name: clean(spans[1]?.textContent),
          state: id.startsWith("PanelTinyCheckIcon") ? "filled" : "review",
          required: id.startsWith("PanelWarningIcon"),
          message: clean(b.querySelector(":scope > div > span:last-child")?.textContent) || null,
        });
      }
    }
    return out.filter((r) => r.name);
  }

  // The button at the bottom of its panel: Continue Application / Submit Application, or the
  // account step's Create Account / Sign In. {cta, enabled, reason}
  function cta(rs) {
    const reason = clean(find(rs, "#panel-cta-reason")?.textContent) || null;
    const submit = find(rs, "#proxy-submit-button");
    if (submit) return { cta: "submit", ctaEnabled: enabled(submit), reason };
    const cont = find(rs, "#proxy-continue-button");
    if (cont) return { cta: "continue", ctaEnabled: enabled(cont), reason };
    if (find(rs, "#panel-cta")) return { cta: "none", ctaEnabled: false, reason }; // use the page's own button
    return { cta: null, ctaEnabled: false, reason };
  }

  // {state, ...}. state is one of:
  //   absent | unsupported | login | start | account | account-busy | password-needed |
  //   account-submit | account-wait | ready | filling | paused | done
  // and, on a form, cta (continue | submit | none | null), ctaEnabled and reason.
  function state() {
    const rs = roots();
    if (!rs.length) return { state: "absent" };
    const text = rs.map((r) => r.textContent).join(" ");
    // Its notice on sites it can't fill ("Autofill isn’t supported on this site"); no panel opens.
    if (/Autofill isn.t supported on this site/.test(text)) return { state: "unsupported" };

    // The account step: Create Account & Autofill, then a password, then Create Account / Sign In.
    const accountFill = find(rs, "#account-fill-button");
    const accountSubmit = find(rs, "#account-submit-button");
    if (accountFill || accountSubmit) {
      const kind = /sign ?in/i.test(label(accountFill) + " " + label(accountSubmit)) ? "signin" : "create";
      const reason = clean(find(rs, "#panel-cta-reason")?.textContent) || null;
      if (/Action Needed! Create a password/.test(text)) return { state: "password-needed", kind, reason };
      if (accountFill && /^Autofilling/.test(clean(accountFill.textContent))) return { state: "account-busy", kind };
      if (/Creating Account|Signing in/.test(text) && !/Completed!/.test(text)) return { state: "account-busy", kind };
      if (enabled(accountSubmit)) return { state: "account-submit", kind, reason };
      if (accountFill && enabled(accountFill)) return { state: "account", kind };
      return { state: "account-wait", kind, reason };
    }

    const b = find(rs, "#fill-button");
    const fillLabel = clean(b?.textContent);
    const paused = rs.map((r) => r.querySelector('button[aria-label="Continue filling"]')).find(Boolean);
    const bottom = cta(rs);
    if (paused) return { state: "paused", ...bottom };
    if (/Autofill complete!/.test(text) || /Run Autofill Again/.test(fillLabel)) return { state: "done", rows: rows(rs), ...bottom };
    if ((b && /^Autofilling/.test(fillLabel)) || /Autofilling this page|Generating Answers|Scanning this page|Autofill is still running/.test(text)) {
      return { state: "filling", ...bottom };
    }
    if (b && /Autofill This Page/i.test(fillLabel)) return { state: b.disabled ? "filling" : "ready", ...bottom };
    const sb = find(rs, "#start-application-button");
    if (sb && !sb.disabled) return { state: "start" };
    if (/Log In to Autofill/.test(text)) return { state: "login" };
    return { state: "absent", ...bottom };
  }

  // The buttons press() may press, by name. Submit Application isn't one of them.
  const PRESSABLE = {
    fill: (rs) => {
      const b = find(rs, "#fill-button");
      return b && /^Autofill This Page$/i.test(clean(b.textContent)) ? b : null;
    },
    start: (rs) => {
      const b = find(rs, "#start-application-button");
      return b && /^Start Application$/.test(clean(b.textContent)) ? b : null;
    },
    account: (rs) => find(rs, "#account-fill-button"),
    accountSubmit: (rs) => {
      const b = find(rs, "#account-submit-button");
      return b && /^(Create Account|Sign In)$/i.test(label(b)) ? b : null;
    },
    resume: (rs) => rs.map((r) => r.querySelector('button[aria-label="Continue filling"]')).find(Boolean),
    continue: (rs) => {
      const b = find(rs, "#proxy-continue-button");
      return b && /^Continue Application$/i.test(label(b)) ? b : null;
    },
  };

  function press(what) {
    const get = PRESSABLE[what];
    if (!get) return { pressed: false };
    const b = get(roots());
    if (!enabled(b)) return { pressed: false };
    b.click();
    return { pressed: true };
  }

  // Older callers: Autofill This Page, or on a posting page Start Application. Neither submits.
  function start() {
    if (press("fill").pressed) return { started: true };
    if (!PRESSABLE.fill(roots()) && press("start").pressed) return { started: true, opened: true };
    return { started: false };
  }

  globalThis.jsSimplify = { state, start, press };
  if (window === window.top) {
    chrome.runtime.onMessage?.addListener((msg, _sender, sendResponse) => {
      if (msg.type !== "simplify") return;
      if (msg.action === "start") sendResponse(start());
      else if (msg.action === "press") sendResponse(press(msg.what));
      else sendResponse(state());
    });
  }
})();

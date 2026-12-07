// First LinkedIn messages written on /outreach (loaded into background.js; profiles.js runs them).
// The tracker hands one out with the founder-profile jobs when its scheduled time has come
// (GET /leads/linkedin/next, mode "message"); it's sent from the profile page and the outcome goes
// to POST /outreach/linkedin/result. Order (the user's call): a free message (1st-degree or Open
// Profile), else a connection request with the text as its note if it fits, else an InMail.
// Only the profile's own top-card buttons are used, never a suggested person's.

// Runs inside the profile page. Self-contained: executeScript sends only this function.
// Returns {ok, via: "message"|"note"|"inmail", error, html}, or {compose, name, inmailOk}: open that
// message page and call again with step {compose: true, ...}. LinkedIn draws its message pop-up
// only in a tab on screen, and these run in a background tab; the full message page always loads.
// step: {compose, name, inmailOk} on that page; {skipFree} back on the profile for a connection note.
async function sendLinkedInPage(text, noteMax, step = {}) {
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  const vis = (e) => !!(e && (e.offsetWidth || e.offsetHeight || e.getClientRects().length));
  // The message window lives in a same-site "interop" iframe, or (Dec 2026) in the open shadow root
  // of #interop-outlet, which querySelector on the document can't see: look in all of them
  const shadows = (d) => [...d.querySelectorAll("*")].map((e) => e.shadowRoot).filter(Boolean);
  const docs = () => {
    const frames = [...document.querySelectorAll("iframe")].map((f) => {
      try { return f.contentDocument; } catch { return null; }  // another site's frame
    }).filter((d) => d && d.body);
    return [document, ...frames].flatMap((d) => [d, ...shadows(d)]);
  };
  // the page itself last: it's huge and gets cut, and the message window is what we need to see
  const snap = () => docs().slice(1).map((d) => `\n<!-- ${d.host ? `shadow root of #${d.host.id}` : `iframe ${d.location?.href}`} -->\n`
    + (d.documentElement || d).innerHTML.slice(0, 200000)).join("").concat("\n<!-- page -->\n", document.documentElement.outerHTML)
    .slice(0, 600000);
  const fail = (error) => ({ ok: false, error, html: snap() });
  const label = (b) => (b.getAttribute("aria-label") || b.innerText || "").trim();
  const until = async (fn, tries = 16) => {
    for (let i = 0; i < tries; i++) { const v = fn(); if (v) return v; await wait(500); }
    return null;
  };
  const escape = () => document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
  const typeInto = (box, value) => {
    box.focus();
    if (box.isContentEditable) {
      const d = box.ownerDocument;  // the iframe's document when the window is in one
      d.execCommand("selectAll", false);
      d.execCommand("insertText", false, value);
    } else {
      const set = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(box), "value").set;
      set.call(box, value);
      box.dispatchEvent(new Event("input", { bubbles: true }));
    }
  };

  // -- the message window: {box, send, inmail, root} once it's open ---------------------------
  const composer = () => {
    const boxes = docs().flatMap((d) => [...d.querySelectorAll("[role='textbox'][contenteditable='true'], .msg-form__contenteditable, div[contenteditable='true']")]).filter(vis);
    const box = boxes[boxes.length - 1];
    if (!box) return null;
    const root = box.closest("[role='dialog'], .msg-overlay-conversation-bubble, form") || box.ownerDocument.body;
    const t = root.innerText || "";
    const inmail = /InMail/i.test(t) && !/free message/i.test(t);
    const send = [...root.querySelectorAll("button")].find((b) => /^send$/i.test(label(b)) || b.classList.contains("msg-form__send-button"));
    return { box, send, inmail, root, noCredits: /(^|[^\d])0 InMail credits|no InMail credits|out of InMail/i.test(t) };
  };
  const closeComposer = (c) => {
    const isClose = (b) => vis(b) && (/^(close|dismiss)/i.test(label(b)) || /close your conversation/i.test(label(b)));
    let x = null;  // the nearest close button around this window, never another chat's
    for (let n = c.root; n && !x && n.querySelectorAll; n = n.parentNode) x = [...n.querySelectorAll("button")].find(isClose);
    if (x) x.click(); else escape();
  };
  let pressedMessage = false;
  let composeUrl = null;
  const openMessage = async () => {
    const btn = inTop((l) => l === `Message ${name}` || /^Message$/i.test(l));
    if (!btn) return null;
    if (/\/messaging\/compose\//.test(btn.href || "")) {
      const u = new URL(btn.getAttribute("href"), "https://www.linkedin.com/");
      u.searchParams.delete("interop");  // the full page, not the pop-up
      composeUrl = u.toString();
    }
    pressedMessage = true;
    btn.click();
    return until(composer);
  };
  const sendIn = async (c, via) => {
    typeInto(c.box, text);
    await wait(800);
    const send = c.send || composer()?.send;
    if (!send) return fail("No Send button in the message window");
    if (send.disabled || send.getAttribute("aria-disabled") === "true") {
      return fail(via === "inmail" ? "LinkedIn wants more before this InMail can go (a subject?)" : "The Send button stayed disabled");
    }
    send.click();
    const gone = await until(() => !(c.box.innerText || "").trim() || !vis(c.box), 12);
    return gone ? { ok: true, via } : fail("Pressed Send, but the message is still in the box: check LinkedIn");
  };

  // -- on the full message page (/messaging/compose/?recipient=…, the top card's own Message link) --
  if (step.compose) {
    const c = await until(composer, 30);
    if (!c) return fail("Opened LinkedIn's message page, but it had no message box");
    if (!document.body.innerText.includes(step.name)) return fail(`The message page isn't addressed to ${step.name}`);
    if (c.inmail && !step.inmailOk) return { ok: false, inmail: true };  // a connection note comes first
    if (c.noCredits) return fail("No InMail credits left");
    return sendIn(c, c.inmail ? "inmail" : "message");
  }

  // The person's own top card: the section with their Contact info link. The title can't be trusted
  // (an open message window makes it "Messaging | LinkedIn"); never guess another section.
  const fromTitle = (document.title || "").replace(/^\(\d+\)\s*/, "").split(" | ")[0].trim();
  const headings = [...document.querySelectorAll("main h1, main h2")];
  const ownCard = (h) => h.closest("section")?.querySelector("a[href*='/overlay/contact-info']");
  const heading = headings.find((h) => h.innerText.trim() === fromTitle && ownCard(h)) || headings.find(ownCard);
  const name = (heading?.innerText || "").trim();
  const top = heading?.closest("section");
  if (!name || !top) return fail("Couldn't find the profile's own top card on the page");
  const inTop = (pred) => [...top.querySelectorAll("button, a, [role='button']")].find((b) => vis(b) && pred(label(b)));

  // 1. free message
  let c = step.skipFree ? null : await openMessage();
  if (!c && composeUrl) return { ok: false, compose: composeUrl, name, inmailOk: text.length > (noteMax || 300) };
  if (c && !c.inmail) return sendIn(c, "message");
  if (c) { closeComposer(c); await wait(1000); }

  // 2. connection request with a note (only if the text fits)
  const invite = (l) => l === `Invite ${name} to connect` || /^Connect$/i.test(l);
  let connect = inTop(invite);
  if (!connect) {  // Connect sits under "More" when Message or Follow is the main button
    const more = inTop((l) => /^More( actions)?$/i.test(l));
    if (more) {
      more.click();
      await wait(1200);
      connect = [...document.querySelectorAll("[role='menu'] [role='button'], [role='menu'] button, .artdeco-dropdown__content [role='button']")]
        .find((b) => vis(b) && invite(label(b)));
      if (!connect) escape();
    }
  }
  if (connect) {
    connect.click();
    const addNote = await until(() => [...document.querySelectorAll("[role='dialog'] button")].find((b) => vis(b) && /^add a note$/i.test(label(b))));
    if (addNote) {
      addNote.click();
      const area = await until(() => [...document.querySelectorAll("[role='dialog'] textarea")].find(vis));
      const max = Math.min(noteMax || 300, area?.maxLength > 0 ? area.maxLength : 300);
      if (area && text.length <= max) {
        typeInto(area, text);
        await wait(800);
        const send = [...document.querySelectorAll("[role='dialog'] button")].find((b) => vis(b) && /^send( invitation| now)?$/i.test(label(b)));
        if (!send || send.disabled) return fail("The invitation's Send button wasn't there or stayed disabled");
        send.click();
        const done = await until(() => !send.isConnected || !vis(send), 12);
        return done ? { ok: true, via: "note" } : fail("Pressed Send on the invitation, but the window stayed open: check LinkedIn");
      }
    }
    // no note possible (or the text is too long): back out without sending the bare invitation
    const dismiss = [...document.querySelectorAll("[role='dialog'] button")].find((b) => /^(dismiss|cancel)$/i.test(label(b)));
    if (dismiss) dismiss.click(); else escape();
    await wait(1000);
  }

  // 3. InMail
  c = await openMessage();
  if (!c && composeUrl) return { ok: false, compose: composeUrl, name, inmailOk: true };
  if (!c) {
    return fail(pressedMessage ? "Pressed Message, but no message window opened"
      : connect ? `Too long for a connection note (over ${noteMax} characters) and no Message button`
      : "No Message or Connect button on the profile");
  }
  if (c.noCredits) { closeComposer(c); return fail("No InMail credits left"); }
  return sendIn(c, c.inmail ? "inmail" : "message");
}

async function sendLinkedIn(job) {
  const tab = await chrome.tabs.create({ url: "about:blank", active: false });
  const out = { draft_id: job.draft_id, ok: false };
  try {
    await chrome.tabs.update(tab.id, { url: job.url });
    await waitForLoad(tab.id);
    await sleep(randInt(4, 8) * 1000);  // a person looks at the profile first
    const main = await readInTab(tab.id, "main");
    if (main.missing || main.wall) {
      out.error = main.wall ? "LinkedIn asked to sign in" : "profile not found";
      return out;
    }
    const run = async (step) => {
      const [res] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: sendLinkedInPage, args: [job.text, job.note_max, step] });
      return res?.result || { ok: false, error: "the page script didn't answer" };
    };
    const open = async (url) => {
      await chrome.tabs.update(tab.id, { url });
      await waitForLoad(tab.id);
      await sleep(randInt(3, 5) * 1000);
    };
    let r = await run({});
    for (let i = 0; r.compose && i < 2; i++) {
      await open(r.compose);
      const page = await run({ compose: true, name: r.name, inmailOk: r.inmailOk });
      if (!(page.inmail && !page.ok && !page.error)) { r = page; break; }
      await open(job.url);  // it'd be an InMail: try a connection note on the profile first
      r = await run({ skipFree: true });
    }
    if (r.compose) r = { ok: false, error: "Kept going between the profile and the message page" };
    // its own kind per reason: the tracker logs a kind once an hour, and a new failure needs its snapshot
    const why = (r.error || "failed").toLowerCase().replace(/[^a-z]+/g, "_").slice(0, 40);
    if (!r.ok) profileIssue(`linkedin_send_${why}`, job.url, r.error, r.html);
    Object.assign(out, { ok: !!r.ok, via: r.via || null, error: r.error || null });
    await sleep(randInt(2, 4) * 1000);
    return out;
  } catch (e) {
    out.error = String(e?.message || e);
    return out;
  } finally {
    chrome.tabs.remove(tab.id).catch(() => {});
  }
}

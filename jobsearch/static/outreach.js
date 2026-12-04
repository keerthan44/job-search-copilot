// Cold outreach page. Write first emails (saved as Gmail drafts) or first LinkedIn messages; "Send all
// unsent drafts" gives them send times on US weekday mornings. The server sends the emails, the
// extension the LinkedIn messages. Each channel and each draft has a Send switch. Built with textContent only.
(() => {
  const $ = (id) => document.getElementById(id);
  const form = $("compose");
  const heading = $("compose-heading");
  const tbody = document.querySelector("#drafts tbody");
  const status = $("status");
  const undoBtn = $("undo");
  const sendAll = $("send-all");
  const stopBtn = $("stop");
  const FIELDS = ["to", "linkedin", "first_name", "company", "subject", "body", "li_body"];

  let data = { drafts: [], versions: [], subjects: [], leads: [], my_name: "" };
  let editing = null;          // the draft being edited
  let link = null;             // {lead_id, person_id} this email belongs to
  let bodyEdited = false;
  let busy = false;
  let lastDeleted = null;
  let lastPaused = "";
  let failedSeen = new Set();
  let sayTimer = null;
  const NOTE_MAX = 300;
  const box = (c) => form.querySelector(`input[name=channel][value=${c}]`);
  const wants = () => ({ email: box("email").checked, linkedin: box("linkedin").checked });
  // both channels and "same text" off: LinkedIn has its own box; otherwise the main one
  const ownLinkedInText = () => { const w = wants(); return w.email && w.linkedin && !$("same").checked; };
  const liBox = () => (ownLinkedInText() ? "li_body" : "body");

  const say = (msg) => {
    clearTimeout(sayTimer);
    status.textContent = "";
    sayTimer = setTimeout(() => { status.textContent = msg; }, 50);
  };

  function el(tag, props = {}, ...kids) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) {
      if (v == null) continue;
      if (k === "text") n.textContent = v;
      else if (k === "class") n.className = v;
      else n.setAttribute(k, v);
    }
    for (const k of kids) if (k != null) n.append(k);
    return n;
  }
  const hidden = (text) => el("span", { class: "sr-only", text });

  // -- times ------------------------------------------------------------------------------
  function clock(d, tz) {
    return new Intl.DateTimeFormat("en-US", { hour: "numeric", minute: "2-digit", timeZone: tz })
      .format(d).replace(" AM", " am").replace(" PM", " pm");
  }
  function zoneName(d, tz) {
    const name = new Intl.DateTimeFormat("en-US", { timeZone: tz, timeZoneName: "short" })
      .formatToParts(d).find((p) => p.type === "timeZoneName").value;
    return { EST: "ET", EDT: "ET", "GMT+5:30": "IST" }[name] || name;
  }
  function when(iso) {  // "Mon 23 Nov, 8:12 am ET (6:42 pm IST)"
    const d = new Date(iso);
    const us = data.window?.tz || "America/New_York";
    const mine = data.my_tz || "Asia/Kolkata";
    const day = new Intl.DateTimeFormat("en-GB", { weekday: "short", day: "numeric", month: "short", timeZone: us }).format(d);
    const t = el("time", { datetime: d.toISOString() });
    t.textContent = `${day.replace(",", "")}, ${clock(d, us)} ${zoneName(d, us)} (${clock(d, mine)} ${zoneName(d, mine)})`;
    return t;
  }

  // -- filling the form -------------------------------------------------------------------
  const firstName = (full) => (full || "").trim().split(/\s+/)[0] || "";
  const leadByName = (name) => {
    const n = (name || "").trim().toLowerCase();
    return n ? data.leads.find((l) => l.name.toLowerCase() === n) : null;
  };
  const leadByDomain = (address) => {
    const d = (address.split("@")[1] || "").toLowerCase();
    return d ? data.leads.find((l) => l.domain && (d === l.domain || d.endsWith("." + l.domain))) : null;
  };

  function setLink(next) {
    const before = link?.lead_id || null;
    link = next;
    const lead = next && data.leads.find((l) => l.id === next.lead_id);
    if ((next?.lead_id || null) !== before) {
      $("company-link").textContent = lead ? `Linked to the lead ${lead.name}.` : "Not linked to a lead.";
    }
  }

  function fill(text) {
    const values = { first_name: $("first_name").value.trim(), company: $("company").value.trim(),
                     companyName: $("company").value.trim(), my_name: data.my_name || "" };
    return (text || "").replace(/\{(first_name|company|companyName|my_name)\}/g, (m, k) => values[k] || m);
  }

  function versionText(name) {
    return (data.versions.find((v) => v.name === name) || {}).body || "";
  }

  function fillSelects() {
    const v = $("version");
    v.replaceChildren(...data.versions.map((x) => el("option", { value: x.name, text: x.name })));
    if (data.variant) v.value = data.variant;
    const s = $("subject");
    s.replaceChildren(...data.subjects.map((x) => el("option", { value: x.subject,
      text: x.sent ? `${x.subject} (${x.sent} sent, ${x.rate ?? 0}% replied)` : `${x.subject} (not sent yet)` })));
    $("lead-names").replaceChildren(...data.leads.map((l) => el("option", { value: l.name })));
  }

  function clearErrors() {
    for (const f of FIELDS) {
      const input = $(f);
      const err = $(`${f}-error`);
      input.removeAttribute("aria-invalid");
      const hint = $(`${f}-hint`) ? `${f}-hint` : null;
      const extra = f === "company" ? " company-link" : "";
      if (hint) input.setAttribute("aria-describedby", hint + extra);
      else input.removeAttribute("aria-describedby");
      if (err) { err.hidden = true; err.textContent = ""; }
    }
    $("channel-error").hidden = true;
  }

  function showError(field, message) {
    if (field === "channel") {
      $("channel-error").textContent = message;
      $("channel-error").hidden = false;
      return box("email").focus();
    }
    const f = FIELDS.includes(field) ? field : "body";
    const input = $(f);
    const err = $(`${f}-error`);
    err.textContent = message;
    err.hidden = false;
    input.setAttribute("aria-invalid", "true");
    const ids = [$(`${f}-hint`) ? `${f}-hint` : null, f === "company" ? "company-link" : null, `${f}-error`].filter(Boolean);
    input.setAttribute("aria-describedby", ids.join(" "));
    input.focus();
  }

  function setChannels(list, locked) {
    for (const c of ["email", "linkedin"]) {
      box(c).checked = list.includes(c);
      box(c).disabled = !!locked;
    }
    $("channel-hint").textContent = locked
      ? "A saved draft keeps its channel. To also reach them on the other one, write a new draft."
      : "LinkedIn: sent from your Chrome by the job tracker extension, as a free message if possible, else a "
        + "connection note (up to 300 characters), else an InMail.";
    applyChannel();
  }

  function applyChannel() {
    const w = wants();
    $("to-field").hidden = !w.email;
    $("linkedin-field").hidden = !w.linkedin;
    $("subject-field").hidden = !w.email;
    $("body-label").textContent = w.email ? "Email body" : "Message";
    $("same-field").hidden = !(w.email && w.linkedin);
    $("li_body-field").hidden = !ownLinkedInText();
    if (ownLinkedInText() && !$("li_body").value.trim()) $("li_body").value = $("body").value;  // start from the email
    $("body-count").hidden = !w.linkedin || ownLinkedInText();
    countChars(false);
  }

  let wasOver = false;
  function countChars(announce = true) {
    const n = $(liBox()).value.trim().length;
    const over = n > NOTE_MAX;
    const out = $(liBox() === "body" ? "body-count" : "li_body-count");
    out.textContent = over
      ? `LinkedIn: ${n} characters, over ${NOTE_MAX}, so it goes as an InMail (it uses a credit) unless a free message is possible.`
      : `LinkedIn: ${n} of ${NOTE_MAX} characters, fits a connection note.`;
    out.classList.toggle("over", over);
    if (announce && wants().linkedin && over !== wasOver) {
      say(over ? `Over ${NOTE_MAX} characters: the LinkedIn message goes as an InMail, not a connection note.`
        : `Back under ${NOTE_MAX} characters: the LinkedIn message fits a connection note.`);
    }
    wasOver = over;
  }

  function newDraft(focusHeading = false) {
    const keep = ["email", "linkedin"].filter((c) => box(c).checked && !box(c).disabled);
    editing = null;
    form.reset();
    clearErrors();
    setLink(null);
    $("company-link").textContent = "";
    fillSelects();
    $("body").value = versionText($("version").value);
    $("li_body").value = "";
    bodyEdited = false;
    heading.textContent = "New draft";
    $("save").textContent = "Save draft";
    $("cancel-edit").hidden = true;
    setChannels(keep.length ? keep : ["email"], false);
    if (focusHeading) heading.focus();
  }

  function startEdit(d) {
    editing = d;
    clearErrors();
    const li = d.channel === "linkedin";
    setChannels([li ? "linkedin" : "email"], true);
    $(li ? "linkedin" : "to").value = d.address;
    $("first_name").value = d.name || "";
    $("company").value = d.company || "";
    setLink(d.lead_id ? { lead_id: d.lead_id, person_id: d.person_id } : null);
    if (d.variant && data.versions.some((v) => v.name === d.variant)) $("version").value = d.variant;
    if (li) { /* no subject */ }
    else if (d.subject_pick && data.subjects.some((s) => s.subject === d.subject_pick)) $("subject").value = d.subject_pick;
    else {  // a subject written by hand: keep it as its own option
      const opt = el("option", { value: d.subject, text: `${d.subject} (this draft)` });
      $("subject").prepend(opt);
      $("subject").value = d.subject;
    }
    $("body").value = d.body;
    bodyEdited = true;
    countChars(false);
    heading.textContent = `Editing the ${li ? "LinkedIn message" : "draft"} to ${d.name || d.address}`;
    $("save").textContent = "Save changes";
    $("cancel-edit").hidden = false;
    heading.scrollIntoView({ block: "start" });
    heading.focus();
  }

  function endEdit(message) {
    const id = editing?.id;
    newDraft();
    const back = id && tbody.querySelector(`tr[data-id="${id}"] [data-focus=edit]`);
    (back || $("drafts-caption")).focus();
    if (message) say(message);
  }

  // -- the drafts table -------------------------------------------------------------------
  const OPEN = ["draft", "scheduled", "failed"];
  const VIA = { message: "a message", note: "a connection note", inmail: "an InMail" };
  const chName = (d) => (d.channel === "linkedin" ? "LinkedIn" : "Email");
  const held = (d) => !d.enabled ? "this draft's Send switch is off"
    : !data.switches?.[d.channel || "email"] ? `${chName(d)} sending is off` : "";
  const sendable = (d) => OPEN.includes(d.status) && !held(d);

  function statusCell(d) {
    const td = el("td", { "data-cell": "status" });
    fillStatus(td, d);
    return td;
  }

  function fillStatus(td, d) {
    td.className = `st-${d.status}`;
    td.replaceChildren();
    if (d.status === "draft") td.append("Draft");
    else if (d.status === "scheduled") td.append("Scheduled: ", when(d.send_at));
    else if (d.status === "sending") td.append("Sending now from your Chrome.");
    else if (d.status === "sent") td.append(d.via ? `Sent as ${VIA[d.via] || d.via}` : "Sent", d.send_at ? ": " : "", d.send_at ? when(d.send_at) : "");
    else if (d.status === "failed") td.append(`Failed: ${d.error || (d.channel === "linkedin" ? "LinkedIn error" : "Gmail error")}. It's tried again when you press Send all unsent drafts.`);
    else if (d.status === "gone") td.append("Deleted in Gmail, so it won't be sent.");
    if (OPEN.includes(d.status) && held(d)) td.append(` On hold: ${held(d)}.`);
  }

  function row(d) {
    const tr = el("tr", { "data-id": String(d.id) });
    tr.append(el("th", { scope: "row" }, el("span", { text: d.name || d.address }),
                 d.name ? el("span", { class: "addr", text: d.address }) : null));
    tr.append(el("td", { text: d.company || "" }), el("td", { text: chName(d) }),
              el("td", { text: d.subject || (d.channel === "linkedin" ? "None (LinkedIn)" : "(no subject)") }), statusCell(d));
    const td = el("td");
    const box = el("div", { class: "row-actions" });
    const who = `draft to ${d.name ? `${d.name}, ` : ""}${d.address}`;
    if (OPEN.includes(d.status)) {
      const sw = el("input", { type: "checkbox", role: "switch" });
      sw.checked = !!d.enabled;
      sw.addEventListener("change", () => toggleDraft(d, sw));
      box.append(el("label", {}, sw, "Send", hidden(` the ${who}`)));
    }
    if (OPEN.includes(d.status)) {
      const edit = el("button", { type: "button", "data-focus": "edit" }, "Edit", hidden(` ${who}`));
      edit.addEventListener("click", () => startEdit(d));
      box.append(edit);
    }
    if (d.status !== "sent") {
      const label = d.status === "gone" ? "Remove from list" : "Delete";
      const del = el("button", { type: "button", "data-focus": d.status === "gone" ? "edit" : null }, label, hidden(` ${who}`));
      del.addEventListener("click", () => remove(d, del));
      box.append(del);
    }
    td.append(box);
    tr.append(td);
    return tr;
  }

  function render() {
    tbody.replaceChildren(...data.drafts.map(row));
    $("empty").hidden = data.drafts.length > 0;
    updateButtons();
  }

  function updateButtons() {
    const unsent = data.drafts.filter(sendable).length;
    const scheduled = data.drafts.filter((d) => d.status === "scheduled").length;
    sendAll.textContent = `Send all unsent drafts (${unsent})`;
    sendAll.setAttribute("aria-disabled", String(unsent === 0));
    stopBtn.textContent = `Stop scheduled sends (${scheduled})`;
    stopBtn.setAttribute("aria-disabled", String(scheduled === 0));
    $("pause-note").hidden = !data.paused;
    for (const c of ["email", "linkedin"]) {
      const sw = $(`switch-${c}`);
      if (document.activeElement !== sw && data.switches) sw.checked = !!data.switches[c];
    }
  }

  async function toggleDraft(d, sw) {
    const on = sw.checked;
    try {
      const saved = await api("POST", `/outreach/drafts/${d.id}/enabled`, { on });
      Object.assign(d, saved);
      fillStatus(tbody.querySelector(`tr[data-id="${d.id}"] [data-cell=status]`), d);
      updateButtons();
      say(on ? `The ${chName(d)} draft to ${d.name || d.address} can be sent.`
        : `The ${chName(d)} draft to ${d.name || d.address} is on hold. It won't be sent until you switch it on.`);
    } catch (e) {
      sw.checked = !on;
      say(`Error: couldn't change the switch for ${d.name || d.address} (${e.message}). Nothing changed.`);
    }
  }

  for (const c of ["email", "linkedin"]) {
    $(`switch-${c}`).addEventListener("change", async (ev) => {
      const sw = ev.target;
      const on = sw.checked;
      const what = c === "email" ? "Email" : "LinkedIn";
      try {
        data.switches = await api("POST", `/outreach/switch/${c}`, { on });
        for (const d of data.drafts) {
          const td = tbody.querySelector(`tr[data-id="${d.id}"] [data-cell=status]`);
          if (td) fillStatus(td, d);
        }
        updateButtons();
        say(on ? `${what} sending is on. Scheduled ${what === "Email" ? "emails" : "messages"} go out at their times.`
          : `${what} sending is off. Its drafts wait, scheduled ones too.`);
      } catch (e) {
        sw.checked = !on;
        say(`Error: couldn't switch ${what} sending (${e.message}). Nothing changed.`);
      }
    });
  }

  function focusAfterRemoval(index) {
    const rows = tbody.querySelectorAll("tr");
    const target = rows[index] || rows[index - 1];
    const f = target && (target.querySelector("[data-focus=edit]") || target.querySelector("button"));
    if (f) f.focus();
    else if (!$("empty").hidden) $("empty").focus();
    else $("drafts-caption").focus();
  }

  async function api(method, url, body) {
    const r = await fetch(url, { method, headers: body ? { "content-type": "application/json" } : {},
                                 body: body ? JSON.stringify(body) : undefined });
    let out = null;
    try { out = await r.json(); } catch { out = null; }
    if (!r.ok) {
      const detail = out && out.detail;
      const e = new Error(typeof detail === "string" ? detail : (detail?.message || `HTTP ${r.status}`));
      e.field = detail?.field;
      e.status = r.status;
      throw e;
    }
    return out;
  }

  async function remove(d, btn) {
    if (busy) return;
    busy = true;
    btn.setAttribute("aria-disabled", "true");
    const index = [...tbody.querySelectorAll("tr")].findIndex((tr) => tr.dataset.id === String(d.id));
    try {
      await api("DELETE", `/outreach/drafts/${d.id}`);
    } catch (e) {
      btn.removeAttribute("aria-disabled");
      busy = false;
      say(`Error: couldn't delete the draft to ${d.address} (${e.message}). It's still there.`);
      return;
    }
    busy = false;
    data.drafts = data.drafts.filter((x) => x.id !== d.id);
    if (editing?.id === d.id) newDraft();
    render();
    focusAfterRemoval(index);
    if (d.status !== "gone") {
      lastDeleted = d;
      undoBtn.hidden = false;
      undoBtn.textContent = `Undo deleting the draft to ${d.address}`;
      say(`Deleted the draft to ${d.address}, here and in Gmail. Undo is after this message.`);
    } else {
      say(`Removed the draft to ${d.address} from the list.`);
    }
  }

  undoBtn.addEventListener("click", async () => {
    if (!lastDeleted || busy) return;
    const d = lastDeleted;
    busy = true;
    try {
      const saved = await api("POST", "/outreach/drafts", {
        lead_id: d.lead_id, person_id: d.person_id, address: d.address, name: d.name, company: d.company,
        subject: d.subject, body: d.body, variant: d.variant, subject_pick: d.subject_pick, channel: d.channel });
      data.drafts.push(saved);
      lastDeleted = null;
      undoBtn.hidden = true;
      render();
      const back = tbody.querySelector(`tr[data-id="${saved.id}"] [data-focus=edit]`);
      (back || $("drafts-caption")).focus();
      say(`The draft to ${d.address} is back${d.channel === "linkedin" ? "" : ", here and in Gmail Drafts"}.`);
    } catch (e) {
      say(`Error: couldn't bring the draft back (${e.message}).`);
    } finally {
      busy = false;
    }
  });

  // -- saving ----------------------------------------------------------------------------
  // One person, one or both channels: each channel is its own draft, with the same or a different text.
  function payloadFor(c) {
    const li = c === "linkedin";
    const subjectTemplate = li ? "" : $("subject").value;
    return {
      channel: c, id: editing?.id ?? null, lead_id: link?.lead_id ?? null, person_id: link?.person_id ?? null,
      address: $(li ? "linkedin" : "to").value.trim(), name: $("first_name").value.trim(),
      company: $("company").value.trim(), subject: fill(subjectTemplate),
      body: fill($(li ? liBox() : "body").value), variant: $("version").value || null,
      subject_pick: !li && data.subjects.some((s) => s.subject === subjectTemplate) ? subjectTemplate : null,
    };
  }
  // the server names the generic fields; on a LinkedIn draft they're the LinkedIn ones
  const fieldFor = (c, f) => (c !== "linkedin" ? f : f === "to" ? "linkedin" : f === "body" ? liBox() : f);

  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    if (busy) return;
    clearErrors();
    const w = wants();
    const chans = ["email", "linkedin"].filter((c) => w[c]);
    if (!chans.length) return showError("channel", "Error: pick Email, LinkedIn message or both.");
    if (w.email && !$("to").value.trim()) return showError("to", "Error: To is empty. Enter the email address, e.g. name@company.com.");
    if (w.linkedin && !$("linkedin").value.trim()) {
      return showError("linkedin", "Error: the profile link is empty. Paste it, e.g. https://www.linkedin.com/in/their-name/.");
    }
    busy = true;
    $("save").setAttribute("aria-disabled", "true");
    say("Saving…");
    const done = [];
    try {
      for (const c of chans) {
        let saved;
        try {
          saved = await api("POST", "/outreach/drafts", payloadFor(c));
        } catch (e) {
          e.channel = c;
          throw e;
        }
        const i = data.drafts.findIndex((x) => x.id === saved.id);
        if (i >= 0) data.drafts[i] = saved; else data.drafts.push(saved);
        done.push(saved);
      }
      render();
      const said = done.map((d) => (d.channel === "linkedin" ? `the LinkedIn message to ${d.address}`
        : `the email to ${d.address} (in Gmail Drafts too)`)).join(" and ");
      if (editing) endEdit(`Saved your changes to ${said}.`);
      else {
        newDraft();
        say(`Saved ${said}. ${unsentCount()} unsent.`);
      }
    } catch (e) {
      if (done.length) {  // the email went in; don't make it twice on the next Save
        render();
        box(done[0].channel).checked = false;
        applyChannel();
      }
      const first = done.length ? `Saved the ${done[0].channel} draft, but not the LinkedIn message. ` : "";
      if (e.status === 400 && e.field) {
        showError(fieldFor(e.channel, e.field), first + e.message);
        if (first) say(first + "Fix it and press Save again: only the LinkedIn message is left.");
      } else say(`Error: couldn't save (${e.message}). ${first || "Nothing was saved."}`);
    } finally {
      busy = false;
      $("save").removeAttribute("aria-disabled");
    }
  });

  const unsentCount = () => data.drafts.filter((d) => OPEN.includes(d.status)).length;
  for (const c of ["email", "linkedin"]) {
    box(c).addEventListener("change", () => {
      applyChannel();
      const w = wants();
      say(w.email && w.linkedin ? "Email and LinkedIn message: a profile link field and a Same text switch were added."
        : w.linkedin ? "LinkedIn message only: no subject; paste the profile link."
        : w.email ? "Email only." : "Nothing picked: choose Email, LinkedIn message or both.");
    });
  }
  $("same").addEventListener("change", () => {
    applyChannel();
    say($("same").checked ? "LinkedIn gets the same text as the email."
      : "A LinkedIn message box was added after this switch, starting from the email text.");
  });
  $("li_body").addEventListener("input", () => countChars());

  $("cancel-edit").addEventListener("click", () => endEdit("Stopped editing. The draft is unchanged."));
  $("body").addEventListener("input", () => { bodyEdited = true; countChars(); });
  for (const f of ["first_name", "company"]) {  // the template's names follow the fields until you edit the text
    $(f).addEventListener("change", () => { if (!bodyEdited) $("body").value = fill(versionText($("version").value)); });
  }
  $("version").addEventListener("change", () => {
    if (!bodyEdited) {
      $("body").value = fill(versionText($("version").value));
      say(`The email text is now ${$("version").value}.`);
    } else {
      say("Kept your edited text. Press Use this version's text to replace it.");
    }
  });
  $("load-version").addEventListener("click", () => {
    $("body").value = fill(versionText($("version").value));
    bodyEdited = false;
    say(`Replaced the email text with ${$("version").value}.`);
  });
  $("company").addEventListener("change", () => {
    const lead = leadByName($("company").value);
    setLink(lead ? { lead_id: lead.id, person_id: link?.lead_id === lead.id ? link.person_id : null } : null);
  });
  $("to").addEventListener("change", () => {
    if ($("company").value.trim()) return;
    const lead = leadByDomain($("to").value.trim());
    if (lead) {
      $("company").value = lead.name;
      setLink({ lead_id: lead.id, person_id: null });
    }
  });
  for (const f of FIELDS) {
    $(f).addEventListener("input", () => {
      if ($(f).getAttribute("aria-invalid")) {
        $(f).removeAttribute("aria-invalid");
        $(`${f}-error`).hidden = true;
      }
    });
  }

  // -- Send all / Stop ----------------------------------------------------------------------
  sendAll.addEventListener("click", () => {
    const ready = data.drafts.filter(sendable);
    const n = ready.length;
    if (n === 0) return say("There are no unsent drafts with their switches on.");
    const li = ready.filter((d) => d.channel === "linkedin").length;
    const em = n - li;
    const parts = [em ? `${em} email${em === 1 ? "" : "s"} from your Gmail` : "",
                   li ? `${li} LinkedIn message${li === 1 ? "" : "s"} from your Chrome` : ""].filter(Boolean);
    $("confirm-heading").textContent = `Schedule ${n} message${n === 1 ? "" : "s"}?`;
    $("confirm-text").textContent = `These will be sent, a few at a time: ${parts.join(" and ")}.`;
    $("confirm").hidden = false;
    $("confirm-heading").focus();
  });

  function closeConfirm() {
    sendAll.focus();
    $("confirm").hidden = true;
  }
  $("confirm-no").addEventListener("click", () => { closeConfirm(); say("Nothing was scheduled."); });
  $("confirm").addEventListener("keydown", (e) => {
    if (e.key === "Escape") { closeConfirm(); say("Nothing was scheduled."); }
  });
  $("confirm-yes").addEventListener("click", async () => {
    if (busy) return;
    closeConfirm();
    busy = true;
    try {
      const plan = await api("POST", "/outreach/send-all");
      $("plan-days").replaceChildren(...plan.days.map((d) => el("li", { text: `${d.day}: ${d.text}` })));
      $("plan").hidden = plan.count === 0;
      await refresh(false);
      say(plan.count
        ? `Scheduled ${plan.count} message${plan.count === 1 ? "" : "s"} over ${plan.days.length} day${plan.days.length === 1 ? "" : "s"}, `
          + `starting ${when(plan.first).textContent}. The days are listed under the buttons.`
        : "There were no unsent drafts.");
    } catch (e) {
      say(`Error: couldn't schedule (${e.message}). Nothing was scheduled.`);
    } finally {
      busy = false;
    }
  });
  stopBtn.addEventListener("click", async () => {
    if (busy) return;
    const n = data.drafts.filter((d) => d.status === "scheduled").length;
    if (n === 0) return say("Nothing is scheduled.");
    busy = true;
    try {
      const out = await api("POST", "/outreach/stop");
      $("plan").hidden = true;
      await refresh(false);
      say(`Stopped ${out.count} scheduled message${out.count === 1 ? "" : "s"}. They're drafts again.`);
    } catch (e) {
      say(`Error: couldn't stop (${e.message}). They're still scheduled.`);
    } finally {
      busy = false;
    }
  });

  // -- loading and refreshing -------------------------------------------------------------
  async function refresh(announce = true) {
    const fresh = await api("GET", "/outreach/data");
    const oldIds = data.drafts.map((d) => d.id).join();
    data = { ...data, drafts: fresh.drafts, paused: fresh.paused, leads: fresh.leads, switches: fresh.switches };
    const sameRows = fresh.drafts.map((d) => d.id).join() === oldIds;
    if (sameRows || tbody.contains(document.activeElement)) {
      for (const d of fresh.drafts) {  // statuses in place: focus stays where it is
        const td = tbody.querySelector(`tr[data-id="${d.id}"] [data-cell=status]`);
        if (td) fillStatus(td, d);
      }
      if (!sameRows && !tbody.contains(document.activeElement)) render();
      updateButtons();
    } else {
      render();
    }
    if (!announce) {
      lastPaused = data.paused || "";
      failedSeen = new Set(data.drafts.filter((d) => d.status === "failed").map((d) => d.id));
      return;
    }
    const newFails = data.drafts.filter((d) => d.status === "failed" && !failedSeen.has(d.id));
    newFails.forEach((d) => failedSeen.add(d.id));
    const msgs = [];
    if (newFails.length) msgs.push(`${newFails.length} message${newFails.length === 1 ? "" : "s"} failed to send: to ${newFails.map((d) => d.address).join(", ")}.`);
    if (data.paused && !lastPaused) msgs.push("Sending is paused after 3 failures. Scheduled emails won't go out until you press Send all unsent drafts.");
    lastPaused = data.paused || "";
    if (msgs.length) say(msgs.join(" "));
  }

  function prefillFromUrl() {
    const q = new URLSearchParams(location.search);
    const leadId = Number(q.get("lead"));
    if (!leadId) return false;
    const lead = data.leads.find((l) => l.id === leadId);
    if (!lead) {
      heading.focus();
      say("Couldn't find that lead (it may have been emailed or hidden). The form is empty.");
      return true;
    }
    const ch = q.get("channel") === "linkedin" ? "linkedin" : "email";
    const existing = data.drafts.find((d) => d.lead_id === leadId && (d.channel || "email") === ch && OPEN.includes(d.status));
    if (existing) {
      startEdit(existing);
      say(`${lead.name} already has a draft; it's open for editing.`);
      return true;
    }
    const founder = lead.founders.find((f) => f.id === Number(q.get("person")));
    setChannels([ch], false);
    $("to").value = founder?.email || lead.email || "";  // both known ones, for ticking the other channel too
    $("linkedin").value = founder?.linkedin || "";
    $("first_name").value = firstName(founder?.name);
    $("company").value = lead.name;
    setLink({ lead_id: lead.id, person_id: founder?.id ?? null });
    if (!bodyEdited) $("body").value = fill(versionText($("version").value));  // names in, not {company}
    countChars(false);
    heading.textContent = `New draft to ${founder ? `${founder.name} at ` : ""}${lead.name}`;
    heading.focus();
    say(`Started a draft to ${founder ? `${founder.name} at ` : ""}${lead.name}. `
        + ($(ch === "linkedin" ? "linkedin" : "to").value ? `${ch === "linkedin" ? "Profile link" : "To"}, first name and company are filled in.`
          : ch === "linkedin" ? "No LinkedIn profile is known yet: paste one." : "No email address is known yet: add one in To.")
        + " Tick the other channel to reach them there too.");
    return true;
  }

  async function load() {
    say("Loading drafts…");
    $("drafts-region").setAttribute("aria-busy", "true");
    try {
      data = await api("GET", "/outreach/data");
      lastPaused = data.paused || "";
      failedSeen = new Set(data.drafts.filter((d) => d.status === "failed").map((d) => d.id));
      newDraft();
      render();
      const prefilled = prefillFromUrl();
      if (data.templates_error) say(`Couldn't read the Email Templates tab (${data.templates_error}). You can still write the email by hand.`);
      else if (!prefilled) say(data.drafts.length ? `Loaded ${data.drafts.length} draft${data.drafts.length === 1 ? "" : "s"}.` : "No drafts yet.");
    } catch (e) {
      say(`Error: couldn't load drafts (${e.message}). Is jobs serve running?`);
    } finally {
      $("drafts-region").removeAttribute("aria-busy");
    }
    setInterval(() => { refresh().catch(() => {}); }, 60000);
  }
  load();
})();

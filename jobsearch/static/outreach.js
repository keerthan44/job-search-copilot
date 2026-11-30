// Cold emails page. Write first emails, saved as Gmail drafts; "Send all unsent drafts" gives
// them send times on US weekday mornings and the server sends them then. Built with textContent only.
(() => {
  const $ = (id) => document.getElementById(id);
  const form = $("compose");
  const heading = $("compose-heading");
  const tbody = document.querySelector("#drafts tbody");
  const status = $("status");
  const undoBtn = $("undo");
  const sendAll = $("send-all");
  const stopBtn = $("stop");
  const FIELDS = ["to", "first_name", "company", "subject", "body"];

  let data = { drafts: [], versions: [], subjects: [], leads: [], my_name: "" };
  let editing = null;          // the draft being edited
  let link = null;             // {lead_id, person_id} this email belongs to
  let bodyEdited = false;
  let busy = false;
  let lastDeleted = null;
  let lastPaused = "";
  let failedSeen = new Set();
  let sayTimer = null;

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
  }

  function showError(field, message) {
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

  function newDraft(focusHeading = false) {
    editing = null;
    form.reset();
    clearErrors();
    setLink(null);
    $("company-link").textContent = "";
    fillSelects();
    $("body").value = versionText($("version").value);
    bodyEdited = false;
    heading.textContent = "New draft";
    $("save").textContent = "Save draft";
    $("cancel-edit").hidden = true;
    if (focusHeading) heading.focus();
  }

  function startEdit(d) {
    editing = d;
    clearErrors();
    $("to").value = d.address;
    $("first_name").value = d.name || "";
    $("company").value = d.company || "";
    setLink(d.lead_id ? { lead_id: d.lead_id, person_id: d.person_id } : null);
    if (d.variant && data.versions.some((v) => v.name === d.variant)) $("version").value = d.variant;
    if (d.subject_pick && data.subjects.some((s) => s.subject === d.subject_pick)) $("subject").value = d.subject_pick;
    else {  // a subject written by hand: keep it as its own option
      const opt = el("option", { value: d.subject, text: `${d.subject} (this draft)` });
      $("subject").prepend(opt);
      $("subject").value = d.subject;
    }
    $("body").value = d.body;
    bodyEdited = true;
    heading.textContent = `Editing the draft to ${d.name || d.address}`;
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
    else if (d.status === "sent") td.append("Sent", d.send_at ? ": " : "", d.send_at ? when(d.send_at) : "");
    else if (d.status === "failed") td.append(`Failed: ${d.error || "Gmail error"}. It's tried again when you press Send all unsent drafts.`);
    else if (d.status === "gone") td.append("Deleted in Gmail, so it won't be sent.");
  }

  function row(d) {
    const tr = el("tr", { "data-id": String(d.id) });
    tr.append(el("th", { scope: "row" }, el("span", { text: d.name || d.address }),
                 d.name ? el("span", { class: "addr", text: d.address }) : null));
    tr.append(el("td", { text: d.company || "" }), el("td", { text: d.subject || "(no subject)" }), statusCell(d));
    const td = el("td");
    const box = el("div", { class: "row-actions" });
    const who = `draft to ${d.name ? `${d.name}, ` : ""}${d.address}`;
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
    const unsent = data.drafts.filter((d) => OPEN.includes(d.status)).length;
    const scheduled = data.drafts.filter((d) => d.status === "scheduled").length;
    sendAll.textContent = `Send all unsent drafts (${unsent})`;
    sendAll.setAttribute("aria-disabled", String(unsent === 0));
    stopBtn.textContent = `Stop scheduled sends (${scheduled})`;
    stopBtn.setAttribute("aria-disabled", String(scheduled === 0));
    $("pause-note").hidden = !data.paused;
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
        subject: d.subject, body: d.body, variant: d.variant, subject_pick: d.subject_pick });
      data.drafts.push(saved);
      lastDeleted = null;
      undoBtn.hidden = true;
      render();
      const back = tbody.querySelector(`tr[data-id="${saved.id}"] [data-focus=edit]`);
      (back || $("drafts-caption")).focus();
      say(`The draft to ${d.address} is back, here and in Gmail Drafts.`);
    } catch (e) {
      say(`Error: couldn't bring the draft back (${e.message}).`);
    } finally {
      busy = false;
    }
  });

  // -- saving ----------------------------------------------------------------------------
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    if (busy) return;
    clearErrors();
    const address = $("to").value.trim();
    if (!address) return showError("to", "Error: To is empty. Enter the email address, e.g. name@company.com.");
    const subjectTemplate = $("subject").value;
    const payload = {
      id: editing?.id ?? null, lead_id: link?.lead_id ?? null, person_id: link?.person_id ?? null, address,
      name: $("first_name").value.trim(), company: $("company").value.trim(), subject: fill(subjectTemplate),
      body: fill($("body").value), variant: $("version").value || null,
      subject_pick: data.subjects.some((s) => s.subject === subjectTemplate) ? subjectTemplate : null,
    };
    busy = true;
    $("save").setAttribute("aria-disabled", "true");
    say("Saving…");
    try {
      const saved = await api("POST", "/outreach/drafts", payload);
      const i = data.drafts.findIndex((x) => x.id === saved.id);
      if (i >= 0) data.drafts[i] = saved; else data.drafts.push(saved);
      render();
      if (editing) {
        endEdit(`Saved your changes to the draft to ${saved.address}. Gmail Drafts has them too.`);
      } else {
        newDraft();
        say(`Saved the draft to ${saved.address}. It's in Gmail Drafts too. ${unsentCount()} unsent.`);
      }
    } catch (e) {
      if (e.status === 400 && e.field) showError(e.field, e.message);
      else say(`Error: couldn't save (${e.message}). Nothing was saved.`);
    } finally {
      busy = false;
      $("save").removeAttribute("aria-disabled");
    }
  });

  const unsentCount = () => data.drafts.filter((d) => OPEN.includes(d.status)).length;

  $("cancel-edit").addEventListener("click", () => endEdit("Stopped editing. The draft is unchanged."));
  $("body").addEventListener("input", () => { bodyEdited = true; });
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
    const n = unsentCount();
    if (n === 0) return say("There are no unsent drafts.");
    $("confirm-heading").textContent = `Schedule ${n} email${n === 1 ? "" : "s"}?`;
    $("confirm-text").textContent = `${n} unsent draft${n === 1 ? "" : "s"} will be sent from your Gmail, a few at a time.`;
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
        ? `Scheduled ${plan.count} email${plan.count === 1 ? "" : "s"} over ${plan.days.length} day${plan.days.length === 1 ? "" : "s"}, `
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
      say(`Stopped ${out.count} scheduled email${out.count === 1 ? "" : "s"}. They're drafts again.`);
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
    data = { ...data, drafts: fresh.drafts, paused: fresh.paused, leads: fresh.leads };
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
    if (newFails.length) msgs.push(`${newFails.length} email${newFails.length === 1 ? "" : "s"} failed to send: to ${newFails.map((d) => d.address).join(", ")}.`);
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
    const existing = data.drafts.find((d) => d.lead_id === leadId && OPEN.includes(d.status));
    if (existing) {
      startEdit(existing);
      say(`${lead.name} already has a draft; it's open for editing.`);
      return true;
    }
    const founder = lead.founders.find((f) => f.id === Number(q.get("person")));
    $("to").value = founder?.email || lead.email || "";
    $("first_name").value = firstName(founder?.name);
    $("company").value = lead.name;
    setLink({ lead_id: lead.id, person_id: founder?.id ?? null });
    if (!bodyEdited) $("body").value = fill(versionText($("version").value));  // names in, not {company}
    heading.textContent = `New draft to ${founder ? `${founder.name} at ` : ""}${lead.name}`;
    heading.focus();
    say(`Started a draft to ${founder ? `${founder.name} at ` : ""}${lead.name}. `
        + ($("to").value ? "To, first name and company are filled in." : "No email address is known yet: add one in To."));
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

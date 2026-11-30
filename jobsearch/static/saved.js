// Saved for later. Three lists, one section each (an in-page nav links them). A button moves
// the job to another list: its row leaves, focus goes to the same button on the next row (else the
// previous, else the list's "empty" note), and the status line says what happened. Same patterns as
// ats.js. Built with textContent only.
(() => {
  const $ = (id) => document.getElementById(id);
  const status = $("status");
  const main = $("lists");

  // Only http(s) links: a saved URL is typed or read from a page, never a javascript: link.
  function safeHref(url) {
    if (!url) return null;
    try {
      const u = new URL(url, location.href);
      return ["http:", "https:"].includes(u.protocol) ? u.href : null;
    } catch { return null; }
  }

  const LISTS = [
    { key: "saved", title: "To apply to", actions: ["applied", "removed"],
      intro: "Oldest first. Applied moves a job to the Applied list; Remove drops it without applying." },
    { key: "applied", title: "Applied", actions: ["saved"],
      intro: "Applied, by you or matched to an application you logged. Put back returns a job to the list." },
    { key: "removed", title: "Removed", actions: ["saved"], intro: "Jobs you removed. Put back returns one to the list." },
  ];
  const ACTION = {
    applied: { label: "Applied", done: "Marked applied:", primary: true },
    removed: { label: "Remove", done: "Removed" },
    saved: { label: "Put back", done: "Put back" },
  };

  let data = { saved: [], applied: [], removed: [] };
  let busy = false;
  let sayTimer = null;

  const say = (msg) => {
    clearTimeout(sayTimer);
    status.textContent = "";
    sayTimer = setTimeout(() => { status.textContent = msg; }, 50);
  };

  function el(tag, props = {}, ...kids) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) {
      if (v == null || v === false) continue;
      if (k === "text") n.textContent = v;
      else if (k === "class") n.className = v;
      else n.setAttribute(k, v === true ? "" : v);
    }
    for (const k of kids) if (k != null) n.append(k);
    return n;
  }
  const hidden = (text) => el("span", { class: "sr-only", text });
  const what = (j) => [j.role, j.company].filter(Boolean).join(" at ") || "this job";
  const listOf = (key) => LISTS.find((l) => l.key === key);
  const count = (key) => (data[key] || []).length;
  const jobsText = (n) => `${n} ${n === 1 ? "job" : "jobs"}`;
  const day = (iso) => {
    if (!iso) return "Unknown";
    const d = new Date(iso);
    return Number.isNaN(d.getTime()) ? iso.slice(0, 10)
      : d.toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
  };

  // -- rendering ---------------------------------------------------------------------------
  function renderNav() {
    $("nav").replaceChildren(...LISTS.map((l) => el("li", {}, el("a", { href: `#${l.key}` }, `${l.title} (${count(l.key)})`))));
  }

  function row(list, j) {
    const tr = el("tr", { "data-id": String(j.id) });
    tr.append(el("th", { scope: "row", text: j.company || "Company not given" }));
    const href = safeHref(j.url);
    const role = j.role || "Job posting";
    const cell = el("td", {}, href
      ? el("a", { href, target: "_blank", rel: "noopener noreferrer" }, role, hidden(" (opens in a new tab)"))
      : role);
    if (j.note) cell.append(el("span", { class: "note", text: j.note }));
    tr.append(cell);
    tr.append(el("td", { class: "saved-on", text: day(list.key === "saved" ? j.saved_at : j.done_at) }));
    const box = el("div", { class: "row-actions" });
    for (const a of list.actions) {
      const btn = el("button", { type: "button", class: ACTION[a].primary ? "primary" : null, "data-action": a },
                     ACTION[a].label, hidden(` ${what(j)}`));
      btn.addEventListener("click", () => move(j, a, list));
      box.append(btn);
    }
    tr.append(el("td", {}, box));
    return tr;
  }

  function section(list) {
    const jobs = data[list.key] || [];
    const sec = el("section", { class: "list", id: list.key, "aria-labelledby": `${list.key}-heading` });
    sec.append(el("h2", { id: `${list.key}-heading`, tabindex: "-1", text: list.title }), el("p", { class: "muted", text: list.intro }));
    const head = el("tr", {});
    const dateCol = list.key === "saved" ? "Saved on" : list.key === "applied" ? "Applied on" : "Removed on";
    for (const h of ["Company", "Role", dateCol, "Actions"]) head.append(el("th", { scope: "col", text: h }));
    const wrap = el("div", { class: "table-wrap", role: "region", "aria-labelledby": `${list.key}-caption`, tabindex: "0", hidden: !jobs.length },
      el("table", { class: "jobs" }, el("caption", { id: `${list.key}-caption`, text: `${list.title}: ${jobsText(jobs.length)}` }),
        el("thead", {}, head), el("tbody", {}, ...jobs.map((j) => row(list, j)))));
    const empty = el("p", { class: "muted empty", tabindex: "-1", hidden: !!jobs.length, "data-empty": "" }, `No jobs in ${list.title}.`);
    sec.append(wrap, empty);
    return sec;
  }

  function render() {
    renderNav();
    main.replaceChildren(...LISTS.map(section));
  }

  const refreshSection = (key) => $(key).replaceWith(section(listOf(key)));

  // -- server -----------------------------------------------------------------------------------
  async function api(method, url, body) {
    const r = await fetch(url, { method, headers: body ? { "content-type": "application/json" } : {},
                                 body: body ? JSON.stringify(body) : undefined });
    let out = null;
    try { out = await r.json(); } catch { out = null; }
    if (!r.ok) throw new Error(typeof out?.detail === "string" ? out.detail : `HTTP ${r.status}`);
    return out;
  }

  // Where focus goes once this row leaves: the same action on the next row, else the previous one,
  // else the list's "empty" note. Looked up after the section is rebuilt.
  function focusAfter(key, id, action) {
    const rows = [...$(key).querySelectorAll("tbody tr")];
    const i = rows.findIndex((r) => r.dataset.id === String(id));
    const target = rows[i + 1] || rows[i - 1];
    if (!target) return () => $(key).querySelector("[data-empty]");
    const tid = target.dataset.id;
    return () => {
      const tr = $(key).querySelector(`tr[data-id="${CSS.escape(tid)}"]`);
      return tr && (tr.querySelector(`button[data-action="${action}"]`) || tr.querySelector("button, a"));
    };
  }

  async function move(j, to, list) {
    if (busy) return say("Still saving the last change. Try again in a moment.");
    busy = true;
    const buttons = [...document.querySelectorAll("#lists button")];
    buttons.forEach((b) => b.setAttribute("aria-disabled", "true"));
    const pressed = document.activeElement;
    try {
      const res = await api("POST", `/saved/${j.id}`, { status: to });
      const target = focusAfter(list.key, j.id, to);
      data[list.key] = data[list.key].filter((x) => x.id !== j.id);
      data[to] = [res.job, ...(data[to] || [])];
      refreshSection(list.key);
      refreshSection(to);
      renderNav();
      say(`${ACTION[to].done} ${what(j)}. ${count(list.key)} left in ${list.title}.`);
      (target() || $(`${list.key}-heading`)).focus();
    } catch (e) {
      buttons.forEach((b) => b.removeAttribute("aria-disabled"));
      say(`Couldn't save: ${e.message}. Nothing changed.`);
      if (pressed) pressed.focus();
    } finally {
      busy = false;
    }
  }

  // -- add a link ---------------------------------------------------------------------------------
  const form = $("add-form");
  const url = $("add-url");
  const urlError = $("add-url-error");

  function showUrlError(msg) {
    url.setAttribute("aria-invalid", msg ? "true" : "false");
    urlError.textContent = msg ? `Error: ${msg}` : "";
    urlError.hidden = !msg;
    url.setAttribute("aria-describedby", msg ? "add-url-error add-url-hint" : "add-url-hint");
  }
  url.addEventListener("input", () => { if (url.getAttribute("aria-invalid") === "true" && safeHref(url.value.trim())) showUrlError(""); });

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const link = url.value.trim();
    if (!link) { showUrlError("enter the link to the job."); return url.focus(); }
    if (!/^https?:\/\//i.test(link) || !safeHref(link)) { showUrlError("the link must start with https:// or http://."); return url.focus(); }
    showUrlError("");
    if (busy) return say("Still saving the last change. Try again in a moment.");
    busy = true;
    try {
      const res = await api("POST", "/saved", { url: link, company: $("add-company").value, role: $("add-role").value });
      const j = res.job;
      for (const key of Object.keys(data)) data[key] = data[key].filter((x) => x.id !== j.id);
      data[j.status] = j.status === "saved" ? [...data.saved, j] : [j, ...data[j.status]];
      render();
      form.reset();
      say(res.outcome === "already_applied" ? `You've already applied to ${what(j)}. It's in the Applied list.`
        : res.outcome === "updated" ? `Already saved: updated ${what(j)}. ${jobsText(count("saved"))} to apply to.`
        : `Saved ${what(j)}. ${jobsText(count("saved"))} to apply to.`);
      url.focus();
    } catch (err) {
      showUrlError(err.message);
      url.focus();
    } finally {
      busy = false;
    }
  });

  async function load() {
    try {
      data = await api("GET", "/saved/data");
      render();
    } catch (e) {
      say(`Couldn't load the saved jobs: ${e.message}. Is jobs serve running?`);
    }
  }

  load();
})();

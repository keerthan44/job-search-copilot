// Jobs from company boards. Six lists, one section each (an in-page nav links them, no tabs
// widget). A decision moves the job to another list: its row leaves, focus goes to the same button
// on the next row (else the previous, else the list's "empty" note), and the status line says what
// happened. Built with textContent only.
(() => {
  const $ = (id) => document.getElementById(id);
  const status = $("status");
  const main = $("lists");

  // Only http(s) links: a board's job URL is data from outside, never a javascript: link.
  function safeHref(url) {
    if (!url) return null;
    try {
      const u = new URL(url, location.href);
      return ["http:", "https:"].includes(u.protocol) ? u.href : null;
    } catch { return null; }
  }

  const LISTS = [
    { key: "review", title: "To review", actions: ["queue", "drop"], bulk: true,
      intro: "Scored 5 to 7. Queue the ones you want the runner to open, drop the rest. The same buttons are in Slack." },
    { key: "queued", title: "Queued for the runner", actions: ["drop"],
      intro: "Scored 8 or more, or queued by you. The runner opens these next, best score first." },
    { key: "opened", title: "Opened, not applied", actions: ["reopen"],
      intro: "Opened by the runner but not submitted. Open again puts a job back in the queue." },
    { key: "applied", title: "Applied", actions: [], intro: "Submitted. These are never opened again." },
    { key: "filtered", title: "Filtered out", actions: ["queue"],
      intro: "Removed by a rule (title, remote, location, US only), a low score, or because you'd already applied. Queue overrides it." },
    { key: "dropped", title: "Dropped", actions: ["queue"], intro: "Jobs you dropped." },
  ];
  const ACTION = {
    queue: { label: "Queue", done: "Queued", to: "queued", primary: true },
    drop: { label: "Drop", done: "Dropped", to: "dropped" },
    reopen: { label: "Open again", done: "Queued again", to: "queued" },
  };

  let data = { jobs: {}, totals: {}, boards: [] };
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
  const what = (j) => `${j.role || "a job"} at ${j.company || "an unknown company"}`;
  const listOf = (key) => LISTS.find((l) => l.key === key);
  const count = (key) => (data.jobs[key] || []).length;
  const jobsText = (n) => `${n} ${n === 1 ? "job" : "jobs"}`;

  // -- rendering ---------------------------------------------------------------------------
  function renderNav() {
    const ul = $("nav");
    ul.replaceChildren(...LISTS.map((l) => el("li", {}, el("a", { href: `#${l.key}`, "data-nav": l.key }, `${l.title} (${count(l.key)})`))));
    const t = data.totals || {};
    const parts = [`${t.queued || 0} queued`, `${t.review || 0} to review`, `${(t.opened || 0) + (t.ready || 0) + (t.skipped || 0)} opened`,
                   `${t.applied || 0} applied`, `${t.filtered || 0} filtered out`, `${t.found || 0} waiting for a score`];
    $("totals").replaceChildren(...parts.map((p) => el("li", { text: p })));
  }

  function row(list, j) {
    const tr = el("tr", { "data-id": j.id });
    if (list.bulk) {
      const id = `pick-${j.id}`;
      tr.append(el("td", { class: "pick" }, el("label", { for: id },
        el("input", { type: "checkbox", id, "data-pick": j.id }), hidden(`Select ${what(j)}`))));
    }
    tr.append(el("th", { scope: "row", text: j.company || "Unknown company" }));
    const href = safeHref(j.url);
    tr.append(el("td", {}, href
      ? el("a", { href, target: "_blank", rel: "noopener" }, j.role || "Job posting", hidden(" (opens in a new tab)"))
      : (j.role || "Job posting")));
    tr.append(el("td", { class: "score", text: j.score == null ? "Not scored" : `${j.score} of 10` }));
    tr.append(el("td", { text: j.location || "Not given" }));
    const why = (j.score_reason || j.reason || "").trim();
    tr.append(el("td", { class: "why" }, why
      ? el("details", {}, el("summary", {}, "Why", hidden(` for ${what(j)}`)), el("p", { text: why }))
      : el("span", { class: "muted", text: "No reason saved" })));
    const actions = el("td", {});
    if (list.actions.length) {
      const box = el("div", { class: "row-actions" });
      for (const a of list.actions) {
        const btn = el("button", { type: "button", class: ACTION[a].primary ? "primary" : null, "data-action": a },
                       ACTION[a].label, hidden(` ${what(j)}`));
        btn.addEventListener("click", () => decide([j.id], a, list));
        box.append(btn);
      }
      actions.append(box);
    } else actions.append(el("span", { class: "muted", text: "None" }));
    tr.append(actions);
    return tr;
  }

  function section(list) {
    const jobs = data.jobs[list.key] || [];
    const sec = el("section", { class: "list", id: list.key, "aria-labelledby": `${list.key}-heading` });
    sec.append(el("h2", { id: `${list.key}-heading`, tabindex: "-1", text: list.title }), el("p", { class: "muted", text: list.intro }));
    if (list.bulk && jobs.length) {
      const bar = el("div", { class: "bulk-bar" });
      for (const a of list.actions) {
        const btn = el("button", { type: "button", class: ACTION[a].primary ? "primary" : null, "data-bulk": a },
                       `${ACTION[a].label} ticked`, hidden(` jobs in ${list.title}`));
        btn.addEventListener("click", () => {
          const ids = [...sec.querySelectorAll("input[data-pick]:checked")].map((c) => c.dataset.pick);
          if (!ids.length) return say(`Tick at least one job in ${list.title} first.`);
          decide(ids, a, list, `[data-bulk="${a}"]`);
        });
        bar.append(btn);
      }
      sec.append(bar);
    }
    const head = el("tr", {});
    if (list.bulk) {
      const all = el("input", { type: "checkbox", id: `${list.key}-all` });
      all.addEventListener("change", () => {
        for (const c of sec.querySelectorAll("input[data-pick]")) c.checked = all.checked;
      });
      head.append(el("th", { scope: "col", class: "pick" }, el("label", { for: all.id }, all, hidden(`Select all jobs in ${list.title}`))));
    }
    for (const h of ["Company", "Role", "Score", "Location", "Why", "Actions"]) head.append(el("th", { scope: "col", text: h }));
    const tbody = el("tbody", {}, ...jobs.map((j) => row(list, j)));
    tbody.addEventListener("change", (e) => { if (e.target.matches("input[data-pick]")) syncAll(sec); });
    const wrap = el("div", { class: "table-wrap", role: "region", "aria-labelledby": `${list.key}-caption`, tabindex: "0", hidden: !jobs.length },
      el("table", { class: "jobs" }, el("caption", { id: `${list.key}-caption`, text: `${list.title}: ${jobsText(jobs.length)}` }),
        el("thead", {}, head), tbody));
    const empty = el("p", { class: "muted empty", tabindex: "-1", hidden: !!jobs.length, "data-empty": "" }, `No jobs in ${list.title}.`);
    sec.append(wrap, empty);
    return sec;
  }

  function syncAll(sec) {
    const all = sec.querySelector('thead input[type="checkbox"]');
    if (!all) return;
    const picks = [...sec.querySelectorAll("input[data-pick]")];
    const on = picks.filter((c) => c.checked).length;
    all.checked = !!picks.length && on === picks.length;
    all.indeterminate = on > 0 && on < picks.length;
  }

  function renderBoards() {
    const tbody = document.querySelector("#boards tbody");
    tbody.replaceChildren(...(data.boards || []).map((b) => el("tr", {},
      el("th", { scope: "row", text: b.kind }), el("td", { text: b.status }), el("td", { text: b.found_via }),
      el("td", { text: String(b.boards) }), el("td", { text: String(b.polled || 0) }), el("td", { text: String(b.jobs || 0) }))));
  }

  function render() {
    renderNav();
    main.replaceChildren(...LISTS.map(section));
    renderBoards();
  }

  function refreshSection(key) {
    const old = $(key);
    const fresh = section(listOf(key));
    old.replaceWith(fresh);
  }

  // -- decisions --------------------------------------------------------------------------------
  async function api(method, url, body) {
    const r = await fetch(url, { method, headers: body ? { "content-type": "application/json" } : {},
                                 body: body ? JSON.stringify(body) : undefined });
    let out = null;
    try { out = await r.json(); } catch { out = null; }
    if (!r.ok) throw new Error(typeof out?.detail === "string" ? out.detail : `HTTP ${r.status}`);
    return out;
  }

  // Where focus goes once these rows leave: the same action on the next row left, else the
  // previous one, else the list's "empty" note.
  function focusAfter(sec, ids, action) {
    const rows = [...sec.querySelectorAll("tbody tr")];
    const gone = new Set(ids);
    const lastGone = rows.reduce((i, r, n) => (gone.has(r.dataset.id) ? n : i), -1);
    const firstGone = rows.findIndex((r) => gone.has(r.dataset.id));
    const after = rows.slice(lastGone + 1).find((r) => !gone.has(r.dataset.id));
    const before = rows.slice(0, Math.max(firstGone, 0)).reverse().find((r) => !gone.has(r.dataset.id));
    const target = after || before;
    const key = sec.id; // the section is rebuilt before focus moves: look it up again then
    if (!target) return () => $(key).querySelector("[data-empty]");
    const id = target.dataset.id;
    return () => {
      const tr = $(key).querySelector(`tr[data-id="${CSS.escape(id)}"]`);
      return tr && (tr.querySelector(`button[data-action="${action}"]`) || tr.querySelector("button, a"));
    };
  }

  // bulkSel: the bulk button pressed, where focus returns after a bulk decision.
  async function decide(ids, action, list, bulkSel = null) {
    if (busy) return say("Still saving the last change. Try again in a moment.");
    busy = true;
    const sec = $(list.key);
    const pressed = document.activeElement;
    const buttons = [...document.querySelectorAll("main button")];
    buttons.forEach((b) => b.setAttribute("aria-disabled", "true"));
    try {
      const res = await api("POST", "/ats/decide", { ids, action });
      const done = res.results.filter((r) => r.ok).map((r) => r.id);
      const failed = res.results.filter((r) => !r.ok);
      if (!done.length) {
        buttons.forEach((b) => b.removeAttribute("aria-disabled"));
        say(`Not changed: ${failed[0]?.reason || "unknown reason"}.`);
        if (pressed) pressed.focus();
        return;
      }
      const target = bulkSel
        ? () => (count(list.key) ? $(list.key).querySelector(bulkSel) : $(list.key).querySelector("[data-empty]"))
        : focusAfter(sec, done, action);
      const from = data.jobs[list.key] || [];
      const moved = from.filter((j) => done.includes(j.id));
      data.jobs[list.key] = from.filter((j) => !done.includes(j.id));
      const to = ACTION[action].to;
      if (to !== list.key) data.jobs[to] = [...moved.map((j) => ({ ...j, status: to })), ...(data.jobs[to] || [])];
      for (const r of res.results) if (r.ok) {
        const j = moved.find((m) => m.id === r.id);
        if (j && data.totals) {
          data.totals[j.status] = Math.max(0, (data.totals[j.status] || 1) - 1);
          data.totals[to] = (data.totals[to] || 0) + 1;
        }
      }
      refreshSection(list.key);
      if (to !== list.key) refreshSection(to);
      renderNav();
      const left = `${count(list.key)} left in ${list.title}.`;
      let msg = done.length === 1 && moved[0] ? `${ACTION[action].done} ${what(moved[0])}. ${left}`
        : done.length ? `${ACTION[action].done} ${jobsText(done.length)}. ${left}` : "";
      if (failed.length) msg += ` ${failed.length === 1 ? "One job was" : `${failed.length} jobs were`} not changed: ${failed[0].reason}.`;
      say(msg.trim());
      (target() || $(`${list.key}-heading`)).focus();
    } catch (e) {
      say(`Couldn't save: ${e.message}. Nothing changed.`);
      buttons.forEach((b) => b.removeAttribute("aria-disabled"));
    } finally {
      busy = false;
    }
  }

  async function load() {
    try {
      data = await api("GET", "/ats/data");
      render();
    } catch (e) {
      say(`Couldn't load the jobs: ${e.message}. Is jobs serve running?`);
    }
  }

  load();
})();

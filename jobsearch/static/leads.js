// Startup leads dashboard (cards). Data comes from scraped pages, so everything is
// built with textContent and only http(s)/mailto/tel links are kept.
(() => {
  const $ = (id) => document.getElementById(id);
  const list = $("leads");
  const status = $("status");
  const undoBtn = $("undo");
  const SVG_NS = "http://www.w3.org/2000/svg";
  // Outline icons (decorative: the badge text says the same).
  const ICON = {
    worldwide: "M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zM2 12h20M12 2a15 15 0 0 1 0 20M12 2a15 15 0 0 0 0 20",
    unstated: "M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zM9.1 9a3 3 0 0 1 5.8 1c0 2-3 3-3 3M12 17h.01",
    us_only: "M4 22V4M4 4h13l-2 4 2 4H4",
    not_remote: "M3 21h18M5 21V7l7-4 7 4v14M9 9h1M14 9h1M9 13h1M14 13h1M10 21v-4h4v4",
    no_roles: "M5 12h14",
    clock: "M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zM12 6v6l4 2",
  };
  let all = [];
  let totals = {};
  let lastHidden = null;
  let announceTimer = null;
  let sayTimer = null;
  // Speed: 702 cards were rebuilt on every keystroke (118k elements, ~3.5 s). Now each card is built
  // once and reused, and only the first PAGE matches are in the page until "Show more" is pressed.
  const PAGE = 50;
  const built = new Map();  // lead id -> its <li>
  let limit = PAGE;
  let searchTimer = null;

  const say = (msg) => {
    clearTimeout(sayTimer);
    status.textContent = "";
    sayTimer = setTimeout(() => { status.textContent = msg; }, 50);
  };

  function safeHref(url) {
    try {
      const u = new URL(url, location.href);
      return ["http:", "https:", "mailto:", "tel:"].includes(u.protocol) ? u.href : null;
    } catch { return null; }
  }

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

  function icon(d) {
    const svg = document.createElementNS(SVG_NS, "svg");
    for (const [k, v] of Object.entries({ viewBox: "0 0 24 24", width: "16", height: "16", fill: "none",
      stroke: "currentColor", "stroke-width": "2", "stroke-linecap": "round", "stroke-linejoin": "round",
      "aria-hidden": "true", focusable: "false" })) svg.setAttribute(k, v);
    const path = document.createElementNS(SVG_NS, "path");
    path.setAttribute("d", d);
    svg.append(path);
    return svg;
  }

  function link(url, text, context, newTab = true) {
    const href = safeHref(url);
    if (!href) return null;
    const a = el("a", { href }, text);
    if (context) a.append(hidden(` ${context}`));
    if (newTab && href.startsWith("http") && !href.startsWith(location.origin)) {
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      a.append(hidden(" (opens in a new tab)"));
    }
    return a;
  }

  // -- one card ----------------------------------------------------------------------------

  const tier = (score) => (score == null ? "" : score >= 70 ? "t-hi" : score >= 50 ? "t-mid" : "t-lo");
  const R = 42, CIRC = 2 * Math.PI * R;
  let ringsDrawn = false;  // the rings fill once, on first load

  function svgEl(tag, attrs) {
    const n = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
    return n;
  }

  function scoreBlock(c) {
    const box = el("div", { class: "score-box" + (c.score == null ? " unranked" : "") });
    const svg = svgEl("svg", { class: "ring", viewBox: "0 0 96 96", width: "100%", height: "100%", "aria-hidden": "true", focusable: "false" });
    svg.append(svgEl("circle", { class: "track", cx: 48, cy: 48, r: R, fill: "none", "stroke-width": 7 }));
    if (c.score != null) {
      const target = CIRC * (1 - Math.max(0, Math.min(100, c.score)) / 100);
      const arc = svgEl("circle", { class: "arc", cx: 48, cy: 48, r: R, fill: "none", "stroke-width": 7,
                                    "stroke-dasharray": CIRC.toFixed(1), "stroke-dashoffset": (ringsDrawn ? target : CIRC).toFixed(1) });
      arc.dataset.target = target.toFixed(1);
      svg.append(arc);
    }
    const inner = el("div", { class: "inner" });
    if (c.score == null) {
      inner.append(el("span", { class: "score-num", text: "Not ranked yet" }));
    } else {
      inner.append(el("span", { class: "score-num", text: String(c.score) }), el("span", { class: "score-label", text: "out of 100" }));
    }
    box.append(svg, inner);
    return box;
  }

  function drawRings() {
    requestAnimationFrame(() => requestAnimationFrame(() => {
      for (const arc of list.querySelectorAll(".ring .arc")) arc.setAttribute("stroke-dashoffset", arc.dataset.target);
      ringsDrawn = true;
    }));
  }

  function remoteBadge(c) {
    const r = c.remote || {};
    return el("span", { class: `badge ${r.badge}` }, icon(ICON[r.badge] || ICON.no_roles), el("span", { text: r.label || "" }));
  }

  function head(c, rank) {
    const h = el("div", { class: "card-head" });
    const title = el("h3", { id: `co-${c.id}`, class: "co-title" });
    const name = link(c.website, c.name, null) || el("span", { text: c.name });
    name.classList.add("co-name");
    name.dataset.focus = "company";
    if (!name.getAttribute("href")) name.tabIndex = -1;
    title.append(el("span", { class: "rank", text: `#${rank}` }), hidden(" "), name);
    const kind = [c.yc ? "YC" : "Non-YC", c.major ? "Major round" : null].filter(Boolean).join(", ");
    const meta = [kind, c.batch, c.team_size ? `${c.team_size} people` : null, c.location].filter(Boolean).join(" · ");
    const sub = el("p", { class: "meta" }, meta ? el("span", { text: meta }) : null);
    const page = link(c.source_url, c.source === "funding" ? "Funding news" : "YC page", `about ${c.name}`);
    if (page) sub.append(meta ? " · " : "", page);
    h.append(el("div", { class: "head-main" }, title, sub),
             el("div", { class: "head-tags" }, remoteBadge(c), sendTag(c)));
    return h;
  }

  // Under the remote badge: when this company's first messages go out, if any are waiting.
  function sendTag(c) {
    const ds = c.drafts || [];
    if (!ds.length) return null;
    const people = new Set(ds.map((d) => d.person_id ?? `d${d.id}`)).size;
    const many = people > 1 ? ` · ${people} people` : "";
    const times = ds.filter((d) => d.status === "scheduled" && d.send_at).map((d) => d.send_at).sort();
    let text, kind = "scheduled";
    if (times.length) text = `Scheduled: ${sendTime(times[0])}${many}`;
    else if (ds.some((d) => d.status === "failed")) { text = `Send failed${many}`; kind = "us_only"; }
    else text = `Draft saved, not scheduled${many}`;
    return el("span", { class: `badge ${kind}` }, icon(ICON.clock), el("span", { text }));
  }

  function sendTime(iso) {  // "Fri 4 Dec, 8:01 am ET (6:31 pm IST)"
    const t = new Date(iso);
    const at = (tz) => new Intl.DateTimeFormat("en-US", { hour: "numeric", minute: "2-digit", timeZone: tz })
      .format(t).replace(" AM", " am").replace(" PM", " pm");
    const day = new Intl.DateTimeFormat("en-GB", { weekday: "short", day: "numeric", month: "short",
                                                   timeZone: "America/New_York" }).format(t).replace(",", "");
    return `${day}, ${at("America/New_York")} ET (${at("Asia/Kolkata")} IST)`;
  }

  function why(c) {
    const box = el("div", { class: "why-box" });
    if (c.one_liner) box.append(el("p", { class: "one-liner", text: c.one_liner }));
    const r = c.last_round;
    if (r && r.date) {  // funding news
      const what = [r.amount, r.round].filter(Boolean).join(" ") || "a round";
      const line = el("p", { class: "raised" }, el("strong", { text: "Raised: " }), `${what} · ${r.date} · `);
      line.append(link(r.url, r.source === "strictlyvc" ? "StrictlyVC" : r.source === "alleywatch" ? "AlleyWatch" :
        r.source === "tfn" ? "Tech Funding News" : r.source === "form_d" ? "SEC Form D" : "source", `on ${c.name}'s round`) || "");
      box.append(line);
    }
    if (c.panel) box.append(el("p", { class: "quote" }, el("strong", { text: "Why it was added: " }), c.panel));
    if (c.description && c.description !== c.one_liner) box.append(about(c));
    if (c.why) box.append(el("p", { class: "why" }, el("strong", { text: "Why: " }), c.why));
    if (c.remote?.quote) box.append(el("p", { class: "quote" }, el("strong", { text: "Job posts say: " }), c.remote.quote));
    return box;
  }

  function about(c) {  // what the company does, from its YC page: the first sentences, the rest on request
    const text = c.description.replace(/\s+/g, " ").trim();
    const LIMIT = 260;
    if (text.length <= LIMIT + 60) return el("p", { class: "about", text });
    const sentences = text.match(/[^.!?]+[.!?]+(\s|$)/g) || [text];
    let short = "";
    for (const sn of sentences) {
      if ((short + sn).length > LIMIT && short) break;
      short += sn;
    }
    if (short.length > LIMIT + 60) short = `${text.slice(0, LIMIT).replace(/\s+\S*$/, "")}…`;
    const box = el("div", { class: "about-box" }, el("p", { class: "about", text: short.trim() }));
    const d = el("details", { class: "more" }, el("summary", {}, "Full description", hidden(` of ${c.name}`)),
                 el("p", { text }));
    box.append(d);
    return box;
  }

  function chips(c) {
    const wrap = el("div", { class: "chips-row" });
    if (c.params.length) {
      const short = { fit: "Fit", stage: "Stage", momentum: "Reach" };
      const ul = el("ul", { class: "chips", "aria-label": "Local model scores" });
      for (const p of c.params) {
        const level = p.score >= 8 ? "hi" : p.score >= 5 ? "mid" : "lo";
        const meter = el("span", { class: "meter", "aria-hidden": "true" });
        for (let k = 1; k <= 10; k++) meter.append(el("i", { class: k <= p.score ? "on" : null }));
        ul.append(el("li", { class: `chip ${level}` }, el("span", { "aria-hidden": "true", text: short[p.param] || p.label }),
                     meter, hidden(`${p.label}: `), `${p.score}/10`));
      }
      wrap.append(ul);
      const d = el("details", { class: "more" }, el("summary", {}, "Score reasons", hidden(` for ${c.name}`)));
      for (const p of c.params) d.append(el("p", {}, el("strong", { text: `${p.label} ${p.score}/10: ` }), p.reason || ""));
      wrap.append(d);
    } else {
      wrap.append(el("span", { class: "muted", text: "Not scored yet" }));
    }
    if (c.summary || c.funding?.length) {
      const d = el("details", { class: "more" }, el("summary", {}, "Funding and traction", hidden(` of ${c.name}`)));
      if (c.summary) d.append(el("p", { text: c.summary }));
      if (c.funding?.length) {
        const ul = el("ul");
        for (const f of c.funding) {
          const src = f.source_url && link(f.source_url, "source", `for ${f.round || "the round"}`);
          ul.append(el("li", {}, [f.round, f.amount, f.date].filter(Boolean).join(", ") + " ", src));
        }
        d.append(ul);
      }
      wrap.append(d);
    }
    return wrap;
  }

  function founders(c) {
    const box = el("div", { class: "col" }, el("h4", { text: "Founders" }));
    if (!c.founders.length) return box.append(el("p", { class: "muted", text: "Unknown" })), box;
    const ul = el("ul", { class: "plain" });
    for (const f of c.founders) {
      const li = el("li", { class: "person" }, el("span", { class: "person-name", text: f.name }),
                    f.title ? el("span", { class: "source", text: ` · ${f.title}` }) : null);
      const links = el("div", { class: "links" });
      if (f.id != null) {  // the /outreach page, same tab: this person's own draft on each channel
        const mine = (c.drafts || []).filter((d) => d.person_id === f.id);
        for (const ch of ["email", "linkedin"]) {
          const d = mine.find((x) => x.channel === ch);
          const q = new URLSearchParams({ lead: c.id, person: f.id, ...(ch === "linkedin" ? { channel: ch } : {}) });
          const text = ch === "email" ? (d ? "Edit email draft" : "Draft email")
            : (d ? "Edit LinkedIn draft" : "Message on LinkedIn");
          const a = link(`/outreach?${q}`, text, `to ${f.name} at ${c.name}`, false);
          a.classList.add("btn-link");
          links.append(a);
        }
      }
      for (const [key, label] of [["linkedin", "LinkedIn"], ["twitter", "X"], ["github", "GitHub"]]) {
        const a = f[key] && link(f[key], label, `profile of ${f.name}`);
        if (a) links.append(a);
      }
      li.append(links);
      ul.append(li);
    }
    box.append(ul);
    return box;
  }

  function contactItem(k) {
    const href = (k.kind === "email" ? "mailto:" : "tel:") + k.value;
    const who = (k.label === "unverified" ? "unverified: only the name matched, check the source, " : "") +
      (k.person ? `${k.person}, ` : (k.label === "generic" ? "company inbox, " : ""));
    const li = el("li", {}, link(href, k.value, null, false));
    const src = el("span", { class: "source" }, ` (${who}from `);
    const srcLink = k.source_url && link(k.source_url, k.source, `page for ${k.value}`);
    src.append(srcLink || k.source, ")");
    li.append(src);
    return li;
  }

  function contacts(c) {
    const box = el("div", { class: "col" }, el("h4", { text: "Contacts" }));
    if (!c.contacts.length) return box.append(el("p", { class: "muted", text: "None found yet" })), box;
    const order = (k) => (k.kind === "email" ? 0 : 2) + (k.label === "founder" ? 0 : k.label === "unverified" ? 1.5 : 1);
    const sorted = [...c.contacts].sort((a, b) => order(a) - order(b));
    const ul = el("ul", { class: "plain" });
    sorted.slice(0, 2).forEach((k) => ul.append(contactItem(k)));
    box.append(ul);
    if (sorted.length > 2) {
      const d = el("details", { class: "more" }, el("summary", {}, `${sorted.length - 2} more`, hidden(` contacts for ${c.name}`)));
      const more = el("ul", { class: "plain" });
      sorted.slice(2).forEach((k) => more.append(contactItem(k)));
      d.append(more);
      box.append(d);
    }
    return box;
  }

  function roles(c) {
    const box = el("div", { class: "col" }, el("h4", { text: "Open roles" }));
    if (!c.jobs.length) return box.append(el("p", { class: "muted", text: "None listed" })), box;
    const ul = el("ul", { class: "plain" });
    for (const j of c.jobs.slice(0, 3)) {
      const a = link(j.url, j.title, `at ${c.name}`) || el("span", { text: j.title });
      ul.append(el("li", {}, a, j.location ? el("span", { class: "source", text: ` · ${j.location}` }) : null));
    }
    box.append(ul);
    if (c.jobs.length > 3) box.append(el("p", { class: "muted small", text: `and ${c.jobs.length - 3} more on the YC page` }));
    return box;
  }

  function repoItem(r, c) {
    const pushed = r.pushed ? new Date(`${r.pushed}T00:00:00Z`).toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" }) : null;
    const facts = [r.language, `${r.stars} ${r.stars === 1 ? "star" : "stars"}`, pushed && `last push ${pushed}`].filter(Boolean).join(" · ");
    const li = el("li", {}, link(r.url, r.name, `repo of ${c.name} on GitHub`) || el("span", { text: r.name }),
                  el("span", { class: "source", text: ` · ${facts}` }));
    if (r.description) li.append(el("span", { class: "repo-desc", text: r.description }));
    return li;
  }

  function openSource(c) {  // public GitHub repos to contribute to before emailing; not in the rank
    const box = el("div", { class: "col" }, el("h4", { text: "Open source" }));
    const o = c.oss;
    if (!o) return box.append(el("p", { class: "muted", text: "Not checked yet" })), box;
    if (!o.login) return box.append(el("p", { class: "muted", text: "No public GitHub found" })), box;
    if (o.score != null) {
      const level = o.score >= 8 ? "hi" : o.score >= 5 ? "mid" : "lo";
      const meter = el("span", { class: "meter", "aria-hidden": "true" });
      for (let k = 1; k <= 10; k++) meter.append(el("i", { class: k <= o.score ? "on" : null }));
      box.append(el("p", { class: `chip ${level} oss-chip` }, el("span", { "aria-hidden": "true", text: "Way in" }), meter,
                    hidden("Open-source way in: "), `${o.score}/10`));
    }
    const top = el("p", { class: "oss-org" }, link(o.url, `${o.login} on GitHub`, `(${c.name})`));
    if (o.starter_issues) top.append(" · ", link(o.starter_url, `${o.starter_issues} starter ${o.starter_issues === 1 ? "issue" : "issues"}`,
                                                 `(good first issue or help wanted) at ${c.name}`));
    box.append(top);
    if (!o.repos.length) return box.append(el("p", { class: "muted", text: "No public repos of their own" })), box;
    const ul = el("ul", { class: "plain" });
    o.repos.slice(0, 2).forEach((r) => ul.append(repoItem(r, c)));
    box.append(ul);
    const rest = o.repos.slice(2);
    if (rest.length || o.reason) {
      const d = el("details", { class: "more" }, el("summary", {}, rest.length ? `${rest.length} more repos, and why this score` : "Why this score",
                                                     hidden(` for ${c.name}`)));
      if (rest.length) {
        const more = el("ul", { class: "plain" });
        rest.forEach((r) => more.append(repoItem(r, c)));
        d.append(more);
      }
      if (o.reason) d.append(el("p", { text: o.reason }));
      box.append(d);
    }
    return box;
  }

  function actions(c) {
    const box = el("div", { class: "actions" });
    const email = c.contacts.find((k) => k.kind === "email" && k.label !== "unverified")
      || c.contacts.find((k) => k.kind === "email");
    if (email) {
      const copy = el("button", { type: "button" }, "Copy email", hidden(` for ${c.name}`));
      copy.addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(email.value);
          say(`Copied ${email.value}.`);
        } catch {
          say(`Couldn't copy. The address is ${email.value}.`);
        }
      });
      const compose = link(`https://mail.google.com/mail/?view=cm&fs=1&to=${encodeURIComponent(email.value)}`,
                           "Open in Gmail", `to write to ${c.name}`);
      compose.classList.add("btn-link");
      box.append(copy, compose);
    }
    const hide = el("button", { type: "button", class: "quiet" }, "Hide", hidden(` ${c.name}`));
    hide.addEventListener("click", () => hideLead(c));
    box.append(hide);
    return box;
  }

  function card(c, rank) {
    const li = el("li", { "data-id": String(c.id) });
    const art = el("article", { class: `card ${tier(c.score)}`, "aria-labelledby": `co-${c.id}` });
    const body = el("div", { class: "card-body" }, head(c, rank), why(c), chips(c));
    art.append(el("div", { class: "card-top" }, scoreBlock(c), body),
               el("div", { class: "card-cols" }, founders(c), contacts(c), roles(c), openSource(c)), actions(c));
    li.append(art);
    return li;
  }

  // -- list, filters, hide -------------------------------------------------------------------

  function filtered() {
    const f = new FormData($("filters"));
    const min = Number(f.get("min") || 0);
    const q = String(f.get("q") || "").trim().toLowerCase();
    const sort = f.get("sort");
    let out = all.filter((c) =>
      (!f.get("email") || c.contacts.some((k) => k.kind === "email")) &&
      (!f.get("ranked") || c.score != null) &&
      (!f.get("oss") || c.oss?.repos?.length) &&
      (!min || (c.score ?? -1) >= min) &&
      (!f.get("remote") || c.remote.badge === f.get("remote")) &&
      (!f.get("kind") || (f.get("kind") === "yc" ? c.yc : f.get("kind") === "non_yc" ? !c.yc :
        f.get("kind") === "major" ? c.major : !!c.last_round)) &&
      (!f.get("source") || (c.sources || []).includes(f.get("source"))) &&
      (!q || [c.name, c.one_liner, c.description, ...c.founders.map((x) => x.name), ...(c.oss?.repos || []).map((r) => r.name)].join(" ").toLowerCase().includes(q)));
    const param = (c, k) => (k === "oss" ? c.oss?.score : (c.params.find((p) => p.param === k) || {}).score) ?? -1;
    if (sort === "batch") out = [...out].sort((a, b) => String(b.batch_date || b.batch).localeCompare(String(a.batch_date || a.batch)));
    else if (sort && sort !== "score") out = [...out].sort((a, b) => param(b, sort) - param(a, sort));
    return out;
  }

  function showTotals() {
    for (const o of $("f-source").options) {  // "StrictlyVC (25)": open leads per feed
      if (!o.value) continue;
      o.dataset.label ??= o.textContent;
      o.textContent = `${o.dataset.label} (${all.filter((c) => (c.sources || []).includes(o.value)).length})`;
    }
    const ranked = all.filter((c) => c.score != null).length;
    const founderEmail = all.filter((c) => c.contacts.some((k) => k.kind === "email" && k.label === "founder")).length;
    const anyEmail = all.filter((c) => c.contacts.some((k) => k.kind === "email")).length;
    const p = $("progress-text");
    p.replaceChildren(el("strong", { text: `${ranked} of ${all.length}` }),
                      ranked < all.length ? " companies ranked so far. The rest are being researched." : " companies ranked.");
    $("progress-bar").style.width = `${all.length ? (100 * ranked) / all.length : 0}%`;
    const items = [["With a founder's email", founderEmail], ["With any email", anyEmail],
                   ["Emailed", totals.contacted || 0], ["Hidden", totals.hidden || 0]];
    $("totals").replaceChildren(...items.map(([k, v]) => el("div", { class: "stat" }, el("dt", { text: k }), el("dd", { text: String(v) }))));
  }

  function cardFor(c, rank) {
    let li = built.get(c.id);
    if (!li) built.set(c.id, (li = card(c, rank)));
    else li.querySelector(".rank").textContent = `#${rank}`;
    return li;
  }

  function render(announce = true) {
    const shown = filtered();
    list.replaceChildren(...shown.slice(0, limit).map((c, i) => cardFor(c, i + 1)));
    const more = $("more");
    const left = shown.length - Math.min(limit, shown.length);
    more.hidden = left <= 0;
    more.textContent = `Show ${Math.min(PAGE, left)} more (${left} not shown yet)`;
    if (!ringsDrawn) drawRings();
    $("empty").hidden = shown.length > 0;
    showTotals();
    if (announce) {
      clearTimeout(announceTimer);
      announceTimer = setTimeout(() => say(`Showing ${shown.length} of ${all.length} leads.`), 600);
    }
  }

  function focusAfterRemoval(index) {
    const items = list.querySelectorAll(":scope > li");
    const target = items[index] || items[index - 1];
    const focusable = target && target.querySelector("[data-focus=company]");
    (focusable || $("leads-heading")).focus();
  }

  async function setHidden(id, hiddenFlag) {
    const r = await fetch(`/leads/${id}/hide`, {
      method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ hidden: hiddenFlag }),
    });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
  }

  async function hideLead(c) {
    const items = [...list.querySelectorAll(":scope > li")];
    const index = items.findIndex((li) => li.dataset.id === String(c.id));
    try {
      await setHidden(c.id, true);
    } catch (e) {
      say(`Error: couldn't hide ${c.name} (${e.message}).`);
      return;
    }
    lastHidden = { lead: c, at: all.indexOf(c) };
    all = all.filter((x) => x.id !== c.id);
    totals.hidden = (totals.hidden || 0) + 1;
    render(false);
    focusAfterRemoval(index);
    undoBtn.hidden = false;
    undoBtn.textContent = `Undo hiding ${c.name}`;
    say(`Hid ${c.name}. ${all.length} leads left. Undo is after this message.`);
  }

  undoBtn.addEventListener("click", async () => {
    if (!lastHidden) return;
    const { lead, at } = lastHidden;
    try {
      await setHidden(lead.id, false);
    } catch (e) {
      say(`Error: couldn't undo (${e.message}).`);
      return;
    }
    all.splice(at, 0, lead);
    totals.hidden = Math.max(0, (totals.hidden || 1) - 1);
    lastHidden = null;
    undoBtn.hidden = true;
    render(false);
    const back = list.querySelector(`li[data-id="${lead.id}"] [data-focus=company]`);
    (back || $("leads-heading")).focus();
    say(`${lead.name} is back in the list.`);
  });

  $("filters").addEventListener("input", (e) => {
    limit = PAGE;
    clearTimeout(searchTimer);
    if (e.target.id === "f-search" || e.target.id === "f-min") searchTimer = setTimeout(() => render(), 250);  // wait for a pause in typing
    else render();
  });
  $("more").addEventListener("click", () => {
    const first = limit;
    limit += PAGE;
    render(false);
    const next = list.querySelectorAll(":scope > li")[first];  // keyboard users land on the first new card
    const target = next && next.querySelector("[data-focus=company]");
    if (target) target.focus();
    say(`Showing ${list.children.length} of ${filtered().length} matching leads.`);
  });
  $("filters").addEventListener("submit", (e) => e.preventDefault());

  async function load() {
    say("Loading leads…");
    try {
      const r = await fetch("/leads/data");
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const d = await r.json();
      all = d.leads;
      totals = d.totals || {};
      render(false);
      say(`Loaded ${all.length} leads.`);
    } catch (e) {
      say(`Error: couldn't load leads (${e.message}). Is jobs serve running?`);
    }
  }
  load();
})();

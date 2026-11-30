// The tabbed layout: This page / Runner / Schedule, using the ARIA tabs pattern.
// Arrow keys move between tabs (Home and End jump to the ends), and the panel follows the focused tab.
// The last tab used opens next time. popup.js does the work; this only shows and hides panels and
// keeps the small summaries (the Runner dot, the search settings line) current.
(() => {
  const $ = (id) => document.getElementById(id);
  const TAB_KEY = "jsPopupTab";
  const tabs = [...document.querySelectorAll('[role="tab"]')];
  if (!tabs.length) return;

  function show(tab, focus = false) {
    for (const t of tabs) {
      const on = t === tab;
      t.setAttribute("aria-selected", String(on));
      t.tabIndex = on ? 0 : -1;
      $(t.getAttribute("aria-controls")).hidden = !on;
    }
    localStorage.setItem(TAB_KEY, tab.id);
    if (focus) tab.focus();
  }

  for (const t of tabs) {
    t.addEventListener("click", () => show(t));
    t.addEventListener("keydown", (e) => {
      const i = tabs.indexOf(t);
      const to = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: tabs.length - 1 }[e.key];
      if (to === undefined) return;
      e.preventDefault();
      show(tabs[(to + tabs.length) % tabs.length], true);
    });
  }

  const saved = $(localStorage.getItem(TAB_KEY) || "");
  show(saved && tabs.includes(saved) ? saved : tabs[0]);

  // popup.js calls these when they exist (the classic layout has neither).
  globalThis.jsShowTab = (name) => show($(`tab-${name}`));
  // Where focus starts: Company on This page (to check the pre-filled values), else the open tab.
  globalThis.jsStartFocus = () => {
    if (!$("panel-page").hidden) $("company").focus();
    else tabs.find((t) => t.getAttribute("aria-selected") === "true")?.focus();
  };
  globalThis.jsRunnerShown = (st) => {
    document.body.dataset.runner = st.running ? "on" : "off";
    $("runner-tab-state").textContent = st.running ? ", running" : ", stopped";
    $("runner-btn").dataset.state = st.running ? "stop" : "start";
  };

  // The collapsed search settings say what they hold, so they rarely need opening.
  function searchSummary() {
    const n = $("searches").value.split("\n").filter((l) => l.trim()).length;
    const kinds = ["wt-remote", "wt-hybrid", "wt-in-person"].filter((id) => $(id).checked).map((id) => $(id).value);
    const parts = [`${n} search${n === 1 ? "" : "es"}`, $("location").value, kinds.length ? kinds.join(", ") : "any workplace"];
    if ($("jt-contract").checked) parts.push("contract only");
    $("search-summary").textContent = `(${parts.join(", ")})`;
  }
  globalThis.jsSearchLoaded = searchSummary;
  $("search-settings").addEventListener("change", searchSummary);
  $("searches").addEventListener("input", searchSummary);
  searchSummary();
})();

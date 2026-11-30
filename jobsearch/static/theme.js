// Light / dark theme for the leads and cold emails pages. With no choice saved, the page
// follows the system setting. Loaded in <head> so the saved theme applies before the first paint.
(() => {
  const KEY = "jobsTheme";
  const root = document.documentElement;
  const read = () => { try { return localStorage.getItem(KEY); } catch { return null; } };
  const save = (v) => { try { localStorage.setItem(KEY, v); } catch { /* private mode: not remembered */ } };
  const saved = read();
  if (saved === "light" || saved === "dark") root.dataset.theme = saved;
  const current = () => root.dataset.theme || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");

  const SUN = "M12 4V2M12 22v-2M4 12H2M22 12h-2M5.6 5.6 4.2 4.2M19.8 19.8l-1.4-1.4M5.6 18.4l-1.4 1.4M19.8 4.2l-1.4 1.4M12 7a5 5 0 1 0 0 10 5 5 0 0 0 0-10z";
  const MOON = "M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z";

  function paint(btn) {
    const next = current() === "dark" ? "light" : "dark";
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    for (const [k, v] of Object.entries({ viewBox: "0 0 24 24", width: "18", height: "18", fill: "none", stroke: "currentColor",
      "stroke-width": "2", "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true", focusable: "false" })) svg.setAttribute(k, v);
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("d", next === "light" ? SUN : MOON);
    svg.append(path);
    btn.replaceChildren(svg, document.createTextNode(`Switch to ${next} theme`));
  }

  document.addEventListener("DOMContentLoaded", () => {
    const btn = document.getElementById("theme-toggle");
    if (!btn) return;
    paint(btn);
    btn.addEventListener("click", () => {
      const next = current() === "dark" ? "light" : "dark";
      root.dataset.theme = next;
      save(next);
      paint(btn);  // focus stays on the button; its new name says what the next press does
      const status = document.getElementById("status");
      if (status) { status.textContent = ""; setTimeout(() => { status.textContent = `${next[0].toUpperCase()}${next.slice(1)} theme on.`; }, 50); }
    });
  });
})();

// The local server wants its per-install token on every call. The server puts it
// in a <meta name="jobs-token"> on the page it serves; every same-origin fetch from these pages
// gets it as X-Jobs-Token. theme.js is in each page's <head>, so this runs before the page's own script.
(() => {
  const token = () => document.querySelector('meta[name="jobs-token"]')?.content || "";
  const plain = window.fetch.bind(window);
  window.fetch = (input, init = {}) => {
    const url = new URL(typeof input === "string" || input instanceof URL ? input : input.url, location.href);
    if (url.origin !== location.origin) return plain(input, init);
    const headers = new Headers(init.headers || (input instanceof Request ? input.headers : undefined));
    headers.set("X-Jobs-Token", token());
    if (init.body != null && !headers.has("content-type")) headers.set("content-type", "application/json");
    return plain(input, { ...init, headers });
  };
})();

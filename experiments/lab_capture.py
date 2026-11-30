"""A fresh test set for the pilot lab: opens job pages from applications (company sites, never LinkedIn) in a
headless browser with no sign-ins, builds the page exactly as the extension does (filler.js pageForPilot),
asks Claude (page_pilot.step, the live prompt) and records it like the live pilot does. Claude's click is
followed (only if pilotAllowed would allow it) for up to 3 steps a job. Nothing is typed, nothing submitted.
  uv run python experiments/lab_capture.py [how many jobs]
Writes data/benchmark/pilot_steps_fresh/<day>.jsonl + screenshots."""
import base64, collections, json, random, re, sqlite3, sys, time
from pathlib import Path

sys.path.insert(0, ".")
from jobsearch import page_pilot
from jobsearch.llm import ClaudeCLI

import os
ROOT = page_pilot.STEPS_DIR.parent / (os.environ.get("LAB_OUT") or ("pilot_steps_feed" if len(sys.argv) > 2 else "pilot_steps_fresh"))
N = int(sys.argv[1]) if len(sys.argv) > 1 else 60

PAGE_JS = r"""() => {
  const clean = (t) => (t || "").replace(/\s+/g, " ").replace(/\s*\*\s*$/, "").trim();
  const visible = (el) => !!(el && el.getClientRects().length && getComputedStyle(el).visibility !== "hidden");
  const KEEP = new Set(["href", "type", "role", "aria-label", "aria-expanded", "name", "title", "alt", "disabled", "data-js-pilot"]);
  const els = [...document.querySelectorAll('a[href], button, [role="button"], [role="tab"], [role="link"], input[type="button"], input[type="submit"], summary')]
    .filter(visible).slice(0, 200);
  els.forEach((el, i) => el.setAttribute("data-js-pilot", String(i)));
  const clone = document.body.cloneNode(true);
  clone.querySelectorAll("script, style, noscript, svg, canvas, iframe, template, link, meta, img, picture, video").forEach((e) => e.remove());
  for (const el of clone.querySelectorAll("*")) for (const a of [...el.attributes]) if (!KEEP.has(a.name)) el.removeAttribute(a.name);
  const candidates = els.map((el, i) => ({
    i, tag: el.tagName.toLowerCase(), text: clean(el.innerText || el.value || el.getAttribute("aria-label") || el.title || ""),
    ...(el.getAttribute("href") ? { href: el.href } : {}), ...(el.getAttribute("type") ? { type: el.getAttribute("type") } : {}),
  }));
  const fields = [...document.querySelectorAll("input:not([type=hidden]):not([type=search]):not([type=submit]):not([type=button]), textarea, select")].filter(visible);
  const form = fields.length >= 3 && fields.some((f) => f.tagName === "TEXTAREA" || f.type === "file");
  return { candidates, html: clone.innerHTML.replace(/\s+/g, " "), title: document.title, url: location.href, form };
}"""

ALLOWED_JS = r"""(i) => {
  const el = document.querySelector(`[data-js-pilot="${i}"]`);
  if (!el) return false;
  const t = (el.innerText || el.value || "").replace(/\s+/g, " ").trim();
  if ((el.getAttribute("type") || "").toLowerCase() === "submit" || /^(submit|send)\b/i.test(t)) return false;
  const form = el.closest("form");
  return !(form && el.tagName !== "A" && form.querySelector('input:not([type="hidden"]):not([type="search"]), textarea, select'));
}"""


def jobs():
    if len(sys.argv) > 2:  # a file of job URLs (public job feeds), one per line
        return [u.strip() for u in Path(sys.argv[2]).read_text().splitlines() if u.strip()][:N]
    c = sqlite3.connect("jobsearch.db")
    urls = [r[0] for r in c.execute("select job_url from applications where job_url like 'http%' and job_url not like '%linkedin.com%'")]
    seen = {json.loads(l)["url"].split("?")[0] for l in (page_pilot.STEPS_DIR / "2026-11-13.jsonl").read_text().splitlines()}
    for d in {ROOT, page_pilot.STEPS_DIR.parent / "pilot_steps_fresh", page_pilot.STEPS_DIR.parent / "pilot_steps_feed"}:
        for f in d.glob("*.jsonl") if d.exists() else []:
            seen |= {json.loads(l)["url"].split("?")[0] for l in f.read_text().splitlines()}
    per = collections.Counter()
    random.Random(14).shuffle(urls)
    out = []
    for u in urls:
        h = re.sub(r"^www\.", "", u.split("/")[2])
        if u.split("?")[0] in seen or per[h] >= 3:
            continue
        per[h] += 1
        out.append(u)
    return out[:N]


def main():
    from playwright.sync_api import sync_playwright
    llm = ClaudeCLI("sonnet")
    done = 0
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        ctx = b.new_context(viewport={"width": 1280, "height": 800}, locale="en-US",
                            user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36")
        for url in jobs():
            page = ctx.new_page()
            history = []
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                for step_no in range(4):
                    page.wait_for_timeout(6000)
                    data = page.evaluate(PAGE_JS)
                    if data["form"]:
                        print(f"  form showing, stop: {data['url'][:80]}", flush=True)
                        break
                    shot = base64.b64encode(page.screenshot(type="jpeg", quality=60)).decode()
                    pg = {"url": data["url"], "title": data["title"], "html": data["html"], "candidates": data["candidates"],
                          "history": list(history), "screenshot": shot}
                    t = time.time()
                    out = page_pilot.step(llm, pg)
                    page_pilot.record(pg, out, getattr(llm, "last_usage", None), time.time() - t, root=ROOT)
                    done += 1
                    print(f"{done:3} {out.get('action'):5} {out.get('index')} {data['url'][:70]} | {out.get('reason', '')[:70]}", flush=True)
                    if out.get("action") == "wait":
                        continue
                    if out.get("action") != "click":
                        break
                    i = out["index"]
                    text = next((c["text"] for c in data["candidates"] if c["i"] == i), "")
                    if not page.evaluate(ALLOWED_JS, i):
                        history.append({"text": text, "reason": "refused: it could send a form, so it wasn't clicked"})
                        continue
                    history.append({"text": text, "reason": out.get("reason", "")})
                    try:
                        with ctx.expect_page(timeout=4000) as new:  # a click that opens a new tab: follow it
                            page.click(f'[data-js-pilot="{i}"]', timeout=5000)
                        page.close()
                        page = new.value
                        page.wait_for_load_state("domcontentloaded", timeout=20000)
                        history = []
                    except Exception as e:
                        if "Timeout" not in type(e).__name__ or "expect" not in str(e).lower() and "page" not in str(e).lower():
                            print("   click:", type(e).__name__, str(e)[:80], flush=True)
            except Exception as e:
                print("  error", url[:80], type(e).__name__, str(e)[:100], flush=True)
            finally:
                try:
                    page.close()
                except Exception:
                    pass
        b.close()
    print("CAPTURE DONE", done, flush=True)


if __name__ == "__main__":
    main()

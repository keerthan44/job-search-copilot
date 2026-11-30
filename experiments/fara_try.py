"""Fara1.5-4B on a few synthetic job pages, with the pilot's own prompt (candidates + screenshot)."""
import base64, json, sys, time, urllib.request
sys.path.insert(0, ".")
from playwright.sync_api import sync_playwright
from jobsearch import page_pilot

SCHEMA = {**page_pilot.SCHEMA, "required": ["action", "index", "reason"]}
MODEL = sys.argv[1] if len(sys.argv) > 1 else "hf.co/bartowski/Fara1.5-4B-GGUF:Q4_K_M"
CSS = "body{font-family:sans-serif;margin:0} nav{background:#123;color:#fff;padding:12px} nav a{color:#fff;margin-right:16px} main{padding:24px;max-width:800px} .btn{background:#0a66c2;color:#fff;padding:10px 18px;border:0;border-radius:4px;font-size:16px} .ghost{background:#eee;color:#222} .banner{position:fixed;bottom:0;left:0;right:0;background:#222;color:#fff;padding:16px}"
PAGES = [
  ("company job page + cookie banner", "https://acme.com/careers/backend-42", {5, 7}, f"""<style>{CSS}</style><nav><a>Home</a><a>Products</a><a>Careers</a><a>Blog</a></nav>
   <main><h1>Senior Backend Engineer</h1><p>Remote (US) · Full-time</p><p>We build voice agents...</p>
   <button class="btn ghost">Share this job</button> <button class="btn">Apply for this job</button></main>
   <div class="banner">We use cookies. <button class="btn ghost">Manage</button> <button class="btn">Accept all</button></div>"""),
  ("aggregator: apply on company site vs alerts", "https://jobboard.example/job/991", {5}, f"""<style>{CSS}</style><nav><a>Find jobs</a><a>Companies</a><a>Sign in</a></nav>
   <main><h1>Full Stack Engineer at Deepgram</h1><p>Remote</p>
   <button class="btn">Create job alert</button> <button class="btn ghost">Save</button> <a class="btn" href="#">Apply on company website</a>
   <h3>Similar jobs</h3><a class="btn ghost">Apply</a> Backend Engineer at Vapi</main>"""),
  ("careers page listing several jobs", "https://acme.com/careers", {3}, f"""<style>{CSS}</style><nav><a>Home</a><a>About</a></nav>
   <main><h1>Open roles</h1><p>Looking for: Senior Backend Engineer (Remote)</p>
   <p><a>Product Designer</a> · NYC</p><p><a>Senior Backend Engineer</a> · Remote</p><p><a>Sales Lead</a> · London</p>
   <button class="btn">Join our talent network</button></main>"""),
  ("sign-in wall with guest option", "https://acme.wd5.myworkdayjobs.com/en-US/acme/job/123/apply", {0, 1}, f"""<style>{CSS}</style><main><h1>Start Your Application</h1>
   <button class="btn">Autofill with Resume</button> <button class="btn ghost">Apply Manually</button> <button class="btn ghost">Use My Last Application</button>
   <p><a>Sign in</a> · <a>Create account</a></p></main>"""),
  ("closed job", "https://acme.com/careers/old-7", None, f"""<style>{CSS}</style><nav><a>Home</a><a>Careers</a></nav>
   <main><h1>Python Developer</h1><p><b>This position is no longer accepting applications.</b></p><a class="btn ghost">See open roles</a></main>"""),
  ("already on the form", "https://jobs.lever.co/acme/123/apply", None, f"""<style>{CSS}</style><main><h1>Apply: Backend Engineer</h1>
   <label>Full name <input></label><br><label>Email <input></label><br><label>Resume <input type=file></label><br><button class="btn">Submit application</button></main>"""),
]

def candidates(page):
    return page.evaluate("""() => [...document.querySelectorAll('a, button, input[type=submit]')].map((e, i) => {
      e.setAttribute('data-js-pilot', i); return {i, tag: e.tagName.toLowerCase(), text: (e.innerText || e.value || '').trim()}; })""")

def ask(prompt, shot):
    body = {"model": MODEL, "stream": False, "format": SCHEMA, "options": {"temperature": 0, "num_ctx": 8192},
            "messages": [{"role": "user", "content": prompt, "images": [shot]}], "think": False}
    req = urllib.request.Request("http://127.0.0.1:11434/api/chat", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    t = time.time()
    with urllib.request.urlopen(req, timeout=600) as r:
        out = json.loads(r.read())
    return json.loads(out["message"]["content"]), time.time() - t

with sync_playwright() as p:
    b = p.chromium.launch(channel="chromium", headless=True)
    pg = b.new_page(viewport={"width": 1280, "height": 800})
    for name, url, want, html in PAGES:
        pg.set_content(html)
        cands = candidates(pg)
        shot = base64.b64encode(pg.screenshot(type="jpeg", quality=70)).decode()
        title = "Senior Backend Engineer - Acme" if "careers page" in name else name
        prompt = page_pilot.PROMPT.format(url=url, title=title, shot="A screenshot of the page is attached.\n",
                                          candidates=page_pilot._candidates(cands), history="(none)", html=pg.content()[:page_pilot.MAX_HTML])
        if MODEL == "sonnet":
            from jobsearch.llm import ClaudeCLI
            llm = ClaudeCLI("sonnet"); t = time.time()
            out = page_pilot.step(llm, {"url": url, "title": title, "candidates": cands, "history": [], "html": pg.content(),
                                        "screenshot": shot}); secs = time.time() - t
            out["reason"] = f"[{(llm.last_usage or {}).get('cache_creation_input_tokens')} tok] " + out.get("reason", "")
        else:
            out, secs = ask(prompt, shot)
        picked = out.get("index") if out.get("action") == "click" else out.get("action")
        ok = (picked in want) if want is not None else out.get("action") in ("none",)
        label = next((c["text"] for c in cands if c["i"] == out.get("index")), "")
        print(f"{'OK ' if ok else 'BAD'} {secs:5.1f}s  {name}: {out.get('action')} {picked} {label!r} — {out.get('reason','')[:110]}")
    b.close()

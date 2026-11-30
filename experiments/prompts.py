"""Prompt builders for experiments/pilot_lab.py. Each builder takes (row, variant) and returns (text, keep),
where `keep` is whatever decode() needs to turn the model's JSON back into {action, index}."""
import json, re, sys

sys.path.insert(0, ".")
from jobsearch import page_pilot

SCHEMA = {**page_pilot.SCHEMA, "required": ["action", "index", "reason"]}


def norm(t):
    return re.sub(r"\s+", " ", (t or "").strip().lower())


def history(row):
    return "\n".join(f'- clicked {h.get("text")!r}' for h in row.get("history") or []) or "(none)"


def base(row, v):
    """The prompt Claude gets today (page_pilot.PROMPT)."""
    shot = "A screenshot of what's on screen is attached: read it to see the page as the person does.\n" if row.get("screenshot_file") and v.get("image", True) else ""
    hist = "\n".join(f'- clicked {h.get("text")!r}: {h.get("reason", "")}' for h in row.get("history") or []) or "(none)"
    text = page_pilot.PROMPT.format(url=row.get("url", ""), title=row.get("title", ""), shot=shot,
                                    candidates=page_pilot._candidates(row.get("candidates") or []), history=hist,
                                    html=(row.get("html") or "")[:v.get("html", page_pilot.MAX_HTML)])
    return text, None


# ---- "decide": name what the page is first, then act --------------------------------------------
STATES = {
    "apply_button": "click",          # a job page with an Apply / Apply now / Start application control
    "popup_in_the_way": "click",      # a cookie banner, privacy notice or popup to accept/close first
    "workday_start": "click",         # Workday's Autofill with Resume / Apply Manually choice
    "form_already_open": "none",      # fields to fill are showing (name, email, resume, step 1 of N…)
    "loading": "wait",                # blank, spinner, "Loading", content not there yet
    "clicked_nothing_changed": "wait",# the right button was already clicked and the page looks the same
    "login_or_signup": "none",        # sign in, create account, email-first login, verify you're human
    "applied_or_closed": "none",      # thank you / already applied / job closed / error page
    "not_one_job": "none",            # a list of many jobs, a search page, a landing page, not a job page
}
DECIDE_SCHEMA = {
    "type": "object",
    "properties": {
        "see": {"type": "string", "description": "one short sentence: what the page shows"},
        "page": {"type": "string", "enum": list(STATES)},
        "index": {"type": "integer", "description": "the element number to click, only for apply_button, popup_in_the_way or workday_start; else -1"},
    },
    "required": ["see", "page", "index"],
}

DECIDE = """You help a person apply to a job. The browser is on a page, and your only job is to get to the
application form. You never fill in, submit, sign in or sign up.

Page: {url}
Title: {title}
{shot}
Clickable elements (number: tag "text"):
{candidates}

Already clicked on this page, oldest first:
{history}

First say in one sentence what the page shows. Then pick what the page is:
- apply_button: a job page with an Apply / Apply now / Apply for this job / Start application / Apply online /
  Chat to Apply button or link. Give its number. If one Apply was already clicked and nothing changed, a
  different Apply (a second copy, or "View original posting") is fine; never the same one again.
- popup_in_the_way: a cookie banner, privacy agreement or popup must be accepted or closed first. Give the
  number of Accept / I Accept / Reject / Close.
- workday_start: Workday's choice of how to apply. Give "Autofill with Resume" (else "Apply Manually").
- form_already_open: application fields are already on screen (name, email, resume upload, questions,
  "Step 1 of 4", "My Information"). Do not click Next, Continue, Save or Submit.
- loading: the page is blank, shows "Loading" or a spinner, or its main content hasn't appeared.
- clicked_nothing_changed: the Apply button was already clicked (see above) and the page looks the same:
  wait for it, don't click it again.
- login_or_signup: the page asks to sign in, log in, enter an email first, create an account, or prove
  you're human ("Quick check", captcha, Google consent).
- applied_or_closed: "thank you for applying", "already submitted", job closed, or an error page.
- not_one_job: a list of many jobs, a search page, a landing or FAQ page.
Prefer the company's own form over "Apply with LinkedIn" / "Apply with Indeed" / "Easy Apply".
For anything but apply_button, popup_in_the_way and workday_start, index is -1.
{html}"""

APPLYISH = re.compile(r"apply|application|start|autofill|manual|original posting|accept|agree|cookie|reject|decline|"
                      r"close|dismiss|got it|^ok(ay)?$|^×$|^x$|continue without|interested|without an account|assessment", re.I)


def cand_lines(row, v):
    tried = {norm(h.get("text")) for h in row.get("history") or []}
    items = row.get("candidates") or []
    if v.get("shortlist") and len(items) > v.get("shortlist_min", 15):
        items = [c for c in items if APPLYISH.search(c.get("text") or "")]
    lines = []
    for c in items:
        bits = [f'{c.get("i")}: <{c.get("tag", "?")}>', json.dumps((c.get("text") or "")[:100])]
        if v.get("href", True) and c.get("href"):
            bits.append(f'href={c["href"][:100]}')
        if norm(c.get("text")) in tried and v.get("mark_tried", True):
            bits.append("(already clicked)")
        lines.append(" ".join(bits))
    return "\n".join(lines) or "(none)"


def page_text(html):
    """Visible text of the cleaned HTML, tags dropped: much shorter than the HTML."""
    t = re.sub(r"<[^>]+>", " ", html or "")
    return re.sub(r"\s+", " ", t).strip()


def decide(row, v):
    shot = "A screenshot of the visible part of the page is attached.\n" if row.get("screenshot_file") and v.get("image", True) else ""
    html = ""
    if v.get("html_mode", "text") == "text":
        html = "\nThe page's text:\n" + page_text(row.get("html"))[:v.get("html", 6000)]
    elif v.get("html_mode") == "html":
        html = "\nThe page's HTML, cleaned:\n" + (row.get("html") or "")[:v.get("html", 20000)]
    text = DECIDE.format(url=row.get("url", ""), title=re.sub(r"^Filling · ", "", row.get("title", "")), shot=shot,
                         candidates=cand_lines(row, v), history=history(row), html=html)
    return text, {"decide": True}


def decode(raw, keep):
    if not keep or not keep.get("decide"):
        return raw
    act = STATES.get(raw.get("page"), "wait")
    out = {"action": act, "page": raw.get("page"), "reason": raw.get("see")}
    if act == "click":
        out["index"] = raw.get("index")
    return out


# ---- few-shot: made-up pages, not from the test set ----------------------------------------------
SHOTS = [
    ({"url": "https://example-jobs.com/jobs/123", "title": "Backend Engineer at Acme",
      "candidates": [{"i": 0, "tag": "a", "text": "Home"}, {"i": 1, "tag": "button", "text": "Save job"},
                     {"i": 2, "tag": "a", "text": "Apply now"}, {"i": 3, "tag": "button", "text": "Accept all cookies"}],
      "history": [], "html": "<h1>Backend Engineer</h1><p>We use cookies.</p>"},
     {"see": "A job page with a cookie banner over it.", "page": "popup_in_the_way", "index": 3}),
    ({"url": "https://example-jobs.com/jobs/123", "title": "Backend Engineer at Acme",
      "candidates": [{"i": 0, "tag": "a", "text": "Home"}, {"i": 1, "tag": "button", "text": "Save job"},
                     {"i": 2, "tag": "a", "text": "Apply now"}],
      "history": [{"text": "Apply now"}], "html": "<h1>Backend Engineer</h1><p>About the role</p>"},
     {"see": "The same job page; Apply now was already clicked and nothing changed.", "page": "clicked_nothing_changed", "index": -1}),
    ({"url": "https://boards.example.io/acme/jobs/9/apply", "title": "Apply: Backend Engineer",
      "candidates": [{"i": 0, "tag": "a", "text": "Back to job"}, {"i": 1, "tag": "button", "text": "Upload resume"},
                     {"i": 2, "tag": "button", "text": "Next"}],
      "history": [], "html": "<h2>Step 1 of 3: Your details</h2><label>First name</label><input><label>Email</label><input>"},
     {"see": "The application form's first step, with name and email fields.", "page": "form_already_open", "index": -1}),
    ({"url": "https://careers.example.com/login", "title": "Sign in",
      "candidates": [{"i": 0, "tag": "button", "text": "Sign in"}, {"i": 1, "tag": "a", "text": "Create an account"}],
      "history": [], "html": "<h1>Sign in</h1><label>Email</label><input><label>Password</label><input>"},
     {"see": "A sign-in page asking for email and password.", "page": "login_or_signup", "index": -1}),
]


def fewshot(row, v):
    msgs = []
    for page, ans in SHOTS:
        text, _ = decide(page, {**v, "image": False})
        msgs += [{"role": "user", "content": text}, {"role": "assistant", "content": json.dumps(ans)}]
    return msgs


# ---- "checklist": yes/no questions, then rules decide ---------------------------------------------
CHECK_SCHEMA = {
    "type": "object",
    "properties": {
        "see": {"type": "string", "description": "one short sentence: what the page shows"},
        "form_fields_showing": {"type": "boolean"},
        "login_signup_or_captcha": {"type": "boolean"},
        "blank_or_loading": {"type": "boolean"},
        "applied_closed_or_error": {"type": "boolean"},
        "list_of_many_jobs": {"type": "boolean"},
        "popup_blocking": {"type": "boolean"},
        "popup_button": {"type": "integer", "description": "number of Accept/Close on the popup, else -1"},
        "apply_button": {"type": "integer", "description": "number of an Apply control not already clicked, else -1"},
    },
    "required": ["see", "form_fields_showing", "login_signup_or_captcha", "blank_or_loading", "applied_closed_or_error",
                 "list_of_many_jobs", "popup_blocking", "popup_button", "apply_button"],
}

CHECK = """You help a person apply to a job: you only get the browser to the application form. You never fill
in, submit, sign in or sign up.

Page: {url}
Title: {title}
{shot}
Clickable elements (number: tag "text"):
{candidates}

Already clicked on this page, oldest first:
{history}

Answer each question about the page as it is now:
- see: one sentence on what the page shows.
- form_fields_showing: are application fields on screen (name, email, resume upload, questions,
  "Step 1 of 4", "My Information")?
- login_signup_or_captcha: does it ask to sign in, log in, enter an email first, create an account, or
  prove you're human?
- blank_or_loading: is it blank, "Loading", a spinner, or missing its main content?
- applied_closed_or_error: does it say thank you for applying / already submitted / job closed / error?
- list_of_many_jobs: is it a list or search of many jobs, a landing page or an FAQ, not one job?
- popup_blocking: does a cookie banner, privacy agreement or popup need accepting or closing first?
- popup_button: the number of its Accept / I Accept / Reject / Close, else -1.
- apply_button: the number of an Apply / Apply now / Apply online / Start application / Chat to Apply /
  Autofill with Resume control that is NOT marked "(already clicked)", else -1. Prefer the company's own
  form over Apply with LinkedIn / Indeed.
{html}"""


def check(row, v):
    text, _ = decide(row, v)
    shot = "A screenshot of the visible part of the page is attached.\n" if row.get("screenshot_file") and v.get("image", True) else ""
    html = "\nThe page's text:\n" + page_text(row.get("html"))[:v.get("html", 6000)] if v.get("html_mode", "text") == "text" else ""
    text = CHECK.format(url=row.get("url", ""), title=re.sub(r"^Filling · ", "", row.get("title", "")), shot=shot,
                        candidates=cand_lines(row, v), history=history(row), html=html)
    return text, {"check": True, "clicked": bool(row.get("history"))}


def decode_check(raw, keep):
    r = raw
    if r.get("form_fields_showing") or r.get("applied_closed_or_error") or r.get("login_signup_or_captcha"):
        if r.get("popup_blocking") and r.get("popup_button", -1) >= 0 and r.get("form_fields_showing"):
            return {"action": "click", "index": r["popup_button"], "page": "popup_in_the_way"}
        return {"action": "none", "page": "form_already_open" if r.get("form_fields_showing") else "login_or_signup"}
    if r.get("popup_blocking") and r.get("popup_button", -1) >= 0:
        return {"action": "click", "index": r["popup_button"], "page": "popup_in_the_way"}
    if r.get("blank_or_loading"):
        return {"action": "wait", "page": "loading"}
    if r.get("apply_button", -1) >= 0 and not r.get("list_of_many_jobs"):
        return {"action": "click", "index": r["apply_button"], "page": "apply_button"}
    if keep.get("clicked"):
        return {"action": "wait", "page": "clicked_nothing_changed"}
    return {"action": "none", "page": "not_one_job"}


_decode_decide = decode


def decode(raw, keep):
    if keep and keep.get("check"):
        return decode_check(raw, keep)
    return _decode_decide(raw, keep)


# ---- per-site hints: what each kind of site does on the way to its form ----------------------------
SITES = [
    ("workday", re.compile(r"myworkday(jobs|site)\.com", re.I), """This is a Workday site. Its steps are always: a cookie banner (Accept Cookies) -> the job
page's Apply -> "Start Your Application" with Autofill with Resume (choose it; else Apply Manually; never
Apply with LinkedIn or Use My Last Application) -> Sign In / Create Account (that is login_or_signup).
A page with only "Skip to main content", Sign In, Search for Jobs and footer links has not loaded yet:
that is loading. "My Information", "My Experience", "Application Questions" or "Step 2 of 5" means
form_already_open. "Candidate Home" with an application listed means applied_or_closed."""),
    ("ats", re.compile(r"greenhouse\.io|ashbyhq\.com|lever\.co|workable\.com|rippling\.com|smartrecruiters\.com|breezy\.hr|applytojob\.com|bamboohr\.com|jobs\.gem\.com|dover\.com", re.I),
     """This is an applicant tracking site (Greenhouse, Ashby, Lever, Workable…). The form is usually on the
same page or one "Apply" / "Application" tab or button away. If fields like First name, Email or Resume
are showing, that is form_already_open; don't click Apply again or anything at the bottom of the form."""),
    ("board", re.compile(r"joblet\.ai|remotehunter\.com|talenthop\.com|cyberjobs\.cc|targetjobs|meeboss\.com|jobright|simplify\.jobs|wellfound|builtin|indeed|glassdoor|ziprecruiter", re.I),
     """This is a job board that lists other companies' jobs. Its own "Apply Now" often opens the company's
site in a new tab or does nothing. If Apply Now was already clicked and nothing changed, "View original
posting" (or a second Apply) is the way on; failing that it's clicked_nothing_changed. A sign-up or
profile popup from the board is login_or_signup."""),
    ("taleo_icims", re.compile(r"taleo\.net|icims\.com|oraclecloud\.com|dayforcehcm\.com|paylocity\.com|successfactors|ultipro|adp\.com", re.I),
     """This is a large-company careers system (Taleo, iCIMS, Oracle, Dayforce…). Expect a privacy agreement
(I Accept) and "Apply without an account" options: choose those. A page asking for an email first, or
to sign in or create an account, is login_or_signup. An empty main area is loading."""),
]


def site_hint(url):
    for name, rx, hint in SITES:
        if rx.search(url or ""):
            return name, hint
    return "other", """This is a company's own careers page. Look for the Apply button for this one job; a cookie
banner may need closing first."""


def decide_site(row, v):
    text, keep = decide(row, v)
    name, hint = site_hint(row.get("url"))
    marker = "First say in one sentence"
    return text.replace(marker, f"About this site: {hint}\n\n{marker}", 1), {**keep, "site": name}


# ---- "ft": the compact prompt the fine-tuned model is trained and run with ---------------------------
FT_SCHEMA = {"type": "object", "properties": {
    "action": {"type": "string", "enum": ["click", "wait", "none"]},
    "index": {"type": "integer"}}, "required": ["action", "index"]}

FT = """Get to this job's application form. Never fill in, submit, sign in or sign up.
Page: {url}
Title: {title}
Elements:
{candidates}
Already clicked: {history}
Page text: {text}
Answer click (with index), wait, or none (index -1)."""


def ft(row, v):
    tried = {norm(h.get("text")) for h in row.get("history") or []}
    lines = []
    for c in (row.get("candidates") or [])[:150]:
        t = (c.get("text") or "")[:40]
        lines.append(f'{c["i"]}:{c.get("tag", "?")} {t}' + (" (clicked)" if norm(c.get("text")) in tried and t else ""))
    hist = "; ".join((h.get("text") or "")[:40] for h in row.get("history") or []) or "nothing"
    text = FT.format(url=(row.get("url") or "")[:150], title=re.sub(r"^Filling · ", "", row.get("title", ""))[:100],
                     candidates="\n".join(lines) or "(none)", history=hist, text=page_text(row.get("html"))[:v.get("html", 2500)])
    return text, None

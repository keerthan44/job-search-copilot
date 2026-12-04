"""extension/filler.js in a real (headless) Chrome against a saved application form.

The tracker is stubbed: chrome.runtime.sendMessage answers by label, as the server would.
"""

import json
from pathlib import Path

import pytest

playwright = pytest.importorskip("playwright.sync_api")
expect = playwright.expect


def _wait_until(check, timeout=10.0):
    """Poll from Python: for extension pages, where Playwright's in-page polling can't eval."""
    import time

    end = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.1)


ROOT = Path(__file__).resolve().parent.parent
EXT = ROOT / "extension"
FORM = ROOT / "tests/fixtures/forms/application.html"

ANSWERS = {
    "Email": "keerthan44@example.com",
    "Cover Letter": "file:cover_letter",
    "Why do you want to work at Vapi?": "Because voice AI.",
    "Can you work US Pacific hours?": "Yes",
    "How did you hear about us?": "Hacker News",
    "I agree to the privacy policy": "Yes",
    # Workday (tests/test_filler.py WORKDAY_FLOW)
    "First Name": "Tracker would have written this",
    "Last Name": "Gopalakrishnan",
    "How Did You Hear About Us?": "LinkedIn",
    "Phone Device Type": "Mobile",
    "Are you legally authorized to work in the US?": "Yes",
    "Why do you want to join Acme?": "Tracker would have written this",
    "Earliest start date (MM/YYYY)": "01/2027",
}

STUB = """
globalThis.jsFillerTiming = { stableMs: 300, maxWaitMs: 2000, tickMs: 100, slackPollMs: 200, simplifyLookMs: 300, simplifyStartMs: 1000, simplifyWaitMs: 3000,
  stepGraceMs: 1200, advanceSettleMs: 1500, accountSettleMs: 800 };
globalThis.jsExtract = () => ({ url: location.href, ats: "greenhouse", company: "Vapi", role: "Backend Engineer" });
globalThis.sent = [];
globalThis.slackReply = {};
const ANSWERS = %s;
globalThis.chrome = { runtime: { sendMessage(msg, cb) {
  sent.push(msg);
  setTimeout(() => {
    if (msg.type === "answers") {
      const answers = {}, ask = {};
      for (const f of msg.data.fields) {
        if (ANSWERS[f.label] !== undefined) answers[f.id] = ANSWERS[f.label];
        else if (/salary/i.test(f.label) || globalThis.askAll) ask[f.id] = "What salary do you expect?";
      }
      cb({ ok: true, answers, ask, sources: globalThis.answerSource ? Object.fromEntries(Object.keys(answers).map((k) => [k, answerSource])) : {},
           eligibility: globalThis.usOnly || null });
    } else if (msg.type === "file") {
      cb({ ok: true, base64: btoa("%%PDF-1.4"), filename: "cover_letter.pdf", mime: "application/pdf" });
    } else if (msg.type === "slackAnswers") {
      cb({ ok: true, answers: slackReply });
    } else if (msg.type === "workdayPassword") {
      cb(globalThis.wdPassword === null ? { ok: false } : { ok: true, password: globalThis.wdPassword || "Pw!12345abc" });
    } else if (msg.type && msg.type.startsWith("workday")) {
      cb({ ok: true });
    }
  }, 20);
} } };
""" % json.dumps(ANSWERS)  # noqa: UP031  (JS braces make an f-string unreadable)


# Simplify's panel as Simplify 3.1.11 draws it: an open shadow root on div.simplify-jobs-shadow-root
# with #fill-button. Pressing it fills Email and an AI answer, then shows "Autofill complete!" and
# one row per field (check icon = filled, warning icon = required field to review).
FAKE_SIMPLIFY = """
const host = document.createElement("div");
host.className = "simplify-jobs-shadow-root";
document.body.appendChild(host);
const root = host.attachShadow({ mode: "open" });
const row = (name, icon, msg) => `<button type="button"><span><svg><g id="${icon}-TinyCheck"></g></svg></span>` +
  (msg ? `<div><span></span><span>${msg}</span></div>` : "") + `<span>${name}</span></button>`;
globalThis.simplifyPressed = 0;
globalThis.simplifyOpened = 0;
function showFill() {
  root.innerHTML = '<button id="fill-button" type="button" aria-label="Autofill this page">Autofill This Page</button>';
  root.querySelector("#fill-button").addEventListener("click", (e) => {
    simplifyPressed++;
    e.target.textContent = "Autofilling";
    setTimeout(() => {
      email.value = "keerthan44@example.com";
      why.value = "Simplify AI wrote this.";
      root.innerHTML = '<span>Autofill complete!</span><div role="group" aria-label="Required fields">' +
        row("Email", "PanelTinyCheckIcon") +
        row("Why do you want to work at Vapi?", "PanelWarningIcon", "AI answer, please review") + "</div>";
    }, 500);
  });
}
// A posting page: the form is hidden until Start Application presses the site's Apply.
function showStart() {
  document.querySelector("form").style.display = "none";
  root.innerHTML = '<button id="start-application-button" type="button" aria-label="Start application"><span>Start Application</span></button>';
  root.querySelector("#start-application-button").addEventListener("click", () => {
    simplifyOpened++;
    document.querySelector("form").style.display = "";
    showFill();
  });
}
"""


def open_form(p, before="", form=FORM):
    try:
        browser = p.chromium.launch(channel="chrome", headless=True)
    except Exception as e:  # no Chrome on this machine
        pytest.skip(f"Chrome not available: {e}")
    page = browser.new_page()
    page.goto(form.as_uri())
    page.evaluate("""() => {
      globalThis.clicked = []; globalThis.submitted = false;
      document.addEventListener("click", (e) => clicked.push(e.target.id || e.target.tagName), true);
      document.querySelector("form").addEventListener("submit", (e) => { submitted = true; e.preventDefault(); });
    }""")
    page.add_script_tag(content=STUB)
    if before:
        page.add_script_tag(content=before)
    page.add_script_tag(path=str(ROOT / "extension/simplify.js"))
    page.add_script_tag(path=str(ROOT / "extension/workday.js"))
    page.add_script_tag(path=str(ROOT / "extension/filler.js"))
    return browser, page


@pytest.fixture
def page():
    with playwright.sync_playwright() as p:
        browser, page = open_form(p)
        yield page
        browser.close()


def test_notes_on_wrapped_radios_and_checkboxes_get_the_full_width():
    # On Ashby the note used to land in the 30px box around the input: one letter per line.
    with playwright.sync_playwright() as p:
        browser, page = open_form(
            p, "globalThis.askAll = true;", ROOT / "tests/fixtures/forms/ashby_options.html"
        )
        try:
            page.wait_for_function(
                "document.querySelectorAll('div[data-js-filler][id]').length >= 5", timeout=10000
            )
            notes = page.evaluate("""() => [...document.querySelectorAll('div[data-js-filler][id]')].map((n) =>
              ({ width: n.getBoundingClientRect().width, inBox: !!n.closest('.box'), inGroup: !!n.closest('fieldset') }))""")
            assert all(n["width"] > 200 and not n["inBox"] for n in notes)
            # the radio group's note, inside its fieldset
            assert sum(n["inGroup"] for n in notes) == 1
            vet = page.evaluate(
                "document.getElementById(document.querySelector('fieldset').getAttribute('aria-describedby')).textContent"
            )
            assert "Slack" in vet
        finally:
            browser.close()


def test_start_application_opens_the_form_then_autofill_runs():
    with playwright.sync_playwright() as p:
        browser, page = open_form(p, FAKE_SIMPLIFY + "showStart();")
        try:
            page.wait_for_function("sent.some((m) => m.type === 'answers')", timeout=10000)
            assert page.evaluate("simplifyOpened") == 1 and page.evaluate("simplifyPressed") == 1
            # Simplify filled it after opening
            assert page.evaluate("email.value") == "keerthan44@example.com"
            assert not page.evaluate("submitted")
        finally:
            browser.close()


def test_presses_simplify_waits_for_it_and_fills_only_what_it_left():
    with playwright.sync_playwright() as p:
        browser, page = open_form(p, FAKE_SIMPLIFY + "showFill();")
        try:
            page.wait_for_function("sent.some((m) => m.type === 'answers')", timeout=10000)
            page.wait_for_timeout(300)
            assert page.evaluate("simplifyPressed") == 1
            [req] = [m for m in page.evaluate("sent") if m["type"] == "answers"]
            labels = {f["label"] for f in req["data"]["fields"]}
            # Simplify filled Email and wrote the "why" answer, so they aren't asked for again.
            assert "Email" not in labels and "Why do you want to work at Vapi?" not in labels
            assert "Can you work US Pacific hours?" in labels
            state = page.evaluate("""() => ({ why: why.value,
              note: document.getElementById(why.getAttribute('aria-describedby'))?.textContent })""")
            assert state["why"] == "Simplify AI wrote this."  # Simplify's answer is kept
            assert state["note"] == "Simplify asks you to check this: AI answer, please review"
            # The full record: who filled each field, and what's there at submit.
            page.wait_for_function("document.querySelector('[name=hours]:checked')", timeout=5000)
            page.fill("#why", "My own words.")
            rec = {f["label"]: f for f in page.evaluate("jsFiller.fields()")}
            why = rec["Why do you want to work at Vapi?"]
            assert (why["page"], why["simplify"], why["final"]) == (
                "",
                "Simplify AI wrote this.",
                "My own words.",
            )
            assert "tool" not in why
            hours = rec["Can you work US Pacific hours?"]
            assert (hours["simplify"], hours["tool"], hours["by"], hours["final"]) == (
                "",
                "Yes",
                "tracker",
                "Yes",
            )
            assert rec["Email"]["simplify"] and rec["Email"]["final"] == rec["Email"]["simplify"]
            assert "Vapi builds voice AI" in page.evaluate("jsFiller.description()")
            assert not page.evaluate("submitted")
        finally:
            browser.close()


def test_fills_empty_fields_marks_them_and_never_submits(page):
    page.wait_for_function(
        "document.querySelectorAll('div[data-js-filler][id]').length >= 7", timeout=10000
    )
    page.wait_for_timeout(200)  # the status message is set a tick later, for screen readers
    [req] = [m for m in page.evaluate("sent") if m["type"] == "answers"]
    labels = {f["label"]: f["type"] for f in req["data"]["fields"]}
    # Simplify's value (First Name) and the hidden honeypot are left alone.
    assert labels == {
        "Email": "email",
        "Resume/CV": "file",
        "Cover Letter": "file",
        "Why do you want to work at Vapi?": "textarea",
        "Can you work US Pacific hours?": "radio",
        "How did you hear about us?": "select",
        "I agree to the privacy policy": "radio",
        "Expected salary (USD)": "text",
    }
    assert "Vapi builds voice AI" in req["data"]["description"]

    state = page.evaluate("""() => ({
      email: email.value, why: why.value, first: first_name.value,
      hours: document.querySelector('[name=hours]:checked')?.value,
      source: document.querySelector('[name=source]').value,
      privacy: document.querySelector('[name=privacy]').checked,
      cover: cover.files[0]?.name, resume: resume.files.length,
      whyNote: document.getElementById(why.getAttribute('aria-describedby')).textContent,
      salaryNote: document.getElementById(salary.getAttribute('aria-describedby')).textContent,
      chip: [...document.querySelectorAll('[data-js-filler]')].find((e) => e.shadowRoot)
              .shadowRoot.querySelector('[role=status]').textContent,
      hoursDesc: document.querySelector('fieldset').getAttribute('aria-describedby'),
      whyMarked: why.hasAttribute('data-js-filled'), whyInlineOutline: why.style.outline,
    })""")
    assert (
        state["email"] == "keerthan44@example.com"
        and state["why"] == "Because voice AI."
        and state["first"] == "Keerthan"
    )
    assert (state["hours"], state["source"], state["privacy"]) == ("y", "hn", True)
    assert state["cover"] == "cover_letter.pdf" and state["resume"] == 0  # resume left to Simplify
    assert "Please check" in state["whyNote"] and "Slack" in state["salaryNote"]
    # site focus ring untouched
    assert state["hoursDesc"] and state["whyMarked"] and not state["whyInlineOutline"]
    assert "filled 6 questions, asked you 1 in Slack" in state["chip"]

    # The user's later Slack reply fills the waiting field.
    page.evaluate("slackReply['Expected salary (USD)'] = '60000'")
    page.wait_for_function("salary.value === '60000'", timeout=5000)

    # Edit tracking: what the tool wrote vs what's there at submit time.
    page.fill("#why", "Because voice AI is my thing.")
    answers = {a["label"]: a for a in page.evaluate("jsFiller.answers()")}
    assert answers["Why do you want to work at Vapi?"] == {
        "label": "Why do you want to work at Vapi?",
        "tool": "Because voice AI.",
        "final": "Because voice AI is my thing.",
    }

    assert not page.evaluate("submitted")
    assert not {"submit", "apply-link"} & set(page.evaluate("clicked"))


def test_safe_click_refuses_submit_buttons_and_links(page):
    page.wait_for_function("globalThis.jsFiller")
    assert page.evaluate("jsFiller.safeClick(document.getElementById('submit'))") is False
    assert page.evaluate("jsFiller.safeClick(document.getElementById('apply-link'))") is False
    assert page.evaluate("submitted") is False and page.url.endswith("application.html")
    assert page.evaluate("jsFiller.safeClick(document.querySelector('[name=hours]'))") is True


LINKEDIN_STUB = (
    STUB.replace("const ANSWERS = ", "const ANSWERS_UNUSED = ")
    .replace(
        "globalThis.chrome = {",
        """const ANSWERS = {
  "Mobile phone number": "+91 90000 00000",
  "How many years of work experience do you have with Python?": "3",
  "Why are you interested in this role?": "Voice agents are what I build.",
};
globalThis.chrome = {""",
    )
    .replace("onMessage", "onMessage")
)


def _linkedin(page, fixture):
    page.goto((ROOT / f"tests/fixtures/forms/{fixture}").as_uri())
    page.evaluate("""() => { globalThis.clicked = [];
      document.addEventListener("click", (e) => clicked.push(e.target.id || e.target.tagName), true); }""")
    stub = (
        LINKEDIN_STUB
        + "\nchrome.runtime.onMessage = { addListener() {} };\nglobalThis.jsLinkedInPace = 0.01;"
    )
    page.add_script_tag(content=stub)
    page.add_script_tag(path=str(ROOT / "extension/filler.js"))
    page.add_script_tag(path=str(ROOT / "extension/sources/linkedin.js"))


def test_easy_apply_fills_each_step_and_stops_before_submit(page):
    _linkedin(page, "linkedin_job.html")
    result = page.evaluate(
        "jsLinkedInTest.prepareJob({id: 'linkedin:1'}, {skip_workplace: ['On-site', 'Hybrid'], easy_apply: 'fill'})"
    )
    assert result == {"status": "ready", "reason": None}
    clicked = page.evaluate("clicked")
    assert clicked[:3] == ["easy", "next1", "review"] and "submit" not in clicked
    assert not page.evaluate("submitted")
    tracked = {a["label"]: a["tool"] for a in page.evaluate("jsFiller.answers()")}
    assert tracked == {
        "Mobile phone number": "+91 90000 00000",
        "How many years of work experience do you have with Python?": "3",
        "Why are you interested in this role?": "Voice agents are what I build.",
    }
    assert page.evaluate("jsLinkedInTest.runnerClick(document.getElementById('submit'))") is False


def test_easy_apply_jobs_go_to_slack_when_set_to_slack(page):
    _linkedin(page, "linkedin_job.html")
    result = page.evaluate(
        "jsLinkedInTest.prepareJob({id: 'linkedin:1'}, {skip_workplace: ['On-site', 'Hybrid'], easy_apply: 'slack'})"
    )
    assert result == {"status": "share"} and page.evaluate("clicked") == []


def test_onsite_jobs_are_skipped(page):
    _linkedin(page, "linkedin_job.html")
    page.evaluate("document.getElementById('workplace').textContent = 'On-site'")
    result = page.evaluate(
        "jsLinkedInTest.prepareJob({id: 'linkedin:1'}, {skip_workplace: ['On-site', 'Hybrid']})"
    )
    assert result == {"status": "skipped", "reason": "On-site"}
    assert page.evaluate("clicked") == []


def test_search_cards_are_read_once_each(page):
    _linkedin(page, "linkedin_search.html")
    cards = page.evaluate("jsLinkedInTest.readCards()")["cards"]
    assert [(c["id"], c["role"], c["company"], c["easy_apply"], c["applied"]) for c in cards] == [
        ("4011111111", "Backend Engineer", "Vapi", True, False),
        ("4022222222", "Full Stack Engineer", "Soundwave", False, True),
    ]
    assert cards[0]["url"] == "https://www.linkedin.com/jobs/view/4011111111/"


def test_extension_service_worker_loads_every_script(tmp_path):
    """background.js + runner.js share one global scope; a clashing name kills the worker silently."""
    with playwright.sync_playwright() as p:
        ext = str(ROOT / "extension")
        try:
            ctx = p.chromium.launch_persistent_context(
                str(tmp_path),
                channel="chromium",
                headless=True,
                args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            )
        except Exception as e:
            pytest.skip(f"Playwright Chromium not installed: {e}")
        sw = (
            ctx.service_workers[0]
            if ctx.service_workers
            else ctx.wait_for_event("serviceworker", timeout=15000)
        )
        assert (
            sw.evaluate(
                "[typeof tick, typeof runnerMessage, typeof onDetected, typeof fileForPage]"
            )
            == ["function"] * 4
        )
        ctx.close()


@pytest.mark.parametrize("case", ["us_remote", "india_hybrid", "contract"])
def test_runner_searches_the_popups_words_with_its_location_and_workplace_filters(tmp_path, case):
    """The runner searches what's typed in the popup, with the popup's location and workplace types
    (United States + Remote by default), page by page, and gets each company-site job's link from
    the search page instead of opening the job. One browser per case, so they run in parallel."""
    search_html = (ROOT / "tests/fixtures/forms/linkedin_search_results.html").read_text()
    with playwright.sync_playwright() as p:
        ext = str(ROOT / "extension")
        try:
            ctx = p.chromium.launch_persistent_context(
                str(tmp_path),
                channel="chromium",
                headless=True,
                args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            )
        except Exception as e:
            pytest.skip(f"Playwright Chromium not installed: {e}")
        loaded = []
        ctx.route(
            "https://www.linkedin.com/**",
            lambda r: (
                loaded.append(r.request.url),
                r.fulfill(body=search_html, content_type="text/html"),
            ),
        )
        sw = (
            ctx.service_workers[0]
            if ctx.service_workers
            else ctx.wait_for_event("serviceworker", timeout=15000)
        )
        run = """async (filters) => {
          calls = [];
          const seen = new Set();
          api = async (path, opts) => {
            const body = opts?.body ? JSON.parse(opts.body) : null;
            if (!path.startsWith("/jobs/deferred")) calls.push([path, body]); // none kept from Easy Apply only mode
            // Like the tracker: Easy Apply jobs are shared on Slack, the rest come back once.
            const jobs = path === "/jobs/candidates" ? body.jobs.filter((j) => !j.easy_apply && !seen.has(j.id) && seen.add(j.id)).map((j) => ({ ...j, id: "linkedin:" + j.id })) : [];
            return { json: async () => ({ jobs, answers: {}, ask: {} }) };
          };
          await chrome.storage.local.clear();
          await chrome.storage.local.set({ jsRunner: { running: true }, jsSearches: ["voice agents"] });
          if (filters) await runnerMessage({ type: "runner", action: "setFilters", ...filters }, {});
          const st = { ...(await runnerState()), running: true };
          globalThis.jsRunnerPace = 0.01;
          await chrome.scripting.executeScript({ target: { tabId: (await searchTab(st)) }, func: () => (globalThis.jsLinkedInPace = 0.01) }).catch(() => {});
          const { job } = await nextJob(st, { searches: ["backend engineer"] });
          globalThis.st = st;
          return { queue: job ? [[job.id, job.apply_url]] : [], pages: st.pages, yours: st.searchingYours,
                   sent: calls.map(([p, b]) => p === "/jobs/candidates" ? [p, b.jobs.map((j) => j.id)] : [p, b]) };
        }"""
        if case == "us_remote":
            _runner_us_remote(sw, run, loaded)
        elif case == "india_hybrid":
            _runner_india_hybrid(sw, run, loaded)
        else:
            _runner_contract(ctx, sw, run, loaded)
        ctx.close()


def _runner_us_remote(sw, run, loaded):
    st = sw.evaluate(run, None)
    base = "https://www.linkedin.com/jobs/search-results/?keywords=voice+agents&location=United+States&geoId=103644278&f_WT=2&f_SAL=f_SA_id_225001%3A272001&f_EA=true&f_TPR=r86400&sortBy=DD"
    assert st["yours"] and st["pages"] == {base: 25}
    assert loaded[0] == base
    # The hybrid card (LinkedIn shows some anyway) and the already-applied one never reach the tracker.
    assert st["sent"][0] == ["/jobs/candidates", ["4483526697", "4481167764"]]
    assert st["queue"] == [
        ["linkedin:4481167764", "https://jobs.ashbyhq.com/droisys/abc/application"]
    ]
    assert not [u for u in loaded if "/jobs/view/" in u]  # no LinkedIn job page opened


def _runner_india_hybrid(sw, run, loaded):
    # India, Remote or Hybrid: LinkedIn's filters change, and the hybrid card is kept.
    st = sw.evaluate(run, {"location": "India", "workplace": ["Remote", "Hybrid"]})
    assert (
        "geoId=102713980" in loaded[0]
        and "f_WT=2%2C3" in loaded[0]
        and "location=India" in loaded[0]
        and "f_SAL" not in loaded[0]
    )
    assert st["sent"][0] == ["/jobs/candidates", ["4483526697", "4481167764", "4479735123"]]


def _runner_contract(ctx, sw, run, loaded):
    # Contract only: f_JT=C in the link, and Contract ticked in All filters on the page.
    sw.evaluate(run, {"location": "United States", "workplace": ["Remote"], "contract": True})
    assert "f_JT=C" in loaded[0] and "f_SAL=f_SA_id_225001%3A272001" in loaded[0]
    pages = [
        pg for pg in ctx.pages if "search-results" in pg.url
    ]  # the newest is this run's search tab
    assert pages[-1].evaluate("filterEvents")[-3:] == [
        "click:few",
        "click:contract",
        "click:show-results",
    ]
    assert sw.evaluate("async () => (await searchFilters()).contract") is True
    # Each search with Under 10 applicants, then straight on to the same search without it.
    order = sw.evaluate(
        "async () => { await chrome.storage.local.set({ jsSearches: ['a', 'b'] }); return (await searchList({}, {})).urls.map((u) => [new URL(u).searchParams.get('keywords'), new URL(u).searchParams.has('f_EA')]); }"
    )
    assert order == [["a", True], ["a", False], ["b", True], ["b", False]]


def test_runner_widens_then_says_jobs_exhausted_on_slack_and_stops(tmp_path):
    """Nothing new anywhere: each search with Under 10 applicants, then
    without, then without Past 24 hours; then "jobs exhausted" goes to Slack and the runner stops."""
    html = (
        (ROOT / "tests/fixtures/forms/linkedin_search_results.html")
        .read_text()
        .replace(
            "<body>",
            "<body><div><p>We found more results related to your search that may not be exact matches, but could still be a great fit.</p></div>",
            1,
        )
    )
    assert "We found more results" in html
    with playwright.sync_playwright() as p:
        ext = str(ROOT / "extension")
        try:
            ctx = p.chromium.launch_persistent_context(
                str(tmp_path),
                channel="chromium",
                headless=True,
                args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            )
        except Exception as e:
            pytest.skip(f"Playwright Chromium not installed: {e}")
        loaded = []
        ctx.route(
            "https://www.linkedin.com/**",
            lambda r: (
                loaded.append(r.request.url),
                r.fulfill(body=html, content_type="text/html"),
            ),
        )
        sw = (
            ctx.service_workers[0]
            if ctx.service_workers
            else ctx.wait_for_event("serviceworker", timeout=15000)
        )
        res = sw.evaluate("""async () => {
          calls = [];
          api = async (path, opts) => {
            calls.push([path, opts?.body ? JSON.parse(opts.body) : null]);
            return { json: async () => ({ jobs: [], shared: 0, answers: {}, ask: {} }) };
          };
          await chrome.storage.local.clear();
          await chrome.storage.local.set({ jsRunner: { running: true }, jsSearches: ["voice agents"] });
          const st = { ...(await runnerState()), running: true };
          globalThis.jsRunnerPace = 0.001;
          await chrome.scripting.executeScript({ target: { tabId: (await searchTab(st)) }, func: () => (globalThis.jsLinkedInPace = 0.01) }).catch(() => {});
          const { job } = await nextJob(st, { searches: ["x"] });
          const now = await runnerState();
          return { job: job || null, running: now.running, note: now.note, sent: calls.filter(([p]) => p === "/runner/exhausted") };
        }""")
        searched = [
            (("f_EA=true" in u), ("f_TPR=r86400" in u)) for u in loaded if "search-results" in u
        ]
        assert searched == [(True, True), (False, True), (False, False)]
        assert res["job"] is None and res["running"] is False and "exhausted" in res["note"]
        assert res["sent"] == [
            ["/runner/exhausted", {"searches": ["voice agents"], "where": "United States, Remote"}]
        ]
        ctx.close()


def test_search_cards_are_read_from_the_new_search_results_layout(page):
    _linkedin(page, "linkedin_search_results.html")
    cards = page.evaluate("jsLinkedInTest.readCards()")["cards"]
    assert [
        (c["id"], c["role"], c["company"], c["easy_apply"], c["applied"], c["onsite"])
        for c in cards
    ] == [
        ("4483526697", "Software Engineer", "Prompt.io", True, False, False),
        ("4481167764", "Backend Engineer", "Droisys", False, False, False),
        ("4479735123", "Full Stack Engineer", "Acme", True, False, True),
        ("4477156603", "LLM Engineer", "Vapi", False, True, False),
    ]
    assert cards[0]["url"] == "https://www.linkedin.com/jobs/view/4483526697/"
    assert not [m for m in page.evaluate("sent") if m.get("type") == "issue"]


def test_cards_after_linkedins_related_results_line_are_not_read(page):
    """Past "We found more results related to your search…" the cards aren't matches: the
    reader stops there and says so, and the runner ends that pass (Under 10 applicants is used up)."""
    _linkedin(page, "linkedin_search_results.html")
    page.evaluate("""() => {
      const third = document.querySelector('[componentkey="job-card-component-ref-4479735123"]');
      const line = document.createElement("div");
      line.innerHTML = "<div><p>We found more results related to your search that may not be exact matches, but could still be a great fit.</p></div>";
      third.before(line);
    }""")
    res = page.evaluate("jsLinkedInTest.readCards()")
    assert [c["id"] for c in res["cards"]] == ["4483526697", "4481167764"]
    assert res["related"] is True
    assert not [m for m in page.evaluate("sent") if m.get("type") == "issue"]


def test_company_link_is_read_from_the_search_page_pane(page):
    _linkedin(page, "linkedin_search_results.html")
    link = lambda job_id: page.evaluate(f"jsLinkedInTest.companyLink('{job_id}')")
    # The Apply button's link, not the one in the description.
    assert link("4481167764") == {"url": "https://jobs.ashbyhq.com/droisys/abc/application"}
    assert link("4483526697") == {"easyApply": True}
    # A pane with no Apply button at all hasn't loaded the job: not "no link", it's tried again later.
    assert link("4479735123") == {"unread": True}
    assert link("999") == {"missing": True}  # no such card on the page
    # The classic layout's Apply is a button with no URL: it's asked from LinkedIn's API.
    page.evaluate("""() => { globalThis.asked = []; globalThis.fetch = async (u) => { asked.push(u);
      return { ok: true, text: async () => '{"applyMethod":{"companyApplyUrl":"https:\\/\\/jobs.lever.co\\/vapi\\/1?lever-source=LinkedIn"}}' }; }; }""")
    assert link("4477156603") == {"url": "https://jobs.lever.co/vapi/1?lever-source=LinkedIn"}
    assert page.evaluate("asked") == ["/voyager/api/jobs/jobPostings/4477156603"]


def test_runner_fills_each_job_in_its_own_window_then_groups_it(tmp_path):
    """Simplify fills only a visible page, so each job opens in its own unfocused window; when the
    filler says it's done, the tab moves into the Jobs group in the parent window and the emptied
    window closes. At most max_fill_windows fill at once; the next tick waits without using a job."""
    with playwright.sync_playwright() as p:
        ext = str(ROOT / "extension")
        try:
            ctx = p.chromium.launch_persistent_context(
                str(tmp_path),
                channel="chromium",
                headless=True,
                args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            )
        except Exception as e:
            pytest.skip(f"Playwright Chromium not installed: {e}")
        ctx.route(
            "https://jobs.example.com/**",
            lambda r: r.fulfill(body="<title>Job</title><p>Apply</p>", content_type="text/html"),
        )
        sw = (
            ctx.service_workers[0]
            if ctx.service_workers
            else ctx.wait_for_event("serviceworker", timeout=15000)
        )
        sw.evaluate("""async () => {
          globalThis.cfg = { searches: ["x"], burst: [3, 3], gap_seconds: [30, 30], break_minutes: [5, 5], daily_cap: 300, max_fill_windows: 1 };
          api = async (path) => ({ json: async () => (path === "/runner/config" ? cfg : { jobs: [] }) });
          await chrome.storage.local.clear();
          const st = { ...(await runnerState()), running: true };
          await searchTab(st); // the search tab and the Jobs group, in the parent window
          st.parentWindowId = await groupWindow(st);
          st.queue = [1, 2].map((n) => ({ id: "linkedin:" + n, apply_url: "https://jobs.example.com/" + n }));
          await saveRunner(st);
        }""")
        opened = sw.evaluate("""async () => {
          await tick();
          const st = await runnerState();
          const [[tabId, job]] = Object.entries(await runnerTabs());
          const tab = await chrome.tabs.get(+tabId);
          return { tabId: +tabId, child: job.child, tabWindow: tab.windowId, parent: st.parentWindowId, grouped: tab.groupId === st.groupId,
                   left: st.queue.length, opened: st.openedToday,
                   filling: (await runnerMessage({ type: "runner", action: "state" }, {})).filling };
        }""")
        assert opened["child"] == opened["tabWindow"] != opened["parent"] and not opened["grouped"]
        assert (opened["left"], opened["opened"], opened["filling"]) == (1, 1, 1)

        # One window is filling and the limit is 1: the next tick waits and keeps the job.
        held = sw.evaluate("""async () => {
          await tick();
          const st = await runnerState();
          return { note: st.note, left: st.queue.length, opened: st.openedToday, windows: (await chrome.windows.getAll()).length };
        }""")
        assert held == {
            "note": "Waiting for forms to finish filling.",
            "left": 1,
            "opened": 1,
            "windows": 2,
        }

        # The filler says it's done: the tab joins the group in the parent window, not in front.
        back = sw.evaluate(
            """async (tabId) => {
          await runnerMessage({ type: "runnerFilled", stage: "form" }, { tab: { id: tabId } });
          await runnerMessage({ type: "runnerFilled", stage: "noForm" }, { tab: { id: tabId } }); // another frame: ignored
          const stillOut = (await chrome.tabs.get(tabId)).windowId;
          await runnerMessage({ type: "runnerFilled" }, { tab: { id: tabId } });
          await runnerMessage({ type: "runnerFilled" }, { tab: { id: tabId } }); // a second one: ignored
          await new Promise((r) => setTimeout(r, 300));
          const st = await runnerState();
          const tab = await chrome.tabs.get(tabId);
          return { stillOut, tabWindow: tab.windowId, grouped: tab.groupId === st.groupId, active: tab.active,
                   windows: (await chrome.windows.getAll()).length, child: (await runnerTabs())[tabId].child ?? null,
                   filling: (await runnerMessage({ type: "runner", action: "state" }, {})).filling };
        }""",
            opened["tabId"],
        )
        assert back["stillOut"] == opened["child"]
        assert back["tabWindow"] == opened["parent"] and back["grouped"] and not back["active"]
        assert (back["windows"], back["child"], back["filling"]) == (1, None, 0)

        # With room again, the next job opens in a new window.
        again = sw.evaluate("""async () => {
          await tick();
          const st = await runnerState();
          return { left: st.queue.length, opened: st.openedToday, windows: (await chrome.windows.getAll()).length };
        }""")
        assert again == {"left": 0, "opened": 2, "windows": 2}
        ctx.close()


# The runner's tab, filling in its own window: runnerWhoAmI says so.
RUNNER_TAB = """
const realSend = chrome.runtime.sendMessage;
chrome.runtime.sendMessage = (msg, cb) => msg.type === "runnerWhoAmI"
  ? (sent.push(msg), setTimeout(() => cb({ job: { id: "linkedin:1" }, filling: true }), 20)) : realSend(msg, cb);
"""


def test_filler_says_when_the_form_is_filled_and_marks_the_window_title():
    with playwright.sync_playwright() as p:
        browser, page = open_form(p, RUNNER_TAB)
        try:
            page.wait_for_function("document.title.startsWith('Filling · ')", timeout=5000)
            page.wait_for_function(
                "sent.some((m) => m.type === 'runnerFilled' && !m.stage)", timeout=10000
            )
            said = [m for m in page.evaluate("sent") if m["type"] == "runnerFilled"]
            assert said == [{"type": "runnerFilled", "stage": "form"}, {"type": "runnerFilled"}]
            # Sent although the salary question still waits on Slack; the prefix is gone.
            assert page.evaluate("salary.value") == "" and "Slack" in page.evaluate(
                "document.getElementById(salary.getAttribute('aria-describedby')).textContent"
            )
            assert not page.evaluate("document.title").startswith("Filling")
            page.wait_for_timeout(500)
            # once
            assert len([m for m in page.evaluate("sent") if m["type"] == "runnerFilled"]) == 2
            assert not page.evaluate("submitted")
        finally:
            browser.close()


def test_filler_gives_the_tab_back_when_no_form_shows_up():
    with playwright.sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", headless=True)
        except Exception as e:
            pytest.skip(f"Chrome not available: {e}")
        try:
            page = browser.new_page()
            # a page with no form
            page.goto((ROOT / "tests/fixtures/forms/linkedin_search.html").as_uri())
            page.add_script_tag(content=STUB + "jsFillerTiming.noFormMs = 500;")
            page.add_script_tag(path=str(ROOT / "extension/simplify.js"))
            page.add_script_tag(path=str(ROOT / "extension/filler.js"))
            page.wait_for_function("sent.some((m) => m.type === 'runnerFilled')", timeout=5000)
            assert [m for m in page.evaluate("sent") if m["type"] == "runnerFilled"] == [
                {"type": "runnerFilled", "stage": "noForm"}
            ]
        finally:
            browser.close()


def test_filler_gives_the_tab_back_when_simplify_says_the_site_isnt_supported():
    """Simplify shows only a notice on sites it can't fill (its panel doesn't open): the tab goes
    back to the Jobs group at once, without waiting for a form."""
    with playwright.sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", headless=True)
        except Exception as e:
            pytest.skip(f"Chrome not available: {e}")
        try:
            page = browser.new_page()
            # a page with no form
            page.goto((ROOT / "tests/fixtures/forms/linkedin_search.html").as_uri())
            page.evaluate("""() => {
                const host = document.createElement("div");
                host.className = "simplify-jobs-shadow-root";
                host.attachShadow({ mode: "open" }).innerHTML =
                  "<div><span>Autofill isn’t supported on this site</span><span>You can still save this job.</span></div>";
                document.body.append(host);
            }""")
            page.add_script_tag(content=STUB)  # noForm stays at 90 s, so only the notice can say it
            page.add_script_tag(path=str(ROOT / "extension/simplify.js"))
            page.add_script_tag(path=str(ROOT / "extension/filler.js"))
            page.wait_for_function("sent.some((m) => m.type === 'runnerFilled')", timeout=5000)
            assert [m for m in page.evaluate("sent") if m["type"] == "runnerFilled"] == [
                {"type": "runnerFilled"}
            ]
        finally:
            browser.close()


def test_outreach_extension_inserts_a_template_and_logs_the_sent_email(tmp_path):
    """email-extension/ (Outreach Email) on a Gmail page with Trusted Types: its popup reads the
    recipient, puts the picked version and subject in (the company left for the user to type), tells
    the tracker what it inserted, then logs the open sent message."""
    compose = """<html><body><div><span email="priya.sharma@acme.com" name="Priya Sharma">Priya</span>
      <input name="subjectbox"><div g_editable="true" contenteditable="true" role="textbox"></div></div></body></html>"""
    sent = """<html><body><h2 class="hP">Quick note for Acme</h2>
      <div data-legacy-message-id="18f00aa"><div class="a3s">Hi Priya</div></div></body></html>"""
    templates = {
        "templates": [
            {
                "name": "Version A",
                "kind": "first",
                "subject": "",
                "body": "Hi {first_name},\n\nI'd love to work on what {company} is doing.\n{my_name}",
            },
            {
                "name": "Version B",
                "kind": "first",
                "subject": "",
                "body": "Hey {companyName} team,\n\nThree points.\n{my_name}",
            },
            {
                "name": "Bump",
                "kind": "follow-up 1",
                "subject": "",
                "body": "Hi {first_name}, bumping this.",
            },
        ],
        "my_name": "Keerthan",
        "variant": "Version B",
        "subjects": [
            {"subject": "Quick note for {company}", "sent": 0, "responded": 0, "rate": None},
            {"subject": "15 minutes?", "sent": 2, "responded": 1, "rate": 50},
        ],
    }
    logged, inserted = [], []
    with playwright.sync_playwright() as p:
        ext = str(ROOT / "email-extension")
        try:
            ctx = p.chromium.launch_persistent_context(
                str(tmp_path),
                channel="chromium",
                headless=True,
                args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            )
        except Exception as e:
            pytest.skip(f"Playwright Chromium not installed: {e}")
        html = {"page": compose}
        ctx.route(
            "https://mail.google.com/**",
            lambda r: r.fulfill(
                status=200,
                body=html["page"],
                headers={
                    "content-type": "text/html",
                    "content-security-policy": "require-trusted-types-for 'script'",
                },
            ),
        )
        ctx.route("http://127.0.0.1:8765/email/templates", lambda r: r.fulfill(json=templates))
        ctx.route(
            "http://127.0.0.1:8765/outreach/inserted",
            lambda r: (
                inserted.append(r.request.post_data_json),
                r.fulfill(json={"ok": True, "id": 1}),
            )[1],
        )
        ctx.route(
            "http://127.0.0.1:8765/email/log",
            lambda r: (
                logged.append(r.request.post_data_json),
                r.fulfill(
                    json={
                        "logged": True,
                        "duplicate": False,
                        "company": "Acme",
                        "address": "priya.sharma@acme.com",
                        "interaction": 1,
                    }
                ),
            )[1],
        )
        gmail = ctx.new_page()
        gmail.goto("https://mail.google.com/mail/u/0/")
        # An unpacked extension's id comes from its path.
        digest = __import__("hashlib").sha256(ext.encode()).hexdigest()[:32]
        ext_id = "".join(chr(ord("a") + int(c, 16)) for c in digest)
        popup = ctx.new_page()
        # The popup acts on the tab it was opened over; here that's the Gmail tab.
        popup.add_init_script("""const q = chrome.tabs.query.bind(chrome.tabs);
            chrome.tabs.query = () => q({ url: "https://mail.google.com/*" });""")
        popup.goto(f"chrome-extension://{ext_id}/popup.html")
        # (no eval on extension pages)
        popup.locator("#version option").nth(1).wait_for(state="attached")
        assert popup.locator("#company").count() == 0  # the company is typed in Gmail now
        assert popup.input_value("#version") == "1"  # Version B: the tracker's pick for an even A/B
        assert popup.locator("#version option").all_inner_texts() == [
            "Version A",
            "Version B",
        ]  # first emails only
        assert popup.locator("#subject option").all_inner_texts() == [
            "Quick note for {company} (not used yet)",
            "15 minutes? (2 sent, 50% replied)",
        ]
        assert popup.input_value("#first-name") == "Priya"
        popup.select_option("#version", "0")
        popup.click("#insert-btn")
        popup.locator("#status", has_text="Inserted Version A").wait_for()
        assert "where it says {company}" in popup.inner_text("#status")
        assert gmail.input_value("input[name=subjectbox]") == "Quick note for {company}"
        assert gmail.inner_text("[g_editable]").split("\n")[0] == "Hi Priya,"
        assert inserted == [
            {
                "address": "priya.sharma@acme.com",
                "name": "Priya",
                "subject": "Quick note for {company}",
                "body": "Hi Priya,\n\nI'd love to work on what {company} is doing.\nKeerthan",
                "variant": "Version A",
                "subject_pick": "Quick note for {company}",
            }
        ]

        html["page"] = sent
        # a new load, not just a hash change
        gmail.goto("https://mail.google.com/mail/u/0/?view=sent")
        popup.reload()
        # (no eval on extension pages)
        popup.locator("#version option").nth(1).wait_for(state="attached")
        popup.click("#log-btn")
        popup.locator("#status", has_text="Logged").wait_for()
        # Person and version remembered from the insert, though the company was typed into the subject.
        assert logged == [
            {"message_id": "18f00aa", "company": None, "name": "Priya", "template": "Version A"}
        ]
        ctx.close()


def test_tracker_popup_refreshes_company_and_role_from_the_page(tmp_path):
    """The Job Tracker popup reads the page when it opens; Refresh reads it again after the page changed
    (a page that finished loading late, or the next job in the same tab)."""
    with playwright.sync_playwright() as p:
        ext = str(ROOT / "extension")
        try:
            ctx = p.chromium.launch_persistent_context(
                str(tmp_path),
                channel="chromium",
                headless=True,
                args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            )
        except Exception as e:
            pytest.skip(f"Playwright Chromium not installed: {e}")
        ctx.route(
            "https://jobs.lever.co/**",
            lambda r: r.fulfill(
                status=200,
                content_type="text/html",
                body="<html><head><title>Acme - Backend Engineer</title></head><body><h1>Backend Engineer</h1></body></html>",
            ),
        )
        job = ctx.new_page()
        job.goto("https://jobs.lever.co/acme/1")
        digest = __import__("hashlib").sha256(ext.encode()).hexdigest()[:32]
        ext_id = "".join(chr(ord("a") + int(c, 16)) for c in digest)
        popup = ctx.new_page()
        popup.add_init_script("""const q = chrome.tabs.query.bind(chrome.tabs);
            chrome.tabs.query = (info) => info && info.active ? q({ url: "https://jobs.lever.co/*" }) : q(info);""")
        popup.goto(f"chrome-extension://{ext_id}/popup.html")
        # Extension pages forbid eval, which wait_for_function's polling needs: wait with a locator.
        expect(popup.locator("#company")).to_have_value("Acme", timeout=10000)
        assert popup.input_value("#role") == "Backend Engineer"

        job.evaluate("document.title = 'Vapi - Voice AI Engineer'")
        popup.click("#refresh-btn")
        popup.locator("#status", has_text="Updated from this page").wait_for()
        assert (popup.input_value("#company"), popup.input_value("#role")) == (
            "Vapi",
            "Voice AI Engineer",
        )
        assert "Company: Vapi. Role: Voice AI Engineer." in popup.inner_text("#status")
        ctx.close()


def test_tracker_popup_uses_the_linkedin_post_for_a_form_the_runner_opened(tmp_path):
    """A company-site form the runner opened from LinkedIn: the parser can't read this page,
    so Company and Role come from the LinkedIn post, which is linked, and the log carries its link."""
    with playwright.sync_playwright() as p:
        ext = str(ROOT / "extension")
        try:
            ctx = p.chromium.launch_persistent_context(
                str(tmp_path),
                channel="chromium",
                headless=True,
                args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            )
        except Exception as e:
            pytest.skip(f"Playwright Chromium not installed: {e}")
        ctx.route(
            "https://careers.newco.example/**",
            lambda r: r.fulfill(
                status=200,
                content_type="text/html",
                body="<html><head><title>Careers</title></head><body><h1>Join us</h1></body></html>",
            ),
        )
        job = ctx.new_page()
        job.goto("https://careers.newco.example/apply/7")
        sw = ctx.service_workers[0] if ctx.service_workers else ctx.wait_for_event("serviceworker")
        sw.evaluate("""async () => {
            const [tab] = await chrome.tabs.query({ url: "https://careers.newco.example/*" });
            await chrome.storage.local.set({ jsRunnerTabs: { [tab.id]: { id: "linkedin:4012345678",
              url: "https://www.linkedin.com/jobs/view/4012345678/", company: "NewCo", role: "Voice AI Engineer",
              apply_url: "https://careers.newco.example/apply/7", handedOff: false } } });
        }""")
        digest = __import__("hashlib").sha256(ext.encode()).hexdigest()[:32]
        ext_id = "".join(chr(ord("a") + int(c, 16)) for c in digest)
        popup = ctx.new_page()
        popup.add_init_script("""const q = chrome.tabs.query.bind(chrome.tabs);
            chrome.tabs.query = (info) => info && info.active ? q({ url: "https://careers.newco.example/*" }) : q(info);
            globalThis.sentLogs = [];
            const send = chrome.runtime.sendMessage.bind(chrome.runtime);
            chrome.runtime.sendMessage = (msg, cb) => msg.type === "applied"
              ? (sentLogs.push(msg.data), cb && cb({ ok: true, created: true, company: msg.data.company }))
              : send(msg, cb);""")
        popup.goto(f"chrome-extension://{ext_id}/popup.html")
        expect(popup.locator("#company")).to_have_value("NewCo", timeout=10000)
        assert popup.input_value("#role") == "Voice AI Engineer"
        link = popup.locator("#linkedin-link")
        assert link.is_visible() and link.inner_text() == "Voice AI Engineer at NewCo"
        assert link.get_attribute("href") == "https://www.linkedin.com/jobs/view/4012345678/"
        popup.click("#log-btn")
        _wait_until(lambda: popup.evaluate("globalThis.sentLogs.length") == 1)
        sent = popup.evaluate("sentLogs[0]")
        assert (
            sent["linkedin_url"] == "https://www.linkedin.com/jobs/view/4012345678/"
            and sent["company"] == "NewCo"
        )
        ctx.close()


# A posting page: the form is hidden behind an "Apply for this job" link, next to a newsletter
# form. Claude (stubbed) is asked through pilotStep, gets the page, and answers with a step.
POSTING = """
const form = document.querySelector("form");
form.id = "app-form";
form.style.display = "none";
const apply = document.createElement("a");
apply.href = "#apply"; apply.textContent = "Apply for this job"; apply.id = "apply-link";
apply.addEventListener("click", (e) => { e.preventDefault(); form.style.display = ""; });
const news = document.createElement("form");
news.innerHTML = '<input id="news-email" type="email"><button id="news-btn" type="submit">Subscribe</button>';
news.addEventListener("submit", (e) => { globalThis.newsSent = true; e.preventDefault(); });
document.body.prepend(apply, news);
globalThis.pilotAsked = [];
const sendBefore = chrome.runtime.sendMessage;
chrome.runtime.sendMessage = (msg, cb) => {
  if (msg.type === "runnerWhoAmI") return (sent.push(msg), setTimeout(() => cb({ job: { id: "linkedin:1" }, filling: true }), 20));
  if (msg.type === "runnerApplying") return (sent.push(msg), setTimeout(() => cb({}), 20));
  if (msg.type !== "pilotStep") return sendBefore(msg, cb);
  sent.push({ type: "pilotStep" });
  pilotAsked.push(msg.data);
  const want = globalThis.pilotPicks.shift() || "Apply for this job";
  const i = msg.data.candidates.find((c) => c.text === want)?.i;
  setTimeout(() => cb({ ok: true, action: "click", index: i, reason: "Opening the form." }), 50);
};
"""


def test_claude_opens_the_application_form_from_a_posting_page_and_never_sends_a_form():
    with playwright.sync_playwright() as p:
        browser, page = open_form(
            p,
            "jsFillerTiming.pilotDelayMs = 200; jsFillerTiming.pilotSettleMs = 300;"
            "globalThis.pilotPicks = ['Subscribe', 'Apply for this job'];" + POSTING,
        )
        try:
            page.wait_for_function("sent.some((m) => m.type === 'answers')", timeout=15000)
            asked = page.evaluate("pilotAsked")
            assert len(asked) == 2
            first = asked[0]
            assert 'data-js-pilot="0"' in first["html"] and "<script" not in first["html"]
            texts = [c["text"] for c in first["candidates"]]
            assert "Apply for this job" in texts and "Subscribe" in texts
            # The newsletter's submit button was refused, and Claude heard so next time.
            assert not page.evaluate("globalThis.newsSent || false")
            assert (
                asked[1]["history"][0]["text"] == "Subscribe"
                and "refused" in asked[1]["history"][0]["reason"]
            )
            # The runner heard before the click, then the form opened and was filled.
            kinds = [m["type"] for m in page.evaluate("sent")]
            assert kinds.index("runnerApplying") < kinds.index("answers")
            assert page.evaluate("document.getElementById('app-form').style.display") == ""
            assert not page.evaluate("submitted")
            # the page is left as it was
            assert not page.evaluate("document.querySelectorAll('[data-js-pilot]').length")
        finally:
            browser.close()


def test_pilot_refuses_a_link_to_another_site():
    with playwright.sync_playwright() as p:
        browser, page = open_form(
            p,
            "jsFillerTiming.pilotDelayMs = 200; jsFillerTiming.pilotSettleMs = 300;"
            "globalThis.pilotPicks = ['Elsewhere', 'Apply for this job'];"
            + POSTING
            + "const out = document.createElement('a'); out.href = 'https://evil.example.com/'; out.textContent = 'Elsewhere';"
            "out.addEventListener('click', (e) => { globalThis.leftSite = true; e.preventDefault(); }); document.body.prepend(out);",
        )
        try:
            page.wait_for_function("sent.some((m) => m.type === 'answers')", timeout=15000)
            assert not page.evaluate("globalThis.leftSite || false")
            asked = page.evaluate("pilotAsked")
            assert (
                asked[1]["history"][0]["text"] == "Elsewhere"
                and "refused" in asked[1]["history"][0]["reason"]
            )
        finally:
            browser.close()


def test_pilot_opens_a_same_site_new_tab_link_in_this_tab():
    """Himalayas' "I'm ready to apply" is a same-site target=_blank link; opened in a new tab it would
    leave the runner tab behind (and a script's click can be popup-blocked), so it opens here."""
    with playwright.sync_playwright() as p:
        browser, page = open_form(
            p,
            "jsFillerTiming.pilotDelayMs = 200; jsFillerTiming.pilotSettleMs = 300;"
            "globalThis.pilotPicks = ['Ready'];"
            + POSTING
            + "const r = document.createElement('a'); r.href = location.href.split('#')[0] + '#ready';"
            "r.target = '_blank'; r.textContent = 'Ready';"
            "r.addEventListener('click', () => { globalThis.newTab = true; }); document.body.prepend(r);",
        )
        try:
            page.wait_for_function("location.hash === '#ready'", timeout=15000)
            assert not page.evaluate("globalThis.newTab || false")
            assert len(browser.contexts[0].pages) == 1 if browser.contexts else True
        finally:
            browser.close()


def test_claude_is_not_asked_on_a_page_the_runner_didnt_open():
    with playwright.sync_playwright() as p:
        browser, page = open_form(
            p,
            "jsFillerTiming.pilotDelayMs = 100; jsFillerTiming.pilotSettleMs = 100;"
            "globalThis.pilotPicks = [];"
            + POSTING.replace('cb({ job: { id: "linkedin:1" }, filling: true })', "cb({})"),
        )
        try:
            page.wait_for_timeout(1500)
            assert page.evaluate("pilotAsked") == []
            assert page.evaluate("document.getElementById('app-form').style.display") == "none"
        finally:
            browser.close()


def test_runner_follows_a_form_that_apply_opens_in_a_new_tab(tmp_path):
    """A tab opened just after the filler says it's pressing Apply is the job's form: it takes the
    job over in the child window and the posting tab closes. Other new tabs are left alone."""
    with playwright.sync_playwright() as p:
        ext = str(ROOT / "extension")
        try:
            ctx = p.chromium.launch_persistent_context(
                str(tmp_path),
                channel="chromium",
                headless=True,
                args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            )
        except Exception as e:
            pytest.skip(f"Playwright Chromium not installed: {e}")
        ctx.route(
            "https://jobs.example.com/**",
            lambda r: r.fulfill(body="<title>Job</title><p>Job</p>", content_type="text/html"),
        )
        sw = (
            ctx.service_workers[0]
            if ctx.service_workers
            else ctx.wait_for_event("serviceworker", timeout=15000)
        )
        out = sw.evaluate("""async () => {
          await chrome.storage.local.clear();
          const wait = (ms) => new Promise((r) => setTimeout(r, ms));
          const tab = await openInChildWindow("https://jobs.example.com/posting");
          await saveRunnerTabs({ [tab.id]: { id: "linkedin:7", child: tab.windowId, openedAt: Date.now() } });
          // A new tab with no Apply press first (a link on the page): not the job's.
          const other = await chrome.tabs.create({ url: "https://jobs.example.com/privacy", openerTabId: tab.id, windowId: tab.windowId });
          await wait(500);
          const ignored = !(await runnerTabs())[other.id];
          await chrome.tabs.remove(other.id);
          await runnerMessage({ type: "runnerApplying" }, { tab: { id: tab.id } });
          const form = await chrome.tabs.create({ url: "https://jobs.example.com/form", openerTabId: tab.id, windowId: tab.windowId });
          await wait(1500);
          const tabs = await runnerTabs();
          const gone = await chrome.tabs.get(tab.id).then(() => false, () => true);
          return { ignored, job: tabs[form.id]?.id, child: tabs[form.id]?.child, window: tab.windowId, gone,
                   filling: (await fillingWindows()).size, skipped: tabs[tab.id] === undefined };
        }""")
        assert (
            out["ignored"]
            and out["job"] == "linkedin:7"
            and out["child"] == out["window"]
            and out["gone"]
        )
        assert out["filling"] == 1
        ctx.close()


# ---- Workday --------------------------------------------------------------------------------
# A small stand-in for Workday's apply flow: one page that changes step without a reload, with
# Workday's data-automation-ids, listbox dropdowns, date spinbuttons and page footer (it copies
# Workday's markup, e.g. the div role=button with a click_filter over it). Kept here rather than as
# an .html fixture; it's written to a temp file per test.
WORKDAY_FLOW = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Backend Engineer - Acme Careers</title>
<style>ul[role="listbox"]{border:1px solid #888;list-style:none;padding:0;margin:0} li[role="option"]{padding:4px} [hidden]{display:none!important}</style>
</head><body><main>
  <ol data-automation-id="progressBar">
    <li data-step="0">Create Account/Sign In</li><li data-step="1">My Information</li>
    <li data-step="2">Application Questions</li><li data-step="3">Review</li>
  </ol>
  <div data-automation-id="applyFlowPage">
    <h2 id="heading"></h2>
    <div data-automation-id="errorBanner" id="errors" hidden></div>
    <form id="page" onsubmit="return false"></form>
    <div id="footer"><button type="button" data-automation-id="bottom-navigation-next-button" id="next">Next</button></div>
  </div>
</main>
<script>
  globalThis.wd = { step: 0, accountMade: null, submitted: false, nexts: 0, values: {} };
  const page = document.getElementById("page");
  const STEPS = ["Create Account/Sign In", "My Information", "Application Questions", "Review"];
  const listbox = (id, label, options) => `<div data-automation-id="formField-${id}"><label for="${id}">${label} *</label>
    <button type="button" id="${id}" aria-haspopup="listbox" aria-required="true" data-options='${JSON.stringify(options)}'>Select One</button></div>`;
  function render() {
    const s = wd.step;
    document.querySelectorAll("[data-automation-id='progressBar'] li").forEach((li) => {
      li.removeAttribute("data-automation-id");
      if (+li.dataset.step === s) li.setAttribute("data-automation-id", "progressBarActiveStep");
    });
    document.getElementById("heading").textContent = STEPS[s];
    document.getElementById("errors").hidden = true;
    document.getElementById("footer").hidden = s === 0;
    document.getElementById("next").textContent = s === 3 ? "Submit" : "Save and Continue";
    if (s === 0) {
      page.innerHTML = `
        <div data-automation-id="formField-email"><label for="email">Email Address *</label><input id="email" type="email" data-automation-id="email" required></div>
        <div data-automation-id="formField-password"><label for="pw">Password *</label><input id="pw" type="password" data-automation-id="password" required></div>
        <div data-automation-id="formField-verifyPassword"><label for="pw2">Verify New Password *</label><input id="pw2" type="password" data-automation-id="verifyPassword" required></div>
        <label><input type="checkbox" data-automation-id="createAccountCheckbox" id="agree"> I agree</label>
        <div><div role="button" data-automation-id="createAccountSubmitButton">Create Account</div><div data-automation-id="click_filter" id="create-filter" style="height:10px"></div></div>`;
      document.getElementById("create-filter").addEventListener("click", () => {
        const pw = document.getElementById("pw").value, email = document.getElementById("email").value;
        if (!email || !pw || pw !== document.getElementById("pw2").value || !document.getElementById("agree").checked) return;
        wd.accountMade = { email, pw };
        wd.step = 1;
        render();
      });
    } else if (s === 1) {
      page.innerHTML = `
        <div data-automation-id="formField-first"><label for="first">First Name *</label><input id="first" type="text" aria-required="true"></div>
        <div data-automation-id="formField-last"><label for="last">Last Name *</label><input id="last" type="text" aria-required="true"></div>
        ${listbox("source", "How Did You Hear About Us?", ["LinkedIn", "Company Website", "Referral"])}
        ${listbox("phoneType", "Phone Device Type", ["Mobile", "Landline"])}`;
    } else if (s === 2) {
      page.innerHTML = `
        <fieldset data-automation-id="formField-authorized"><legend>Are you legally authorized to work in the US? *</legend>
          <label><input type="radio" name="auth" value="yes" required> Yes</label><label><input type="radio" name="auth" value="no"> No</label></fieldset>
        <div data-automation-id="formField-why"><label for="why">Why do you want to join Acme? *</label><textarea id="why" aria-required="true"></textarea></div>
        <div data-automation-id="formField-startDate" role="group"><label>Earliest start date *</label>
          <input type="text" role="spinbutton" id="month" data-automation-id="dateSectionMonth-input" aria-required="true">
          <input type="text" role="spinbutton" id="year" data-automation-id="dateSectionYear-input"></div>`;
    } else {
      page.innerHTML = `<p>Review your application.</p>`;
    }
    globalThis.onStep?.(s);
  }
  document.addEventListener("click", (e) => {
    if (e.target.closest("[role='option']")) return;
    const b = e.target.closest("button[aria-haspopup='listbox']");
    document.querySelectorAll("ul[role='listbox']").forEach((u) => u.remove());
    if (!b) return;
    const ul = document.createElement("ul");
    ul.setAttribute("role", "listbox");
    for (const o of JSON.parse(b.dataset.options)) {
      const li = document.createElement("li");
      li.setAttribute("role", "option");
      li.textContent = o;
      li.addEventListener("click", () => { b.textContent = o; ul.remove(); });
      ul.appendChild(li);
    }
    b.after(ul);
  });
  document.getElementById("next").addEventListener("click", () => {
    if (wd.step === 3) { wd.submitted = true; page.innerHTML = "<p>Application Submitted</p>"; return; }
    wd.nexts++;
    const missing = [...page.querySelectorAll("[aria-required='true'], [required]")].filter((el) =>
      el.tagName === "BUTTON" ? el.textContent === "Select One" : el.type === "radio" ? !page.querySelector(`[name='${el.name}']:checked`) : !el.value);
    if (missing.length) {
      const e = document.getElementById("errors");
      e.textContent = `Errors Found: ${missing.length}`;
      e.hidden = false;
      return;
    }
    const v = {};
    page.querySelectorAll("input, textarea, button").forEach((el) => {
      v[el.id || el.name] = el.tagName === "BUTTON" ? el.textContent : el.type === "radio" ? (el.checked ? el.value : v[el.name] || "") : el.value;
    });
    wd.values[wd.step] = v;
    wd.step++;
    render();
  });
  render();
</script></body></html>"""

# Simplify 3.1.13 on Workday: Create Account & Autofill fills the email and then asks for a
# password; on each later step its continuous autofill starts a moment after the step shows (its
# panel still says "complete" from the step before meanwhile), and writes the "why" answer last.
# Continue Application presses the page's Save and Continue; on Review it offers Submit Application.
FAKE_SIMPLIFY_WORKDAY = """
const host = document.createElement("div");
host.className = "simplify-jobs-shadow-root";
document.body.appendChild(host);
const root = host.attachShadow({ mode: "open" });
globalThis.simplifySubmitPressed = false;
globalThis.simplifyContinues = 0;
const done = () => {
  root.innerHTML = '<span>Autofill complete!</span><button id="proxy-continue-button" type="button" aria-label="Continue Application"><span>Continue Application</span></button>';
  root.querySelector("#proxy-continue-button").addEventListener("click", () => { simplifyContinues++; document.getElementById("next").click(); });
};
globalThis.onStep = (s) => {
  if (s === 3) {
    root.innerHTML = '<span>Autofill complete!</span><button id="proxy-submit-button" type="button" aria-label="Submit Application">Submit Application</button>';
    root.querySelector("#proxy-submit-button").addEventListener("click", () => (simplifySubmitPressed = true));
    return;
  }
  setTimeout(() => {
    root.innerHTML = '<button id="fill-button" type="button">Autofilling</button><span>Autofilling this page</span>';
    setTimeout(() => {
      if (s === 1) document.getElementById("first").value = "Keerthan";
      if (s === 2) document.getElementById("why").value = "Simplify wrote this.";
      done();
    }, 600);
  }, 300);
};
root.innerHTML = '<button id="account-fill-button" type="button" aria-label="Create account and autofill"><span>Create Account & Autofill</span></button>';
root.querySelector("#account-fill-button").addEventListener("click", () => {
  document.getElementById("email").value = "keerthan44@example.com";
  root.innerHTML = '<span>Action Needed! Create a password to continue</span><button id="account-submit-button" type="button" aria-label="Create Account">Create Account</button>';
  root.querySelector("#account-submit-button").addEventListener("click", () => document.getElementById("create-filter").click());
});
"""


WORKDAY_WIDGETS = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>My Experience</title></head><body><main>
<div data-automation-id="applyFlowPage"><h2>My Experience</h2><form onsubmit="return false">
  <div data-automation-id="formField-startDate" role="group"><label>From *</label>
    <input type="text" role="spinbutton" data-automation-id="dateSectionMonth-input" aria-required="true">
    <input type="text" role="spinbutton" data-automation-id="dateSectionYear-input"></div>
  <div data-automation-id="formField-endDate" role="group"><label>To *</label>
    <input type="text" role="spinbutton" data-automation-id="dateSectionMonth-input" aria-required="true">
    <input type="text" role="spinbutton" data-automation-id="dateSectionYear-input"></div>
  <div data-automation-id="formField-firstYearAttended" role="group"><label>From *</label>
    <input type="text" role="spinbutton" data-automation-id="dateSectionYear-input" aria-required="true"></div>
  <div data-automation-id="formField-lastYearAttended" role="group"><label>To (Actual or Expected) *</label>
    <input type="text" role="spinbutton" data-automation-id="dateSectionYear-input" aria-required="true"></div>
  <div data-automation-id="formField-school"><label>School or University *</label>
    <div data-automation-id="multiSelectContainer"><input type="text" id="school" aria-required="true"><div id="picked"></div></div></div>
</form></div></main>
<script>
  // Like Workday: a date section keeps what's typed only if it was clicked first; leaving it
  // without that clears it.
  globalThis.kept = [];
  document.querySelectorAll("[role=spinbutton]").forEach((el, i) => {
    el.addEventListener("mousedown", () => (el.dataset.clicked = "1"));
    el.addEventListener("focusout", () => {
      if (el.dataset.clicked && el.value) kept[i] = el.value; else el.value = "";
      delete el.dataset.clicked;
    });
  });
  // The school search: nothing until Enter, then the server's matches after a moment.
  const SCHOOLS = ["PES Institute of Technology", "PES University", "PSG College of Technology"];
  globalThis.searches = [];
  const school = document.getElementById("school");
  school.addEventListener("keydown", (e) => {
    if (e.key !== "Enter") return;
    const q = school.value.toLowerCase();
    searches.push(school.value);
    document.querySelector("[role=listbox]")?.remove();
    setTimeout(() => {
      const ul = document.createElement("ul");
      ul.setAttribute("role", "listbox");
      const hits = SCHOOLS.filter((x) => x.toLowerCase().includes(q));
      ul.innerHTML = hits.length ? hits.map((x) => `<li role="option" data-automation-id="promptOption">${x}</li>`).join("") : "<li>No Items.</li>";
      ul.addEventListener("click", (ev) => {
        const o = ev.target.closest("[role=option]");
        if (!o) return;
        document.getElementById("picked").innerHTML = `<span data-automation-id="selectedItem">${o.textContent}</span>`;
        ul.remove();
      });
      school.after(ul);
    }, 1500);
  });
</script></body></html>"""


def test_workday_dates_are_clicked_then_left_and_schools_load_after_enter(tmp_path):
    """Workday keeps a date only if it's clicked, typed and clicked away
    from (experience month/year and education year-only alike), and a school search loads its
    options only after the name is typed and Enter pressed."""
    form = tmp_path / "workday_widgets.html"
    form.write_text(WORKDAY_WIDGETS)
    with playwright.sync_playwright() as p:
        browser, page = open_form(p, "", form)
        try:
            got = page.evaluate("""async () => {
              const h = { press: (el) => ["pointerdown", "mousedown", "pointerup", "mouseup", "click"].forEach((t) =>
                            el.dispatchEvent(new MouseEvent(t, { bubbles: true, cancelable: true, view: window }))),
                          typeText: async () => {} };
              const cs = jsWorkday.controls().sort((a, b) => (a.el.compareDocumentPosition(b.el) & 4 ? -1 : 1)); // page order
              const answers = ["05/2021", "2024-11", "2015", "2019", "PES University, Bangalore"];
              const shown = [];
              for (const [i, c] of cs.entries()) shown.push((await jsWorkday.fill(c, answers[i], h))());
              return { types: cs.map((c) => c.type + (c.yearOnly ? ":year" : "")), shown, kept, searches };
            }""")
            assert got["types"] == ["date", "date", "date:year", "date:year", "multiselect"]
            assert got["kept"] == [
                "05",
                "2021",
                "11",
                "2024",
                "2015",
                "2019",
            ]  # every section stuck
            assert got["shown"] == ["05/2021", "11/2024", "2015", "2019", "PES University"]
            assert got["searches"] == [
                "PES University, Bangalore",
                "PES University",
            ]  # full name found nothing
        finally:
            browser.close()


def _workday(p, tmp_path, before=""):
    form = tmp_path / "workday_flow.html"
    form.write_text(WORKDAY_FLOW)
    return open_form(p, before + FAKE_SIMPLIFY_WORKDAY, form)


# A tab the runner opened (runnerWhoAmI names its job); the other messages go to the stub.
RUNNER_TAB = """
const sendStub = chrome.runtime.sendMessage;
chrome.runtime.sendMessage = (msg, cb) => msg.type === "runnerWhoAmI"
  ? (sent.push(msg), setTimeout(() => cb({ job: { id: "ats:1" }, filling: true }), 20)) : sendStub(msg, cb);
"""


def test_workday_goes_step_by_step_after_simplify_and_submits_at_review(tmp_path):
    """In a runner tab, with every tool answer Claude's, Review's Submit is pressed."""
    with playwright.sync_playwright() as p:
        browser, page = _workday(p, tmp_path, RUNNER_TAB + "globalThis.answerSource = 'claude';")
        try:
            page.wait_for_function("wd.step === 3", timeout=30000)
            wd = page.evaluate("wd")
            # The account: Simplify's email, the .env password in both fields, through Simplify's button.
            assert wd["accountMade"] == {"email": "keerthan44@example.com", "pw": "Pw!12345abc"}
            # My Information: Simplify's First Name kept; the rest filled by the tracker, dropdowns included.
            assert wd["values"]["1"] == {
                "first": "Keerthan",
                "last": "Gopalakrishnan",
                "source": "LinkedIn",
                "phoneType": "Mobile",
            }
            # Application Questions: Simplify's late "why" answer isn't overwritten.
            q = wd["values"]["2"]
            assert (
                q["why"] == "Simplify wrote this."
                and q["auth"] == "yes"
                and (q["month"], q["year"]) == ("01", "2027")
            )
            assert page.evaluate("simplifyContinues") == 2 and wd["nexts"] == 2  # no blind retries

            sent = page.evaluate("sent")
            asked = [
                f["label"] for m in sent if m["type"] == "answers" for f in m["data"]["fields"]
            ]
            assert "First Name" not in asked and "Why do you want to join Acme?" not in asked
            assert not any("assword" in a for a in asked)
            assert "Pw!12345abc" not in json.dumps(sent)  # the password is never sent anywhere
            page.wait_for_function(
                "sent.some((m) => m.type === 'workdayNotify' && m.data.kind === 'submitted')",
                timeout=15000,
            )
            sent = page.evaluate("sent")
            assert any(m["type"] == "runnerFilled" and m.get("stage") == "step" for m in sent)
            # Review: the page's own Submit is pressed once; Simplify's isn't needed.
            assert page.evaluate("wd.submitted") and page.evaluate("jsAutoSubmit")
            assert not page.evaluate("simplifySubmitPressed")
        finally:
            browser.close()


def _workday_review_hold(page):
    page.wait_for_function("sent.some((m) => m.type === 'workdayNotify')", timeout=30000)
    page.wait_for_timeout(500)
    notes = [m["data"] for m in page.evaluate("sent") if m["type"] == "workdayNotify"]
    assert page.evaluate("wd.step") == 3 and not page.evaluate("wd.submitted")
    assert not page.evaluate("globalThis.jsAutoSubmit || false") and not page.evaluate(
        "simplifySubmitPressed"
    )
    return notes


def test_workday_opened_by_hand_is_filled_but_stops_at_review(tmp_path):
    """A Workday form the runner didn't open: filled and moved through, Submit left to the user."""
    with playwright.sync_playwright() as p:
        browser, page = _workday(p, tmp_path, "globalThis.answerSource = 'claude';")
        try:
            [note] = _workday_review_hold(page)
            assert note["kind"] == "review" and "runner" in note["detail"]
        finally:
            browser.close()


def test_workday_runner_tab_holds_at_review_when_an_answer_is_qwens(tmp_path):
    with playwright.sync_playwright() as p:
        browser, page = _workday(p, tmp_path, RUNNER_TAB + "globalThis.answerSource = 'qwen';")
        try:
            [note] = _workday_review_hold(page)
            assert note["kind"] == "review" and "by Qwen" in note["detail"]
        finally:
            browser.close()


def test_workday_without_a_password_stops_on_the_account_step(tmp_path):
    with playwright.sync_playwright() as p:
        browser, page = _workday(p, tmp_path, "globalThis.wdPassword = null;")
        try:
            page.wait_for_function("sent.some((m) => m.type === 'workdayNotify')", timeout=10000)
            [note] = [m for m in page.evaluate("sent") if m["type"] == "workdayNotify"]
            assert note["data"]["kind"] == "password"
            assert (
                page.evaluate("wd.step") == 0
                and page.evaluate("document.getElementById('pw').value") == ""
            )
        finally:
            browser.close()


def test_simplify_states_and_it_cannot_press_submit():
    with playwright.sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", headless=True)
        except Exception as e:
            pytest.skip(f"Chrome not available: {e}")
        page = browser.new_page()
        page.set_content("<body></body>")
        page.add_script_tag(content="globalThis.chrome = { runtime: {} };")
        page.add_script_tag(path=str(ROOT / "extension/simplify.js"))
        states = page.evaluate("""() => {
          const host = document.createElement("div"); host.className = "simplify-jobs-shadow-root"; document.body.append(host);
          const root = host.attachShadow({ mode: "open" });
          const at = (html) => { root.innerHTML = html; return jsSimplify.state(); };
          let submitClicked = false;
          const out = {
            account: at('<button id="account-fill-button" aria-label="Sign in and autofill">Sign In & Autofill</button>'),
            busy: at('<button id="account-fill-button" disabled>Autofilling</button><span>Signing in</span>'),
            password: at('<span>Action Needed! Create a password to continue</span><button id="account-submit-button" aria-label="Create Account">Create Account</button>'),
            submit_ready: at('<button id="account-submit-button" aria-label="Create Account">Create Account</button>'),
            filling: at('<span>Generating Answers and Autofilling this page</span>'),
            paused: at('<button aria-label="Continue filling"></button>'),
            blocked: at('<span>Autofill complete!</span><p id="panel-cta-reason">Complete 2 required fields to continue</p><button id="proxy-continue-button" aria-label="Continue Application" disabled>Continue Application</button>'),
            cont: at('<span>Autofill complete!</span><button id="proxy-continue-button" aria-label="Continue Application">Continue Application</button>'),
            last: at('<span>Autofill complete!</span><button id="proxy-submit-button" aria-label="Submit Application">Submit Application</button>'),
          };
          root.querySelector("#proxy-submit-button").addEventListener("click", () => (submitClicked = true));
          out.pressed = ["fill", "start", "account", "accountSubmit", "resume", "continue", "submit"].map((w) => jsSimplify.press(w).pressed);
          out.submitClicked = submitClicked;
          return out;
        }""")
        browser.close()
    assert (states["account"]["state"], states["account"]["kind"]) == ("account", "signin")
    assert states["busy"]["state"] == "account-busy"
    assert states["password"]["state"] == "password-needed"
    assert states["submit_ready"]["state"] == "account-submit"
    assert states["filling"]["state"] == "filling"
    assert states["paused"]["state"] == "paused"
    assert (
        states["blocked"]["state"],
        states["blocked"]["cta"],
        states["blocked"]["ctaEnabled"],
    ) == ("done", "continue", False)
    assert states["blocked"]["reason"] == "Complete 2 required fields to continue"
    assert (states["cont"]["cta"], states["cont"]["ctaEnabled"]) == ("continue", True)
    assert states["last"]["cta"] == "submit"
    # nothing on the last page, Submit least of all
    assert states["pressed"] == [False] * 7 and not states["submitClicked"]


def test_runner_skips_adzuna_links(tmp_path):
    """Adzuna's listings are US-residents only: a job whose company link goes there is skipped, not opened."""
    with playwright.sync_playwright() as p:
        ext = str(ROOT / "extension")
        try:
            ctx = p.chromium.launch_persistent_context(
                str(tmp_path),
                channel="chromium",
                headless=True,
                args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            )
        except Exception as e:
            pytest.skip(f"Playwright Chromium not installed: {e}")
        sw = (
            ctx.service_workers[0]
            if ctx.service_workers
            else ctx.wait_for_event("serviceworker", timeout=15000)
        )
        out = sw.evaluate("""async () => {
          const calls = [];
          api = async (path, opts) => (calls.push([path, JSON.parse(opts.body)]), { json: async () => ({}) });
          const links = { "1": "https://www.adzuna.com/details/123?utm=li", "2": "https://jobs.lever.co/acme/x",
                          "3": "https://us.thebigjobsite.com/redirectjob?id=DC3A&source=sundayyapius",
                          "4": "https://joblet.ai/jobs/abc?ref=linkedin", "5": "https://experts.afterquery.com/apply" };
          chrome.tabs.sendMessage = async (_tab, msg) => ({ url: links[msg.id] });
          const st = { queue: [] };
          await withCompanyLink(0, { id: "linkedin:1" }, st);
          await withCompanyLink(0, { id: "linkedin:2" }, st);
          await withCompanyLink(0, { id: "linkedin:3" }, st);
          await withCompanyLink(0, { id: "linkedin:4" }, st);
          await withCompanyLink(0, { id: "linkedin:5" }, st);
          // Joblet's own LinkedIn posts ("Joblet-AI") are dropped with the cards, never posted.
          const filters = { workplace: [] };
          const dropped = [{ company: "Joblet-AI" }, { company: "joblet.ai" }, { company: "AfterQuery" }, { company: "Acme" }].filter((c) => unwanted(c, filters)).map((c) => c.company);
          return { queue: st.queue.map((j) => j.apply_url), calls, dropped };
        }""")
        assert out["queue"] == ["https://jobs.lever.co/acme/x"]
        assert out["calls"] == [
            [
                "/jobs/status",
                {
                    "id": "linkedin:1",
                    "status": "skipped",
                    "reason": "adzuna link (US-only job board)",
                },
            ],
            [
                "/jobs/status",
                {
                    "id": "linkedin:3",
                    "status": "skipped",
                    "reason": "thebigjobsite link (US-only job board)",
                },
            ],
            [
                "/jobs/status",
                {
                    "id": "linkedin:4",
                    "status": "skipped",
                    "reason": "joblet link (Joblet, skipped by you)",
                },
            ],
            [
                "/jobs/status",
                {
                    "id": "linkedin:5",
                    "status": "skipped",
                    "reason": "afterquery link (AfterQuery, skipped by you)",
                },
            ],
        ]
        assert out["dropped"] == ["Joblet-AI", "joblet.ai", "AfterQuery"]
        ctx.close()


def test_fill_button_refills_empty_fields_on_demand_and_never_submits(page):
    """The popup's "Fill empty fields": answers what's empty now, including a field filled earlier and
    then cleared (the automatic fill won't try it twice), and leaves filled fields alone."""
    page.wait_for_function(
        "document.querySelectorAll('div[data-js-filler][id]').length >= 7", timeout=10000
    )
    page.evaluate("why.value = ''; email.value = ''")
    res = page.evaluate("jsFiller.fillNow()")
    assert res["filled"] >= 2 and res["fields"] >= 2
    state = page.evaluate("({why: why.value, email: email.value, first: first_name.value})")
    assert state == {
        "why": "Because voice AI.",
        "email": "keerthan44@example.com",
        "first": "Keerthan",
    }
    assert not page.evaluate("submitted")
    assert not {"submit", "apply-link"} & set(page.evaluate("clicked"))


def test_job_board_pages_give_the_hiring_company_not_the_board():
    # Himalayas: og:site_name is "Himalayas"; the JobPosting data names the company.
    posting = {
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "title": "Python developer",
        "hiringOrganization": {"@type": "Organization", "name": "Hivex"},
    }
    html = (
        "<html><head><title>Hivex hiring Python developer • Remote | Himalayas</title>"
        '<meta property="og:site_name" content="Himalayas">'
        f'<script type="application/ld+json">{json.dumps(posting)}</script></head>'
        "<body><h1>Python developer</h1></body></html>"
    )
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        try:
            page.set_content(html)
            page.add_script_tag(path=str(EXT / "extract.js"))
            got = page.evaluate("jsExtract()")
            assert (got["company"], got["role"]) == ("Hivex", "Python developer")
            # In an @graph, and with no posting data the site name is still the last resort.
            page.set_content(
                '<html><head><meta property="og:site_name" content="Acme Careers">'
                f'<script type="application/ld+json">{json.dumps({"@graph": [posting]})}</script></head></html>'
            )
            page.add_script_tag(path=str(EXT / "extract.js"))
            assert page.evaluate("jsExtract().company") == "Hivex"
            page.set_content(
                '<html><head><meta property="og:site_name" content="Acme Careers"></head><body><h1>SWE</h1></body></html>'
            )
            page.add_script_tag(path=str(EXT / "extract.js"))
            assert page.evaluate("jsExtract().company") == "Acme Careers"
        finally:
            browser.close()


def test_runner_sets_easy_apply_aside_during_a_burst_and_applies_in_the_break(tmp_path):
    """Company-site jobs keep their pace; Easy Apply jobs wait for the break after the burst, are
    applied to in the search tab while the break lasts (set-aside ones first, then the backlog),
    and the tab goes back to its search page."""
    with playwright.sync_playwright() as p:
        ext = str(ROOT / "extension")
        try:
            ctx = p.chromium.launch_persistent_context(
                str(tmp_path),
                channel="chromium",
                headless=True,
                args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            )
        except Exception as e:
            pytest.skip(f"Playwright Chromium not installed: {e}")
        ctx.route(
            "https://www.linkedin.com/**",
            lambda r: r.fulfill(body="<html><body>job</body></html>", content_type="text/html"),
        )
        sw = (
            ctx.service_workers[0]
            if ctx.service_workers
            else ctx.wait_for_event("serviceworker", timeout=15000)
        )
        got = sw.evaluate("""async () => {
          const msgs = [], calls = [], urls = [];
          chrome.tabs.sendMessage = async (tabId, msg) => {
            if (msg.type !== "applyInline") return { cards: [] };
            msgs.push(msg.job.id);
            urls.push((await chrome.tabs.get(tabId)).url);
            return msg.job.id === "linkedin:9" ? { status: "submitted" } : { status: "saved", reason: "1 answer by Qwen" };
          };
          const backlog = [{ id: "linkedin:3", url: "https://www.linkedin.com/jobs/view/3/", easy_apply: true }];
          api = async (path, opts) => (calls.push([path, opts?.body ? JSON.parse(opts.body) : null]),
            { json: async () => ({ jobs: path.startsWith("/jobs/backlog") ? backlog.splice(0, 1) : [] }) });
          const tab = await chrome.tabs.create({ url: "https://www.linkedin.com/jobs/search-results/?keywords=x" });
          await chrome.storage.local.set({ jsRunner: { running: true } });
          const cfg = { easy_apply: "fill", easy_apply_daily_cap: 5, gap_seconds: [0, 0] };
          const st = { ...(await runnerState()), running: true, searchTabId: tab.id, queue: [], pending: [], openedToday: 0,
                       searchPageUrl: "https://www.linkedin.com/jobs/search-results/?keywords=x&start=25" };
          // During the burst: set aside, nothing applied.
          await withCompanyLink(tab.id, { id: "linkedin:9", url: "https://www.linkedin.com/jobs/view/9/", easy_apply: true }, st, cfg);
          const during = { applied: msgs.length, aside: st.easyQueue.map((j) => j.id) };
          // A break too short to start one: nothing.
          st.breakUntil = Date.now() + 60000;
          await easyBreak(st, cfg);
          const short = msgs.length;
          // A real break: the set-aside job, then the backlog, then back to the search page.
          st.breakUntil = Date.now() + 10 * 60000;
          await easyBreak(st, cfg);
          return { during, short, msgs, urls, left: st.easyQueue.length, submitted: st.easySubmittedToday,
                   url: (await chrome.tabs.get(tab.id)).url,
                   statuses: calls.filter(([p]) => p === "/jobs/status" || p === "/jobs/share").map(([p, b]) => [b.id, b.status || b.kind]) };
        }""")
        assert got["during"] == {"applied": 0, "aside": ["linkedin:9"]} and got["short"] == 0
        assert (
            got["msgs"] == ["linkedin:9", "linkedin:3"]
            and got["left"] == 0
            and got["submitted"] == 1
        )
        assert got["url"] == "https://www.linkedin.com/jobs/search-results/?keywords=x&start=25"
        # The backlog job opens in the same search list's side pane, never on its own /jobs/view/ page.
        assert (
            got["urls"][1]
            == "https://www.linkedin.com/jobs/search-results/?keywords=x&start=25&currentJobId=3"
        )
        assert got["statuses"] == [
            ["linkedin:9", "opened"],
            ["linkedin:9", "applied"],
            ["linkedin:3", "opened"],
            ["linkedin:3", "saved"],
        ]
        ctx.close()


def test_easy_apply_types_key_by_key_with_a_corrected_slip(page):
    """LinkedIn answers are typed like a person: key by key, a wrong neighbouring key now and then,
    fixed with Backspace; the field ends with exactly the answer."""
    page.set_content('<textarea id="t"></textarea><input id="n" type="number">')
    page.add_script_tag(content=LINKEDIN_STUB)
    page.add_script_tag(path=str(ROOT / "extension" / "filler.js"))
    text = "I have spent four years building backend services in Python and Go, mostly for voice products."
    got = page.evaluate(
        """async (text) => {
      const keys = [], t = document.getElementById("t"), n = document.getElementById("n");
      t.addEventListener("keydown", (e) => keys.push(e.key));
      n.addEventListener("keydown", (e) => keys.push("n:" + e.key));
      const real = Math.random; Math.random = () => 0.01; // always slip when a slip is allowed
      try { await jsFiller.humanType(t, text); await jsFiller.humanType(n, "4"); } finally { Math.random = real; }
      return { value: t.value, number: n.value, keys };
    }""",
        text,
    )
    assert got["value"] == text and got["number"] == "4"
    backspaces = got["keys"].count("Backspace")
    assert 2 <= backspaces <= len(text) // 15  # a few slips, spaced out
    assert len(got["keys"]) == len(text) + 2 * backspaces + 1  # every key, plus a slip and its fix
    assert got["keys"][-1] == "n:4"  # numbers: no slips


def _linkedin_job_page(page, source=None):
    """linkedin_job.html served as a real /jobs/view/ page (applyInline tells the job page by its path),
    with content.js too, to see the automatic log."""
    html = (ROOT / "tests/fixtures/forms/linkedin_job.html").read_text()
    page.route(
        "https://www.linkedin.com/**", lambda r: r.fulfill(body=html, content_type="text/html")
    )
    page.goto("https://www.linkedin.com/jobs/view/1/")
    page.evaluate("""() => { globalThis.clicked = [];
      document.addEventListener("click", (e) => clicked.push(e.target.id || e.target.tagName), true); }""")
    stub = (
        LINKEDIN_STUB
        + "\nchrome.runtime.onMessage = { addListener() {} };\nglobalThis.jsLinkedInPace = 0.01;"
        "\nchrome.runtime.id = 'test';\nchrome.storage = { local: { set() {}, get(k, cb) { cb({}); }, remove() {} } };"
        + (f"\nglobalThis.answerSource = {json.dumps(source)};" if source else "")
    )
    page.add_script_tag(content=stub)
    for f in ("filler.js", "content.js", "sources/linkedin.js"):
        page.add_script_tag(path=str(ROOT / "extension" / f))


JOB = "{id: 'linkedin:1', company: 'Retell AI', role: 'Voice AI Engineer'}"


def test_easy_apply_inline_submits_only_when_claude_wrote_every_answer_and_logs_it(page):
    _linkedin_job_page(page, "claude")
    result = page.evaluate(
        f"jsLinkedInTest.applyInline({JOB}, {{skip_workplace: ['On-site', 'Hybrid']}})"
    )
    assert result == {"status": "submitted"}
    assert page.evaluate("submitted") and not page.evaluate("savedDraft")
    assert page.evaluate("clicked")[:4] == ["easy", "next1", "review", "submit"]
    # content.js logged it automatically (no popup), flagged Easy Apply, with the card's details.
    page.wait_for_function("sent.some((m) => m.type === 'detected')", timeout=5000)
    [det] = [m["data"] for m in page.evaluate("sent") if m["type"] == "detected"]
    assert (
        det["auto"]
        and det["easy_apply"]
        and (det["company"], det["role"]) == ("Retell AI", "Voice AI Engineer")
    )
    assert det["url"] == "https://www.linkedin.com/jobs/view/1/"
    assert {f["label"]: f["by"] for f in det["fields"]} == {
        "Mobile phone number": "claude",
        "How many years of work experience do you have with Python?": "claude",
        "Why are you interested in this role?": "claude",
    }


def test_easy_apply_inline_saves_the_draft_when_qwen_wrote_an_answer(page):
    _linkedin_job_page(page, "qwen")
    result = page.evaluate(f"jsLinkedInTest.applyInline({JOB}, {{}})")
    assert result == {"status": "saved", "reason": "3 answers by Qwen"}
    assert page.evaluate("savedDraft") and not page.evaluate("submitted")
    assert "discard" not in page.evaluate("clicked")
    assert not [
        m for m in page.evaluate("sent") if m["type"] == "detected"
    ]  # nothing logged as applied


def test_easy_apply_inline_saves_the_draft_when_claudes_answer_holds_a_secret(page):
    """Job text reaches Claude: an answer carrying a token is never submitted by itself."""
    _linkedin_job_page(page, "claude")
    page.evaluate(
        "ANSWERS['Why are you interested in this role?'] = 'Voice agents. ya29.a0AfH6SMBx'"
    )
    result = page.evaluate(f"jsLinkedInTest.applyInline({JOB}, {{}})")
    assert result == {
        "status": "saved",
        "reason": '"Why are you interested in this role?" looks like it holds a secret',
    }
    assert page.evaluate("savedDraft") and not page.evaluate("submitted")


def test_easy_apply_hold_reason_flags_strange_links_emails_and_long_short_answers(page):
    _linkedin(page, "linkedin_job.html")
    got = page.evaluate("""async () => {
      const set = (id, v) => { const el = document.getElementById(id); el.value = v; el.dispatchEvent(new Event("input", { bubbles: true })); };
      globalThis.answerSource = "claude";
      document.getElementById("easy").click();
      for (let i = 0; i < 100 && !document.getElementById("phone"); i++) await new Promise((r) => setTimeout(r, 100));
      const dlg = jsLinkedInTest.dialog();
      await jsFiller.fillWithin(dlg);
      const out = { clean: jsLinkedInTest.holdReason(dlg) };
      set("phone", "+91 90000 00000 see https://evil.example.com/x");
      out.url = jsLinkedInTest.holdReason(dlg);
      set("phone", "mail attacker@evil.example.com");
      out.email = jsLinkedInTest.holdReason(dlg);
      set("phone", "9".repeat(1001));
      out.long = jsLinkedInTest.holdReason(dlg);
      return out;
    }""")
    assert got["clean"] is None
    assert "isn't yours: https://evil.example.com/x" in got["url"]
    assert "isn't yours: attacker@evil.example.com" in got["email"]
    assert "unusually long" in got["long"]


def test_easy_apply_inline_saves_when_a_required_answer_is_missing(page):
    _linkedin_job_page(page, "claude")
    page.evaluate("delete ANSWERS['How many years of work experience do you have with Python?']")
    result = page.evaluate(f"jsLinkedInTest.applyInline({JOB}, {{}})")
    assert result == {
        "status": "saved",
        "reason": "not answered: How many years of work experience do you have with Python?",
    }
    assert (
        page.evaluate("savedDraft")
        and not page.evaluate("submitted")
        and "next1" not in page.evaluate("clicked")
    )


def test_easy_apply_retries_a_refused_number_answer_as_a_bare_number_and_submits(page):
    # "80000 INR/yr"-style answers in LinkedIn's number boxes made Next do nothing, and the
    # runner pressed it 15 times ("more steps than expected"). Now one retry with the number alone.
    _linkedin_job_page(page, "claude")
    page.evaluate("""() => { numberCheck = true;
      ANSWERS['How many years of work experience do you have with Python?'] = '3 years (Python, FastAPI)'; }""")
    result = page.evaluate(f"jsLinkedInTest.applyInline({JOB}, {{}})")
    assert result == {"status": "submitted"}
    assert page.evaluate("clicked")[:5] == ["easy", "next1", "next1", "review", "submit"]
    page.wait_for_function("sent.some((m) => m.type === 'detected')", timeout=5000)
    [det] = [m["data"] for m in page.evaluate("sent") if m["type"] == "detected"]
    [yrs] = [f for f in det["fields"] if f["label"].startswith("How many years")]
    # still Claude's, not your edit
    assert (yrs["final"], yrs["tool"], yrs["by"]) == (
        "3",
        "3",
        "claude",
    )


def test_easy_apply_saves_with_linkedins_message_when_a_step_is_refused(page):
    _linkedin_job_page(page, "claude")
    page.evaluate("""() => { numberCheck = true;
      ANSWERS['How many years of work experience do you have with Python?'] = 'about three'; }""")
    result = page.evaluate(f"jsLinkedInTest.applyInline({JOB}, {{}})")
    assert result == {
        "status": "saved",
        "reason": "LinkedIn didn't accept an answer: Enter a whole number between 0 and 99",
    }
    assert page.evaluate("clicked").count("next1") == 1 and page.evaluate("savedDraft")
    assert any(
        m["type"] == "issue" and m["data"]["kind"] == "linkedin_easy_apply_not_accepted"
        for m in page.evaluate("sent")
    )


def test_easy_apply_saves_when_next_does_nothing_instead_of_pressing_it_15_times(page):
    _linkedin_job_page(page, "claude")
    page.evaluate("stuck = true")
    result = page.evaluate(f"jsLinkedInTest.applyInline({JOB}, {{}})")
    assert result == {"status": "saved", "reason": "Next didn't move on (LinkedIn showed no error)"}
    assert page.evaluate("clicked").count("next1") == 1


def test_linkedin_number_boxes_are_sent_as_number_fields(page):
    page.set_content(
        '<label for="a">Years with Go</label><input id="a" inputmode="numeric">'
        '<label for="b">Notice period</label><input id="b" type="text">'
        '<label for="c-numeric">Salary</label><input id="c-numeric">'
    )
    page.add_script_tag(content=LINKEDIN_STUB)
    page.add_script_tag(path=str(ROOT / "extension" / "filler.js"))
    assert page.evaluate("jsFiller.controls().map((c) => c.type)") == ["number", "text", "number"]


def test_linkedins_2026_job_page_and_easy_apply_dialog_are_recognised(page):
    # A real LinkedIn job page with Easy Apply open: no named classes, a native <dialog>.
    # Every job page used to count as "page didn't look like a job" here.
    html = (ROOT / "tests/fixtures/forms/linkedin_job_2026_layout.html").read_text()
    page.route(
        "https://www.linkedin.com/**", lambda r: r.fulfill(body=html, content_type="text/html")
    )
    page.goto("https://www.linkedin.com/jobs/view/4489095329/")
    page.add_script_tag(
        content=LINKEDIN_STUB
        + "\nchrome.runtime.onMessage = { addListener() {} };\nglobalThis.jsLinkedInPace = 0.01;"
    )
    for f in ("filler.js", "sources/linkedin.js"):
        page.add_script_tag(path=str(ROOT / "extension" / f))
    got = page.evaluate("""() => { const t = jsLinkedInTest, d = t.dialog();
      return { top: !!t.topCard(), easy: t.easyButtons().length, dialog: d && d.tagName,
               fields: jsFiller.controls(d).map((c) => c.label),
               next: [...d.querySelectorAll('button')].some((b) => b.innerText.trim() === 'Next') }; }""")
    assert got == {
        "top": True,
        "easy": 1,
        "dialog": "DIALOG",
        "next": True,
        "fields": [
            "First name",
            "Last name",
            "Phone country code",
            "Mobile phone number",
            "Email address",
        ],
    }


def test_under_10_applicants_is_clicked_on_in_all_filters_and_left_on(page):
    _linkedin(page, "linkedin_search_results.html")
    res = page.evaluate("jsLinkedInTest.fewApplicants()")
    assert res["on"] and res["clicked"] and "f_EA=true" in res["url"]
    assert page.evaluate("document.getElementById('few').checked")
    events = page.evaluate("filterEvents")
    assert events[:2] == ["move:all-filters", "click:all-filters"]  # the pointer goes there first
    assert events[2:] == ["click:few", "click:show-results"]
    # Already on: it's not clicked off again.
    page.evaluate("filterEvents.length = 0")
    res = page.evaluate("jsLinkedInTest.fewApplicants()")
    assert (
        res["on"] and not res["clicked"] and page.evaluate("document.getElementById('few').checked")
    )
    assert "click:few" not in page.evaluate("filterEvents")


def test_contract_only_is_ticked_in_all_filters_with_under_10_applicants(page):
    _linkedin(page, "linkedin_search_results.html")
    res = page.evaluate("jsLinkedInTest.allFilters({ few: true, contract: true })")
    assert res["on"] and res["clicked"]
    assert page.evaluate(
        "document.getElementById('few').checked && document.getElementById('jt-contract').checked"
    )
    assert not page.evaluate("document.getElementById('jt-full').checked")
    events = page.evaluate("filterEvents")
    assert events == [
        "move:all-filters",
        "click:all-filters",
        "click:few",
        "click:contract",
        "click:show-results",
    ]
    # Contract alone, already on: nothing clicked off, and a card's "Contract" text is never clicked.
    page.evaluate("filterEvents.length = 0")
    res = page.evaluate("jsLinkedInTest.allFilters({ contract: true })")
    assert (
        res["on"]
        and not res["clicked"]
        and page.evaluate("document.getElementById('jt-contract').checked")
    )
    assert "click:card-contract" not in page.evaluate("filterEvents")


def test_contract_missing_from_all_filters_is_reported_not_ignored(page):
    _linkedin(page, "linkedin_search_results.html")
    page.evaluate(
        "document.getElementById('jt-contract').parentElement.parentElement.parentElement.remove()"
    )
    res = page.evaluate("jsLinkedInTest.allFilters({ contract: true })")
    assert res == {"missing": True}
    assert any(
        m["type"] == "issue" and m["data"]["kind"] == "linkedin_contract"
        for m in page.evaluate("sent")
    )
    # The panel was left open. It's closed with its Close button (Escape doesn't close it).
    assert page.evaluate("filterEvents").count("click:close") == 1
    assert page.evaluate("document.getElementById('filters-panel').hidden")


def test_pilot_budget_stops_claude_calls_on_bot_checks_unchanged_pages_and_after_six_calls(
    tmp_path,
):
    """A Cloudflare page that reloaded itself got 419 Claude calls. The budget lives in the
    service worker per job, so reloads don't reset it (Claude is stubbed; time is faked)."""
    with playwright.sync_playwright() as p:
        ext = str(ROOT / "extension")
        try:
            ctx = p.chromium.launch_persistent_context(
                str(tmp_path),
                channel="chromium",
                headless=True,
                args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            )
        except Exception as e:
            pytest.skip(f"Playwright Chromium not installed: {e}")
        sw = (
            ctx.service_workers[0]
            if ctx.service_workers
            else ctx.wait_for_event("serviceworker", timeout=15000)
        )
        out = sw.evaluate("""async () => {
          await chrome.storage.local.clear(); await chrome.storage.session.clear();
          let t = 1e12, claude = 0, reply = "wait";
          Date.now = () => t;
          const reports = [];
          api = async (path, init) => path === "/pilot/outcome" ? (reports.push(JSON.parse(init.body)), {})
            : { json: async () => (claude++, { action: reply, reason: "stub", ...(reply === "click" ? { index: 0 } : {}) }) };
          const tab = { id: 1, active: false };
          await saveRunnerTabs({ 1: { id: "a" }, 2: { id: "b" }, 3: { id: "c" } });
          const cf = { url: "https://careers.leidos.com/jobs/1", title: "Just a moment...", html: "<div>Verification successful</div>", candidates: [] };
          const look = (data, id) => pilotStep(data, { id, active: false });
          // 1. A bot check page, looked at every 10 s for 10 minutes (reloads change nothing here).
          const bot = [];
          for (let i = 0; i < 60; i++) { bot.push((await look(cf, 1)).action); t += 10000; }
          const botClaude = claude;
          // 2. One page that never changes: Claude says wait once, then it's answered here.
          const page = { url: "https://jobs.example.com/2", title: "Job", html: "<a>Apply</a>", candidates: [{ tag: "a", text: "Apply", i: 0 }] };
          const same = [];
          for (let i = 0; i < 12; i++) { same.push((await look(page, 2)).action); t += 10000; }
          const sameClaude = claude - botClaude;
          // 3. A page that changes every look: 6 Claude calls, then it stops.
          const before = claude, moving = [];
          reply = "click";
          for (let i = 0; i < 10; i++) { moving.push((await look({ ...page, url: `https://jobs.example.com/3?p=${i}` }, 3)).action); t += 10000; }
          // The job ends without a form: its steps go to the tracker once.
          await pilotReport("c", false); await pilotReport("c", false); await pilotReport("zzz", true);
          return { bot, botClaude, same, sameClaude, moving, movingClaude: claude - before, reports };
        }""")
        assert out["botClaude"] == 0
        assert out["bot"][:12] == ["wait"] * 12 and out["bot"][-1] == "none"
        assert out["sameClaude"] == 1 and out["same"][0] == "wait" and out["same"][-1] == "none"
        assert (
            out["movingClaude"] == 6
            and out["moving"][:6] == ["click"] * 6
            and out["moving"][6:] == ["none"] * 4
        )
        (rep,) = out["reports"]
        assert rep["job_id"] == "c" and rep["reached_form"] is False and "6 times" in rep["reason"]
        assert (
            len(rep["steps"]) == 10
            and [x["local"] for x in rep["steps"]] == [False] * 6 + [True] * 4
        )
        assert rep["steps"][0]["text"] == "Apply" and rep["steps"][0]["url"].endswith("p=0")
        ctx.close()


def test_scheduled_start_once_or_daily_with_a_random_delay(tmp_path):
    """The popup's schedule (runner.js): a past one-time start is refused; at the time the runner
    starts; a daily one plans the next day; a start Chrome missed by over 2 hours is skipped."""
    with playwright.sync_playwright() as p:
        ext = str(ROOT / "extension")
        try:
            ctx = p.chromium.launch_persistent_context(
                str(tmp_path),
                channel="chromium",
                headless=True,
                args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            )
        except Exception as e:
            pytest.skip(f"Playwright Chromium not installed: {e}")
        sw = (
            ctx.service_workers[0]
            if ctx.service_workers
            else ctx.wait_for_event("serviceworker", timeout=15000)
        )
        out = sw.evaluate("""async () => {
          await chrome.storage.local.clear();
          tick = async () => {};  // no real searching
          const H = 3600e3, now = Date.now();
          const past = await runnerMessage({ type: "runner", action: "setSchedule", at: now - H, jitter: 30, daily: false }, {});
          const daily = (await runnerMessage({ type: "runner", action: "setSchedule", at: now - H, jitter: 30, daily: true }, {})).schedule;
          const alarm = await chrome.alarms.get("runnerSchedule");
          // The time comes: it starts and plans the next day.
          const realNow = Date.now;
          Date.now = () => daily.nextAt + 60e3;
          await scheduledStart();
          const started = (await runnerState()).running;
          const after = await runnerSchedule();
          // Stopped, and the next one fires 3 hours late: skipped, the day after is planned.
          await stopRunner();
          Date.now = () => after.nextAt + 3 * H;
          await scheduledStart();
          const skipped = { running: (await runnerState()).running, ...(await runnerSchedule()) };
          // One-time: started, then nothing more planned.
          Date.now = realNow;
          const once = (await runnerMessage({ type: "runner", action: "setSchedule", at: Date.now() + H, jitter: 0, daily: false }, {})).schedule;
          Date.now = () => once.nextAt;
          await scheduledStart();
          const onceAfter = { running: (await runnerState()).running, ...(await runnerSchedule()) };
          Date.now = realNow;
          await runnerMessage({ type: "runner", action: "clearSchedule" }, {});
          return { past, daily, now, alarm: alarm?.scheduledTime, started, after, skipped, once, onceAfter,
                   cleared: (await runnerSchedule()) === null && !(await chrome.alarms.get("runnerSchedule")) };
        }""")
        H = 3600e3
        assert "already passed" in out["past"]["error"]
        d = out["daily"]
        # tomorrow, 0-30 min late
        assert out["now"] + 23 * H - 1000 <= d["nextAt"] <= out["now"] + 23 * H + 30 * 60e3 + 1000
        assert out["alarm"] == d["nextAt"]
        assert out["started"] and out["after"]["last"]["result"] == "Started on schedule."
        assert 24 * H - 30 * 60e3 <= out["after"]["nextAt"] - d["nextAt"] <= 24 * H + 30 * 60e3
        assert not out["skipped"]["running"] and "Skipped" in out["skipped"]["last"]["result"]
        assert out["skipped"]["nextAt"] > out["after"]["nextAt"]
        assert out["once"]["nextAt"] == out["once"]["at"]
        assert out["onceAfter"]["running"] and out["onceAfter"]["nextAt"] is None
        assert out["cleared"]
        ctx.close()


def test_popup_schedule_errors_are_marked_and_focused_and_clear_moves_focus(tmp_path):
    with playwright.sync_playwright() as p:
        ext = str(ROOT / "extension")
        try:
            ctx = p.chromium.launch_persistent_context(
                str(tmp_path),
                channel="chromium",
                headless=True,
                args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            )
        except Exception as e:
            pytest.skip(f"Playwright Chromium not installed: {e}")
        sw = (
            ctx.service_workers[0]
            if ctx.service_workers
            else ctx.wait_for_event("serviceworker", timeout=15000)
        )
        sw.evaluate("async () => { await chrome.storage.local.clear(); tick = async () => {}; }")
        ext_id = sw.url.split("/")[2]
        popup = ctx.new_page()
        popup.goto(f"chrome-extension://{ext_id}/popup.html")
        popup.click("#tab-schedule")  # The schedule has its own tab
        popup.locator("#schedule-status", has_text="No automatic start set").wait_for()
        # Nothing entered: the date field is marked, explained and focused.
        popup.click("#schedule-save")
        popup.locator("#schedule-at-error", has_text="Enter the date and time").wait_for()
        assert popup.get_attribute("#schedule-at", "aria-invalid") == "true"
        assert popup.evaluate("document.activeElement.id") == "schedule-at"
        # A past one-time start: refused, by the runner.
        popup.fill("#schedule-at", "2020-01-01T06:00")
        popup.click("#schedule-save")
        popup.locator("#schedule-at-error", has_text="already passed").wait_for()
        # The same time every day: saved, with the next start shown.
        popup.check("#schedule-daily")
        popup.fill("#schedule-jitter", "30")
        popup.click("#schedule-save")
        popup.locator("#schedule-status", has_text="Next automatic start").wait_for()
        assert popup.get_attribute("#schedule-at", "aria-invalid") is None and popup.is_hidden(
            "#schedule-at-error"
        )
        assert "Repeats every day" in popup.inner_text("#schedule-status")
        # Clear: the button goes, focus moves to Save.
        popup.click("#schedule-clear")
        popup.locator("#schedule-status", has_text="Schedule cleared").wait_for()
        assert (
            popup.is_hidden("#schedule-clear")
            and popup.evaluate("document.activeElement.id") == "schedule-save"
        )
        assert sw.evaluate("async () => (await runnerSchedule()) === null")
        ctx.close()


def test_an_empty_label_falls_back_to_the_question_text_near_the_field(page):
    """Talent.fullstack.com's <label>s held only a zero-width space; the question is beside it."""
    page.set_content(
        '<div><p>Current company</p><label for="c">\u200b</label><input id="c" type="text"></div>'
        '<div><label for="y">&#8203;</label><input id="y" type="text" placeholder="Years of experience"></div>'
    )
    page.add_script_tag(content=LINKEDIN_STUB)
    page.add_script_tag(path=str(ROOT / "extension" / "filler.js"))
    labels = page.evaluate("jsFiller.controls().map((c) => c.label)")
    assert labels[0].startswith("Current company") and "\u200b" not in labels[0]
    assert labels[1] == "Years of experience"


CHIP = "[...document.querySelectorAll('[data-js-filler]')].find((e) => e.shadowRoot).shadowRoot"


def test_a_us_only_job_shows_a_lasting_heads_up_announced_once():
    # Flagged with the job's own sentence, never skipped; the form fills as usual.
    flag = {
        "level": "strong",
        "quote": "You must reside in the United States.",
        "source": "description",
    }
    with playwright.sync_playwright() as p:
        browser, page = open_form(p, f"globalThis.usOnly = {json.dumps(flag)};")
        try:
            page.wait_for_function(
                "document.querySelectorAll('div[data-js-filler][id]').length >= 7", timeout=10000
            )
            page.wait_for_timeout(300)
            got = page.evaluate(f"""() => {{ const r = {CHIP}; const w = r.querySelector('.warn');
              return {{ warn: w.textContent, hidden: w.hidden, live: r.querySelector('[role=status]').textContent,
                        inLive: w.parentElement.querySelector('[role=status]') !== null && !w.matches('[role=status] *') }}; }}""")
            assert (
                got["warn"]
                == "Heads-up: this job may be US-only: “You must reside in the United States.”"
                and not got["hidden"]
            )
            # One announcement: the heads-up with the fill result joined, not dropped by it.
            assert (
                got["live"].startswith("Job Tracker: Heads-up: this job may be US-only")
                and "filled 6 questions" in got["live"]
            )
            assert got["inLive"]  # the lasting line itself is not a live region
            page.evaluate("jsFiller.status('waiting for you to submit.')")
            page.wait_for_timeout(2900)  # after the hold
            after = page.evaluate(
                f"() => {{ const r = {CHIP}; return [r.querySelector('.warn').hidden, r.querySelector('.warn').getAttribute('aria-hidden'), r.querySelector('[role=status]').textContent]; }}"
            )
            assert after == [
                False,
                None,
                "Job Tracker: waiting for you to submit.",
            ]  # still shown, read normally now
            assert page.evaluate("document.querySelector('#why').value") and not page.evaluate(
                "submitted"
            )
        finally:
            browser.close()


def test_easy_apply_inline_saves_a_draft_for_a_us_only_job(page):
    _linkedin_job_page(page, "claude")
    page.evaluate(
        "globalThis.usOnly = {level: 'form', quote: 'Are you legally authorized to work in the United States?', source: 'form'}"
    )
    result = page.evaluate(f"jsLinkedInTest.applyInline({JOB}, {{}})")
    assert result == {
        "status": "saved",
        "reason": 'may be US-only: "Are you legally authorized to work in the United States?"',
    }
    assert page.evaluate("savedDraft") and not page.evaluate("submitted")


def test_easy_apply_inline_submits_when_the_us_hint_is_weak(page):
    _linkedin_job_page(page, "claude")
    page.evaluate(
        "globalThis.usOnly = {level: 'weak', quote: 'Remote (US)', source: 'description'}"
    )
    assert page.evaluate(f"jsLinkedInTest.applyInline({JOB}, {{}})") == {"status": "submitted"}


PROFILE_HTML = """<html><head><title>Asha Rao | LinkedIn</title></head><body><main>
<section><div id="about"></div><h2><span aria-hidden="true">About</span></h2>
<div class="inline-show-more-text"><span aria-hidden="true">I build voice agents for clinics.</span></div></section>
</main></body></html>"""
CONTACT_HTML = """<html><body><div role="dialog"><h2>Contact info</h2>
<section><h3>Email</h3><a href="mailto:asha@voxly.ai">asha@voxly.ai</a></section>
<section><h3>Phone</h3><ul><li><span>+1 415 555 0100</span> <span>(Mobile)</span></li></ul></section>
<section><h3>Website</h3><a href="https://www.linkedin.com/redir/redirect?url=https%3A%2F%2Fasha.dev&urlhash=x">asha.dev</a></section>
<section><h3>Your Profile</h3><a href="https://www.linkedin.com/in/asharao">linkedin.com/in/asharao</a></section>
</div></body></html>"""


def test_extension_reads_a_founders_linkedin_profile_and_contact_info(tmp_path):
    """Leads: a profile from GET /leads/linkedin/next is opened in a background tab, About
    and the Contact info overlay are read, the tab closes, and the result goes to the tracker."""
    with playwright.sync_playwright() as p:
        ext = str(ROOT / "extension")
        try:
            ctx = p.chromium.launch_persistent_context(
                str(tmp_path),
                channel="chromium",
                headless=True,
                args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            )
        except Exception as e:
            pytest.skip(f"Playwright Chromium not installed: {e}")
        loaded = []

        def route(r):
            loaded.append(r.request.url)
            body = CONTACT_HTML if "overlay/contact-info" in r.request.url else PROFILE_HTML
            r.fulfill(body=body, content_type="text/html")

        ctx.route("https://www.linkedin.com/**", route)
        sw = (
            ctx.service_workers[0]
            if ctx.service_workers
            else ctx.wait_for_event("serviceworker", timeout=15000)
        )
        assert sw.evaluate("typeof profileTick") == "function"
        out = sw.evaluate("""async () => {
          calls = [];
          let handed = false;
          api = async (path, opts) => {
            calls.push([path, opts?.body ? JSON.parse(opts.body) : null]);
            if (path === "/leads/linkedin/next") {
              const job = handed ? { person_id: null } : { person_id: 7, url: "https://www.linkedin.com/in/asharao/", name: "Asha Rao", company: "Voxly" };
              handed = true;
              return { json: async () => job };
            }
            return { json: async () => ({ ok: true }) };
          };
          await chrome.storage.local.clear();
          globalThis.jsRunnerPace = 0.01;
          const before = (await chrome.tabs.query({})).length;
          await profileTick();
          const st = await profileState();
          return { calls, tabsLeft: (await chrome.tabs.query({})).length - before, st };
        }""")
        result = [b for path, b in out["calls"] if path == "/leads/linkedin/result"][0]
        assert result == {
            "person_id": 7,
            "ok": True,
            "about": "I build voice agents for clinics.",
            "emails": ["asha@voxly.ai"],
            "phones": ["+1 415 555 0100"],
            "websites": ["https://asha.dev"],
        }
        assert loaded == [
            "https://www.linkedin.com/in/asharao/",
            "https://www.linkedin.com/in/asharao/overlay/contact-info/",
        ]
        assert out["tabsLeft"] == 0  # the profile tab was closed
        assert out["st"]["readToday"] == 1 and out["st"]["burstLeft"] >= 0

        # The job runner about to act: the profile reader waits its turn and opens nothing.
        loaded.clear()
        waited = sw.evaluate("""async () => {
          await chrome.storage.local.set({ jsRunner: { running: true, nextAt: Date.now() + 10000 } });
          await profileTick();
          return (await profileState()).note;
        }""")
        assert waited.startswith("Waiting for the job runner") and loaded == []
        ctx.close()


def test_easy_apply_only_mode_defers_company_site_jobs_and_opens_them_first_when_off(tmp_path):
    """Easy Apply only: Easy Apply jobs are applied to in the search tab, back to back;
    company-site jobs are read but kept (deferred) with their link, never opened. With the mode
    off, the deferred ones are the first company-site jobs opened."""
    with playwright.sync_playwright() as p:
        ext = str(ROOT / "extension")
        try:
            ctx = p.chromium.launch_persistent_context(
                str(tmp_path),
                channel="chromium",
                headless=True,
                args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            )
        except Exception as e:
            pytest.skip(f"Playwright Chromium not installed: {e}")
        ctx.route(
            "https://www.linkedin.com/**",
            lambda r: r.fulfill(body="<html><body>job</body></html>", content_type="text/html"),
        )
        sw = (
            ctx.service_workers[0]
            if ctx.service_workers
            else ctx.wait_for_event("serviceworker", timeout=15000)
        )
        got = sw.evaluate("""async () => {
          const applied = [], calls = [];
          let windows = 0;
          chrome.windows.create = async () => (windows++, { tabs: [{ id: -1, windowId: -1 }] });
          chrome.tabs.sendMessage = async (_tab, msg) => {
            if (msg.type === "companyLink") return { url: "https://jobs.lever.co/acme/" + msg.id };
            if (msg.type === "applyInline") return (applied.push(msg.job.id), { status: "submitted" });
            return { cards: [] };
          };
          const deferredRows = [{ id: "linkedin:2", url: "https://www.linkedin.com/jobs/view/2/", apply_url: "https://jobs.lever.co/acme/2" }];
          api = async (path, opts) => (calls.push([path, opts?.body ? JSON.parse(opts.body) : null]),
            { json: async () => ({ jobs: path.startsWith("/jobs/deferred") ? deferredRows.splice(0, 1) : [] }) });
          const filters = await runnerMessage({ type: "runner", action: "setFilters", location: "United States", workplace: ["Remote"], easyOnly: true }, {});
          const tab = await chrome.tabs.create({ url: "https://www.linkedin.com/jobs/search-results/?keywords=x" });
          await chrome.storage.local.set({ jsRunner: { running: true } });
          const cfg = { easy_apply: "fill", easy_apply_daily_cap: 5, gap_seconds: [0, 0], burst: [3, 3], break_minutes: [5, 5], easyOnly: true };
          const st = { ...(await runnerState()), running: true, searchTabId: tab.id, queue: [], openedToday: 0, burstLeft: 0,
                       searchPageUrl: "https://www.linkedin.com/jobs/search-results/?keywords=x",
                       pending: [{ id: "linkedin:2", url: "https://www.linkedin.com/jobs/view/2/" },
                                 { id: "linkedin:9", url: "https://www.linkedin.com/jobs/view/9/", easy_apply: true }] };
          await easyOnlyTick(st, cfg);
          const easyOnly = { applied: [...applied], queue: st.queue.length, windows, note: st.note,
                             defers: calls.filter(([p]) => p === "/jobs/defer").map(([, b]) => b) };
          // Mode off: the deferred job is the next company-site job, before any search.
          const next = await nextJob({ ...st, queue: [], pending: [] }, { ...cfg, easyOnly: false });
          return { filters, easyOnly, next: next.job && [next.job.id, next.job.apply_url], searched: next.searched };
        }""")
        assert (
            got["easyOnly"]["applied"] == ["linkedin:9"]
            and got["easyOnly"]["windows"] == 0
            and got["easyOnly"]["queue"] == 0
        )
        assert got["easyOnly"]["defers"] == [
            {"id": "linkedin:2", "apply_url": "https://jobs.lever.co/acme/2"}
        ]
        assert got["filters"]["easyOnly"] is True
        assert "Easy Apply only" in got["easyOnly"]["note"]
        assert (
            got["next"] == ["linkedin:2", "https://jobs.lever.co/acme/2"]
            and got["searched"] is False
        )
        ctx.close()


def test_ats_loop_opens_queued_jobs_without_bursts_and_skips_refused_ones(tmp_path):
    """ATS board jobs: their own loop, not paused by LinkedIn's breaks. A job the tracker
    refuses at claim (applied, or already open from LinkedIn) is not opened; with ATS off, nothing is."""
    with playwright.sync_playwright() as p:
        ext = str(ROOT / "extension")
        try:
            ctx = p.chromium.launch_persistent_context(
                str(tmp_path),
                channel="chromium",
                headless=True,
                args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            )
        except Exception as e:
            pytest.skip(f"Playwright Chromium not installed: {e}")
        ctx.route(
            "https://jobs.example.com/**",
            lambda r: r.fulfill(body="<title>Job</title><p>Apply</p>", content_type="text/html"),
        )
        sw = (
            ctx.service_workers[0]
            if ctx.service_workers
            else ctx.wait_for_event("serviceworker", timeout=15000)
        )
        res = sw.evaluate("""async () => {
          globalThis.atsCfg = { searches: ["x"], max_fill_windows: 3, ats: { enabled: true, daily_cap: 150, gap_seconds: [5, 5] } };
          globalThis.refuse = new Set(["ats:greenhouse:2"]);
          globalThis.queue = ["ats:greenhouse:1", "ats:greenhouse:2"];
          calls = [];
          api = async (path, opts) => {
            const body = opts?.body ? JSON.parse(opts.body) : null;
            calls.push(path);
            let out = {};
            if (path === "/runner/config") out = atsCfg;
            else if (path.startsWith("/jobs/ats/next")) out = { opened_today: 0, jobs: queue.length ? [{ id: queue[0], url: "https://jobs.example.com/" + queue[0], company: "Acme" }] : [] };
            else if (path === "/jobs/claim") { queue.shift(); out = refuse.has(body.id) ? { ok: false, reason: "already applied" } : { ok: true }; }
            return { json: async () => out };
          };
          await chrome.storage.local.clear();
          await chrome.storage.local.set({ jsRunner: { running: true, breakUntil: Date.now() + 600000, easyBreak: true } }); // LinkedIn on a break
          await atsTick();
          const first = Object.values(await runnerTabs()).map((j) => j.id);
          await atsTick(); // the refused one
          const second = Object.values(await runnerTabs()).map((j) => j.id);
          atsCfg.ats.enabled = false;
          queue.push("ats:greenhouse:3");
          await atsTick();
          const third = Object.values(await runnerTabs()).map((j) => j.id);
          const alarm = await chrome.alarms.get("runnerAts");
          return { first, second, third, alarmSet: !!alarm };
        }""")
        assert res["first"] == ["ats:greenhouse:1"]
        assert res["second"] == ["ats:greenhouse:1"]
        assert res["third"] == ["ats:greenhouse:1"] and res["alarmSet"]
        ctx.close()


def test_open_job_tabs_cap_counts_waiting_tabs_not_closed_ones(tmp_path):
    """The system crashed with ~30 job tabs open, because
    max_fill_windows only counts forms still filling. max_open_jobs counts every open job tab, filled ones
    waiting for Submit too, for LinkedIn and ATS. An entry whose tab is gone (closed, or a Chrome crash) doesn't count."""
    with playwright.sync_playwright() as p:
        ext = str(ROOT / "extension")
        try:
            ctx = p.chromium.launch_persistent_context(
                str(tmp_path),
                channel="chromium",
                headless=True,
                args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            )
        except Exception as e:
            pytest.skip(f"Playwright Chromium not installed: {e}")
        ctx.route(
            "https://jobs.example.com/**",
            lambda r: r.fulfill(body="<title>Job</title><p>Apply</p>", content_type="text/html"),
        )
        sw = (
            ctx.service_workers[0]
            if ctx.service_workers
            else ctx.wait_for_event("serviceworker", timeout=15000)
        )
        res = sw.evaluate("""async () => {
          globalThis.atsCfg = { searches: ["x"], max_fill_windows: 5, max_open_jobs: 2, ats: { enabled: true, daily_cap: 150, gap_seconds: [5, 5] } };
          globalThis.queue = ["ats:greenhouse:9"];
          globalThis.full = [];
          api = async (path, opts) => {
            let out = {};
            if (path === "/runner/tabs_full") full.push(JSON.parse(opts.body));
            if (path === "/runner/config") out = atsCfg;
            else if (path.startsWith("/jobs/ats/next")) out = { opened_today: 0, jobs: queue.length ? [{ id: queue[0], url: "https://jobs.example.com/" + queue[0], company: "Acme" }] : [] };
            else if (path === "/jobs/claim") { queue.shift(); out = { ok: true }; }
            return { json: async () => out };
          };
          await chrome.storage.local.clear();
          await chrome.storage.local.set({ jsRunner: { running: true } });
          // Two filled forms waiting for Submit (no child window: they count only toward max_open_jobs), plus a stale entry.
          const a = await chrome.tabs.create({ url: "https://jobs.example.com/a" });
          const b = await chrome.tabs.create({ url: "https://jobs.example.com/b" });
          await chrome.storage.local.set({ jsRunnerTabs: { [a.id]: { id: "w1" }, [b.id]: { id: "w2" }, 999999: { id: "gone" } } });
          const counted = await openJobTabs();
          await atsTick();
          await atsTick(); // still full: no second Slack note
          const blocked = Object.values(await runnerTabs()).map((j) => j.id).sort();
          await chrome.tabs.remove(b.id);
          await new Promise((r) => setTimeout(r, 300));
          await atsTick();
          const after = Object.values(await runnerTabs()).map((j) => j.id).sort();
          return { counted, blocked, after, full };
        }""")
        assert res["counted"] == 2
        assert "ats:greenhouse:9" not in res["blocked"]
        assert "ats:greenhouse:9" in res["after"]
        assert res["full"] == [{"open": 2, "cap": 2}]
        ctx.close()


def test_popup_tabs_and_layout_switch(tmp_path):
    """The tabbed popup. Arrow keys move between tabs and show their panel, the Runner tab says
    whether it runs, the last tab opens next time, and the classic layout is one click away and back."""
    with playwright.sync_playwright() as p:
        ext = str(ROOT / "extension")
        try:
            ctx = p.chromium.launch_persistent_context(
                str(tmp_path),
                channel="chromium",
                headless=True,
                args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            )
        except Exception as e:
            pytest.skip(f"Playwright Chromium not installed: {e}")
        sw = (
            ctx.service_workers[0]
            if ctx.service_workers
            else ctx.wait_for_event("serviceworker", timeout=15000)
        )
        ext_id = sw.url.split("/")[2]
        popup = ctx.new_page()
        url = f"chrome-extension://{ext_id}/popup.html"
        popup.goto(url)
        selected = lambda: popup.evaluate(
            "document.querySelector('[role=tab][aria-selected=true]').id"
        )
        popup.locator("#runner-tab-state", has_text="stopped").wait_for(state="attached")
        assert selected() == "tab-page" and popup.is_hidden("#panel-runner")
        popup.focus("#tab-page")
        popup.keyboard.press("ArrowRight")
        assert (
            selected() == "tab-runner"
            and popup.is_visible("#panel-runner")
            and popup.is_hidden("#panel-page")
        )
        popup.keyboard.press("End")
        assert selected() == "tab-schedule"
        popup.keyboard.press("ArrowRight")  # wraps
        assert selected() == "tab-page"
        popup.keyboard.press("ArrowLeft")
        popup.goto(url)
        assert selected() == "tab-schedule"
        popup.click("text=Switch to the classic layout")
        popup.wait_for_url("**/popup-classic.html")
        popup.goto(url)
        popup.wait_for_url("**/popup-classic.html")  # the choice sticks
        popup.click("text=Switch to the new layout")
        popup.wait_for_url("**/popup.html")
        popup.goto(url)
        assert popup.url.endswith("/popup.html") and popup.locator("[role=tablist]").count() == 1
        ctx.close()


def test_popup_says_how_many_easy_apply_and_company_site_jobs_were_applied_to_today(tmp_path):
    """An "Applied today" line under the header, in both layouts; hidden while the tracker is offline."""
    with playwright.sync_playwright() as p:
        ext = str(ROOT / "extension")
        try:
            ctx = p.chromium.launch_persistent_context(
                str(tmp_path),
                channel="chromium",
                headless=True,
                args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            )
        except Exception as e:
            pytest.skip(f"Playwright Chromium not installed: {e}")
        ctx.route("http://127.0.0.1:8765/health", lambda r: r.fulfill(json={"ok": True}))
        ctx.route(
            "http://127.0.0.1:8765/applications/today",
            lambda r: r.fulfill(json={"easy": 2, "other": 1}),
        )
        sw = (
            ctx.service_workers[0]
            if ctx.service_workers
            else ctx.wait_for_event("serviceworker", timeout=15000)
        )
        ext_id = sw.url.split("/")[2]
        popup = ctx.new_page()
        for page in ("popup.html", "popup-classic.html"):
            popup.goto(f"chrome-extension://{ext_id}/{page}")
            line = popup.locator("#applied-today")
            line.wait_for(state="visible")
            assert line.inner_text() == "Applied today: 2 Easy Apply, 1 company site."
        popup.screenshot(path=str(tmp_path / "classic.png"))
        ctx.unroute("http://127.0.0.1:8765/applications/today")
        ctx.route("http://127.0.0.1:8765/applications/today", lambda r: r.abort())
        popup.goto(f"chrome-extension://{ext_id}/popup-classic.html")
        popup.wait_for_timeout(500)
        assert popup.is_hidden("#applied-today")
        ctx.close()

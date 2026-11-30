"""Startup leads: YC source, contacts, remote indicator, GitHub, Qwen agent, scores, Sonnet
rank, contacted marking, the nightly schedule and the dashboard data."""

import html
import json
from datetime import UTC, date, datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

from jobsearch import db
from jobsearch.leads import agent, contacts, dashboard, pipeline, rank, remote, score, store
from jobsearch.leads.github import founder_emails, login_of
from jobsearch.leads.sources import yc
from jobsearch.leads.web import Web, blocked_reason, html_to_text
from jobsearch.llm import OllamaLLM


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "t.db")


YC_ITEM = {
    "slug": "voxly",
    "name": "Voxly",
    "website": "https://www.voxly.ai",
    "status": "Active",
    "isHiring": True,
    "batch": "Summer 2026",
    "one_liner": "Voice agents for clinics",
    "long_description": "We build voice AI.",
    "team_size": 6,
    "all_locations": "San Francisco",
    "tags": ["AI", "Voice"],
    "industries": ["B2B"],
    "url": "https://www.ycombinator.com/companies/voxly",
}

PROPS = {
    "company": {
        "founders": [
            {
                "full_name": "Asha Rao",
                "title": "CEO",
                "founder_bio": "Ex-Google",
                "linkedin_url": "https://www.linkedin.com/in/asharao/",
                "twitter_url": "https://x.com/asha",
                "is_active": True,
            },
            {
                "full_name": "Ben Ortiz",
                "title": "CTO",
                "founder_bio": "",
                "linkedin_url": "",
                "twitter_url": None,
                "is_active": True,
            },
            {"full_name": "Gone Person", "title": "Founder", "is_active": False},
        ],
        "github_url": "https://github.com/voxly",
        "linkedin_url": "https://www.linkedin.com/company/voxly",
        "location": "SF",
    },
    "jobPostings": [
        {
            "title": "Backend Engineer",
            "url": "/companies/voxly/jobs/1-backend",
            "location": "Remote",
            "visa": "Will sponsor",
            "salaryRange": "$150K",
            "roleSpecificType": "Backend",
        }
    ],
    "newsItems": [
        {"title": "Voxly raises $4M", "url": "https://tc.example/voxly", "date": "2026-09-01"}
    ],
}


def add_lead(conn, **over) -> int:
    rec = yc.record({**YC_ITEM, **over})
    lead_id, _ = store.upsert_company(conn, rec)
    return lead_id


# --- source ------------------------------------------------------------------------------


def test_batch_dates_and_scope():
    assert yc.batch_date("Winter 2026") == date(2026, 1, 1)
    assert yc.batch_date("Fall 2025") == date(2025, 9, 1)
    assert yc.batch_date("S23") == date(2023, 6, 1)
    today = date(2026, 11, 17)
    assert yc.in_scope(YC_ITEM, 3, today)
    assert not yc.in_scope({**YC_ITEM, "batch": "Summer 2021"}, 3, today)
    assert not yc.in_scope({**YC_ITEM, "status": "Inactive"}, 3, today)
    assert not yc.in_scope({**YC_ITEM, "isHiring": False}, 3, today)
    assert yc.in_scope({**YC_ITEM, "isHiring": False}, 3, today, hiring_only=False)


def test_yc_page_is_read_into_people_jobs_and_news(conn):
    lead_id = add_lead(conn)
    page = f'<div id="app" data-page="{html.escape(json.dumps({"props": PROPS}))}"></div>'

    class FakeWeb:
        def raw(self, url, accept_json=False):
            return NS(status_code=200, text=page)

    yc.YCSource(FakeWeb()).detail(conn, lead_id)
    co = store.lead(conn, lead_id)
    assert [p["name"] for p in co["people"]] == [
        "Asha Rao",
        "Ben Ortiz",
    ]  # inactive founder left out
    assert (
        co["people"][0]["linkedin_status"] == "todo"
        and co["people"][1]["linkedin_status"] == "none"
    )
    assert co["jobs"][0]["url"] == "https://www.ycombinator.com/companies/voxly/jobs/1-backend"
    assert co["news"][0]["title"] == "Voxly raises $4M"
    assert co["links"]["github"] == "https://github.com/voxly" and co["status"] == "detailed"
    assert co["domain"] == "voxly.ai"


# --- contacts ----------------------------------------------------------------------------


def test_emails_and_phones_from_a_page():
    text, links = html_to_text(
        '<p>Write to asha@voxly.ai or hello [at] voxly [dot] ai</p><img src="logo@2x.png">'
        '<a href="mailto:ben@voxly.ai?subject=hi">Ben</a><a href="tel:+1 (415) 555-0100">Call</a>'
        '<script>var x="noreply@voxly.ai"</script><p>user@example.com</p>',
        "https://voxly.ai",
    )
    assert contacts.emails_in(text, links) == ["ben@voxly.ai", "asha@voxly.ai", "hello@voxly.ai"]
    assert contacts.phones_in(text, links) == ["+14155550100"]


def test_email_labels():
    people = [{"id": 1, "name": "Asha Rao"}, {"id": 2, "name": "Ben Ortiz"}]
    assert contacts.label_email("asha@voxly.ai", people, "voxly.ai")[:2] == ("founder", people[0])
    assert contacts.label_email("bortiz@voxly.ai", people, "voxly.ai")[:2] == ("founder", people[1])
    assert contacts.label_email("hello@voxly.ai", people, "voxly.ai")[0] == "generic"
    assert contacts.label_email("sam@voxly.ai", people, "voxly.ai")[0] == "person"


def test_site_pages_stay_on_the_site():
    links = [
        ("About us", "https://voxly.ai/about"),
        ("Team", "https://www.voxly.ai/team#x"),
        ("Blog", "https://voxly.ai/blog"),
        ("Careers", "https://jobs.ashbyhq.com/voxly"),
        ("Contact", "https://voxly.ai/contact"),
    ]
    assert contacts.site_pages("https://voxly.ai", links) == [
        "https://voxly.ai/about",
        "https://www.voxly.ai/team",
        "https://voxly.ai/contact",
    ]


def test_url_guards():
    assert (
        blocked_reason("https://www.linkedin.com/in/x") == "LinkedIn is read only by the extension"
    )
    assert blocked_reason("http://127.0.0.1:8765/leads") == "private address"
    assert blocked_reason("file:///etc/passwd") == "only http(s) URLs"
    assert blocked_reason("http://localhost/") == "local address"


# --- remote indicator --------------------------------------------------------------------


@pytest.mark.parametrize(
    "loc,visa,want",
    [
        ("Remote", "Will sponsor", "unstated"),
        ("San Francisco, CA, US / Remote (US)", "", "us_only"),
        ("Remote", "US citizen/visa only", "us_only"),
        ("Remote (Worldwide)", "", "worldwide"),
        ("Remote (IN; US)", "", "worldwide"),
        ("Bengaluru, KA, IN", "", "worldwide"),
        ("New York, NY, US", "", "not_remote"),
    ],
)
def test_remote_badge(loc, visa, want):
    assert remote.job_badge({"location": loc, "visa": visa})[0] == want


def test_company_badge_takes_the_best_post():
    jobs = [{"location": "NYC"}, {"location": "Remote (US)"}, {"location": "Remote"}]
    assert remote.company_badge(jobs)[0] == "unstated"
    assert remote.company_badge([])[0] == "no_roles"


# --- GitHub ------------------------------------------------------------------------------


def test_github_founder_emails():
    assert (
        login_of("https://github.com/voxly") == "voxly"
        and login_of("github.com/orgs/acme/people") == "acme"
    )
    assert login_of("https://gitlab.com/x") is None
    people = [{"id": 1, "name": "Asha Rao"}, {"id": 2, "name": "Ben Ortiz"}]
    authors = [
        {"name": "Asha Rao", "email": "asha.r@gmail.com", "url": "u1"},
        {"name": "dependabot", "email": "bot@voxly.ai", "url": "u2"},
        {"name": "B", "email": "ben@voxly.ai", "url": "u3"},
    ]
    got = [(a["email"], p["name"]) for a, p in founder_emails(authors, people)]
    assert got == [("asha.r@gmail.com", "Asha Rao"), ("ben@voxly.ai", "Ben Ortiz")]


# --- Qwen agent --------------------------------------------------------------------------


def _call(name, **args):
    return NS(function=NS(name=name, arguments=args))


class ScriptedOllama:
    """Plays back tool calls, then the final JSON."""

    def __init__(self, steps, final):
        self.steps, self.final, self.calls = list(steps), final, []

    def chat(self, model, messages, tools=None, format=None, options=None):
        self.calls.append({"messages": list(messages), "tools": tools, "format": format})
        if format is not None:
            return NS(message=NS(content=json.dumps(self.final), tool_calls=None))
        if self.steps:
            return NS(message=NS(content="", tool_calls=self.steps.pop(0)))
        return NS(message=NS(content="done", tool_calls=None))


def _qwen(steps, final):
    llm = OllamaLLM.__new__(OllamaLLM)
    llm.model, llm.schema_format = "qwen-test", True
    llm.client = ScriptedOllama(steps, final)
    return llm


class FakeWeb:
    def __init__(self, pages, results=()):
        self.pages, self.results, self.fetched = pages, list(results), []

    def search(self, q, n=8, strict=False):
        return self.results

    def page(self, url, use_cache=True):
        if (why := blocked_reason(url)) and "private" not in why:
            from jobsearch.leads.web import Blocked

            raise Blocked(why)
        self.fetched.append(url)
        text, links = html_to_text(self.pages.get(url, ""), url)
        return {
            "url": url,
            "status": 200 if url in self.pages else 404,
            "text": text,
            "links": links,
        }


def test_agent_runs_tools_and_keeps_only_contacts_it_saw(conn):
    lead_id = add_lead(conn)
    store.upsert_person(conn, lead_id, "Asha Rao", title="CEO")
    web = FakeWeb(
        {"https://asha.dev": "<p>Reach me: asha@asharao.dev</p>"},
        [{"title": "Asha Rao", "url": "https://asha.dev", "snippet": "personal site"}],
    )
    llm = _qwen(
        [
            [_call("web_search", query="Asha Rao Voxly")],
            [_call("fetch_url", url="https://asha.dev")],
            [_call("fetch_url", url="https://www.linkedin.com/in/asharao")],
        ],
        {
            "contacts": [
                {
                    "person": "Asha Rao",
                    "kind": "email",
                    "value": "asha@asharao.dev",
                    "source_url": "https://asha.dev",
                },
                {
                    "person": "Asha Rao",
                    "kind": "email",
                    "value": "asha@voxly.ai",
                    "source_url": "https://asha.dev",
                },
            ],
            "notes": "",
        },
    )
    tb = agent.Toolbox(web)
    found, trace = agent.find_contacts(llm, tb, store.lead(conn, lead_id))
    assert [c["value"] for c in found] == ["asha@asharao.dev"]  # the guessed one wasn't on any page
    assert [t["tool"] for t in trace] == ["web_search", "fetch_url", "fetch_url"]
    assert trace[2]["result"].startswith("error: not allowed (LinkedIn")
    assert llm.client.calls[-1]["format"] == agent.CONTACTS_SCHEMA


def test_agent_stops_at_max_steps():
    llm = _qwen(
        [[_call("web_search", query="x")]] * 50,
        {"funding": [], "signals": [], "summary": "nothing"},
    )
    tb = agent.Toolbox(FakeWeb({}, []))
    out, trace = agent.research_momentum(
        llm, tb, {"name": "X", "website": "", "batch": "", "one_liner": ""}, max_steps=3
    )
    assert len(trace) == 3 and out["summary"] == "nothing"


def test_fetch_limit():
    tb = agent.Toolbox(FakeWeb({"https://a.dev": "<p>a</p>"}), max_fetches=1)
    assert "a" in tb.fetch_url("https://a.dev")
    assert tb.fetch_url("https://a.dev").startswith("error: fetch limit")


# --- scores and rank ---------------------------------------------------------------------


class FakeQwen:
    model = "qwen-test"

    def __init__(self):
        self.prompts = []

    def json(self, system, prompt, schema):
        self.prompts.append(prompt)
        return {"quotes": ["voice AI"], "reason": "close match", "score": 8}


def test_scores_are_three_params_and_rescored_only_on_change(conn):
    lead_id = add_lead(conn)
    store.set_status(conn, lead_id, "enriched")
    q = FakeQwen()
    assert score.score_lead(conn, q, lead_id, "PROFILE", "2026-11-17") == {
        "fit": 8,
        "stage": 8,
        "momentum": 8,
    }
    assert len(q.prompts) == 3
    assert "PROFILE" in q.prompts[0] and "PROFILE" not in q.prompts[1]  # only fit gets the profile
    assert "remote" not in score.dossier(store.lead(conn, lead_id)).lower().split("location")[0]
    score.score_lead(conn, q, lead_id, "PROFILE", "2026-11-17")
    assert len(q.prompts) == 3  # same dossier: nothing rescored
    conn.execute("UPDATE leads SET one_liner = 'Changed' WHERE id = ?", (lead_id,))
    score.score_lead(conn, q, lead_id, "PROFILE", "2026-11-17")
    assert len(q.prompts) == 6


def test_location_and_website_formatting_dont_trigger_a_rescore(conn):
    """Yc-oss rewrote every location ("San Francisco" -> "San Francisco, CA, USA") and all 669
    leads were re-scored and re-ranked. Only a real change (a new domain, new facts) rescores."""
    lead_id = add_lead(conn)
    conn.execute(
        "UPDATE leads SET location = 'San Francisco', website = 'https://speko.ai' WHERE id = ?",
        (lead_id,),
    )
    store.set_status(conn, lead_id, "enriched")
    q = FakeQwen()
    score.score_lead(conn, q, lead_id, "PROFILE", "2026-11-17")
    assert len(q.prompts) == 3
    conn.execute(
        "UPDATE leads SET location = 'San Francisco, CA, USA', "
        "website = 'https://www.speko.ai/?utm_source=ycombinator&utm_medium=profile' WHERE id = ?",
        (lead_id,),
    )
    score.score_lead(conn, q, lead_id, "PROFILE", "2026-11-17")
    assert len(q.prompts) == 3  # same company, reworded: nothing rescored
    # Qwen still sees the location
    assert "San Francisco, CA, USA" in score.dossier(store.lead(conn, lead_id))
    conn.execute("UPDATE leads SET website = 'https://speko.com' WHERE id = ?", (lead_id,))
    score.score_lead(conn, q, lead_id, "PROFILE", "2026-11-17")
    assert len(q.prompts) == 6  # a new domain is a real change


class FakeClaude:
    def __init__(self, scores):
        self.scores, self.prompts = scores, []

    def structured(self, prompt, schema, tools=True, timeout=0, add_dirs=()):
        self.prompts.append(prompt)
        ids = [
            int(x)
            for x in __import__("re").findall(r"\[id (\d+)\]", prompt.split("NEW COMPANIES:")[1])
        ]
        return {
            "ranks": [{"id": i, "score": self.scores.get(i, 50), "why": f"why {i}"} for i in ids]
        }


def test_rank_in_batches_with_anchors(conn):
    q = FakeQwen()
    ids = [add_lead(conn, slug=f"c{i}", name=f"C{i}") for i in range(5)]
    for i in ids:
        store.set_status(conn, i, "enriched")
        score.score_lead(conn, q, i, "P", "2026-11-17")
    claude = FakeClaude({ids[0]: 90, ids[1]: 10})
    assert rank.rank(conn, claude, "P", batch_size=2) == 5
    assert len(claude.prompts) == 3
    assert (
        "(none yet" in claude.prompts[0]
        and "CALIBRATION" in claude.prompts[1]
        and "Score: 90" in claude.prompts[1]
    )
    assert rank.to_rank(conn) == []  # nothing changed: nothing to rank again
    order = [c["id"] for c in dashboard.visible(conn)]
    assert order[0] == ids[0] and order[-1] == ids[1]


# --- contacted, dashboard, schedule -------------------------------------------------------


def test_emailed_lead_leaves_the_dashboard_but_stays(conn):
    a = add_lead(conn)
    b = add_lead(conn, slug="other", name="Other", website="https://other.io")
    store.add_contact(conn, b, "email", "founder@gmail.com", "agent", "https://x", "founder")
    assert store.mark_contacted(conn, "Asha@VOXLY.ai") == [a]
    assert store.mark_contacted(conn, "founder@gmail.com") == [b]
    assert dashboard.visible(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0] == 2
    assert dashboard.data(conn)["totals"] == {"contacted": 2}


def test_leads_emailed_before_fetch_are_marked(conn):
    conn.execute(
        "INSERT INTO sent_emails(message_id, recipient, address, subject, sent_at, followup_due, logged_at) "
        "VALUES('m1', 'x@voxly.ai', 'x@voxly.ai', 's', '2026-11-01T00:00:00+00:00', '', '')"
    )
    a = add_lead(conn)
    assert store.mark_from_sent(conn) == 1
    assert store.lead(conn, a)["contacted_at"] == "2026-11-01T00:00:00+00:00"


def test_hide_and_sheet_rows(conn):
    a = add_lead(conn)
    b = add_lead(conn, slug="b", name="B")
    store.add_contact(conn, a, "email", "asha@voxly.ai", "site", "https://voxly.ai", "founder")
    rows = dashboard.sheet_rows(conn)
    assert rows[0] == dashboard.HEADER and len(rows) == 3
    assert dashboard.hide(conn, b)
    rows = dashboard.sheet_rows(conn)
    assert len(rows) == 2 and rows[1][1] == "Voxly" and rows[1][9] == "asha@voxly.ai"
    assert rows[1][5] == "No open roles listed"


def test_nightly_schedule_with_catch_up(conn):
    ist = lambda h, d=17: datetime(
        2026, 11, d, h, 0, tzinfo=timezone(timedelta(hours=5, minutes=30))
    )
    tz = "Asia/Kolkata"
    assert pipeline.due(conn, tz, 0, ist(0))  # midnight
    # server first up at 10:00, today's run missing: catch up
    assert pipeline.due(conn, tz, 0, ist(10))
    db.set_state(conn, "leads_run_date", "2026-11-17")
    assert not pipeline.due(conn, tz, 0, ist(23))  # done today: not twice
    assert pipeline.due(conn, tz, 0, ist(0, 18))  # next midnight


def test_lock_expires_when_the_run_died(conn):
    assert not pipeline._locked(conn)
    pipeline._beat(conn)
    assert pipeline._locked(conn)
    later = datetime.now(UTC) + timedelta(minutes=30)
    assert not pipeline._locked(conn, later)
    pipeline._release(conn)
    assert not pipeline._locked(conn)


def test_web_cache(conn):
    import httpx

    n = []

    def handler(request):
        n.append(str(request.url))
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=b"<html><p>hi there</p><a href='/about'>About</a></html>",
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    w = Web(conn, None, gap=(0, 0), client=client, check_robots=False, check_hosts=False)
    p = w.page("https://a.dev")
    assert p["text"] == "hi there\nAbout" and p["links"] == [("About", "https://a.dev/about")]
    w.page("https://a.dev")
    assert len(n) == 1  # second read came from web_cache


def test_glued_link_text_and_machine_hostnames_are_not_emails():
    text, links = html_to_text(
        '<footer><a href="/terms">Terms &amp; Conditions</a>hello@acmelaw.com</footer>',
        "https://w.com",
    )
    assert contacts.emails_in(text, links) == ["hello@acmelaw.com"]
    assert contacts.emails_in("Conditionshello@w.com or hello@w.com") == ["hello@w.com"]
    assert contacts.clean_email("dev@devbook-air24.local") is None
    assert contacts.clean_email("dev@build.lan") is None


def test_nightly_sets_the_day_only_when_the_run_finishes(conn, monkeypatch):
    from jobsearch.config import Config

    posted = []
    svc = NS(
        conn=conn,
        cfg=Config({"timezone": "Asia/Kolkata", "leads": {"enabled": True, "run_hour": 0}}),
        notifier=NS(post=lambda text, **k: posted.append(text)),
    )

    class Boom:
        def __init__(self, svc):
            pass

        def run(self):
            raise RuntimeError("Ollama down")

    monkeypatch.setattr(pipeline, "Runner", Boom)
    assert pipeline.nightly(svc) is None
    assert db.get_state(conn, "leads_run_date") is None and posted[-1].startswith(
        ":warning: Leads run failed"
    )

    class Fine(Boom):
        def run(self):
            return {"new": 1, "enriched": 1, "contacts": 0, "scored": 1, "ranked": 1}

    monkeypatch.setattr(pipeline, "Runner", Fine)
    assert pipeline.nightly(svc)["ranked"] == 1
    assert db.get_state(conn, "leads_run_date") and posted[-1].startswith(":rocket: Leads run done")
    assert pipeline.nightly(svc) is None  # not twice a day

    svc.cfg = Config({"timezone": "Asia/Kolkata"})  # off unless leads.enabled
    db.set_state(conn, "leads_run_date", "2000-01-01")
    assert pipeline.nightly(svc) is None and pipeline.start_if_due(svc) is None


def test_agent_email_only_counts_for_the_founder_when_the_page_ties_it_to_the_company(conn):
    co = {"name": "Lucebox", "domain": "lucebox.com"}
    assert agent.tied_to_company("a@lucebox.com", "", co)
    assert agent.tied_to_company("a@gmail.com", "Co-founder of Lucebox, Milan", co)
    assert not agent.tied_to_company(
        "mario.derossi@exampleuniversity.edu", "Prof. Mario De Rossi, Example University", co
    )
    lead_id = add_lead(conn, slug="lucebox", name="Lucebox", website="https://lucebox.com")
    store.upsert_person(conn, lead_id, "Mario Rossi", title="CEO")
    web = FakeWeb(
        {
            "https://exampleuniversity.edu/p": "<p>Prof. Mario De Rossi mario.derossi@exampleuniversity.edu</p>"
        }
    )
    llm = _qwen(
        [[_call("fetch_url", url="https://exampleuniversity.edu/p")]],
        {
            "contacts": [
                {
                    "person": "Mario Rossi",
                    "kind": "email",
                    "value": "mario.derossi@exampleuniversity.edu",
                    "source_url": "https://exampleuniversity.edu/p",
                }
            ],
            "notes": "",
        },
    )
    found, _ = agent.find_contacts(llm, agent.Toolbox(web), store.lead(conn, lead_id))
    assert [(c["value"], c["verified"]) for c in found] == [
        ("mario.derossi@exampleuniversity.edu", False)
    ]


def test_only_one_of_serve_and_the_timer_takes_the_run_lock(conn):
    assert pipeline._claim(conn)  # the first trigger
    assert not pipeline._claim(conn)  # the other one, at the same time
    later = datetime.now(UTC) + timedelta(minutes=30)
    assert pipeline._claim(conn, later)  # the first one died: its lock went stale
    pipeline._release(conn)
    assert pipeline._claim(conn)


def test_nightly_waits_for_run_hour_and_skips_while_another_run_holds_the_lock(conn, monkeypatch):
    from jobsearch.config import Config

    svc = NS(
        conn=conn,
        cfg=Config({"timezone": "Asia/Kolkata", "leads": {"enabled": True, "run_hour": 2}}),
        notifier=NS(post=lambda text, **k: None),
    )
    monkeypatch.setattr(pipeline, "Runner", lambda svc: NS(run=lambda: {"ranked": 0}))
    ist = timezone(timedelta(hours=5, minutes=30))
    assert not pipeline.due(conn, "Asia/Kolkata", 2, datetime(2026, 11, 20, 1, 30, tzinfo=ist))
    assert pipeline.due(conn, "Asia/Kolkata", 2, datetime(2026, 11, 20, 2, 0, tzinfo=ist))
    pipeline._beat(conn)  # the timer's run is going
    assert pipeline.nightly(svc) is None and db.get_state(conn, "leads_run_date") is None
    pipeline._release(conn)


def test_a_full_run_by_hand_counts_as_todays_run_but_a_limited_one_does_not(conn, monkeypatch):
    from jobsearch.config import Config

    svc = NS(
        conn=conn,
        cfg=Config({"timezone": "Asia/Kolkata", "leads": {"enabled": True, "run_hour": 0}}),
        notifier=NS(post=lambda text, **k: None),
        google_signin_failed=lambda e: False,
    )

    class Stub:
        def start(self):
            pass

        def finish(self):
            pass

        def qwen_done(self):
            pass

        def stop(self):
            pass

        ranked = 0

    monkeypatch.setattr(pipeline, "RankWorker", lambda *a, **k: Stub())
    monkeypatch.setattr(pipeline, "profile", lambda *a: "")
    monkeypatch.setattr(pipeline, "_profile_paths", lambda cfg: ())
    for name in ("fetch", "funding", "score", "enrich", "open_source"):
        monkeypatch.setattr(pipeline.Runner, name, lambda self, *a: 0)
    monkeypatch.setattr("jobsearch.leads.dashboard.push_sheet", lambda svc: None)

    r = pipeline.Runner(svc, limit=3)
    r.web.prune = lambda: None
    r.run()
    assert db.get_state(conn, "leads_run_date") is None  # a dry run with --limit doesn't count

    r = pipeline.Runner(svc)
    r.web.prune = lambda: None
    r.run()
    assert db.get_state(conn, "leads_run_date") == r.today
    # the 02:00 one skips
    assert not pipeline.due(conn, "Asia/Kolkata", 0) and pipeline.nightly(svc) is None

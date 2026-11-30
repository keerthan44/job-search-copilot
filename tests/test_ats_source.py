"""ATS job source: board readers, rules, ingest/poll, scoring and routing, decisions,
Claude's per-page budget, and the server endpoints the runner uses."""

import pytest

from jobsearch import db
from jobsearch.ats import boards as B
from jobsearch.ats.discover import _due_queries, register, seed_known, seed_search
from jobsearch.ats.messy import judge
from jobsearch.ats.pipeline import (
    Settings,
    decide,
    due_boards,
    ingest,
    next_jobs,
    poll,
    refilter,
    score_pending,
)
from jobsearch.ats.relevance import route, rules
from jobsearch.tracker import record_application

UUID = "1d2c3b4a-1111-2222-3333-444455556666"


class Cfg:
    def __init__(self, **over):
        self.over = over

    def get(self, key, default=None):
        return self.over.get(key, default)


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "t.db")


@pytest.fixture
def s():
    return Settings(Cfg())


# ---- board readers -------------------------------------------------------------------------

ASHBY = {
    "jobs": [
        {
            "id": UUID,
            "title": "Backend Engineer",
            "location": "United States",
            "isRemote": True,
            "workplaceType": "Remote",
            "isListed": True,
            "jobUrl": f"https://jobs.ashbyhq.com/acme/{UUID}",
            "descriptionPlain": "Build voice agents.",
            "publishedAt": "2026-11-20T00:00:00Z",
            "department": "Engineering",
        },
        {
            "id": "x",
            "title": "Hidden",
            "isListed": False,
            "jobUrl": "https://jobs.ashbyhq.com/acme/x",
        },
        {
            "id": "h",
            "title": "Forward Deployed Engineer - NYC",
            "location": "New York City",
            "isRemote": True,
            "workplaceType": "Hybrid",
            "isListed": True,
            "jobUrl": "https://jobs.ashbyhq.com/acme/h",
        },
    ]
}
GREENHOUSE = {
    "jobs": [
        {
            "id": 555,
            "title": "Software Engineer",
            "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/555",
            "location": {"name": "Remote - US"},
            "content": "&lt;p&gt;Python &amp;amp; Go&lt;/p&gt;",
            "company_name": "Acme",
            "metadata": [{"name": "Location Type", "value": "Remote"}],
            "first_published": "2026-11-21T00:00:00-04:00",
        },
        {
            "id": 556,
            "title": "Software Engineer",
            "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/556",
            "location": {"name": "New York"},
            "content": "",
            "metadata": [{"name": "Location Type", "value": "On-Site"}],
        },
    ]
}
LEVER = [
    {
        "id": UUID,
        "text": "Full Stack Engineer",
        "hostedUrl": f"https://jobs.lever.co/acme/{UUID}",
        "workplaceType": "remote",
        "categories": {"location": "Remote", "team": "Eng"},
        "descriptionPlain": "React and Node.",
        "createdAt": 1795000000000,
        "lists": [{"text": "Requirements", "content": "<li>2+ years</li>"}],
    }
]
WORKABLE = {
    "name": "Vapi",
    "jobs": [
        {
            "shortcode": "AB12CD",
            "title": "AI Engineer",
            "telecommuting": True,
            "shortlink": "https://apply.workable.com/j/AB12CD",
            "locations": [{"country": "India", "city": "Bengaluru"}],
            "description": "<p>LLMs</p>",
            "published_on": "2026-11-22",
        }
    ],
}


def test_readers_give_one_shape():
    a = B.parse("ashby", "acme", ASHBY, "Acme")
    assert [j["title"] for j in a] == ["Backend Engineer", "Forward Deployed Engineer - NYC"]
    assert a[0]["remote"] and a[0]["description"] == "Build voice agents."
    assert a[1]["remote"] is False  # isRemote is set on Hybrid jobs; the workplace type wins
    g = B.parse("greenhouse", "acme", GREENHOUSE)
    assert (
        g[0]["description"] == "Python & Go" and g[0]["remote"] is True and g[1]["remote"] is False
    )
    lv = B.parse("lever", "acme", LEVER, "Acme")
    assert lv[0]["remote"] and "2+ years" in lv[0]["description"]
    w = B.parse("workable", "vapi", WORKABLE)
    assert w[0]["company"] == "Vapi" and w[0]["location"] == "Bengaluru, India" and w[0]["remote"]


def test_board_slugs_from_urls():
    assert B.slug_from_url(f"https://jobs.ashbyhq.com/Acme/{UUID}") == ("ashby", "Acme")
    assert B.slug_from_url("https://job-boards.eu.greenhouse.io/acme/jobs/1") == (
        "greenhouse",
        "acme",
    )
    assert B.slug_from_url("https://boards.greenhouse.io/embed/job_board?for=retell") == (
        "greenhouse",
        "retell",
    )
    assert B.slug_from_url("https://bunq.recruitee.com/o/x") == ("recruitee", "bunq")
    # a job link with no account in it
    assert B.slug_from_url("https://apply.workable.com/j/AB12CD") is None
    assert B.slug_from_url("https://example.com/careers") is None


# ---- rules -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "title, location, remote, out",
    [
        ("Backend Engineer", "Remote - Worldwide", None, None),
        ("Backend Engineer", "Remote - US", None, "location"),  # Worldwide or India/IST only
        ("Software Engineer", "Bangalore, India", True, None),
        ("Backend Engineer", "London; Remote - US", True, "location"),
        ("Backend Engineer", "United States; India", True, None),
        ("Senior Backend Engineer", "Remote", True, None),  # Senior titles allowed
        ("Staff Backend Engineer", "Remote", True, "title: staff"),
        ("Sales Engineer", "Remote", True, "title: sales"),
        ("Product Designer", "Remote", True, "title: not an engineering role"),
        ("Full Stack Engineer", "San Francisco, CA", False, "not remote"),
        ("Software Engineer", "Remote - Germany", True, "location"),
        ("Software Engineer II", "Remote (EMEA)", True, "location"),
        # a bare "Remote" doesn't rescue a list of other countries
        (
            "Software Engineer",
            "Remote; Croatia; Poland",
            True,
            "location",
        ),
        ("Software Engineer", "Remote, KSA", True, "location"),
        ("Software Engineer", "Remote - Latin America", True, "location"),
        ("Software Engineer", "Mountain View, CA", True, "location"),
        ("Software Engineer", "Remote (IST hours)", True, None),
        ("Software Engineer", "Remote - Americas", True, "location"),
        ("Software Engineer", "Remote - APAC", True, None),
        ("AI Co-Founder / CTO (100 % remote)", "Remote", True, "title"),
        ("Application Security Engineer", "Remote", True, "title"),
        ("People AI Operations Specialist", "Remote", True, "title"),
        # Testing roles are wanted
        ("QA Engineer", "Remote", True, None),
        ("SDET", "Remote", True, None),
        ("Software Engineer in Test", "Remote", True, None),
        ("QA Analyst", "Remote", True, None),
        ("Automation Tester (Playwright)", "Remote", True, None),
        ("QA Specialist", "Remote", True, None),
        ("Quality Assurance Engineer", "Remote", True, None),
        ("Contest Coordinator", "Remote", True, "title: not an engineering role"),
        ("QA Lead", "Remote", True, "title: lead"),
    ],
)
def test_rules(title, location, remote, out):
    why = rules({"title": title, "location": location, "remote": remote, "description": ""})
    assert (why is None) if out is None else why.startswith(out)


def test_us_work_authorization_only_is_out():
    why = rules(
        {
            "title": "Backend Engineer",
            "location": "Remote",
            "remote": True,
            "description": "Candidates must be authorized to work in the United States.",
        }
    )
    assert why and why.startswith("US only")


@pytest.mark.parametrize(
    "text, out",
    [
        ("You have 8+ years of experience building distributed systems.", "asks 8+ years"),
        # the smallest ask counts
        (
            "6-9 years of professional software experience. 2+ years of Go experience.",
            None,
        ),
        ("At least 3 years of experience with Python.", None),
        ("Founded 12 years ago, we have no experience requirement.", None),
    ],
)
def test_years_asked(text, out):
    why = rules(
        {"title": "Backend Engineer", "location": "Remote", "remote": True, "description": text}
    )
    assert why == out


def test_route():
    assert [route(x) for x in (9, 8, 7, 5, 4)] == [
        "queued",
        "queued",
        "review",
        "review",
        "filtered",
    ]


# ---- ingest, poll ----------------------------------------------------------------------------------


def _status(conn, jid):
    return conn.execute("SELECT status, reason FROM found_jobs WHERE id = ?", (jid,)).fetchone()


def test_ingest_rules_and_dedup(conn, s):
    record_application(conn, "https://acme.com/careers?gh_jid=999", "Acme", "Platform Engineer")
    jobs = B.parse("greenhouse", "acme", GREENHOUSE) + [
        B._job(
            native_id="999",
            url="https://job-boards.greenhouse.io/acme/jobs/999",
            title="Platform Engineer",
            remote=True,
            company="Acme",
        )
    ]
    jobs[0]["location"] = "Remote - Worldwide"  # the fixture says "Remote - US", out
    c = ingest(conn, "greenhouse", "acme", jobs, s, now="2026-11-24T00:00:00+00:00")
    assert (c["passed"], c["filtered"], c["duplicate"]) == (1, 1, 1)
    assert _status(conn, "ats:greenhouse:555")["status"] == "found"
    assert _status(conn, "ats:greenhouse:556")["reason"].startswith("not remote")
    assert _status(conn, "ats:greenhouse:999")["status"] == "duplicate"
    # Seen again unchanged: nothing new.
    assert ingest(conn, "greenhouse", "acme", jobs, s, now="2026-11-24T04:00:00+00:00")["new"] == 0


def test_old_postings_are_skipped(conn, s):
    # Nov 2023
    job = B._job(
        native_id="1",
        url="https://jobs.lever.co/acme/1",
        title="Backend Engineer",
        remote=True,
        posted_at=1700000000000,
    )
    assert ingest(conn, "lever", "acme", [job], s, now="2026-11-24T00:00:00+00:00")["new"] == 0


class FakeFetcher:
    def __init__(self, answers):
        self.answers, self.asked = answers, []

    def get_many(self, urls):
        self.asked += urls
        return [self.answers.get(u, (404, None)) for u in urls]

    def get(self, url):
        return self.answers.get(url, (404, None))


def test_poll_reads_due_boards_and_marks_dead_ones(conn, s):
    register(conn, "ashby", "acme", "manual")
    register(conn, "lever", "gone", "manual")
    worldwide = {
        **ASHBY,
        "jobs": [{**j, "location": "Worldwide"} for j in ASHBY["jobs"]],
    }  # "United States" is out
    f = FakeFetcher({B.api_url("ashby", "acme"): (200, worldwide)})
    for _ in range(2):
        conn.execute("UPDATE ats_boards SET last_polled = NULL")
        out = poll(conn, s, f)
    assert out["ok"] == 1 and out["missing"] == 1
    assert conn.execute("SELECT status FROM ats_boards WHERE slug = 'gone'").fetchone()[0] == "dead"
    assert (
        conn.execute(
            "SELECT last_relevant IS NOT NULL FROM ats_boards WHERE slug = 'acme'"
        ).fetchone()[0]
        == 1
    )
    assert [
        b["slug"] for b in due_boards(conn, s)
    ] == []  # both just polled (the dead one never again)


def test_seed_known_finds_boards_in_urls_already_held(conn):
    record_application(conn, f"https://jobs.lever.co/acme/{UUID}/apply", "Acme", "Engineer")
    assert seed_known(conn) == 1 and seed_known(conn) == 0


class FakeWeb:
    def __init__(self, results, pages=None):
        self.results, self.pages, self.queries = results, pages or {}, []

    def search(self, q, n=8, strict=False):
        self.queries.append(q)
        return self.results

    def page(self, url):
        return self.pages[url]


def test_search_registers_boards_and_returns_pages_with_no_api(conn):
    web = FakeWeb(
        [
            {"url": f"https://jobs.ashbyhq.com/newco/{UUID}", "title": "x"},
            {"url": "https://newco2.com/careers/backend-engineer", "title": "Backend Engineer"},
            {"url": "https://www.indeed.com/jobs?q=x", "title": "indeed"},
        ]
    )
    added, pages = seed_search(conn, web, ["q1", "q2"], cap=1, now="2026-11-24T00:00:00+00:00")
    assert added == 1 and [p["url"] for p in pages] == [
        "https://newco2.com/careers/backend-engineer"
    ]
    assert web.queries == ["q1"]  # the daily cap
    assert _due_queries(conn, ["q1", "q2"], 3, 10, "2026-11-24T01:00:00+00:00") == ["q2"]


# ---- scoring, decisions, queue ----------------------------------------------------------------------


class FakeLLM:
    def __init__(self, scores):
        self.scores = scores

    def json(self, system, prompt, schema):
        for word, score in self.scores.items():
            if word in prompt.split("JOB POSTING:")[1]:
                return {"score": score, "reason": f"because {word}", "quotes": []}
        return {"score": 0, "reason": "", "quotes": []}


def _found(conn, s, n, title):
    job = B._job(
        native_id=str(n),
        url=f"https://job-boards.greenhouse.io/acme/jobs/{n}",
        title=title,
        remote=True,
        company=f"Co{n}",
        description=f"{title} work",
    )
    ingest(conn, "greenhouse", "acme", [job], s)
    return f"ats:greenhouse:{n}"


def test_score_routes_and_queue_order(conn, s):
    a, b, c = (
        _found(conn, s, 1, "Voice AI Engineer"),
        _found(conn, s, 2, "Backend Engineer"),
        _found(conn, s, 3, "Platform Engineer"),
    )
    out = score_pending(conn, FakeLLM({"Voice": 9, "Backend": 6, "Platform": 2}), "profile", s)
    assert (out["queued"], out["review"], out["filtered"]) == (1, 1, 1)
    assert [_status(conn, j)["status"] for j in (a, b, c)] == ["queued", "review", "filtered"]
    assert decide(conn, b, "queue")["status"] == "queued"
    assert [j["id"] for j in next_jobs(conn, 5)] == [a, b]  # best score first
    assert decide(conn, a, "drop")["status"] == "dropped"
    conn.execute("UPDATE found_jobs SET status = 'applied' WHERE id = ?", (b,))
    assert decide(conn, b, "drop") == {
        "ok": False,
        "reason": "already applied",
        "status": "applied",
    }


# ---- pages with no API: Claude's budget -----------------------------------------------------------


class FakeClaude:
    def __init__(self, answers):
        self.answers, self.calls = answers, 0

    def structured(self, prompt, schema, **kw):
        self.calls += 1
        url = prompt.split("PAGE: ")[1].split("\n")[0]
        return dict(self.answers[url])


def test_claude_never_spends_more_than_the_budget_on_a_page(conn):
    links = [("job", f"https://co.com/jobs/{i}") for i in range(10)]
    pages = {
        "https://co.com/careers": {
            "url": "https://co.com/careers",
            "status": 200,
            "text": "Jobs",
            "links": links,
        }
    }
    answers = {
        "https://co.com/careers": {"page": "list", "reason": "", "links": [h for _, h in links[:3]]}
    }
    for i in range(10):  # each job page is itself a list pointing at more pages
        u = f"https://co.com/jobs/{i}"
        pages[u] = {"url": u, "status": 200, "text": "more", "links": links}
        answers[u] = {
            "page": "list",
            "reason": "",
            "links": [h for _, h in links[(i + 3) % 10 : (i + 6) % 10 or 10]],
        }
    claude = FakeClaude(answers)
    res = judge(
        conn, FakeWeb([], pages), claude, "profile", {"url": "https://co.com/careers"}, budget=6
    )
    assert claude.calls == res["calls"] == 6


def test_a_link_to_an_api_portal_is_polled_not_read(conn):
    pages = {
        "https://co.com/careers": {
            "url": "https://co.com/careers",
            "status": 200,
            "text": "Jobs",
            "links": [("Open roles", "https://jobs.lever.co/co")],
        }
    }
    claude = FakeClaude({"https://co.com/careers": {"page": "unrelated", "reason": ""}})
    res = judge(conn, FakeWeb([], pages), claude, "profile", {"url": "https://co.com/careers"})
    assert res["boards"] == 1 and claude.calls == 1


# ---- server ---------------------------------------------------------------------------------------


def test_endpoints(conn, s, tmp_path):
    from fastapi.testclient import TestClient

    from jobsearch.server import create_app

    class Svc:
        def __init__(self):
            import threading

            self.conn, self.cfg, self.lock = conn, Cfg(**{"server.port": 8765}), threading.Lock()
            self.cfg.tz = "Asia/Kolkata"

    a = _found(conn, s, 1, "Voice AI Engineer")
    score_pending(conn, FakeLLM({"Voice": 9}), "profile", s)
    client = TestClient(create_app(Svc()))
    nxt = client.get("/jobs/ats/next").json()
    assert [j["id"] for j in nxt["jobs"]] == [a] and nxt["opened_today"] == 0
    assert client.post("/jobs/claim", json={"id": a}).json()["ok"]
    assert client.get("/jobs/ats/next").json()["jobs"] == []  # opened: no longer queued
    assert client.get("/jobs/ats/next").json()["opened_today"] == 1
    assert client.post("/ats/decide", json={"ids": [a], "action": "nope"}).status_code == 400
    d = client.get("/ats/data").json()
    assert [j["id"] for j in d["jobs"]["opened"]] == [a]


def test_boards_from_a_shared_sheet(conn):
    from jobsearch.ats.discover import seed_sheets, sheet_csv_url

    assert (
        sheet_csv_url("https://docs.google.com/spreadsheets/d/AbC-1/edit?gid=42#gid=42")
        == "https://docs.google.com/spreadsheets/d/AbC-1/export?format=csv&gid=42"
    )

    class Resp:
        status_code, headers = 200, {"content-type": "text/csv; charset=utf-8"}
        text = 'Companies\n"https://jobs.ashbyhq.com/1password,"\n"https://jobs.ashbyhq.com/A1%20Garage,"\nnot a link\n'

    class Client:
        def get(self, url):
            return Resp()

    assert seed_sheets(conn, ["https://docs.google.com/spreadsheets/d/AbC-1/edit"], Client()) == 2
    assert {r[0] for r in conn.execute("SELECT slug FROM ats_boards")} == {"1password", "A1 Garage"}


def test_one_role_listed_per_city_is_scored_once(conn, s):
    jobs = [
        B._job(
            native_id=str(n),
            url=f"https://jobs.ashbyhq.com/harvey/{n}",
            title="Research Engineer, Infrastructure",
            remote=True,
            location=city,
            company="Harvey",
        )
        for n, city in ((1, "Bengaluru, India"), (2, "Remote - Worldwide"), (3, "Remote - APAC"))
    ]
    c = ingest(conn, "ashby", "harvey", jobs, s)
    assert (c["passed"], c["duplicate"]) == (1, 2)


def test_ai_in_a_title_is_not_enough():
    assert rules(
        {"title": "Airbnb Co-Host: Grow With an AI Startup", "location": "Remote", "remote": True}
    ).startswith("title")
    assert rules(
        {"title": "Technical Marketing Engineer", "location": "Remote", "remote": True}
    ).startswith("title")


def test_refilter_brings_back_what_todays_rules_pass(conn, s):
    def row(jid, role, location, reason, score=None, job_key=None):
        conn.execute(
            "INSERT INTO found_jobs(id, source, url, company, role, easy_apply, status, reason, found_at, updated_at, "
            "board, location, score, job_key) VALUES(?, 'ats', ?, 'Acme', ?, 0, 'filtered', ?, 'now', 'now', "
            "'lever:acme', ?, ?, ?)",
            (jid, f"https://jobs.lever.co/acme/{jid}", role, reason, location, score, job_key),
        )

    row("a", "QA Engineer", "Remote", "title: qa")
    row("b", "Senior Backend Engineer", "Remote", "title: senior")
    row("c", "Staff Engineer", "Remote", "title: staff")
    row("d", "Playwright Test Engineer", "Remote", "score 3", score=3)
    row("e", "Frontend Engineer", "Remote", "score 3", score=3)
    row("f", "Backend Engineer", "Remote", "posted over 30 days ago")
    assert refilter(conn, s, dry_run=True)["back"] == 2
    assert _status(conn, "a")["status"] == "filtered"  # a dry run changes nothing
    out = refilter(conn, s)
    assert (out["back"], out["rescore"], out["still_filtered"]) == (2, 1, 2)
    assert [_status(conn, j)["status"] for j in "abcdef"] == [
        "found",
        "found",
        "filtered",
        "found",
        "filtered",
        "filtered",
    ]
    assert conn.execute("SELECT score FROM found_jobs WHERE id = 'd'").fetchone()[0] is None
    # Staff is still out, but the next poll looks at it again from its feed (desc_hash cleared).
    assert out["recheck_on_poll"] == 1
    assert (
        ingest(
            conn,
            "lever",
            "acme",
            [
                B._job(
                    native_id="c",
                    url="https://jobs.lever.co/acme/c",
                    title="Senior Engineer",
                    remote=True,
                    location="Remote",
                    company="Acme",
                )
            ],
            s,
        )["passed"]
        == 1
    )

"""Companies' own careers pages: JSON-LD JobPosting reading (trimmed real pages), board embeds,
robots.txt and request caps, bot checks, which companies are read and when, and the run step."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from jobsearch import db
from jobsearch.ats import careers as C
from jobsearch.ats.pipeline import Settings, run

FIX = Path(__file__).parent / "fixtures" / "careers"
NOW = "2026-11-26T00:00:00+00:00"
NOW_DT = datetime.fromisoformat(NOW)


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "t.db")


class Cfg:
    def __init__(self, **over):
        self.over = over

    def get(self, key, default=None):
        return self.over.get(key, default)


class FakeFetcher:
    """url → (status, text); anything else 404. robots.txt is 404 (no rules) unless given."""

    def __init__(self, answers):
        self.answers, self.asked = answers, []

    def get(self, url, as_text=False, check=None, with_url=False):
        cur = url
        for _ in range(6):  # like guarded_send: every hop goes through check first
            if check and check(cur):
                return (0, None, cur) if with_url else (0, None)
            self.asked.append(cur)
            ans = self.answers.get(cur, (404, None))
            if ans[0] == "redirect":
                cur = ans[1]
                continue
            return (*ans, cur) if with_url else ans
        return (0, None, cur) if with_url else (0, None)

    def robots_txt(self, url):
        self.asked.append(url)
        return self.answers.get(url, (404, None))

    def close(self):
        pass


def site(answers, **kw):
    return C.Site(FakeFetcher(answers), gap=(0, 0), sleep=lambda s: None, **kw)


def fx(name):
    return (FIX / name).read_text()


def ld(*objs):
    return "".join(f'<script type="application/ld+json">{json.dumps(o)}</script>' for o in objs)


def posting(title="Backend Engineer", **kw):
    return {
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "title": title,
        "description": "<p>Build our <b>voice AI</b> backend.</p>",
        "datePosted": "2026-11-20",
        **kw,
    }


S = C.Settings(Cfg())


# ---- JSON-LD on real pages (trimmed) ---------------------------------------------------------------


def test_remote_posting_with_applicant_countries():
    """jobs.martinexsa-usa.com: TELECOMMUTE + applicantLocationRequirements (a list of Country)."""
    [p] = C.json_ld(fx("martinexsa_job.html"))
    j = C.to_job(
        p,
        "https://jobs.martinexsa-usa.com/jobs/sqa-tooling-engineer",
        "jobs.martinexsa-usa.com",
        None,
        True,
        NOW_DT,
    )
    assert (
        j["title"] == "Software Quality Tooling & Dashboarding Engineer"
        and j["company"] == "Martinexsa USA"
    )
    assert j["remote"] is True and j["workplace"] == "Remote"
    assert j["location"].startswith("Mexico; United States; Colombia")
    # the posting's own url
    assert j["url"] == "https://jobs.martinexsa-usa.com/jobs/sqa-tooling-engineer/"
    assert j["posted_at"].startswith("2026-11-23") and "<p>" not in j["description"]
    assert j["native_id"].startswith("jobs.martinexsa-usa.com:")


def test_office_posting_reads_its_address():
    """solvatechnology.com: one PostalAddress, no url in the posting (the page's is used)."""
    [p] = C.json_ld(fx("solva_job.html"))
    page = "https://solvatechnology.com/careers/software-engineer"
    j = C.to_job(p, page, "solvatechnology.com", "Solva", True, NOW_DT)
    assert (j["location"], j["remote"], j["url"], j["company"]) == (
        "New York, NY, US",
        None,
        page,
        "Solva Technology Inc.",
    )
    assert j["description"].startswith("About Solva")
    # stable: the same page gives the same id next run
    assert (
        C.to_job(p, page, "solvatechnology.com", "Solva", True, NOW_DT)["native_id"]
        == j["native_id"]
    )


def test_remote_requirement_beats_office_list():
    """careers.searchatlas.com (Teamtailor-hosted): one Country requirement and offices in three cities."""
    [p] = C.json_ld(fx("searchatlas_job.html"))
    j = C.to_job(
        p,
        "https://careers.searchatlas.com/jobs/741825-agentic-sdr-enterprise",
        "careers.searchatlas.com",
        None,
        True,
        NOW_DT,
    )
    assert (j["location"], j["remote"]) == ("United States", True)


# ---- JSON-LD shapes -------------------------------------------------------------------------------


def test_json_ld_shapes():
    graph = {
        "@context": "https://schema.org",
        "@graph": [{"@type": "Organization", "name": "Acme"}, posting("A")],
    }
    listing = [posting("B"), {"@type": "WebPage"}]
    item_list = {
        "@type": "ItemList",
        "itemListElement": [{"@type": "ListItem", "item": posting("C")}],
    }
    typed = posting("D", **{"@type": ["JobPosting"]})
    page = (
        ld(graph, listing, item_list, typed)
        + '<script type="application/ld+json">{broken</script>'
        + '<script type="application/ld+json"><!-- {"@type": "JobPosting", "title": "E"} --></script>'
    )
    assert [p["title"] for p in C.json_ld(page)] == ["A", "B", "C", "D", "E"]
    assert C.json_ld("<html>no data</html>") == []


def test_expired_untitled_and_apply_link():
    assert (
        C.to_job(posting(validThrough="2026-01-01"), "https://a.com/j", "a.com", "A", True, NOW_DT)
        is None
    )
    assert C.to_job(posting(title=""), "https://a.com/j", "a.com", "A", True, NOW_DT) is None
    p = posting(
        potentialAction={
            "@type": "ApplyAction",
            "target": {"urlTemplate": "https://a.com/j/apply"},
        },
        jobLocationType="TELECOMMUTE",
    )
    j = C.to_job(p, "https://a.com/j", "a.com", "A", True, NOW_DT)
    assert j["url"] == "https://a.com/j/apply" and j["location"] == "Remote" and j["company"] == "A"
    # several postings on one listing page with no url of their own: no link to open, skipped
    assert C.to_job(posting(), "https://a.com/careers", "a.com", "A", False, NOW_DT) is None


# ---- boards, links, bot checks ----------------------------------------------------------------------


def test_embedded_boards():
    page = (
        '<script src="https://boards.greenhouse.io/embed/job_board/js?for=acmeco"></script>'
        '<script>fetch("https:\\/\\/api.lever.co\\/v0\\/postings\\/acme-lever?mode=json")</script>'
        '<a href="https://jobs.ashbyhq.com/Gray Swan AI">Jobs</a>'
        '<link href="https://careers-analytics.recruitee.com">'
    )
    assert C.embedded_boards(page, "https://acme.com") == [
        ("ashby", "Gray Swan AI"),
        ("lever", "acme-lever"),
        ("greenhouse", "acmeco"),
    ]


def test_bot_check_is_a_challenge_page_not_a_form_captcha():
    assert C.bot_check("<html><head><title>Just a moment...</title></head></html>")
    assert C.bot_check("<html><script>window._cf_chl_opt={}</script></html>")
    newsletter = (
        "<html><title>Careers</title>"
        + "x" * 40_000
        + '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script></html>'
    )
    assert not C.bot_check(newsletter)


def test_job_links_own_host_engineering_first():
    page = (
        '<a href="/careers/account-executive">AE</a><a href="/careers/backend-engineer">Backend Engineer</a>'
        '<a href="/careers/benefits">Benefits</a><a href="https://other.com/jobs/x">x</a>'
        '<a href="/careers/handbook.pdf">pdf</a><a href="https://jobs.acme.com/o/ml-platform">ML</a>'
        '<a href="/about">About</a>'
    )
    assert C.job_links(page, "https://www.acme.com/careers") == [
        "https://www.acme.com/careers/backend-engineer",
        "https://jobs.acme.com/o/ml-platform",
        "https://www.acme.com/careers/account-executive",
    ]


# ---- robots.txt and pacing ----------------------------------------------------------------------------


def test_robots_disallow_and_unreadable_robots():
    s = site(
        {
            "https://a.com/robots.txt": (200, "User-agent: *\nDisallow: /careers\n"),
            "https://a.com/": (200, "<html>home</html>"),
        }
    )
    assert s.get("https://a.com/careers")[:2] == ("robots", None)
    assert s.get("https://a.com/") == (200, "<html>home</html>", "https://a.com/")
    assert s.fetcher.asked == ["https://a.com/robots.txt", "https://a.com/"]  # robots.txt read once
    down = site({"https://b.com/robots.txt": (503, None), "https://b.com/": (200, "home")})
    # 5xx: nothing
    assert (
        down.get("https://b.com/")[:2] == (0, None) and "https://b.com/" not in down.fetcher.asked
    )
    missing = site({"https://c.com/": (200, "home")})  # robots.txt 404: everything allowed
    assert missing.get("https://c.com/")[:2] == (200, "home")


def test_crawl_delay_is_honoured_up_to_ten_seconds():
    slept = []
    s = C.Site(
        FakeFetcher(
            {
                "https://a.com/robots.txt": (200, "User-agent: *\nCrawl-delay: 60\n"),
                "https://a.com/": (200, "x"),
                "https://a.com/jobs": (200, "y"),
            }
        ),
        gap=(0, 0),
        sleep=slept.append,
    )
    s.get("https://a.com/")
    s.get("https://a.com/jobs")
    # the clock doesn't move under a fake sleep: each request is booked 10 s (not 60) after the one before
    assert [round(x) for x in slept] == [10, 20]


# ---- one company -------------------------------------------------------------------------------------


def co(host="acme.com", hint=None, name="Acme"):
    return {"host": host, "name": name, "website": f"https://{host}/", "hint": hint, "via": "leads"}


def test_home_to_careers_page_to_job_pages():
    jobs_page = (
        '<a href="/careers/backend-engineer">Backend Engineer</a>'
        '<a href="/careers/sales-lead">Sales lead</a>'
    )
    answers = {
        "https://acme.com/": (200, '<a href="/careers">Careers</a>'),
        "https://acme.com/careers": (200, jobs_page),
        "https://acme.com/careers/backend-engineer": (
            200,
            ld(
                posting(
                    jobLocationType="TELECOMMUTE",
                    applicantLocationRequirements={"@type": "Country", "name": "India"},
                )
            ),
        ),
        "https://acme.com/careers/sales-lead": (200, ld(posting("Sales Lead"))),
    }
    o = C.check(site(answers), co(), S, NOW_DT)
    assert o["result"] == "jobs:2" and o["careers"] == "https://acme.com/careers"
    assert [(j["title"], j["location"]) for j in o["jobs"]] == [
        ("Backend Engineer", "India"),
        ("Sales Lead", None),
    ]
    assert o["pages"] == 2 and o["job_pages"] == 2 and o["requests"] == 5  # robots.txt + 4 pages


def test_a_board_on_the_careers_page_ends_the_visit():
    answers = {
        "https://acme.com/": (200, '<a href="/join-us">Join us</a>'),
        "https://acme.com/join-us": (200, '<a href="https://jobs.lever.co/acme">Open roles</a>'),
    }
    s = site(answers)
    o = C.check(s, co(), S, NOW_DT)
    assert (
        o["boards"] == [("lever", "acme")]
        and o["result"] == "board:lever:acme"
        and len(s.fetcher.asked) == 3
    )


def test_a_job_page_applying_on_a_portal_gives_the_board():
    answers = {
        "https://acme.com/": (200, "<p>home</p>"),
        "https://acme.com/careers": (200, '<a href="/careers/eng">Engineer</a>'),
        "https://acme.com/careers/eng": (
            200,
            ld(posting(url="https://job-boards.greenhouse.io/acme/jobs/123")),
        ),
    }
    o = C.check(site(answers), co(), S, NOW_DT)
    assert o["boards"] == [("greenhouse", "acme")] and o["jobs"] == []


def test_request_caps_and_nothing_found():
    links = "".join(f'<a href="/jobs/role-{i}">Engineer {i}</a>' for i in range(40))
    answers = {"https://acme.com/": (200, "<p>home</p>"), "https://acme.com/careers": (200, links)}
    s = site(answers)
    o = C.check(s, co(), C.Settings(Cfg(**{"ats.careers.max_job_pages": 5})), NOW_DT)
    # job pages 404: three misses and it stops; never more than max_pages + max_job_pages + robots
    assert o["result"] == "page:https://acme.com/careers" and o["job_pages"] <= 5
    s2 = site({"https://b.com/": (200, "<p>nothing</p>")})
    o2 = C.check(s2, co("b.com"), S, NOW_DT)
    assert o2["result"] == "none" and o2["pages"] <= 4 and len(s2.fetcher.asked) <= 5


def test_refusals_and_bot_checks_are_recorded_not_worked_around():
    o = C.check(site({"https://acme.com/": (403, None)}), co(), S, NOW_DT)
    assert o["result"] == "refused:https://acme.com/" and o["pages"] == 1
    o = C.check(
        site({"https://acme.com/": (200, "<title>Just a moment...</title>")}), co(), S, NOW_DT
    )
    assert o["result"] == "bot:https://acme.com/" and o["pages"] == 1
    o = C.check(site({"https://acme.com/": (0, None)}), co(), S, NOW_DT)
    # a dead site: no /careers, /jobs guesses
    assert o["result"] == "unreachable" and o["pages"] == 1


def test_a_hint_job_page_and_its_listing():
    hint = "https://jobs.acme.com/jobs/backend"
    answers = {
        "https://jobs.acme.com/jobs/": (
            200,
            '<a href="/jobs/backend">Backend Engineer</a>'
            '<a href="/jobs/frontend">Frontend Engineer</a>',
        ),
        hint: (200, ld(posting())),
        "https://jobs.acme.com/jobs/frontend": (200, ld(posting("Frontend Engineer"))),
    }
    o = C.check(site(answers), {**co("jobs.acme.com"), "hint": hint}, S, NOW_DT)
    assert sorted(j["title"] for j in o["jobs"]) == ["Backend Engineer", "Frontend Engineer"]


# ---- inputs and cadence --------------------------------------------------------------------------------


def _lead(conn, name, website, hidden=False):
    return conn.execute(
        "INSERT INTO leads(source, source_key, name, domain, website, first_seen, updated_at, hidden_at) "
        "VALUES('yc', ?, ?, ?, ?, ?, ?, ?)",
        (name, name, C.host_of(website), website, NOW, NOW, NOW if hidden else None),
    ).lastrowid


def test_companies_from_leads_applications_and_feeds(conn):
    _lead(conn, "Acme", "https://www.acme.com")
    _lead(conn, "Hidden", "https://hidden.com", hidden=True)
    boarded = _lead(conn, "Boarded", "https://boarded.com")
    conn.execute(
        "INSERT INTO lead_jobs(lead_id, title, url) VALUES(?, 'x', 'https://jobs.ashbyhq.com/boarded/1')",
        (boarded,),
    )
    for url in (
        "https://acme.com/careers/x",
        "https://beta.io/careers/eng",
        "https://linkedin.com/jobs/view/1",
        "https://job-boards.greenhouse.io/x/jobs/1",
        "https://foo.myworkdayjobs.com/x",
    ):
        conn.execute(
            "INSERT INTO applications(id, company, job_url, source, status) VALUES(?, 'Co', ?, 'extension', 'applied')",
            (url, url),
        )
    conn.execute(
        "INSERT INTO found_jobs(id, source, url, company, status, found_at, updated_at, apply_url, board) "
        "VALUES('ats:hn:1', 'ats', 'u', 'Gamma', 'found', ?, ?, 'https://gamma.dev/jobs/1', 'hn:feed')",
        (NOW, NOW),
    )
    got = {c["host"]: c for c in C.companies(conn)}
    assert set(got) == {"acme.com", "beta.io", "gamma.dev"}
    assert (
        got["acme.com"]["hint"] == "https://acme.com/careers/x"
        and got["acme.com"]["via"] == "leads"
    )
    assert got["beta.io"]["website"] == "https://beta.io/" and got["gamma.dev"]["via"] == "feed"


def test_recheck_cadence(conn):
    cos = [co(h) for h in ("jobs.com", "none.com", "board.com", "down.com", "bot.com", "new.com")]
    old = lambda d: (
        NOW_DT.replace(tzinfo=UTC) - __import__("datetime").timedelta(days=d)
    ).isoformat(timespec="seconds")
    for host, result, age in [
        ("jobs.com", "jobs:3", 8),
        ("none.com", "none", 20),
        ("board.com", "board:lever:x", 60),
        ("down.com", "unreachable", 4),
        ("bot.com", "bot:https://bot.com/", 10),
    ]:
        db.set_state(conn, C.STATE + host, f"{old(age)} {result}")
    assert [c["host"] for c in C._due(conn, cos, S, NOW)] == ["new.com", "jobs.com", "down.com"]


# ---- the run step ----------------------------------------------------------------------------------------


def test_seed_ingests_jobs_registers_boards_and_remembers(conn):
    answers = {
        "https://remote.co/": (200, '<a href="/careers">Careers</a>'),
        "https://remote.co/careers": (
            200,
            ld(
                posting(
                    "Backend Engineer",
                    url="https://remote.co/careers/1",
                    jobLocationType="TELECOMMUTE",
                    applicantLocationRequirements=[{"@type": "Country", "name": "India"}],
                ),
                posting(
                    "Software Engineer",
                    url="https://remote.co/careers/2",
                    jobLocation={"address": {"addressLocality": "Berlin", "addressCountry": "DE"}},
                ),
            ),
        ),
        "https://boardco.com/": (200, '<a href="https://jobs.ashbyhq.com/boardco">Jobs</a>'),
        "https://shy.com/": (403, None),
    }
    s = Settings(Cfg())
    cos = [co("remote.co", name="Remote Co"), co("boardco.com"), co("shy.com")]
    stats = C.seed_careers(conn, s.careers, s, site=site(answers), now=NOW, cos=cos)
    assert (
        stats["checked"] == 3
        and stats["with_jobs"] == 1
        and stats["boards_added"] == 1
        and stats["blocked"] == 1
    )
    assert (
        stats["passed"] == 1
        and stats["filtered"] == 1
        and stats["needs_human"] == ["HTTP 403: https://shy.com/"]
    )
    rows = {
        r["role"]: dict(r)
        for r in conn.execute("SELECT * FROM found_jobs WHERE board = 'careers:remote.co'")
    }
    assert rows["Backend Engineer"]["status"] == "found" and rows["Backend Engineer"][
        "id"
    ].startswith("ats:careers:remote.co:")
    assert rows["Software Engineer"]["status"] == "filtered"
    assert (
        conn.execute(
            "SELECT found_via FROM ats_boards WHERE kind = 'ashby' AND slug = 'boardco'"
        ).fetchone()[0]
        == "careers"
    )
    assert db.get_state(conn, C.STATE + "remote.co") == f"{NOW} jobs:2"
    again = C.seed_careers(conn, s.careers, s, site=site(answers), now=NOW, cos=cos)
    assert again["due"] == 0 and again["checked"] == 0


def test_per_run_cap_and_stop(conn):
    s = Settings(Cfg(**{"ats.careers.per_run": 2}))
    cos = [co(f"c{i}.com") for i in range(5)]
    stats = C.seed_careers(conn, s.careers, s, site=site({}), now=NOW, cos=cos)
    assert stats["checked"] == 2 and stats["left"] == 3
    stopped = C.seed_careers(
        conn, s.careers, s, site=site({}), now=NOW, cos=cos, should_stop=lambda: True
    )
    assert stopped["checked"] == 0


def test_pages_for_messy(conn):
    db.set_state(conn, C.STATE + "a.com", f"{NOW} page:https://a.com/careers")
    db.set_state(conn, C.STATE + "b.com", f"{NOW} page:https://b.com/jobs")
    db.set_state(conn, C.STATE + "c.com", f"{NOW} none")
    conn.execute(
        "INSERT INTO ats_pages(url, verdict, calls, note, checked_at) VALUES('https://b.com/jobs', 'list', 1, '', ?)",
        (NOW,),
    )
    assert [p["url"] for p in C.pages_for_messy(conn, 5)] == ["https://a.com/careers"]


def test_settings_default_off_and_run_calls_it_only_when_on(conn, monkeypatch):
    from jobsearch.ats import careers, pipeline

    assert not Settings(Cfg()).careers.enabled and Settings(Cfg()).careers.per_run == 60
    calls = []
    monkeypatch.setattr(
        careers, "seed_careers", lambda conn, cs, s, **kw: calls.append(cs.per_run) or {"left": 0}
    )
    monkeypatch.setattr(pipeline, "poll", lambda *a, **k: {})

    class Svc:
        cfg = Cfg()

    run(Svc(), conn, search=False, commoncrawl=False, score=False)
    assert calls == []
    Svc.cfg = Cfg(**{"ats.careers.enabled": True, "ats.careers.per_run": 9})
    stats = run(Svc(), conn, search=False, commoncrawl=False, score=False)
    assert calls == [9] and stats["careers"] == {"left": 0}


def test_only_old_postings_wait_like_nothing_found(conn):
    answers = {
        "https://old.co/": (200, ld(posting(url="https://old.co/j/1", datePosted="2024-01-01")))
    }
    s = Settings(Cfg())
    stats = C.seed_careers(conn, s.careers, s, site=site(answers), now=NOW, cos=[co("old.co")])
    assert stats["old_or_seen"] == 1 and db.get_state(conn, C.STATE + "old.co") == f"{NOW} stale:1"


# ---- robots.txt on every redirect hop, robots.txt read failures, the URL after redirects ----


def test_a_redirect_to_a_host_whose_robots_disallows_it_is_not_read():
    answers = {
        "https://acme.com/": (200, '<a href="/careers">Careers</a>'),
        "https://acme.com/careers": ("redirect", "https://jobs.other.com/acme"),
        "https://jobs.other.com/robots.txt": (200, "User-agent: *\nDisallow: /\n"),
        "https://jobs.other.com/acme": (200, ld(posting())),
    }
    s = site(answers)
    assert s.get("https://acme.com/careers")[0] == "robots"
    assert (
        "https://jobs.other.com/acme" not in s.fetcher.asked
        and "https://jobs.other.com/robots.txt" in s.fetcher.asked
    )
    o = C.check(site(answers), co(), S, NOW_DT)
    assert o["jobs"] == [] and o["robots"]


def test_links_resolve_against_the_url_after_redirects():
    answers = {
        "https://acme.com/careers": ("redirect", "https://www.acme.com/en/careers/"),
        "https://www.acme.com/en/careers/": (
            200,
            '<a href="backend-engineer">Backend Engineer</a>',
        ),
        "https://www.acme.com/en/careers/backend-engineer": (
            200,
            ld(posting(jobLocationType="TELECOMMUTE")),
        ),
    }
    o = C.check(site(answers), {**co(), "website": "https://acme.com/careers"}, S, NOW_DT)
    assert [j["url"] for j in o["jobs"]] == ["https://www.acme.com/en/careers/backend-engineer"]


def _real_site(handler, monkeypatch=None):
    import httpx

    from jobsearch.ats.fetch import Fetcher

    f = Fetcher(
        per_host=1,
        retries=0,
        text_types=("html",),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    f._check = lambda url: None  # no DNS for the test hosts
    return C.Site(f, gap=(0, 0), sleep=lambda s: None)


def test_robots_txt_is_read_whatever_its_content_type():
    import httpx

    def handler(req):
        # no content type at all: still read (not a 415 → allow-all)
        if req.url.path == "/robots.txt":
            return httpx.Response(
                200, content=b"User-agent: *\nDisallow: /careers\n", headers={"content-type": ""}
            )
        return httpx.Response(200, html="<p>page</p>")

    s = _real_site(handler)
    assert s.get("https://a.example/careers")[0] == "robots"
    assert s.get("https://a.example/")[:2] == (200, "<p>page</p>")


def test_a_robots_txt_past_its_deadline_or_unreachable_means_nothing_is_read(monkeypatch):
    import httpx

    asked = []

    def handler(req):
        asked.append(str(req.url))
        if req.url.host == "down.example":
            raise httpx.ConnectError("no route")
        return (
            httpx.Response(200, text="User-agent: *\nAllow: /\n")
            if req.url.path == "/robots.txt"
            else httpx.Response(200, html="<p>page</p>")
        )

    # every robots.txt read runs past its deadline: 408
    monkeypatch.setattr(C, "ROBOTS_SECONDS", -1)
    s = _real_site(handler)
    assert (
        s.get("https://slow.example/")[:2] == (0, None)
        and s.robots("https://slow.example/") is None
    )
    assert asked == ["https://slow.example/robots.txt"]
    monkeypatch.setattr(C, "ROBOTS_SECONDS", 10)
    assert (
        s.get("https://down.example/")[:2] == (0, None)
        and s.robots("https://down.example/") is None
    )
    assert "https://down.example/" not in asked


def test_a_slow_company_does_not_hold_up_the_others(conn):
    import threading

    gate = threading.Event()

    class Slow(FakeFetcher):
        def get(self, url, **kw):
            if "slow.com" in url and "robots" not in url:
                gate.wait(5)
            return super().get(url, **kw)

    saved = []
    s = Settings(Cfg(**{"ats.careers.workers": 2}))
    cos = [co("slow.com")] + [co(f"c{i}.com") for i in range(6)]
    orig = C._save

    def spy(conn, c, o, *a):
        saved.append(c["host"])
        if len(saved) == 6:
            gate.set()  # the six fast ones finished while slow.com was still reading
        return orig(conn, c, o, *a)

    C._save, old = spy, C._save
    try:
        stats = C.seed_careers(
            conn,
            s.careers,
            s,
            site=C.Site(Slow({}), gap=(0, 0), sleep=lambda x: None),
            now=NOW,
            cos=cos,
        )
    finally:
        C._save = old
    assert stats["checked"] == 7 and saved[-1] == "slow.com"

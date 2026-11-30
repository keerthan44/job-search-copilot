"""YC companies → their ATS boards: board links on the company's site, verified guesses,
companies remembered between runs, and the run's cadence."""

import pytest

from jobsearch import db
from jobsearch.ats import boards as B
from jobsearch.ats import yc
from jobsearch.ats.pipeline import Settings, run

NOW = "2026-11-25T00:00:00+00:00"


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "t.db")


class FakeFetcher:
    def __init__(self, answers):
        self.answers, self.asked = answers, []

    def get(self, url, as_text=False):
        self.asked.append(url)
        return self.answers.get(url, (404, None))

    def get_many(self, urls, as_text=False):
        return [self.get(u) for u in urls]


def co(slug, name, website, batch="Summer 2025", hiring=True, status="Active"):
    return {
        "slug": slug,
        "name": name,
        "website": website,
        "batch": batch,
        "isHiring": hiring,
        "status": status,
    }


def ashby(desc, n=1):
    return {
        "jobs": [
            {
                "id": f"j{i}",
                "title": "Backend Engineer",
                "jobUrl": f"https://jobs.ashbyhq.com/x/j{i}",
                "descriptionPlain": desc,
                "isListed": True,
            }
            for i in range(n)
        ]
    }


def test_companies_in_scope_newest_first():
    rows = [
        co("old", "Old", "https://old.com", "Winter 2012"),
        co("new", "New", "https://new.com", "Fall 2025"),
        co("gone", "Gone", "https://gone.com", status="Inactive"),
        co("full", "Full", "https://full.com", hiring=False),
    ]
    f = FakeFetcher({yc.LIST_URL: (200, rows)})
    assert [c["slug"] for c in yc.companies(f)] == ["new", "old"]
    assert [c["slug"] for c in yc.companies(f, hiring_only=False)] == ["new", "full", "old"]


def test_candidates_and_links():
    assert yc.candidates(co("trellis-ai", "Trellis AI, Inc.", "https://www.runtrellis.com")) == [
        "trellis-ai",
        "trellisai",
        "runtrellis",
    ]
    page = (
        '<a href="/careers">Careers</a><a href="https://jobs.ashbyhq.com/Acme">Jobs</a>'
        '<script>x="https:\\/\\/boards.greenhouse.io\\/embed\\/job_board?for=acme"</script>'
        '<a href="https://jobs.lever.co/acme/123?lever-source=x">Role</a>'
    )
    assert yc.boards_in(page, "https://acme.com") == [
        ("ashby", "Acme"),
        ("greenhouse", "acme"),
        ("lever", "acme"),
    ]
    assert yc.boards_in(
        '<a href="https://apply.workable.com/acme/">Jobs</a>', "https://acme.com"
    ) == [("workable", "acme")]
    assert yc.careers_links(
        '<a href="/about">a</a><a href="/join-us">Join</a><a href="https://other.com/jobs">x</a>',
        "https://acme.com/",
    ) == ["https://acme.com/join-us"]


def test_a_guess_is_kept_only_when_the_board_shows_its_the_company():
    c = co("acme", "Acme", "https://acme.dev")
    assert yc.same_company(c, B.parse("ashby", "acme", ashby("Apply at acme.dev/jobs"))) == "domain"
    assert (
        yc.same_company(c, B.parse("ashby", "acme", ashby("Acme (YC S25) builds voice agents.")))
        == "yc"
    )
    assert (
        yc.same_company(c, B.parse("ashby", "acme", ashby("Acme makes rivets for bridges.")))
        is None
    )
    far = "Acme makes rivets. " + "x " * 200 + "Our advisor once worked at a YC company."
    # the name and YC far apart
    assert yc.same_company(c, B.parse("ashby", "acme", ashby(far))) is None
    assert yc.same_company(c, []) is None  # an empty board can't show it
    gh = {
        "jobs": [
            {
                "id": 1,
                "title": "SWE",
                "absolute_url": "https://boards.greenhouse.io/acme/jobs/1",
                "company_name": "Acme",
                "content": "We make bolts.",
            }
        ]
    }
    # the same name alone isn't enough
    assert yc.same_company(c, B.parse("greenhouse", "acme", gh)) is None


def test_seed_registers_site_boards_and_verified_guesses_once(conn):
    cos = [
        co("linked", "Linked", "https://linked.ai"),
        co("guessy", "Guessy", "https://guessy.io"),
        co("other", "Rivet", "https://rivet.dev"),
        co("down", "Down", "https://down.com"),
    ]
    api = FakeFetcher(
        {
            B.api_url("lever", "guessy"): (
                200,
                [
                    {
                        "id": "1",
                        "text": "SWE",
                        "hostedUrl": "https://jobs.lever.co/guessy/1",
                        "descriptionPlain": "See guessy.io",
                    }
                ],
            ),
            B.api_url("ashby", "rivet"): (200, ashby("Rivet builds industrial fasteners.")),
            B.api_url("greenhouse", "down"): (503, None),
        }
    )
    site = FakeFetcher(
        {
            "https://linked.ai": (200, '<a href="/careers">Careers</a>'),
            "https://linked.ai/careers": (
                200,
                '<iframe src="https://jobs.ashbyhq.com/linked/embed"></iframe>',
            ),
            "https://guessy.io": (200, "<html>no jobs here</html>"),
        }
    )
    out = yc.seed_yc(conn, api, site, cos=cos, now=NOW)
    assert (
        out["site"] == 1
        and out["guessed"] == 1
        and out["none"] == 1
        and out["unsure"] == 1
        and out["added"] == 2
    )
    assert out["left"] == 0  # "down" errored: recorded as unsure, so the pass still finishes
    assert {
        (r["kind"], r["slug"], r["found_via"]) for r in conn.execute("SELECT * FROM ats_boards")
    } == {("ashby", "linked", "yc"), ("lever", "guessy", "yc")}
    # its site named the board: no guesses
    assert not any("ashbyhq.com/posting-api/job-board/linked" in u for u in api.asked)
    assert db.get_state(conn, "ats_yc:guessy") == f"{NOW} domain:lever:guessy"
    assert db.get_state(conn, "ats_yc:other") == f"{NOW} none"
    assert db.get_state(conn, "ats_yc:down") == f"{NOW} unsure"

    api.asked.clear()
    again = yc.seed_yc(conn, api, site, cos=cos, now="2026-12-01T00:00:00+00:00")
    assert again["due"] == 1  # only "down" (unsure, 3+ days ago)
    later = yc.seed_yc(conn, api, site, cos=cos, now="2026-12-30T00:00:00+00:00")
    assert later["due"] == 2  # "other" (none, 30+ days ago) and "down"; never the two with boards


def test_per_run_cap(conn):
    cos = [co(f"c{i}", f"C{i}", f"https://c{i}.com") for i in range(5)]
    out = yc.seed_yc(
        conn, FakeFetcher({}), FakeFetcher({}), cos=cos, per_run=2, guess=False, now=NOW
    )
    assert out["checked"] == 2 and out["left"] == 3


class Cfg:
    def __init__(self, **over):
        self.over = over

    def get(self, key, default=None):
        return self.over.get(key, default)


def test_settings_defaults():
    s = Settings(Cfg())
    assert (
        not s.yc_enabled
        and s.yc_portals == ("ashby", "greenhouse", "lever")
        and s.yc_recheck_days == 30
    )
    assert Settings(Cfg(**{"ats.yc.enabled": True})).yc_enabled is True


def test_run_calls_the_yc_seed_daily_until_the_pass_is_done(conn, monkeypatch):
    from jobsearch.ats import pipeline

    calls = []
    left = [3]

    def fake_seed(conn, fetcher, **kw):
        calls.append(kw)
        return {"left": left[0], "added": 0}

    monkeypatch.setattr(pipeline, "seed_yc", fake_seed)
    monkeypatch.setattr(pipeline, "poll", lambda *a, **k: {})

    class Svc:
        cfg = Cfg(**{"ats.yc.per_run": 7, "ats.yc.enabled": True})

    run(Svc(), conn, search=False, commoncrawl=False, score=False)
    # companies left: next run goes on
    assert calls[-1]["per_run"] == 7 and db.get_state(conn, "ats_yc_at") is None
    left[0] = 0
    run(Svc(), conn, search=False, commoncrawl=False, score=False)
    assert db.get_state(conn, "ats_yc_at")
    run(Svc(), conn, search=False, commoncrawl=False, score=False)
    assert len(calls) == 2  # done for today


def test_a_site_page_read_is_capped_and_html_only(monkeypatch):
    import httpx

    monkeypatch.setattr(yc, "MAX_BYTES", 1000)
    monkeypatch.setattr("jobsearch.leads.web.blocked_reason", lambda url: None)

    def answer(req):
        if req.url.path == "/pdf":
            return httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"%PDF")
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            content=b"<p>" + b"a" * 50_000,
        )

    f = yc.html_fetcher()
    f.client.close()
    f.client = httpx.Client(transport=httpx.MockTransport(answer), follow_redirects=False)
    f._check = lambda url: None
    status, text = f.get("https://big.example/", as_text=True)
    assert status == 200 and len(text) == 1000
    assert f.get("https://big.example/pdf", as_text=True) == (415, None)
    f.close()

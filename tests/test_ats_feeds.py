"""Job feeds: the shared hook every feed module plugs into (ats/feeds/__init__.py)."""

import types
from datetime import UTC

import pytest

from jobsearch import db
from jobsearch.ats import boards as B
from jobsearch.ats import feeds as F
from jobsearch.ats.pipeline import Settings


class Cfg:
    def __init__(self, **over):
        self.over = over

    def get(self, key, default=None):
        return self.over.get(key, default)


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "t.db")


def _feed(name, jobs=None, error=None, every=6):
    def fetch(ctx):
        if error:
            raise error
        return jobs

    return types.SimpleNamespace(NAME=name, EVERY_HOURS=every, fetch=fetch)


def test_feed_jobs_are_ingested_and_their_ats_boards_registered(conn, monkeypatch):
    jobs = [
        B._job(
            native_id="42",
            url="https://jobs.ashbyhq.com/acme/1d2c3b4a-1111-2222-3333-444455556666",
            title="Backend Engineer",
            company="Acme",
            location="Remote",
            remote=True,
            description="Python APIs",
        ),
        B._job(
            native_id="43",
            url="https://acme.example/jobs/43",
            title="Sales Lead",
            company="Acme",
            remote=True,
        ),
        B._job(native_id="44", url="https://x.example/44", title="Backend Engineer", company=None),
    ]  # no company: dropped
    monkeypatch.setattr(F, "available", lambda: {"fake": _feed("fake", jobs)})
    out = F.poll_feeds(conn, Settings(Cfg()), fetcher=None, names=["fake"])
    assert (
        out["fake"]["jobs"] == 2 and out["fake"]["passed"] == 1 and out["fake"]["boards_added"] == 1
    )
    row = conn.execute("SELECT status, board FROM found_jobs WHERE id = 'ats:fake:42'").fetchone()
    assert (row["status"], row["board"]) == ("found", "fake:feed")
    assert (
        conn.execute(
            "SELECT found_via FROM ats_boards WHERE kind = 'ashby' AND slug = 'acme'"
        ).fetchone()[0]
        == "feed:fake"
    )
    # Not due again within EVERY_HOURS.
    assert F.poll_feeds(conn, Settings(Cfg()), fetcher=None, names=["fake"]) == {}


def test_a_feed_that_needs_a_human_tells_slack_once_a_day(conn, monkeypatch):
    told = []
    monkeypatch.setattr(
        F,
        "available",
        lambda: {"wf": _feed("wf", error=F.NeedsHuman("log in", "https://wf.example/login"))},
    )
    for _ in range(2):
        out = F.poll_feeds(
            conn, Settings(Cfg()), fetcher=None, names=["wf"], tell=told.append, force=True
        )
    assert out["wf"].startswith("needs a human")
    assert len(told) == 1 and "log in" in told[0] and "https://wf.example/login" in told[0]


def test_a_failing_or_unknown_feed_does_not_stop_the_others(conn, monkeypatch):
    ok = [
        B._job(
            native_id="1",
            url="https://ok.example/1",
            title="Backend Engineer",
            company="Ok",
            remote=True,
        )
    ]
    monkeypatch.setattr(
        F,
        "available",
        lambda: {"bad": _feed("bad", error=RuntimeError("boom")), "ok": _feed("ok", ok)},
    )
    out = F.poll_feeds(conn, Settings(Cfg()), fetcher=None, names=["bad", "nope", "ok"])
    assert (
        out["bad"].startswith("failed") and out["nope"] == "unknown feed" and out["ok"]["jobs"] == 1
    )


def test_a_failing_feed_backs_off_and_a_good_read_resets_it(conn, monkeypatch):
    """A feed that fails or blocks us waits 2^fails hours (at most EVERY_HOURS), not 2 h."""
    from datetime import datetime, timedelta

    mod = _feed("bad", error=RuntimeError("boom"), every=12)
    monkeypatch.setattr(F, "available", lambda: {"bad": mod})
    F.poll_feeds(conn, Settings(Cfg()), fetcher=None, names=["bad"])
    # 2 fails → wait 4 h
    F.poll_feeds(conn, Settings(Cfg()), fetcher=None, names=["bad"], force=True)
    now = datetime.now(UTC)
    assert not F.due(conn, mod, now + timedelta(hours=3)) and F.due(
        conn, mod, now + timedelta(hours=5)
    )
    mod.fetch = lambda ctx: []
    F.poll_feeds(conn, Settings(Cfg()), fetcher=None, names=["bad"], force=True)
    assert db.get_state(conn, "ats_feed_fail:bad") is None


@pytest.mark.parametrize(
    "loc,ok",
    [
        ("Worldwide", True),
        ("Anywhere in the World", True),
        ("India (UTC+5.5)", True),
        ("Remote - IST", True),
        ("Asia Only", True),
        ("APAC", True),
        ("India; United States (and 246 other countries)", True),
        ("Remote", True),
        ("", True),
        (None, True),
        ("REMOTE (Worldwide)", True),
        ("Global", True),
        ("US Only", False),
        ("USA Only", False),
        ("REMOTE (US only)", False),
        ("Europe", False),
        ("Americas", False),
        ("United States; Canada", False),
        ("UTC-5 to UTC+1", False),
        ("Remote, UK", False),
        ("LATAM", False),
        ("Anywhere in the US", False),
        ("Remote - Anywhere in the United States", False),
        ("Anywhere in Europe", False),
        ("Remote, anywhere in EMEA", False),
        ("Global (US only)", False),
        ("Anywhere in India", True),
        ("Anywhere in the World", True),
        ("Worldwide (APAC hours)", True),
    ],
)
def test_feed_jobs_must_be_worldwide_or_open_to_india(loc, ok):
    """Alongside India or IST, worldwide remote jobs only."""
    assert F.region_ok({"location": loc}) is ok


def test_jobs_from_other_regions_are_not_ingested(conn, monkeypatch):
    jobs = [
        B._job(
            native_id="1",
            url="https://a.example/1",
            title="Backend Engineer",
            company="A",
            location="US Only",
            remote=True,
        ),
        B._job(
            native_id="2",
            url="https://b.example/2",
            title="Backend Engineer",
            company="B",
            location="Worldwide",
            remote=True,
        ),
    ]
    monkeypatch.setattr(F, "available", lambda: {"f": _feed("f", jobs)})
    out = F.poll_feeds(conn, Settings(Cfg()), fetcher=None, names=["f"])["f"]
    assert out["other_region"] == 1 and out["passed"] == 1
    assert conn.execute("SELECT 1 FROM found_jobs WHERE id = 'ats:f:1'").fetchone() is None


def test_us_region_can_be_switched_on_later(conn, monkeypatch):
    """India or worldwide now; US-only remote should be switchable on later (ats.rules.regions)."""
    from jobsearch.ats.relevance import rubric, rules

    assert not F.region_ok({"location": "US Only"}) and F.region_ok(
        {"location": "US Only"}, ["worldwide", "india", "us"]
    )
    us = {"regions": ["worldwide", "india", "us"]}
    job = {
        "title": "Backend Engineer",
        "location": "Mountain View, CA",
        "remote": True,
        "description": "Candidates must be authorized to work in the United States.",
    }
    # the US-only description check is off too
    assert rules(job).startswith("location") and rules(job, us) is None
    assert "outside India," in rubric() and "outside India or the US," in rubric(us["regions"])
    jobs = [
        B._job(
            native_id="1",
            url="https://a.example/1",
            title="Backend Engineer",
            company="A",
            location="US Only",
            remote=True,
        )
    ]
    monkeypatch.setattr(F, "available", lambda: {"f": _feed("f", jobs)})
    out = F.poll_feeds(conn, Settings(Cfg(**{"ats.rules": us})), fetcher=None, names=["f"])["f"]
    assert out["other_region"] == 0 and out["passed"] == 1


def test_uk_region_and_india_worldwide_open_first(conn):
    """US remote, UK remote too, but India / worldwide jobs preferred."""
    from jobsearch.ats.pipeline import next_jobs
    from jobsearch.ats.relevance import location_ok, region_tier, rubric

    allowed = ("worldwide", "india", "us", "uk")
    assert location_ok("Remote - UK", allowed) and location_ok("London, England", allowed)
    assert not location_ok("London, England") and not location_ok("Remote (Germany)", allowed)
    assert not location_ok("Anywhere in the EU", allowed) and location_ok(
        "Anywhere in the UK", allowed
    )
    assert region_tier("Remote (India)") == 0 and region_tier("Worldwide") == 0
    assert region_tier("Remote") == 1 and region_tier("") == 1
    assert (
        region_tier("Remote - US") == 2
        and region_tier("London, UK") == 2
        and region_tier("GMT+5:30") == 0
    )
    assert "outside India, the US or the UK," in rubric(allowed)
    for i, (loc, score) in enumerate(
        [
            ("Remote - US", 10),
            ("Remote", 8),
            ("Remote (India)", 8),
            ("London, UK", 9),
            ("Worldwide", 9),
        ]
    ):
        conn.execute(
            "INSERT INTO found_jobs(source, url, company, role, status, found_at, updated_at, score, location) "
            "VALUES('ats', ?, ?, 'Backend Engineer', 'queued', ?, ?, ?, ?)",
            (f"https://a.example/{i}", f"C{i}", f"2026-11-26T00:0{i}:00+00:00", "x", score, loc),
        )
    assert [j["company"] for j in next_jobs(conn, 5)] == ["C4", "C2", "C1", "C0", "C3"]


def test_ashby_then_greenhouse_open_first(conn):
    """Ashby first, then Greenhouse, then the rest (a feed job by its link)."""
    from jobsearch.ats.pipeline import next_jobs, portal_rank

    assert portal_rank("himalayas:feed", "https://jobs.ashbyhq.com/a/1") == 0
    assert (
        portal_rank("greenhouse:x", "") == 1
        and portal_rank("lever:x", "https://jobs.lever.co/x/1") == 2
    )
    for i, (board, url, loc, score) in enumerate(
        [
            ("lever:a", "https://jobs.lever.co/a/1", "Worldwide", 10),
            ("greenhouse:b", "https://job-boards.greenhouse.io/b/jobs/1", "Remote - US", 9),
            ("himalayas:feed", "https://jobs.ashbyhq.com/c/1", "Remote - US", 8),
            ("ashby:d", "https://jobs.ashbyhq.com/d/1", "Remote (India)", 8),
            ("greenhouse:e", "https://job-boards.greenhouse.io/e/jobs/1", "Worldwide", 8),
        ]
    ):
        conn.execute(
            "INSERT INTO found_jobs(id, source, url, board, company, role, status, found_at, updated_at, score, location) "
            "VALUES(?, 'ats', ?, ?, ?, 'Backend Engineer', 'queued', ?, 'x', ?, ?)",
            (f"J{i}", url, board, f"C{i}", f"2026-11-26T00:0{i}:00+00:00", score, loc),
        )
    assert [j["company"] for j in next_jobs(conn, 5)] == ["C3", "C2", "C4", "C1", "C0"]

"""AI Dev Jobs feed. Fixtures are trimmed real API answers (descriptions cut to 400 chars):
page1 has seven real jobs and two hand-edited copies (an internship, an on-site Bangalore job), has_next true;
page2 has two real jobs (one repeated from page1), has_next false; empty is a real no-match answer (jobs: null)."""

import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from jobsearch import db
from jobsearch.ats import feeds as F
from jobsearch.ats.feeds import aidevboard as A
from jobsearch.ats.pipeline import Settings
from jobsearch.ats.relevance import location_ok, rules

DIR = Path(__file__).parent / "fixtures" / "aidevboard"
P1, P2, EMPTY = (
    json.loads((DIR / f).read_text(encoding="utf-8"))
    for f in ("page1.json", "page2.json", "empty.json")
)


class Cfg:
    def __init__(self, **over):
        self.over = over

    def get(self, key, default=None):
        return self.over.get(key, default)


class FakeFetcher:
    """Answers by page number (and by `location` when `by_location` names it)."""

    def __init__(self, pages=None, status=200, by_location=None):
        self.pages, self.status, self.by_location, self.urls = (
            pages or {1: P1, 2: P2},
            status,
            by_location or {},
            [],
        )

    def get(self, url, as_text=False):
        assert not as_text
        self.urls.append(url)
        if self.status != 200:
            return self.status, None
        q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        if q.get("location") in self.by_location:
            return self.by_location[q["location"]]
        return 200, self.pages.get(int(q["page"]), EMPTY)


def _fetch(fetcher, **options):
    return A.fetch(F.FeedContext(fetcher, None, {"searches": [{"location": "India"}], **options}))


def _by_title(jobs):
    return {j["company"] + " / " + j["title"]: j for j in jobs}


def test_remote_jobs_open_to_india_or_worldwide_become_board_jobs():
    jobs = _by_title(_fetch(FakeFetcher()))
    assert set(jobs) == {
        "Sourcegraph / ML & Agentic Systems Engineer [IC4]",
        "Twilio / Machine Learning Engineer (L3)",
        "StarTree / Software Engineer, Data Platform",
        "LILT / Voice Talent Required - Hindi (female) - Remote",
        "Roboflow / Full Stack Engineer",
        "Gradient AI / AI Research Engineer",
        "Supabase / Software Engineer - AI Tooling",
    }
    # Out: Diligent Robotics ("Anywhere in the US", restricted), the internship, the on-site copy.
    t = jobs["Twilio / Machine Learning Engineer (L3)"]
    assert t["native_id"] == "16ca9f52-180f-4665-82ce-3c5d888315bb"
    # the company's own ATS job
    assert t["url"] == "https://job-boards.greenhouse.io/twilio/jobs/8258587"
    assert (t["location"], t["remote"], t["workplace"]) == ("Remote (India)", True, "Remote")
    assert t["posted_at"] == "2026-10-08T12:35:31Z"
    assert t["department"] == "healthcare, embeddings, llm, agents, payments, machine-learning"
    assert t["description"] and "<" not in t["description"]
    assert (
        jobs["Sourcegraph / ML & Agentic Systems Engineer [IC4]"]["location"]
        == "Remote (worldwide)"
    )
    assert jobs["Gradient AI / AI Research Engineer"]["location"] == "Anywhere"
    assert rules(t) is None and rules(jobs["Roboflow / Full Stack Engineer"]) is None


def test_every_kept_location_passes_the_default_regions():
    for j in _fetch(FakeFetcher()):
        assert location_ok(j["location"]), j["location"]


def test_restricted_scope_needs_india_in_the_location():
    us = next(j for j in P1["jobs"] if j["company_name"] == "Diligent Robotics")
    assert not location_ok(us["location"])  # "Anywhere in the US" is scoped, not worldwide
    assert A.to_job(us) is None
    # "us" switched on
    assert A.to_job(us, ("worldwide", "india", "us"))["location"] == "Anywhere in the US"
    assert A.to_job({**us, "location": "Remote (Canada)"}, ("worldwide", "india", "us")) is None
    assert A.to_job({**us, "location": "Remote (India)"})["location"] == "Remote (India)"
    assert A.to_job({**us, "location": "APAC"}) is not None
    assert A.to_job({**us, "remote_scope": "not_remote", "location": "India"}) is None
    assert A.to_job({**us, "status": "expired", "remote_scope": "unknown"}) is None
    # the board's page
    assert A.to_job({**us, "apply_url": None, "remote_scope": "unknown"})["url"] == us["url"]


def test_pages_are_read_until_has_next_is_false_and_repeats_dropped():
    f = FakeFetcher()
    jobs = _fetch(f)
    assert len(f.urls) == 2 and len(jobs) == 7
    q = parse_qs(urlparse(f.urls[1]).query)
    assert q == {
        "location": ["India"],
        "workplace": ["remote"],
        "posted_within_days": ["30"],
        "limit": ["50"],
        "page": ["2"],
    }
    f = FakeFetcher(pages={n: P1 for n in range(1, 10)})
    _fetch(f, max_pages=3)
    assert len(f.urls) == 3


def test_default_searches_and_a_null_jobs_answer():
    f = FakeFetcher(pages={1: EMPTY})
    assert A.fetch(F.FeedContext(f, None, {})) == []
    assert len(f.urls) == len(A.SEARCHES)
    assert all(parse_qs(urlparse(u).query)["workplace"] == ["remote"] for u in f.urls)


def test_403_needs_a_human_429_or_errors_fail():
    with pytest.raises(F.NeedsHuman):
        _fetch(FakeFetcher(status=403))
    for status in (429, 500, 0):
        with pytest.raises(RuntimeError):
            _fetch(FakeFetcher(status=status))
    # One search failing doesn't sink the others; a 429 after some answers keeps what was read.
    f = FakeFetcher(by_location={"India": (500, None)})
    assert (
        len(
            A.fetch(
                F.FeedContext(
                    f, None, {"searches": [{"location": "India"}, {"location": "Anywhere"}]}
                )
            )
        )
        == 7
    )
    f = FakeFetcher(by_location={"Anywhere": (429, None)})
    assert (
        len(
            A.fetch(
                F.FeedContext(
                    f, None, {"searches": [{"location": "India"}, {"location": "Anywhere"}]}
                )
            )
        )
        == 7
    )


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "t.db")


def test_through_poll_feeds_registers_the_ats_boards(conn):
    s = Settings(
        Cfg(
            **{
                "ats.max_age_days": 0,
                "ats.feed_options": {"aidevboard": {"searches": [{"location": "India"}]}},
            }
        )
    )
    out = F.poll_feeds(conn, s, FakeFetcher(), ["aidevboard"])["aidevboard"]
    assert out["jobs"] == 7 and out["other_region"] == 0
    # greenhouse sourcegraph91, twilio, startree; ashby lilt-production, roboflow, Gradient, supabase
    assert out["boards_added"] == 7
    row = conn.execute(
        "SELECT status, board, url FROM found_jobs WHERE id = 'ats:aidevboard:16ca9f52-180f-4665-82ce-3c5d888315bb'"
    ).fetchone()
    assert (row["status"], row["board"], row["url"]) == (
        "found",
        "aidevboard:feed",
        "https://job-boards.greenhouse.io/twilio/jobs/8258587",
    )


def test_regions_and_max_age_come_from_the_settings():
    def run(**cfg):
        f = FakeFetcher()
        jobs = A.fetch(
            F.FeedContext(f, Settings(Cfg(**cfg)), {"searches": [{"location": "India"}]})
        )
        return {j["company"] for j in jobs}, parse_qs(urlparse(f.urls[0]).query)[
            "posted_within_days"
        ]

    names, days = run()
    assert "Diligent Robotics" not in names and days == ["30"]
    names, days = run(
        **{"ats.rules": {"regions": ["worldwide", "india", "us"]}, "ats.max_age_days": 14}
    )
    assert "Diligent Robotics" in names and days == ["14"]


def test_a_global_job_with_a_city_is_trusted_as_worldwide():
    sg = P1["jobs"][0]
    assert A.to_job({**sg, "location": "Atlanta, GA"})["location"] == "Atlanta, GA (worldwide)"

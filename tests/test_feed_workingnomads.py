"""Working Nomads feed: parsing a trimmed copy of the live feed, the region check, and the hook."""

import json
from pathlib import Path

import pytest

from jobsearch import db
from jobsearch.ats import feeds as F
from jobsearch.ats.feeds import workingnomads as W
from jobsearch.ats.pipeline import Settings
from jobsearch.ats.relevance import rules

API = json.loads(
    (Path(__file__).parent / "fixtures" / "feeds" / "workingnomads_api.json").read_text()
)


class Cfg:
    def __init__(self, **over):
        self.over = over

    def get(self, key, default=None):
        return self.over.get(key, default)


class FakeFetcher:
    def __init__(self, answers):
        self.answers, self.urls = answers, []

    def get(self, url, as_text=False):
        self.urls.append(url)
        return self.answers.get(url, (404, None))


def test_parse_reads_the_feed_and_keeps_development_by_default():
    jobs = W.parse(API)
    assert [j["native_id"] for j in jobs] == [
        "2032572",
        "2016531",
        "2007975",
        "1978731",
    ]  # the 4 Development jobs
    j = jobs[1]
    assert j["title"] == "Senior React Full-stack Developer" and j["company"] == "Lemon.io"
    # 302s to the employer's apply page
    assert j["url"] == "https://www.workingnomads.com/job/go/2016531/"
    assert (
        j["location"] == "Europe, LATAM, APAC, the U.S., Canada"
        and j["department"] == "Development"
    )
    assert (
        j["remote"] is True
        and j["workplace"] == "Remote"
        and j["posted_at"] == "2026-11-12T06:47:52-05:00"
    )
    assert "Lemon.io helps companies" in j["description"] and "<p>" not in j["description"]
    assert len(W.parse(API, [])) == len(API)  # [] keeps every category
    assert [j["company"] for j in W.parse(API, ["sales"])] == ["Surfer"]  # case doesn't matter


def test_broken_rows_are_skipped():
    rows = [
        {"url": "https://www.workingnomads.com/jobs", "title": "No id"},
        {"url": API[0]["url"], "title": " "},
        "junk",
        {**API[0], "company_name": None},
    ]
    jobs = W.parse(rows, [])
    assert len(jobs) == 1 and jobs[0]["company"] is None  # the hook drops a job with no company
    assert W.parse({"error": "x"}) == []


def test_the_region_check_and_rules_on_real_locations():
    by = {j["native_id"]: j for j in W.parse(API, [])}
    assert F.region_ok(by["2032572"]) and rules(by["2032572"]) is None  # "Global"
    assert F.region_ok(by["2016531"])  # names APAC
    assert not F.region_ok(by["2007975"])  # "Time zone: CET (+/- 3 hours)" doesn't reach IST
    # Europe/US/...; "USA only"
    assert not F.region_ok(by["1978731"]) and not F.region_ok(by["2034803"])
    assert F.region_ok(by["2034803"], ("worldwide", "india", "us"))  # once the user allows US-only
    assert rules(by["2007538"]) == "title: not an engineering role"


@pytest.mark.parametrize("answer", [(403, None), (200, None), (200, {"detail": "blocked"})])
def test_a_block_or_bot_check_needs_a_human(answer):
    with pytest.raises(F.NeedsHuman) as e:
        W.fetch(F.FeedContext(FakeFetcher({W.API: answer}), None, {}))
    assert e.value.url == W.API


def test_an_outage_is_a_failure_not_a_human_problem():
    with pytest.raises(RuntimeError):
        W.fetch(F.FeedContext(FakeFetcher({W.API: (503, None)}), None, {}))


def test_fetch_reads_one_url_and_honours_the_categories_option():
    ctx = F.FeedContext(
        FakeFetcher({W.API: (200, API)}), None, {"categories": ["Development", "Sales"]}
    )
    assert len(W.fetch(ctx)) == 5 and ctx.fetcher.urls == [W.API]


def test_the_feed_plugs_into_the_hook(tmp_path):
    assert F.available()["workingnomads"] is W
    conn = db.connect(tmp_path / "t.db")
    out = F.poll_feeds(
        conn, Settings(Cfg(max_age_days=3650)), FakeFetcher({W.API: (200, API)}), ["workingnomads"]
    )
    got = out["workingnomads"]
    assert got["jobs"] == 4 and got["other_region"] == 2 and got["passed"] == 2  # Global and APAC
    row = conn.execute(
        "SELECT status, board, url FROM found_jobs WHERE id = 'ats:workingnomads:2032572'"
    ).fetchone()
    assert (row["status"], row["board"]) == ("found", "workingnomads:feed")
    assert row["url"] == "https://www.workingnomads.com/job/go/2032572/"

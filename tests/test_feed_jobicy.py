"""Jobicy job feed. The fixture is a trimmed real geo=apac answer plus two jobs from the
unfiltered list; descriptions are cut short and the first one's last paragraph (with an Ashby link) is added.
Every other field is as Jobicy sent it (Wellhub's "Part-Time" too). No network: a fake fetcher serves it."""

import json
from pathlib import Path

import pytest

from jobsearch.ats.feeds import FeedContext, NeedsHuman, region_ok
from jobsearch.ats.feeds import jobicy as J
from jobsearch.ats.pipeline import Settings, review_only
from jobsearch.ats.relevance import rules

FIX = json.loads((Path(__file__).parent / "fixtures" / "jobicy" / "jobs.json").read_text())


class Cfg:
    def __init__(self, **values):
        self.values = values

    def get(self, key, default=None):
        return self.values.get(key, default)


class FakeFetcher:
    """Answers the fixture; `pages` > 1 hands out a nextCursor until the last page."""

    def __init__(self, status=200, pages=1, fail_after=None, body=None):
        self.status, self.pages, self.fail_after, self.body, self.urls = (
            status,
            pages,
            fail_after,
            body,
            [],
        )

    def get(self, url, as_text=False):
        self.urls.append(url)
        if self.body is not None:
            return 200, self.body
        if self.status != 200 or (self.fail_after is not None and len(self.urls) > self.fail_after):
            return (self.status if self.status != 200 else 503), None
        base = url.split("&cursor=")[0]
        page = sum(1 for u in self.urls if u.split("&cursor=")[0] == base)
        return 200, {**FIX, "nextCursor": f"c{page}" if page < self.pages else None}


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    slept = []
    monkeypatch.setattr(J, "_sleep", slept.append)
    monkeypatch.setattr(J, "_now", lambda: 1_764_000_000 + 25 * 60 + 7)  # minute 25 of an hour
    return slept


def _fetch(fetcher, **options):
    return J.fetch(FeedContext(fetcher, Settings(Cfg()), options))


def test_jobs_are_read_in_the_board_shape_with_jobgeo_as_location():
    jobs = {j["company"] + " / " + j["title"]: j for j in _fetch(FakeFetcher())}
    # Out: Wellhub's backend role is listed as Part-Time only.
    assert set(jobs) == {
        "Supabase / Software Engineer - Storage",
        "Supabase / Data API Engineer",
        "WIN Home Inspection / Software Engineer- Agentic AI & Integrations",
        "RevenueCat / Senior Product Manager, User Acquisition",
        "Thumbtack / Senior Financial Analyst (FP&A)",
        "Mythic / Compiler Engineer - Machine Learning Compiler",
    }
    j = jobs["Supabase / Software Engineer - Storage"]
    assert j["native_id"] == "156940"
    # their terms: the Jobicy listing
    assert j["url"] == "https://jobicy.com/jobs/156940-software-engineer-storage"
    assert (j["location"], j["remote"], j["workplace"]) == ("Worldwide", True, "Remote")
    assert j["department"] == "Software Engineering"
    assert j["posted_at"] == "2026-11-25T03:25:15+00:00"
    assert j["description"] and "<" not in j["description"]
    # Links in the description, for poll_feeds to register any ATS board; jobicy.com links are left out.
    assert j["links"] == [
        "https://supabase.com/docs/guides/storage",
        "https://jobs.ashbyhq.com/supabase",
    ]
    assert (
        jobs["RevenueCat / Senior Product Manager, User Acquisition"]["location"]
        == "APAC; EMEA; LATAM; Canada; USA"
    )
    assert (
        jobs["Mythic / Compiler Engineer - Machine Learning Compiler"]["location"] == "Canada; USA"
    )


def test_region_filter_keeps_worldwide_and_apac_and_drops_the_rest():
    kept = {j["company"] for j in _fetch(FakeFetcher()) if region_ok(j)}
    assert kept == {"Supabase", "WIN Home Inspection", "RevenueCat"}
    assert "Mythic" in {
        j["company"] for j in _fetch(FakeFetcher()) if region_ok(j, ["worldwide", "india", "us"])
    }


def test_kept_engineering_jobs_pass_the_rules():
    passing = {j["title"] for j in _fetch(FakeFetcher()) if region_ok(j) and rules(j) is None}
    assert {
        "Software Engineer - Storage",
        "Software Engineer- Agentic AI & Integrations",
    } <= passing
    assert "Senior Product Manager, User Acquisition" not in passing


def test_pages_follow_the_cursor_one_second_apart_up_to_max_pages(no_sleep):
    f = FakeFetcher(pages=10)
    jobs = _fetch(f, max_pages=3)
    assert len(f.urls) == 3 and no_sleep == [J.GAP, J.GAP]
    assert f.urls[0] == "https://jobicy.com/api/jobs?count=100&geo=apac"
    assert f.urls[1].endswith("&cursor=c1") and f.urls[2].endswith("&cursor=c2")
    assert len(jobs) == len({j["native_id"] for j in jobs}) == 6  # same jobs on each page: deduped


def test_each_geo_and_industry_is_its_own_search():
    f = FakeFetcher()
    _fetch(f, geos=["apac", "usa"], industries=["engineering", "admin"])
    assert f.urls == [
        f"https://jobicy.com/api/jobs?count=100&geo={g}&industry={i}"
        for g in ("apac", "usa")
        for i in ("engineering", "admin")
    ]


def test_a_403_needs_a_human_a_first_failure_fails_and_a_later_one_ends_the_search(caplog):
    with pytest.raises(NeedsHuman):
        _fetch(FakeFetcher(status=403))
    with pytest.raises(RuntimeError):
        _fetch(FakeFetcher(status=503))
    jobs = _fetch(FakeFetcher(pages=5, fail_after=1))
    assert len(jobs) == 6
    assert any(r.levelname == "WARNING" and "503" in r.getMessage() for r in caplog.records)


def test_a_success_false_answer_on_the_first_page_fails_with_its_message():
    with pytest.raises(RuntimeError, match="Jobicy answered success:false: Invalid geo"):
        _fetch(FakeFetcher(body={"success": False, "statusCode": 400, "error": "Invalid geo"}))


def test_a_run_at_minute_00_waits_until_01_first(monkeypatch, no_sleep):
    """Their fair use: don't hit the API at :00, when most integrations do."""
    hour = 1_764_000_000 - 1_764_000_000 % 3600
    monkeypatch.setattr(J, "_now", lambda: hour + 20)  # hh:00:20
    f = FakeFetcher()
    _fetch(f)
    assert no_sleep == [40] and len(f.urls) == 1


def test_built_in_review_only_hosts_always_apply_and_the_config_adds_to_them():
    s = Settings(Cfg(**{"ats.review_only_hosts": ["example.com"]}))
    assert {"example.com", "news.ycombinator.com"} <= set(s.review_only_hosts)
    # Signed in, Apply works
    assert (
        review_only("queued", "https://jobicy.com/jobs/156940-software-engineer-storage", s)[0]
        == "queued"
    )
    assert "jobicy.com" not in Settings(Cfg()).review_only_hosts

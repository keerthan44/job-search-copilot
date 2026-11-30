"""Himalayas job feed. The fixture is a trimmed real search answer; its last job is an
edited copy of the first with US-only timezones. No network: a fake fetcher serves it."""

import json
from pathlib import Path

import pytest

from jobsearch.ats.feeds import FeedContext, NeedsHuman
from jobsearch.ats.feeds import himalayas as H
from jobsearch.ats.pipeline import Settings
from jobsearch.ats.relevance import rules

FIX = json.loads((Path(__file__).parent / "fixtures" / "himalayas" / "search.json").read_text())


class Cfg:
    def get(self, key, default=None):
        return default


class FakeFetcher:
    """Every search answers the fixture."""

    def __init__(self, status=200):
        self.status, self.urls = status, []

    def get(self, url, as_text=False):
        self.urls.append(url)
        if self.status != 200:
            return self.status, None
        return 200, FIX


def _fetch(fetcher, **options):
    return H.fetch(FeedContext(fetcher, Settings(Cfg()), options))


def test_jobs_that_can_hire_from_india_are_kept_in_the_board_shape():
    jobs = {
        j["company"] + " / " + j["title"]: j for j in _fetch(FakeFetcher(), queries=["engineer"])
    }
    assert set(jobs) == {
        "Indigo VC / Full Stack Developer",
        "Twilio / Software Engineer (L3)",
        "Tolken / Senior Full Stack Engineer",
        "Canonical / Embedded Devices Software Solution Sales - All Roles",
    }
    # Out: South Africa only, an internship, a worldwide job that wants US hours only.
    j = jobs["Indigo VC / Full Stack Developer"]
    assert j["native_id"] == "indigo-vc/jobs/full-stack-developer"
    assert (
        j["url"]
        == "https://himalayas.app/companies/indigo-vc/jobs/full-stack-developer?utm_source=api"
    )
    assert (j["location"], j["remote"], j["workplace"]) == ("Worldwide", True, "Remote")
    assert j["posted_at"].startswith("2026-11-25")
    twilio = jobs["Twilio / Software Engineer (L3)"]
    assert twilio["location"] == "India (UTC+5.5)"
    # The full description, as plain text (the fixture keeps a trimmed real one).
    assert (
        twilio["description"].startswith("Who we are")
        and "Twilio" in twilio["description"]
        and "<" not in twilio["description"]
    )
    assert (
        jobs["Tolken / Senior Full Stack Engineer"]["location"]
        == "India (and 1 other country) (UTC-10 to UTC+14)"
    )
    assert (
        jobs["Canonical / Embedded Devices Software Solution Sales - All Roles"]["location"]
        == "India (and 247 other countries)"
    )


def test_only_jobs_a_person_living_in_india_can_take_in_ist_hours_and_still_open():
    base = FIX["jobs"][1]  # Twilio, India, UTC+5.5
    assert H.to_job(base)
    assert (
        H.to_job(
            {
                **base,
                "locationRestrictions": ["United States", "Canada"],
                "timezoneRestrictions": [],
            }
        )
        is None
    )
    assert (
        H.to_job(
            {
                **base,
                "locationRestrictions": ["India", "United Kingdom"],
                "timezoneRestrictions": [0, 1],
            }
        )
        is None
    )
    assert H.to_job({**base, "locationRestrictions": [], "timezoneRestrictions": [5, 5.5, 6]})
    assert H.to_job({**base, "expiryDate": 1700000000}) is None


def test_kept_jobs_meet_the_location_rule():
    for j in _fetch(FakeFetcher(), queries=["engineer"]):
        assert not (rules(j) or "").startswith(("location", "not remote")), j["location"]
    assert rules({**H.to_job(FIX["jobs"][0]), "title": "Backend Engineer"}) is None


def test_each_query_and_country_is_searched_once_without_a_page_param_and_jobs_are_deduped():
    """Robots.txt disallows /jobs*&page= and /jobs/*?page=, so only the first page is read."""
    f = FakeFetcher()
    jobs = _fetch(f, queries=["backend engineer", "voice AI"], countries=["India", "US"])
    assert len(f.urls) == 4 and not any("page" in u for u in f.urls)
    assert all(
        u.startswith("https://himalayas.app/jobs/api/search?") and "sort=recent" in u
        for u in f.urls
    )
    assert "q=backend+engineer&country=India" in f.urls[0]
    assert len(jobs) == len({j["native_id"] for j in jobs}) == 4


def test_a_403_needs_a_human_and_a_429_is_logged_and_ends_the_query(caplog):
    with pytest.raises(NeedsHuman):
        _fetch(FakeFetcher(status=403))
    assert _fetch(FakeFetcher(status=429), queries=["x"]) == []
    assert any(r.levelname == "WARNING" and "429" in r.getMessage() for r in caplog.records)

"""Remote OK feed: parsing a trimmed copy of the live API answer, the URL it opens, and the hook."""

import json
from pathlib import Path

import pytest

from jobsearch import db
from jobsearch.ats import feeds as F
from jobsearch.ats.feeds import remoteok as R
from jobsearch.ats.pipeline import Settings
from jobsearch.ats.relevance import rules

API = json.loads((Path(__file__).parent / "fixtures" / "feeds" / "remoteok_api.json").read_text())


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


def test_parse_skips_the_terms_and_fixes_the_text():
    jobs = R.parse(API)
    assert len(jobs) == len(API) - 1  # the first element is the legal notice
    by = {j["native_id"]: j for j in jobs}
    reddit = by["1138093"]
    assert (
        reddit["company"] == "Reddit"
        and reddit["location"] == "US Only"
        and reddit["remote"] is True
    )
    assert (
        reddit["url"]
        == "https://remoteok.com/remote-jobs/remote-senior-software-engineer-ai-science-platform-reddit-1138093"
    )
    # tags are junk
    assert reddit["posted_at"] == "2026-11-24T10:52:19+00:00" and reddit["department"] is None
    assert (
        "It’s built on shared interests" in reddit["description"]
        and "<div>" not in reddit["description"]
    )
    assert by["1137917"]["location"] == "München"
    assert by["1137805"]["location"] is None  # "" is no place, so the location rule lets it by


def test_the_rules_decide_not_the_tags():
    by = {j["native_id"]: j for j in R.parse(API)}
    assert rules(by["1138093"]) == "location: US Only"  # Senior titles pass; US Only does not
    assert rules(by["1138090"]) == "title: not an engineering role"
    # Supabase "Software Engineer AI Tooling", no location given
    assert rules(by["1137793"]) is None
    worldwide = {**by["1137793"], "location": "Worldwide"}
    assert rules(worldwide) is None
    assert rules({**worldwide, "location": "Europe"}) == "location: Europe"


def test_garbled_text_is_repaired_run_by_run():
    # "—" is not Latin-1: whole-string repair fails
    assert R._fix("It\xe2\x80\x99s \u2014 done") == "It\u2019s \u2014 done"
    assert R._fix("M\xc3\xbcnchen") == "München" and R._fix("café") == "café" and R._fix(None) == ""


def test_fetch_reads_the_tag_lists_once_per_job():
    ctx = F.FeedContext(
        FakeFetcher(
            {
                R.API: (200, API),
                f"{R.API}?tag=backend": (200, [API[0], API[4], API[5]]),
                f"{R.API}?tag=full%20stack": (503, None),
                f"{R.API}?tag=ai": (403, None),
            }
        ),
        None,
        {"tags": ["backend", "full stack", "ai"]},
    )
    jobs = R.fetch(ctx)
    # a 503 or 403 on a tag list is skipped
    assert len(jobs) == 5 and len({j["native_id"] for j in jobs}) == 5
    assert ctx.fetcher.urls == [
        R.API,
        f"{R.API}?tag=backend",
        f"{R.API}?tag=full%20stack",
        f"{R.API}?tag=ai",
    ]


@pytest.mark.parametrize("answer", [(403, None), (200, None), (200, {"error": "suspended"})])
def test_a_block_or_bot_check_on_the_main_list_needs_a_human(answer):
    with pytest.raises(F.NeedsHuman) as e:
        R.fetch(F.FeedContext(FakeFetcher({R.API: answer}), None, {"tags": []}))
    assert e.value.url == R.API


def test_an_outage_is_a_failure_not_a_human_problem():
    with pytest.raises(RuntimeError):
        R.fetch(F.FeedContext(FakeFetcher({R.API: (503, None)}), None, {"tags": []}))


def test_the_feed_plugs_into_the_hook(tmp_path, monkeypatch):
    assert F.available()["remoteok"] is R
    monkeypatch.setattr(R, "TAGS", [])
    conn = db.connect(tmp_path / "t.db")
    out = F.poll_feeds(
        conn, Settings(Cfg(max_age_days=3650)), FakeFetcher({R.API: (200, API)}), ["remoteok"]
    )
    assert out["remoteok"]["jobs"] == 5 and out["remoteok"]["passed"] == 2  # Treatwell and Supabase
    row = conn.execute(
        "SELECT status, board, url FROM found_jobs WHERE id = 'ats:remoteok:1137793'"
    ).fetchone()
    assert (row["status"], row["board"]) == ("found", "remoteok:feed") and "remoteok.com" in row[
        "url"
    ]

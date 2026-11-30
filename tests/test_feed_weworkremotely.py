"""We Work Remotely feed: RSS → jobs, location for the rules, ATS links, bot checks.
The fixture is the live full-stack feed, trimmed to 7 items with shortened descriptions. One
edit was made by hand: the Ashby job link in OpenTrain AI's description is invented, to test that path.
GitLab (Canada and US) and Lemon.io (70 countries, the US but not India) list countries without India."""

from pathlib import Path

import pytest

from jobsearch import db
from jobsearch.ats import feeds as F
from jobsearch.ats.feeds import weworkremotely as W
from jobsearch.ats.pipeline import Settings
from jobsearch.ats.relevance import rules

RSS = (Path(__file__).parent / "fixtures" / "weworkremotely" / "full-stack.rss").read_text(
    encoding="utf-8"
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
        assert as_text
        return self.answers.get(url, (404, None))


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "t.db")


def _by_company(jobs):
    return {j["company"]: j for j in jobs}


def test_items_become_jobs_in_the_board_shape():
    jobs = W.parse(RSS)
    assert len(jobs) == 5
    j = _by_company(jobs)["G-P"]
    assert j["title"] == "Software Engineer II" and j["native_id"] == "g-p-software-engineer-ii"
    assert j["url"] == "https://weworkremotely.com/remote-jobs/g-p-software-engineer-ii"
    assert j["remote"] is True and j["department"] == "Full-Stack Programming"
    assert j["posted_at"] == "2026-11-18T11:31:09+00:00"
    assert "<" not in j["description"] and j["description"]


def test_location_is_the_region_text_and_reads_for_the_rules():
    jobs = _by_company(W.parse(RSS))
    assert jobs["Customer.io"]["location"] == "Anywhere in the World"
    assert jobs["G-P"]["location"] == "Asia Only"
    assert jobs["Dropbox"]["location"] == "Europe Only"
    # <state>Washington</state> is not used
    assert jobs["OpenTrain AI"]["location"] == "Anywhere in the World"
    assert rules(jobs["G-P"]) is None and rules(jobs["OpenTrain AI"]) is None
    assert rules(jobs["Dropbox"]) == "location: Europe Only"  # Its senior title passes now
    assert rules({**jobs["Dropbox"], "title": "Software Engineer"}) == "location: Europe Only"


def test_rules_take_asia_as_a_place_india_is_in():
    job = {"title": "Software Engineer", "remote": True, "description": ""}
    assert rules({**job, "location": "Asia Only"}) is None
    assert rules({**job, "location": "Asia"}) is None
    assert rules({**job, "location": "Europe Only"}) == "location: Europe Only"


def test_a_country_list_without_india_drops_the_job():
    jobs = _by_company(W.parse(RSS))
    # Lemon.io's 70 countries name the US, not India
    assert "GitLab" not in jobs and "Lemon.io" not in jobs
    with_india = RSS.replace(
        "🇨🇦 Canada and 🇺🇸 United States of America",
        "🇨🇦 Canada, 🇮🇳 India, and 🇺🇸 United States of America",
    )
    j = _by_company(W.parse(with_india))["GitLab"]
    assert (
        j["location"] == "Canada; India; United States of America"
        and rules({**j, "title": "Backend Engineer"}) is None
    )


def test_countries_split_on_flags():
    assert W._countries("🇺🇸 United States of America, 🇦🇲 Armenia, and 🇬🇪 Georgia") == [
        "United States of America",
        "Armenia",
        "Georgia",
    ]
    assert W._countries(
        "🇵🇱 Poland and 🇬🇧 United Kingdom of Great Britain and Northern Ireland"
    ) == ["Poland", "United Kingdom of Great Britain and Northern Ireland"]
    assert W._countries("") == []


def test_a_company_ats_job_link_in_the_description_is_the_apply_url():
    j = _by_company(W.parse(RSS))["OpenTrain AI"]
    assert j["url"] == "https://jobs.ashbyhq.com/opentrain/1d2c3b4a-1111-2222-3333-444455556666"
    one = '<a href="https://jobs.lever.co/acme/1d2c3b4a-1111-2222-3333-444455556666">apply</a>'
    assert (
        W._ats_job_link(one + one.replace(">apply<", ">here<"))
        == "https://jobs.lever.co/acme/1d2c3b4a-1111-2222-3333-444455556666"
    )
    for not_a_job in (
        "https://jobs.ashbyhq.com/opentrain",
        "https://jobs.lever.co/acme/apply",
        "https://job-boards.greenhouse.io/acme/jobs",
        "https://acme.example/careers",
    ):
        assert W._ats_job_link(f'<a href="{not_a_job}">x</a>') is None, not_a_job
    two = one + '<a href="https://job-boards.greenhouse.io/acme/jobs/555">other role</a>'
    assert W._ats_job_link(two) is None  # two different jobs: which one is this listing is unclear


def test_fetch_reads_the_categories_and_drops_repeats():
    a, b = W.BASE.format("one"), W.BASE.format("two")
    f = FakeFetcher({a: (200, RSS), b: (200, RSS)})
    jobs = W.fetch(F.FeedContext(f, None, {"categories": ["one", "two"]}))
    assert f.urls == [a, b] and len(jobs) == 5
    f = FakeFetcher({W.BASE.format(c): (200, RSS) for c in W.DEFAULT_CATEGORIES})
    W.fetch(F.FeedContext(f, None, {}))
    assert f.urls == [W.BASE.format(c) for c in W.DEFAULT_CATEGORIES]


def test_a_bot_check_needs_a_human_but_a_plain_403_is_a_failure():
    page = "<!DOCTYPE html><html><head><title>Just a moment...</title></head><body>challenge-platform</body></html>"
    f = FakeFetcher({W.BASE.format("one"): (200, page)})
    with pytest.raises(F.NeedsHuman) as e:
        W.fetch(F.FeedContext(f, None, {"categories": ["one"]}))
    assert e.value.url == W.BASE.format("one")
    f = FakeFetcher({W.BASE.format("one"): (403, None)})
    with pytest.raises(RuntimeError):
        W.fetch(F.FeedContext(f, None, {"categories": ["one"]}))


def test_one_bad_category_is_skipped_but_all_bad_fails():
    ok, bad = W.BASE.format("ok"), W.BASE.format("bad")
    assert (
        len(
            W.fetch(
                F.FeedContext(
                    FakeFetcher({ok: (200, RSS), bad: (200, "not xml")}),
                    None,
                    {"categories": ["bad", "ok"]},
                )
            )
        )
        == 5
    )
    with pytest.raises(RuntimeError):
        W.fetch(F.FeedContext(FakeFetcher({}), None, {"categories": ["bad"]}))
    with pytest.raises(ValueError):
        W.parse('<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><rss><channel/></rss>')
    with pytest.raises(ValueError):  # the guard looks at everything before <rss, however long
        W.parse(
            '<?xml version="1.0"?>'
            + " " * 5000
            + '<!DOCTYPE x [<!ENTITY a "b">]><rss><channel/></rss>'
        )


def test_through_poll_feeds(conn, monkeypatch):
    f = FakeFetcher({W.BASE.format(c): (200, RSS) for c in W.DEFAULT_CATEGORIES})
    s = Settings(Cfg(**{"ats.max_age_days": 0}))
    out = F.poll_feeds(conn, s, f, ["weworkremotely"])["weworkremotely"]
    assert out["jobs"] == 5 and out["boards_added"] == 1
    row = conn.execute(
        "SELECT status, board FROM found_jobs WHERE id = 'ats:weworkremotely:g-p-software-engineer-ii'"
    ).fetchone()
    assert (row["status"], row["board"]) == ("found", "weworkremotely:feed")

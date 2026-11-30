"""HN "Who is hiring?" feed: thread lookup, header parsing, role splitting, links, and the run
through poll_feeds. Fixtures are eight real posts from the November 2026 thread; no network."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from jobsearch import db
from jobsearch.ats import feeds as F
from jobsearch.ats.feeds import hn
from jobsearch.ats.pipeline import Settings
from jobsearch.ats.relevance import rules

FIX = Path(__file__).parent / "fixtures" / "hn"
THREAD = json.loads((FIX / "thread.json").read_text())
SEARCH = json.loads((FIX / "search.json").read_text())
NOW = datetime(2026, 11, 25, tzinfo=UTC)


class Cfg:
    def __init__(self, **over):
        self.over = over

    def get(self, key, default=None):
        return self.over.get(key, default)


class FakeFetcher:
    def __init__(self, search=SEARCH, thread=THREAD):
        self.search, self.thread, self.urls = search, thread, []

    def get(self, url, as_text=False):
        self.urls.append(url)
        if "search_by_date" in url:
            return 200, self.search
        if url.endswith(f"/items/{self.thread['id']}"):
            return 200, self.thread
        return 404, None

    def location(self, url):
        self.urls.append(url)
        return GRNH.get(url)


GRNH = {
    "https://grnh.se/h4368vl55us": "https://job-boards.greenhouse.io/peregrinetechnologies/jobs/4721013005?gh_src=h4368vl55us"
}


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "t.db")


def post(cid):
    return next(c for c in THREAD["children"] if c["id"] == cid)


def test_the_newest_who_is_hiring_thread_is_read_not_who_wants_to_be_hired():
    assert [t["id"] for t in hn.threads(FakeFetcher(), now=NOW)] == ["50338728"]
    assert [t["id"] for t in hn.threads(FakeFetcher(), 2, now=NOW)] == ["50338728", "49922569"]
    # No thread in the last 45 days (whoishiring stopped): nothing, rather than months-old posts.
    assert hn.threads(FakeFetcher(), now=datetime(2027, 2, 1, tzinfo=UTC)) == []


def test_a_one_role_post():
    [j] = hn.parse_post(post(50338732))
    assert (j["native_id"], j["company"], j["title"]) == (
        "50338732-devops-engineer",
        "Simple Analytics",
        "DevOps Engineer",
    )
    assert (
        j["location"] == "REMOTE (worldwide, any timezone)"
        and j["remote"] is True
        and j["workplace"] == "Remote"
    )
    assert j["url"] == "https://www.simpleanalytics.com/jobs/devops"  # the post's jobs link
    assert j["posted_at"].startswith("2026-11-02") and "privacy-first analytics" in j["description"]
    assert "news.ycombinator.com/item?id=50338732" in j["description"]
    assert rules(j) is None


def test_a_role_list_becomes_one_job_per_role_with_the_header_location():
    jobs = hn.parse_post(post(50338907))
    assert [j["title"] for j in jobs] == [
        "Technical CSMs",
        "SRE",
        "Product Manager",
        "AI Research Engineer",
    ]
    # Keyed on the title, so an edit that reorders or adds roles keeps each role's id.
    assert [j["native_id"] for j in jobs] == [
        "50338907-technical-csms",
        "50338907-sre",
        "50338907-product-manager",
        "50338907-ai-research-engineer",
    ]
    assert {j["company"] for j in jobs} == {"PostHog"}
    # Hours outside India's: the location text is kept, so the rules see it.
    assert jobs[3]["location"] == "REMOTE (all remote); Hiring GMT-8 to GMT+2" and rules(
        jobs[3]
    ).startswith("location")


def test_seniority_alternatives_stay_one_role():
    [j] = hn.parse_post(post(50340242))
    assert j["title"] == "Senior or Lead Backend Engineer" and j["location"] == "Remote (US, CA)"
    assert rules(j) == "title: lead"  # Senior passes, lead does not


def test_roles_from_the_body_with_their_own_links_and_a_company_from_a_sentence():
    jobs = hn.parse_post(post(50339454))  # no resolver: the grnh.se links stay as they are
    assert {j["company"] for j in jobs} == {"Peregrine"}
    assert jobs[0]["title"] == "Staff SWE" and jobs[0]["url"] == "https://grnh.se/h4368vl55us"
    assert jobs[0]["remote"] is False and jobs[0]["workplace"] == "Onsite"


def test_a_grnh_se_short_link_is_resolved_once_and_its_board_registered():
    asked = []
    resolve = lambda u: asked.append(u) or GRNH.get(u)
    [j] = hn.parse_post(post(50339454), resolve=resolve)
    assert asked == ["https://grnh.se/h4368vl55us"]  # the first one only, though the post has six
    assert j["title"] == "" and j["links"] == [GRNH["https://grnh.se/h4368vl55us"]]


def test_fetcher_location_reads_the_redirect_without_following_it():
    import httpx

    from jobsearch.ats.fetch import Fetcher

    seen = []

    def handler(req):
        seen.append(str(req.url))
        return httpx.Response(301, headers={"Location": GRNH["https://grnh.se/h4368vl55us"]})

    f = Fetcher(client=httpx.Client(transport=httpx.MockTransport(handler)))
    f._check = lambda url: None  # no DNS in tests
    assert f.location("https://grnh.se/h4368vl55us") == GRNH["https://grnh.se/h4368vl55us"]
    assert seen == ["https://grnh.se/h4368vl55us"]
    f._check = lambda url: "local address"
    assert f.location("https://grnh.se/x") is None and len(seen) == 1


# A job seeker's post in the hiring thread (comment 50454490, the name replaced).
SEEKER_POST = {
    "id": 50454490,
    "created_at": "2026-11-20T10:00:00.000Z",
    "text": (
        "Jane Doe | Software Engineer &#x2F; Backend Engineer | India (REMOTE &#x2F; ONSITE)<p>I&#x27;m a software "
        "engineer focused on backend development, primarily working with Java, Spring Boot, and Python.<p>Technical Skills:\n"
        "- Languages: Java, Python, C++, JavaScript\n- Backend: Spring Boot, FastAPI, REST APIs"
    ),
}


def test_job_seekers_posts_are_not_jobs():
    assert hn.parse_post(SEEKER_POST) == []
    # A recruiter or founder writing in the first person is still a hiring post.
    hiring = {
        **SEEKER_POST,
        "text": SEEKER_POST["text"].split("<p>")[0]
        + "<p>I&#x27;m an independent recruiter for a startup.",
    }
    assert [j["title"] for j in hn.parse_post(hiring)] == ["Software Engineer", "Backend Engineer"]


def test_each_role_gets_the_link_on_its_own_line():
    jobs = hn.parse_post(post(50341570))
    assert [(j["title"], j["url"]) for j in jobs] == [
        ("Backend Engineer", "https://zed.dev/jobs/backend-engineer"),
        ("Product Designer", "https://zed.dev/jobs/product-designer"),
    ]


def test_a_post_with_an_ats_board_only_brings_its_board_links():
    [j] = hn.parse_post(post(50340584))
    assert j["title"] == "" and j["company"] == "Oklo"
    assert "https://job-boards.greenhouse.io/oklo" in j["links"]
    kept = hn.parse_post(post(50340584), keep_ats=True)  # ats.feed_options.hn.ats_posts: true
    assert kept and all(j["title"] and j["links"] for j in kept)


def test_closed_and_headerless_posts_are_skipped():
    assert hn.parse_post(post(50338809)) == []  # "UPDATE: We're no longer taking applications"
    assert hn.parse_post(post(50348693)) == []  # just "India"
    assert hn.parse_post({"id": 1, "text": None}) == []


def test_split_roles():
    assert hn._split_roles("Backend / Frontend Engineer") == [
        "Backend Engineer",
        "Frontend Engineer",
    ]
    assert hn._split_roles("Senior Software Engineer, Full Stack") == [
        "Senior Software Engineer, Full Stack"
    ]
    assert hn._split_roles("Senior/Staff Java Engineers, Account Executive") == [
        "Senior/Staff Java Engineers",
        "Account Executive",
    ]
    assert hn._split_roles("Systems Administrator (Infra, Storage, Backup)") == [
        "Systems Administrator (Infra, Storage, Backup)"
    ]
    assert hn._split_roles("Hiring Java Developer") == ["Java Developer"]
    assert hn._split_roles("Hiring Coordinator") == ["Hiring Coordinator"]


def test_fetch_and_poll_feeds_register_the_boards(conn, monkeypatch):
    monkeypatch.setattr(F, "available", lambda: {"hn": hn})
    fetcher = FakeFetcher()
    # 0: the fixture never ages out
    s = Settings(Cfg(**{"ats.feed_options": {"hn": {"threads": 1}}, "ats.max_age_days": 0}))
    out = F.poll_feeds(conn, s, fetcher, ["hn"], force=True)["hn"]
    assert len(fetcher.urls) == 3  # one search, one thread, one grnh.se link
    # Oklo's board from its links, Peregrine's from its grnh.se link; both posts give no HN jobs of their own.
    assert out["jobs"] == 8 and out["boards_added"] == 2
    assert (
        conn.execute(
            "SELECT found_via FROM ats_boards WHERE kind = 'greenhouse' AND slug = 'oklo'"
        ).fetchone()[0]
        == "feed:hn"
    )
    row = conn.execute(
        "SELECT status, board, company, role FROM found_jobs WHERE id = 'ats:hn:50338732-devops-engineer'"
    ).fetchone()
    assert tuple(row) == ("found", "hn:feed", "Simple Analytics", "DevOps Engineer")


def test_a_failed_read_is_an_error_not_an_empty_feed():
    class Down(FakeFetcher):
        def get(self, url, as_text=False):
            return 503, None

    with pytest.raises(RuntimeError):
        hn.fetch(F.FeedContext(Down(), None, {}))


def test_a_job_on_a_page_with_no_form_goes_to_review_not_the_queue(conn):
    from jobsearch.ats.pipeline import review_only, score_pending

    s = Settings(Cfg())
    assert review_only("queued", "https://news.ycombinator.com/item?id=1", s) == (
        "review",
        "review only: no form at news.ycombinator.com",
    )
    assert review_only("queued", "https://acme.example/jobs/1", s) == ("queued", None)
    assert review_only("filtered", "https://news.ycombinator.com/item?id=1", s) == (
        "filtered",
        None,
    )
    assert (
        review_only(
            "queued",
            "https://weworkremotely.com/x",
            Settings(Cfg(**{"ats.review_only_hosts": ["weworkremotely.com"]})),
        )[0]
        == "review"
    )

    class LLM:
        def json(self, system, prompt, schema):
            return {"reason": "fits", "score": 9}

    for jid, url in (
        ("ats:hn:1-backend-engineer", "https://news.ycombinator.com/item?id=1"),
        ("ats:hn:2-backend-engineer", "https://acme.example/jobs/2"),
    ):
        conn.execute(
            "INSERT INTO found_jobs(id, source, url, company, role, easy_apply, status, apply_url, found_at, updated_at, board) "
            "VALUES(?, 'ats', ?, 'Acme', 'Backend Engineer', 0, 'found', ?, '2026-11-25', '2026-11-25', 'hn:feed')",
            (jid, url, url),
        )
    out = score_pending(conn, LLM(), "profile", s)
    assert out["queued"] == 1 and out["review"] == 1
    row = conn.execute(
        "SELECT status, score, score_reason, reason FROM found_jobs WHERE id = 'ats:hn:1-backend-engineer'"
    ).fetchone()
    assert tuple(row) == ("review", 9, "fits", "review only: no form at news.ycombinator.com")


def test_workable_subdomain_boards():
    from jobsearch.ats import boards as B

    assert B.slug_from_url("https://acme.workable.com/jobs/123") == ("workable", "acme")
    assert B.slug_from_url("https://apply.workable.com/j/AB12CD") is None

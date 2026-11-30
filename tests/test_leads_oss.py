"""Open-source way in: finding a company's GitHub org without picking a same-name stranger,
the repo facts, Qwen's score (kept out of the rank), the pipeline step and the dashboard data."""

import pytest

from jobsearch import db
from jobsearch.leads import dashboard, oss, rank, store
from jobsearch.leads.github import RateLimited
from jobsearch.leads.sources import yc
from tests.test_leads import YC_ITEM


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "t.db")


def add_lead(conn, **over) -> int:
    lead_id, _ = store.upsert_company(conn, yc.record({**YC_ITEM, **over}))
    return lead_id


def repo(name, stars=5, **kw):
    return {
        "name": name,
        "html_url": f"https://github.com/x/{name}",
        "description": f"{name} repo",
        "language": "Python",
        "stargazers_count": stars,
        "forks_count": 1,
        "pushed_at": "2026-11-10T00:00:00Z",
        "open_issues_count": 3,
        "fork": False,
        "archived": False,
        "topics": [],
        **kw,
    }


class FakeGitHub:
    def __init__(self, owners, repos=None, search=(), starters=4, limit_after=None):
        self.owners, self.repo_map, self.search, self.starters = (
            owners,
            repos or {},
            list(search),
            starters,
        )
        self.calls, self.limit_after = [], limit_after

    def _tick(self, what):
        self.calls.append(what)
        if self.limit_after is not None and len(self.calls) > self.limit_after:
            raise RateLimited(0)

    def owner(self, login):
        self._tick(("owner", login))
        return self.owners.get(login.lower())

    def repos(self, login, kind="orgs", n=30):
        self._tick(("repos", login))
        return self.repo_map.get(login.lower(), [])

    def search_orgs(self, text, n=3):
        self._tick(("search", text))
        return self.search

    def issue_count(self, query):
        self._tick(("issues", query))
        return self.starters


class FakeWeb:
    def __init__(self, links=()):
        self.links = list(links)

    def page(self, url, use_cache=True):
        return {"url": url, "status": 200, "text": "", "links": self.links}


class FakeQwen:
    model = "qwen-test"

    def __init__(self, score=7):
        self.prompts, self.score = [], score

    def json(self, system, prompt, schema):
        self.prompts.append(prompt)
        return {"quotes": ["voxly-sdk"], "reason": "Active Python SDK.", "score": self.score}


def org(login, blog="", name=None, kind="Organization"):
    return {
        "login": login,
        "name": name,
        "blog": blog,
        "type": kind,
        "html_url": f"https://github.com/{login}",
    }


def test_org_from_site_link_and_repo_facts(conn):
    lid = add_lead(conn)
    gh = FakeGitHub(
        {"voxly-hq": org("voxly-hq")},
        {"voxly-hq": [repo("voxly-sdk", 40), repo("old", 2, fork=True), repo("site", 1)]},
    )
    web = FakeWeb(
        [
            ("GitHub", "https://github.com/voxly-hq"),
            ("Star us", "https://github.com/voxly-hq/voxly-sdk"),
            ("A post", "https://github.com/someone/thing"),
        ]
    )
    facts = oss.lookup(conn, gh, web, lid)
    assert facts["login"] == "voxly-hq" and facts["via"] == "site" and facts["repo_count"] == 2
    assert [r["name"] for r in facts["repos"]] == [
        "voxly-sdk",
        "site",
    ]  # forks dropped, most stars first
    assert facts["starter_issues"] == 4 and "org%3Avoxly-hq" in facts["starter_url"]
    assert store.lead(conn, lid)["oss"]["login"] == "voxly-hq"


def test_same_name_stranger_is_not_picked(conn):
    lid = add_lead(conn)  # voxly.ai
    stranger = org("voxly", blog="https://voxly.de")  # same name, another company's site
    gh = FakeGitHub({"voxly": stranger}, {"voxly": [repo("unrelated")]}, search=["voxly"])
    facts = oss.lookup(conn, gh, FakeWeb(), lid)
    assert facts == {"login": None}
    assert ("search", "Voxly") in gh.calls


def test_guess_counts_when_the_profile_site_is_the_domain(conn):
    lid = add_lead(conn)
    gh = FakeGitHub({"voxly": org("voxly", blog="voxly.ai")}, {"voxly": [repo("core", 100)]})
    facts = oss.lookup(conn, gh, FakeWeb(), lid)
    assert facts["login"] == "voxly" and facts["via"] == "name"


def test_score_kept_out_of_the_rank_and_rescored_only_on_change(conn):
    lid = add_lead(conn)
    gh = FakeGitHub(
        {"voxly": org("voxly", blog="https://voxly.ai")}, {"voxly": [repo("voxly-sdk", 40)]}
    )
    oss.lookup(conn, gh, FakeWeb(), lid)
    q = FakeQwen(7)
    assert oss.score(conn, q, lid, "PROFILE", "2026-11-18") == 7
    assert "PROFILE" in q.prompts[0] and "voxly-sdk [Python] 40 stars" in q.prompts[0]
    # same facts: no call
    assert oss.score(conn, q, lid, "PROFILE", "2026-11-18") == 7 and len(q.prompts) == 1
    co = store.lead(conn, lid)
    assert co["scores"]["oss"]["score"] == 7
    assert "Open-source" not in rank._brief(co)  # Sonnet doesn't see it
    c = dashboard.card(co)
    assert [
        p["param"] for p in c["params"]
    ] == []  # the three ranked meters only (none scored here)
    assert (
        c["oss"]["score"] == 7
        and c["oss"]["repos"][0]["name"] == "voxly-sdk"
        and c["oss"]["starter_issues"] == 4
    )


def test_no_repos_scores_zero_without_a_call(conn):
    lid = add_lead(conn)
    oss.lookup(conn, FakeGitHub({}), FakeWeb(), lid)
    q = FakeQwen()
    assert oss.score(conn, q, lid, "P", "2026-11-18") == 0 and not q.prompts
    assert "No public GitHub repos" in store.lead(conn, lid)["scores"]["oss"]["reason"]
    # not looked up
    assert oss.score(conn, q, add_lead(conn, slug="b", name="Bee"), "P", "2026-11-18") is None


def test_pipeline_step_stops_at_the_rate_limit_and_scores_what_it_has(conn):
    from types import SimpleNamespace as NS

    from jobsearch.leads.pipeline import Runner

    a = add_lead(conn)
    b = add_lead(conn, slug="b", name="Bee", website="https://bee.dev")
    r = Runner.__new__(Runner)
    r.conn, r.limit, r.holding, r.wait_for_gpu, r.today = conn, None, False, False, "2026-11-18"
    r.stats = {"oss": 0}
    r.svc = NS(llm=FakeQwen(6))
    r.web = FakeWeb()
    r.gh = FakeGitHub(
        {"voxly": org("voxly", blog="voxly.ai")}, {"voxly": [repo("sdk")]}, limit_after=3
    )
    r.open_source("P")
    assert store.lead(conn, a)["oss"]["login"] == "voxly"
    assert store.lead(conn, b)["oss"] is None  # waits for the limit
    assert r.stats["oss"] == 1
    assert oss.due({"oss_at": store.lead(conn, a)["oss_at"]}) is False and oss.due({"oss_at": None})


def test_sheet_has_the_open_source_columns(conn):
    lid = add_lead(conn)
    oss.lookup(
        conn,
        FakeGitHub({"voxly": org("voxly", blog="voxly.ai")}, {"voxly": [repo("sdk")]}),
        FakeWeb(),
        lid,
    )
    oss.score(conn, FakeQwen(5), lid, "P", "2026-11-18")
    rows = dashboard.sheet_rows(conn)
    assert rows[0][-2:] == ["Open source", "GitHub"] and rows[1][-2:] == [
        5,
        "https://github.com/voxly",
    ]


def test_rejected_token_is_dropped_and_reported_once():
    from types import SimpleNamespace as NS

    from jobsearch.leads.github import GitHub

    seen, notes = [], []

    class Client:
        def get(self, url, params=None, headers=None, timeout=0):
            seen.append("Authorization" in headers)
            ok = "Authorization" not in headers
            return NS(
                status_code=200 if ok else 401,
                headers={},
                json=lambda: {"login": "x"},
                raise_for_status=lambda: None,
            )

    gh = GitHub(Client(), "expired")
    gh.on_rejected = lambda: notes.append(1)
    assert gh.owner("x") == {"login": "x"} and gh.owner("y") == {"login": "x"}
    assert seen == [True, False, False] and notes == [1]

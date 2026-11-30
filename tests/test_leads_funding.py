"""Funding news into leads: the feed readers on real saved items,
the splitter, the YC / major tags, the Qwen panel with its discussion round, Sonnet's tie-break, and
the job-board reader. No network: feeds are fixtures, the web, Qwen and Sonnet are fakes."""

import json
from pathlib import Path

import pytest

from jobsearch import db
from jobsearch.leads import ats, chunks, funding, panel, store
from jobsearch.leads.score import dossier, money_line
from jobsearch.leads.sources import funding as feeds
from jobsearch.leads.web import html_to_text
from tests.test_leads import add_lead

FIX = Path(__file__).parent / "fixtures" / "funding"


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "t.db")


# --- feeds (real items saved in testing) ------------------------------------------------------------


def test_strictlyvc_reads_one_deal_per_paragraph_and_skips_new_funds():
    deals = feeds.parse_strictlyvc((FIX / "strictlyvc.xml").read_text())
    by = {d.name: d for d in deals}
    assert len(deals) > 10 and all(d.name for d in deals)
    arva = by["Arva AI"]
    assert (arva.amount_usd, arva.round, arva.country, arva.location) == (
        20e6,
        "Series A",
        "US",
        "New York",
    )
    assert "Y Combinator" in arva.investors and arva.lead_text.startswith("Arthur Ventures")
    assert "utm_" not in arva.url
    assert by["Genesis AI"].country == "other"  # Paris
    xml = (FIX / "strictlyvc.xml").read_text()
    assert 'id="new-funds"' not in xml or not any(
        d.text in xml.split('id="new-funds"')[1][:20000] for d in deals
    )


def test_alleywatch_daily_report_gives_founders_and_the_company_page():
    deals = feeds.parse_alleywatch((FIX / "alleywatch.xml").read_text())
    finch = next(d for d in deals if d.name == "Finch Legal")
    assert (finch.amount_usd, finch.country, finch.location) == (65.5e6, "US", "New York")
    assert finch.founders == ["Viraj Bindra", "Ben Weems"]
    assert finch.company_url == "https://funding.alleywatch.com/companies/finch-legal"
    assert finch.text.startswith("[LegalTech]")


def test_tfn_reads_titles_and_leaves_unreadable_names_to_qwen():
    deals = feeds.parse_tfn((FIX / "tfn.xml").read_text())
    by = {d.name: d for d in deals}
    assert (
        by["Speakeasy"].company_url == "https://spkeasy.com/"
        and by["Speakeasy"].round == "Series A"
    )
    assert by["Tesorai"].amount_usd == 5.3e6
    unnamed = [d for d in deals if not d.name]
    assert unnamed and all(d.needs_llm for d in unnamed)


@pytest.mark.parametrize(
    "text, want",
    [
        ("raised a $22 million seed round", ("$22 million", 22e6)),
        ("bags €7.3 million", ("€7.3 million", round(7.3e6 * 1.08))),
        ("£2.2m to automate", ("£2.2m", round(2.2e6 * 1.27))),
        ("$1.2 billion Series E", ("$1.2 billion", 1.2e9)),
        ("costs $20 a month", (None, None)),
    ],
)
def test_money(text, want):
    assert feeds.money(text) == want


# --- splitting long text ----------------------------------------------------------------------------


def test_split_keeps_windows_small_and_overlapping():
    paras = [f"Paragraph {i}. " + ("word " * 120) for i in range(40)]
    windows = chunks.split("\n\n".join(paras), size=2000, overlap=300)
    assert len(windows) > 5 and all(len(w) <= 2000 + 300 + 10 for w in windows)
    for a, b in zip(windows, windows[1:]):
        assert a[-200:].split()[-1] in b  # the boundary is in both
    assert chunks.split("short") == ["short"] and chunks.split("") == []


def test_quotes_must_be_in_the_text_and_merge_keeps_conflicts():
    text = "We’re a remote-first team building voice agents.\nFounded by Asha Rao (CEO)."
    assert chunks.quoted("we're a remote-first   team", text)
    assert not chunks.quoted("fully in office", text)
    assert not chunks.quoted("We", text)  # too short to mean anything
    got = chunks.merge(
        [
            {"people": [{"value": "Asha Rao", "quote": "Asha Rao"}], "location": "SF"},
            {
                "people": [
                    {"value": "asha rao", "quote": "Asha"},
                    {"value": "Ben", "quote": "Ben"},
                ],
                "location": "London, UK",
            },
        ],
        ("people",),
        ("location",),
    )
    assert [p["value"] for p in got["people"]] == ["Asha Rao", "Ben"]
    assert got["location"] == "London, UK" and got["conflicts"] == {"location": ["SF"]}


# --- tags ----------------------------------------------------------------------------------------------


def deal(name="Voxly", text=None, **kw):
    return feeds.Deal(
        source=kw.pop("source", "strictlyvc"),
        url=kw.pop("url", f"https://news.example/{name}"),
        name=name,
        published=kw.pop("published", "2026-11-18"),
        text=text
        or f"{name}, a two-year-old New York startup building voice agents, raised a $4 million seed round.",
        **kw,
    )


YC_LIST = [
    {"name": "Ramp", "website": "https://ramp.dev", "batch": "W24"},
    {"name": "Voxly", "website": "https://www.voxly.ai", "batch": "Summer 2026"},
]


def test_yc_needs_the_domain_or_the_news_never_the_name_alone():
    yc = funding.YCIndex(YC_LIST)
    assert funding.tags([deal("Ramp")], "ramp.com", yc)["yc"] is False  # same name, other company
    assert funding.tags([deal("Voxly")], "voxly.ai", yc)["yc"] is True
    named = deal("Ramp", text="Ramp, with Y Combinator also investing, raised $5 million.")
    assert funding.tags([named], None, yc)["yc"] is True
    assert (
        funding.tags([deal("Nova", text="Nova (YC F26) raised $2 million.")], None, yc)["yc"]
        is True
    )


def test_major_rounds():
    yc = funding.YCIndex([])
    assert funding.tags([deal(round="Series B", amount_usd=30e6)], None, yc)["major"]
    assert funding.tags([deal(round="Seed", amount_usd=60e6)], None, yc)["major"]
    assert funding.tags(
        [deal(round="Seed", amount_usd=5e6, lead_text="Sequoia Capital")], None, yc
    )["major"]
    t = funding.tags(
        [deal(round="Series A", amount_usd=12e6, lead_text="Arthur Ventures")], None, yc
    )
    assert not t["major"] and t["why"] == ""


# --- the panel ------------------------------------------------------------------------------------------


class PanelQwen:
    """Answers each judge from a table {judge: [round1, round2]}; facts calls get `facts`."""

    def __init__(self, verdicts=None, facts=None, quote="voice agents"):
        self.verdicts, self.facts, self.quote, self.calls = verdicts or {}, facts, quote, []

    def json(self, system, prompt, schema):
        self.calls.append(prompt)
        if schema is panel.FACTS_SCHEMA:
            return self.facts or {
                "what_they_do": "Voice agents for clinics",
                "location": "New York",
                "people": [{"value": "Asha Rao - CEO", "quote": "Asha Rao"}],
                "product": [{"value": "voice agents", "quote": "voice agents for clinics"}],
                "hiring": [{"value": "hiring", "quote": "made up and not on the page"}],
                "remote": [],
                "stage": [],
            }
        if schema is funding.EXTRACT_SCHEMA:
            return {"is_funding_round": True, "company": "each::labs", "round": "Seed"}
        judge = prompt.split("YOUR QUESTION (")[1].split(")")[0]
        n = 1 if "THE OTHER JUDGES" in prompt else 0
        v = (self.verdicts.get(judge) or ["yes"])[
            min(n, len(self.verdicts.get(judge) or ["yes"]) - 1)
        ]
        return {
            "verdict": v,
            "confidence": 0.8,
            "reason": f"{judge} says {v}",
            "quotes": [self.quote],
        }


FACTS = "FUNDING NEWS:\n- Voxly raised $4M. It builds voice agents for clinics.\nCOMPANY WEBSITE: https://voxly.ai"


def test_panel_agrees_in_one_round():
    q = PanelQwen()
    out = panel.run(q, FACTS)
    assert out["decision"] == "add" and len(out["rounds"]) == 1 and len(q.calls) == 4


def test_panel_discusses_when_undecided_and_can_change_its_mind():
    q = PanelQwen({"identity": ["unsure", "yes"]})
    out = panel.run(q, FACTS)
    assert len(out["rounds"]) == 2 and out["decision"] == "add"
    discussion = [c for c in q.calls if "THE OTHER JUDGES" in c]
    assert (
        len(discussion) == 4
        and "relevance: yes" in discussion[0]
        and "YOUR FIRST ANSWER: unsure" in discussion[0]
    )


def test_a_firm_verdict_with_no_real_quote_counts_as_unsure():
    out = panel.run(PanelQwen(quote="something the facts never said"), FACTS)
    assert (
        all(v["verdict"] == "unsure" for v in out["rounds"][-1].values())
        and out["decision"] == "unsure"
    )


@pytest.mark.parametrize(
    "v, want",
    [
        (
            {"identity": "yes", "relevance": "yes", "reachability": "unsure", "remote": "unsure"},
            "add",
        ),
        ({"identity": "yes", "relevance": "yes", "reachability": "no", "remote": "unsure"}, "add"),
        ({"identity": "yes", "relevance": "yes", "reachability": "no", "remote": "no"}, "unsure"),
        ({"identity": "no", "relevance": "yes", "reachability": "yes", "remote": "yes"}, "reject"),
        ({"identity": "yes", "relevance": "no", "reachability": "yes", "remote": "yes"}, "reject"),
        (
            {"identity": "unsure", "relevance": "yes", "reachability": "yes", "remote": "yes"},
            "unsure",
        ),
    ],
)
def test_decide(v, want):
    assert panel.decide({k: {"verdict": x} for k, x in v.items()}) == want


def test_site_facts_drop_made_up_quotes_and_read_long_sites_in_windows():
    q = PanelQwen()
    long = "\n\n".join(["Voice agents for clinics. Asha Rao runs it."] + ["filler text " * 60] * 30)
    got = panel.site_facts(q, [{"url": "https://voxly.ai", "text": long}])
    assert got["windows"] > 1 and len(q.calls) == got["windows"]
    assert got["hiring"] == []  # its quote isn't on the page
    assert got["product"][0]["value"] == "voice agents"


# --- the whole step -------------------------------------------------------------------------------------


class Resp:
    def __init__(self, status=200, text="", data=None):
        self.status_code, self.text, self._data = status, text, data

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class FundWeb:
    def __init__(self, pages=None, raw=None, results=None):
        self.pages, self.raws, self.results = pages or {}, raw or {}, results or {}

    def raw(self, url, accept_json=False, headers=None):
        if url == funding.YC_ALL:
            return Resp(data=YC_LIST)
        r = self.raws.get(url)
        return r if isinstance(r, Resp) else Resp(404)

    def page(self, url, use_cache=True):
        html = self.pages.get(url)
        text, links = html_to_text(html or "", url)
        return {
            "url": url,
            "status": 200 if html is not None else 404,
            "text": text,
            "links": links,
        }

    def search(self, q, n=8, strict=False):
        return next((v for k, v in self.results.items() if k in q), [])


class Sonnet:
    def __init__(self, fail=False):
        self.fail, self.prompts = fail, []

    def structured(self, prompt, schema, tools=False, timeout=600):
        self.prompts.append(prompt)
        if self.fail:
            raise RuntimeError("usage limit")
        keys = [k.split(" ===")[0] for k in prompt.split("=== key: ")[1:]]
        return {"rulings": [{"key": k, "decision": "add", "why": "software company"} for k in keys]}


SITE = "<html><body><h1>Voxly</h1><p>Voxly builds voice agents for clinics. We are a remote-first team.</p></body></html>"


def store_deals(conn, *deals):
    assert funding.save_deals(conn, list(deals)) == len(deals)


def test_new_company_is_added_with_its_round_and_founders(conn):
    d = deal(
        "Voxly",
        source="alleywatch",
        company_url="https://funding.alleywatch.com/companies/voxly",
        founders=["Asha Rao"],
        amount="$4M",
        amount_usd=4e6,
        round="Seed",
        country="US",
        location="New York",
    )
    store_deals(conn, d)
    web = FundWeb(
        pages={"https://voxly.ai": SITE},
        raw={
            d.company_url: Resp(
                text='<script>{"@type":"Organization","url":"https://voxly.ai"}</script>'
            )
        },
    )
    stats = funding.process(conn, web, PanelQwen(), Sonnet())
    assert stats["added"] == 1
    row = conn.execute("SELECT * FROM funding_rounds").fetchone()
    assert (row["decision"], row["website"], row["found_by"]) == (
        "add",
        "https://voxly.ai",
        "AlleyWatch company page",
    )
    co = store.lead(conn, row["lead_id"])
    assert (co["source"], co["domain"], co["yc"], co["batch_date"]) == (
        "funding",
        "voxly.ai",
        1,
        "2026-11-18",
    )
    assert co["last_round"]["round"] == "Seed" and co["people"][0]["name"] == "Asha Rao"
    assert "Raised $4M Seed" in co["news"][0]["title"]
    assert "Money: raised $4M Seed" in money_line(
        co, "2026-11-19"
    ) and "Found in funding news (YC company)" in dossier(co)
    assert json.loads(row["panel"])["rounds"][0]["identity"]["verdict"] == "yes"
    # decided: not asked again
    assert funding.process(conn, web, PanelQwen(), Sonnet())["companies"] == 0


def test_a_round_for_a_company_already_on_the_dashboard_is_attached(conn):
    lid = add_lead(conn)  # YC lead voxly.ai
    store_deals(
        conn,
        deal(
            "Voxly",
            text="Voxly, a New York startup, raised a $9 million Series A with Y Combinator.",
            amount="$9 million",
            amount_usd=9e6,
            round="Series A",
            country="US",
        ),
    )
    q = PanelQwen()
    stats = funding.process(conn, FundWeb(), q, None)
    assert stats["attached"] == 1 and q.calls == []  # no panel for a known company
    co = store.lead(conn, lid)
    assert (
        co["last_round"]["amount"] == "$9 million"
        and co["news"][0]["title"] == "Raised $9 million Series A"
    )


def test_same_name_as_a_yc_lead_without_yc_in_the_news_is_not_attached(conn):
    add_lead(conn, slug="ramp", name="Ramp", website="https://ramp.dev")
    store_deals(
        conn,
        deal(
            "Ramp",
            text="Ramp, a New York startup, raised $500 million.",
            country="US",
            company_url="https://ramp.com",
        ),
    )
    web = FundWeb(pages={"https://ramp.com": "<p>Ramp: finance automation software</p>"})
    stats = funding.process(conn, web, PanelQwen(quote="a New York startup"), None)
    assert stats["attached"] == 0 and stats["added"] == 1


def test_rejected_and_skipped_and_no_site(conn):
    store_deals(
        conn,
        deal("Biolab", country="US", company_url="https://biolab.bio"),
        deal("Parisco", country="other"),
        deal("Ghost", country="US"),
    )
    web = FundWeb(
        pages={"https://biolab.bio": "<p>Biolab: voice agents? no, wet lab drug discovery</p>"}
    )
    stats = funding.process(conn, web, PanelQwen({"relevance": ["no"]}), None)
    assert (stats["rejected"], stats["skipped"], stats["no_site"]) == (1, 1, 1)
    got = {
        r["name"]: r["decision"] for r in conn.execute("SELECT name, decision FROM funding_rounds")
    }
    assert got == {"Biolab": "reject", "Parisco": "skipped", "Ghost": "no_site"}
    # looked for again on the next run
    assert funding.process(conn, web, PanelQwen(), None)["no_site"] == 1


def test_unsure_goes_to_sonnet_and_waits_when_sonnet_fails(conn):
    store_deals(conn, deal("Voxly", country="US", company_url="https://voxly.ai"))
    web = FundWeb(pages={"https://voxly.ai": SITE})
    undecided = PanelQwen({"identity": ["unsure", "unsure"]})
    stats = funding.process(conn, web, undecided, Sonnet(fail=True))
    assert stats["unsure"] == 1 and stats["sonnet"] == 0
    assert conn.execute("SELECT decision FROM funding_rounds").fetchone()[0] == "unsure"  # parked
    sonnet = Sonnet()
    stats = funding.process(conn, web, undecided, sonnet)  # next run: the parked one goes to Sonnet
    grp = conn.execute("SELECT grp FROM funding_rounds").fetchone()[0]
    assert (
        stats["sonnet"] == 1
        and f"key: {grp} ===" in sonnet.prompts[0]
        and "identity: unsure" in sonnet.prompts[0]
    )
    row = conn.execute("SELECT * FROM funding_rounds").fetchone()
    assert (
        row["decision"] == "add"
        and row["lead_id"]
        and row["reason"].startswith("Sonnet: software company")
    )
    assert json.loads(row["panel"])["sonnet"]["decision"] == "add"


def test_website_from_a_search_must_look_like_the_name(conn):
    store_deals(conn, deal("Voxly", country="US"))
    web = FundWeb(
        pages={"https://voxly.ai": SITE},
        results={
            "Voxly": [
                {"url": "https://techcrunch.com/voxly", "title": "", "snippet": ""},
                {"url": "https://other.com/", "title": "", "snippet": ""},
                {"url": "https://www.voxly.ai/about", "title": "", "snippet": ""},
            ]
        },
    )
    funding.process(conn, web, PanelQwen(), None)
    row = conn.execute("SELECT website, found_by FROM funding_rounds").fetchone()
    assert (row["website"], row["found_by"]) == (
        "https://voxly.ai",
        "search (to be confirmed by the panel)",
    )


def test_qwen_names_what_regex_could_not(conn):
    d = feeds.Deal(
        "tfn",
        "https://techfundingnews.com/x",
        None,
        "2026-11-18",
        "each::labs bags $7M seed to build AI workflows. each::labs, an Istanbul startup...",
        needs_llm=True,
    )
    web = FundWeb(raw={feeds.FEEDS["tfn"]: Resp(text="<rss/>")})
    import jobsearch.leads.sources.funding as f

    orig = f.fetch_all
    f.fetch_all = lambda web, since, feeds=None, pages=3: [d]
    try:
        assert funding.collect(conn, web, PanelQwen(), "2026-11-19") == 1
    finally:
        f.fetch_all = orig
    assert conn.execute("SELECT name, round FROM funding_rounds").fetchone()[:] == (
        "each::labs",
        "Seed",
    )


# --- job boards --------------------------------------------------------------------------------------------


def test_job_board_found_from_the_careers_page_and_read():
    web = FundWeb(
        pages={
            "https://voxly.ai": '<a href="/careers">Careers</a>',
            "https://voxly.ai/careers": '<a href="https://jobs.ashbyhq.com/voxly">Open roles</a>',
        },
        raw={
            "https://api.ashbyhq.com/posting-api/job-board/voxly": Resp(
                data={
                    "jobs": [
                        {
                            "title": "Backend Engineer",
                            "location": "New York",
                            "isRemote": True,
                            "jobUrl": "https://jobs.ashbyhq.com/voxly/1",
                            "department": "Engineering",
                        },
                        {"title": "Hidden", "isListed": False},
                    ]
                }
            )
        },
    )
    board, jobs = ats.find_jobs(web, "https://voxly.ai", "Voxly")
    assert board == "https://jobs.ashbyhq.com/voxly"
    assert jobs == [
        {
            "title": "Backend Engineer",
            "kind": "Engineering",
            "location": "New York (Remote)",
            "url": "https://jobs.ashbyhq.com/voxly/1",
        }
    ]


def test_no_board_link_means_no_guessing():
    web = FundWeb(pages={"https://voxly.ai": "<p>no careers link</p>"})
    assert ats.find_jobs(web, "https://voxly.ai") == (None, [])


def test_funding_source_detail_stores_jobs(conn):
    store_deals(conn, deal("Voxly", country="US", company_url="https://voxly.ai"))
    web = FundWeb(
        pages={"https://voxly.ai": SITE + '<a href="https://boards.greenhouse.io/voxly">Jobs</a>'},
        raw={
            "https://boards-api.greenhouse.io/v1/boards/voxly/jobs": Resp(
                data={
                    "jobs": [
                        {
                            "title": "Full Stack Engineer",
                            "location": {"name": "Remote (US)"},
                            "absolute_url": "https://x/1",
                        }
                    ]
                }
            )
        },
    )
    funding.process(conn, web, PanelQwen(), None)
    lid = conn.execute("SELECT lead_id FROM funding_rounds").fetchone()[0]
    feeds.FundingSource(web).detail(conn, lid)
    co = store.lead(conn, lid)
    assert (
        co["jobs"][0]["title"] == "Full Stack Engineer"
        and co["is_hiring"] == 1
        and co["status"] == "detailed"
    )
    assert co["links"]["jobs"] == "https://boards.greenhouse.io/voxly"


def test_news_deals_are_kept_when_form_d_fails(conn, monkeypatch):
    """A Form D error made collect() raise, so the pipeline skipped process() and the 152 news
    deals already stored were never reviewed (0 non-YC leads)."""
    d = feeds.Deal(
        "tfn",
        "https://techfundingnews.com/x",
        None,
        "2026-11-18",
        "each::labs bags $7M seed to build AI workflows. each::labs, an Istanbul startup...",
        needs_llm=True,
    )
    import jobsearch.leads.sources.funding as f

    monkeypatch.setattr(f, "fetch_all", lambda web, since, feeds=None, pages=3: [d])

    def broken(*a, **k):
        raise RuntimeError("no such column: file_date")

    monkeypatch.setattr(funding, "collect_form_d", broken)
    assert funding.collect(conn, FundWeb(), PanelQwen(), "2026-11-19") == 1

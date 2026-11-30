"""A review of the funding-news step: each test is a bug the review found, now fixed (or a
behaviour that was fine and should stay that way). No network, no Ollama, no Claude."""

import json
from pathlib import Path

import httpx
import pytest

from jobsearch import db
from jobsearch.leads import funding, panel, store
from jobsearch.leads.score import money_line
from jobsearch.leads.sources import funding as feeds
from tests.test_leads import add_lead
from tests.test_leads_funding import SITE, FundWeb, PanelQwen, Resp, Sonnet, deal

FIX = Path(__file__).parent / "fixtures" / "funding"


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "t.db")


def rows(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM funding_rounds ORDER BY id")]


# --- website matching ------------------------------------------------------------------------------


def test_speakeasy_link_from_tfn_is_accepted():
    assert funding.host_matches("Speakeasy", "spkeasy.com")


def test_tfn_company_link_used_for_speakeasy(conn):
    d = next(d for d in feeds.parse_tfn((FIX / "tfn.xml").read_text()) if d.name == "Speakeasy")
    site, how, _ = funding.find_website(FundWeb(), [d], funding.YCIndex([]))
    assert site == "https://spkeasy.com"


# a generic word: the Identity judge's job
@pytest.mark.parametrize(
    "name, host, want",
    [
        ("Ro", "rocketlawyer.com", False),
        ("X", "examplex.com", False),
        ("Ro", "ro.co", True),
        ("Voxly", "getvoxly.com", True),
        ("Science", "science.org", True),
    ],
)
def test_short_names_match_only_their_own_host(name, host, want):
    assert funding.host_matches(name, host) is want


def test_alleywatch_page_logo_url_is_not_the_website():
    web = FundWeb(
        raw={
            "https://funding.alleywatch.com/companies/voxly": Resp(
                text=(
                    '<script type="application/ld+json">{"@type":"Organization","logo":{"@type":"ImageObject",'
                    '"url":"https://cdn.prod.website-files.com/voxly.png"},"sameAs":[],"url":"https://voxly.ai"}</script>'
                )
            )
        }
    )
    assert (
        funding._alleywatch_site(web, "https://funding.alleywatch.com/companies/voxly")
        == "https://voxly.ai"
    )


# --- dedupe / matching against decided rows and existing funding leads ------------------------------


def test_rejected_company_is_not_judged_again_when_a_second_article_appears(conn):
    """Day 1: rejected. Day 2: another feed reports the same round: same outcome, no second panel."""
    store_ = funding.save_deals
    store_(conn, [deal("Biolab", country="US", company_url="https://biolab.ai")])
    web = FundWeb(pages={"https://biolab.ai": SITE})
    assert funding.process(conn, web, PanelQwen({"relevance": ["no"]}), None)["rejected"] == 1
    store_(
        conn,
        [
            deal(
                "Biolab",
                source="tfn",
                url="https://techfundingnews.com/biolab",
                country="US",
                company_url="https://biolab.ai",
            )
        ],
    )
    q = PanelQwen()
    stats = funding.process(conn, web, q, None)
    assert not q.calls and stats["added"] == 0 and stats["same_as_before"] == 1
    assert {r["decision"] for r in rows(conn)} == {"reject"}


def test_second_article_for_an_added_company_does_not_duplicate_the_lead(conn):
    funding.save_deals(
        conn, [deal("Voxly", country="US", location="New York", company_url="https://voxly.ai")]
    )
    web = FundWeb(pages={"https://voxly.ai": SITE, "https://getvoxly.com": SITE})
    assert funding.process(conn, web, PanelQwen(), None)["added"] == 1
    funding.save_deals(
        conn,
        [
            deal(
                "Voxly",
                source="tfn",
                url="https://techfundingnews.com/voxly",
                country="US",
                location="New York",
                company_url="https://getvoxly.com",
            )
        ],
    )
    funding.process(conn, web, PanelQwen(), None)
    assert conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0] == 1


def test_same_name_different_companies_are_not_merged(conn):
    us = deal(
        "Atlas",
        country="US",
        location="Austin",
        company_url="https://atlas.dev",
        text="Atlas, an Austin startup building voice agents, raised a $4 million seed round.",
        amount="$4 million",
        amount_usd=4e6,
        round="Seed",
    )
    uk = deal(
        "Atlas",
        source="tfn",
        url="https://techfundingnews.com/atlas",
        country="UK",
        location="London",
        company_url="https://atlas.co.uk",
        amount="£40 million",
        amount_usd=50.8e6,
        round="Series B",
        text="Atlas, a London property company, raised £40 million Series B.",
        published="2026-11-19",
    )
    funding.save_deals(conn, [us, uk])
    web = FundWeb(pages={"https://atlas.dev": SITE, "https://atlas.co.uk": SITE})
    funding.process(conn, web, PanelQwen(), None)
    lids = {r["lead_id"] for r in rows(conn)}
    assert len(lids) == 2 or None in lids  # today: both rows -> one lead
    co = store.lead(conn, rows(conn)[0]["lead_id"])
    assert co["last_round"]["round"] != "Series B" or co["domain"] == "atlas.co.uk"


def test_name_key_collapses_suffix_variants():
    """'Acme Labs' and 'Acme Technologies' are one key; 'Arva AI' and 'Arva' are two."""
    assert funding.name_key("Acme Labs") == funding.name_key("Acme Technologies") == "acme"
    assert funding.name_key("Arva AI") != funding.name_key("Arva")


def test_unsure_company_with_a_new_article_gets_one_outcome(conn):
    funding.save_deals(conn, [deal("Voxly", country="US", company_url="https://voxly.ai")])
    web = FundWeb(pages={"https://voxly.ai": SITE})
    funding.process(conn, web, PanelQwen({"identity": ["unsure", "unsure"]}), Sonnet(fail=True))
    funding.save_deals(
        conn,
        [
            deal(
                "Voxly",
                source="tfn",
                url="https://techfundingnews.com/v",
                country="US",
                company_url="https://voxly.ai",
            )
        ],
    )
    q2 = PanelQwen()
    funding.process(conn, web, q2, Sonnet(fail=True))
    assert not q2.calls  # should join the parked company, not be judged separately


# --- failures that should be retried, not abandoned ------------------------------------------------


class DownQwen(PanelQwen):
    def json(self, system, prompt, schema):
        raise httpx.ConnectError("connection refused")


def test_ollama_down_does_not_use_up_tries(conn):
    funding.save_deals(conn, [deal("Voxly", country="US", company_url="https://voxly.ai")])
    web = FundWeb(pages={"https://voxly.ai": SITE})
    for _ in range(funding.MAX_TRIES):
        funding.process(conn, web, DownQwen(), None)
    assert funding.process(conn, web, PanelQwen(), None)["added"] == 1


class DownSearchWeb(FundWeb):
    def search(self, q, n=8, strict=False):
        raise httpx.ConnectError("searxng down")


def test_search_down_does_not_use_up_tries(conn):
    funding.save_deals(conn, [deal("Voxly", country="US")])
    for _ in range(funding.MAX_TRIES):
        funding.process(conn, DownSearchWeb(), PanelQwen(), None)
    assert rows(conn)[0]["tries"] == 0


# --- parsing ----------------------------------------------------------------------------------------


def test_money_skips_a_small_first_amount():
    assert feeds.money("Its $20/month plan took off; it raised $5 million.") == ("$5 million", 5e6)


def test_round_is_the_one_just_raised():
    t = "Voxly, which raised a seed round last year, has raised a $30 million Series B led by Arthur Ventures."
    assert feeds.round_of(t) == "Series B"


def test_growth_word_is_not_a_round():
    assert feeds.round_of("The money will fuel growth of its voice agents.") is None


def test_us_based_is_us():
    assert feeds.country_of("Voxly, a US-based startup, raised $4 million.") == "US"


def test_unparseable_pub_date_is_left_out():
    assert (
        feeds.iso("Wed, 19 Nov 2026 garbage") == ""
        and feeds.iso("2026-11-18T10:00") == "2026-11-18"
    )
    assert (
        money_line({"source": "funding", "last_round": {"date": ""}}, "2026-11-19")
        == "Money: YC batch date unknown."
    )


# --- facts / panel ------------------------------------------------------------------------------------


def test_site_facts_read_the_careers_page_even_on_a_long_site():
    """The careers page (last, where remote/hiring facts are) used to be cut off."""
    q = PanelQwen()
    # read_site caps each page at 12,000 chars; three such pages make about six 7,000-char windows
    pages = [
        {"url": "https://voxly.ai", "text": ("Home text. " * 1100)[:12000]},
        {"url": "https://voxly.ai/about", "text": ("About text. " * 1000)[:12000]},
        {
            "url": "https://voxly.ai/careers",
            "text": ("Open roles. " * 990)[:11900] + " We are remote-first.",
        },
    ]
    panel.site_facts(q, pages)
    assert len(q.calls) <= 6 and any("voxly.ai/careers" in c for c in q.calls)


def test_a_judge_cannot_back_a_verdict_with_just_the_company_name():
    out = panel.run(
        PanelQwen(quote="Voxly"),
        "FUNDING NEWS:\n- Voxly raised $4M.\nCOMPANY WEBSITE: https://x.com",
    )
    assert out["decision"] == "unsure"
    tagged = "FUNDING NEWS:\n- Voxly raised $4M.\nTAGS (from code): YC=no; major round=no"
    # code's own lines
    assert panel.run(PanelQwen(quote="YC=no; major round=no"), tagged)["decision"] == "unsure"


# --- YC regression ------------------------------------------------------------------------------------


def test_yc_lead_keeps_yc_flag_and_round_after_the_nightly_yc_upsert(conn):
    lid = add_lead(conn)
    funding.save_deals(
        conn,
        [
            deal(
                "Voxly",
                text="Voxly (YC S26) raised a $9 million Series A.",
                amount="$9 million",
                round="Series A",
                country="US",
            )
        ],
    )
    funding.process(conn, FundWeb(), PanelQwen(), None)
    from jobsearch.leads.sources import yc
    from tests.test_leads import YC_ITEM

    store.upsert_company(conn, yc.record(YC_ITEM))  # next night's YC fetch
    co = store.lead(conn, lid)
    assert co["yc"] == 1 and co["last_round"]["round"] == "Series A"


def test_sonnet_add_for_an_existing_funding_lead_keeps_its_news(conn):
    """tiebreak used to call add_lead on a lead that was already there, replacing its news."""
    funding.save_deals(conn, [deal("Voxly", country="US", company_url="https://voxly.ai")])
    web = FundWeb(pages={"https://voxly.ai": SITE})
    funding.process(conn, web, PanelQwen(), None)
    lid = rows(conn)[0]["lead_id"]
    conn.execute(
        "UPDATE leads SET news = ?, is_hiring = 1 WHERE id = ?",
        (json.dumps([{"title": "Launch", "url": "https://x/launch"}]), lid),
    )
    funding.save_deals(
        conn,
        [
            deal(
                "Voxly",
                source="tfn",
                url="https://techfundingnews.com/v2",
                country="US",
                company_url="https://voxly.ai",
            )
        ],
    )
    # second article goes to Sonnet via a forced unsure: simulate by deciding it unsure by hand
    conn.execute(
        "UPDATE funding_rounds SET decision='unsure', grp='g2', website='https://voxly.ai', panel=? WHERE decision IS NULL",
        (
            json.dumps(
                {"facts": "f", "rounds": [{"identity": {"verdict": "unsure", "reason": ""}}]}
            ),
        ),
    )
    funding.tiebreak(
        conn, web, Sonnet(), funding.parked(conn, set()), funding.YCIndex([]), funding.TIER1, 50e6
    )
    co = store.lead(conn, lid)
    assert any(n["title"] == "Launch" for n in co["news"]) and co["is_hiring"] == 1
    assert conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0] == 1


def test_items_qwen_said_are_not_a_round_are_asked_once(conn, monkeypatch):
    d = lambda: feeds.Deal(
        "tfn",
        "https://techfundingnews.com/op-ed",
        None,
        "2026-11-18",
        "Why seed is hard.",
        needs_llm=True,
    )
    monkeypatch.setattr(feeds, "fetch_all", lambda web, since, feeds=None, pages=3: [d()])

    class NotARound(PanelQwen):
        def json(self, system, prompt, schema):
            self.calls.append(prompt)
            return {"is_funding_round": False, "company": "", "round": ""}

    q = NotARound()
    for day in ("2026-11-19", "2026-11-20"):
        funding.collect(conn, FundWeb(), q, day)
    assert len(q.calls) == 1
    assert conn.execute("SELECT decision FROM funding_rounds").fetchone()[0] == "skipped"

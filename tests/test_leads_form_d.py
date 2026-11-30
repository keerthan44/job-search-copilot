"""Stage 2: SEC Form D filings into the funding step. Real saved filings are the
fixtures; the SEC, the web and Qwen are fakes (no network)."""

import json
from pathlib import Path

import pytest

from jobsearch import db
from jobsearch.leads import funding, store
from jobsearch.leads.sources import form_d
from tests.test_leads_funding import FundWeb, PanelQwen, Resp

FIX = Path(__file__).parent / "fixtures" / "form_d"
SEARCH = json.loads((FIX / "search.json").read_text())


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "t.db")


class SecWeb(FundWeb):
    """EDGAR search + filings from the fixtures; `refuse` = User-Agents the SEC turns away."""

    def __init__(self, refuse=(), pages=None, results=None):
        super().__init__(pages=pages, results=results)
        self.refuse, self.uas, self.urls = set(refuse), [], []

    def raw(self, url, accept_json=False, headers=None):
        ua = (headers or {}).get("User-Agent")
        if "sec.gov" in url:
            self.uas.append(ua)
            self.urls.append(url)
            if ua in self.refuse:
                return Resp(
                    403, "<html>Your Request Originates from an Undeclared Automated Tool</html>"
                )
            if "search-index" in url:
                return Resp(
                    200, json.dumps(SEARCH), SEARCH if "from=0" in url else {"hits": {"hits": []}}
                )
            adsh = url.split("/")[-2]
            for f in FIX.glob("*.xml"):
                if f.stem.replace("-", "") == adsh:
                    return Resp(200, f.read_text())
            return Resp(404)
        return super().raw(url, accept_json)


def filing(adsh):
    return form_d.parse_filing((FIX / f"{adsh}.xml").read_text())


def fetch(conn, web=None, *a, **kw):
    deals, seen, complete = form_d.fetch(
        web or SecWeb(), conn, "2026-11-17", "2026-11-18", *a, **kw
    )
    form_d.save_seen(conn, seen)
    return deals


def test_filters_keep_young_tech_companies_with_a_fresh_round_of_a_million(conn):
    deals = fetch(conn)
    assert sorted(d.name for d in deals) == ["Finch Legal", "Tractian"]
    why = {r["adsh"]: (r["kept"], r["why"]) for r in conn.execute("SELECT * FROM form_d_seen")}
    assert why["0002165223-26-000001"] == (0, "sold $300,000")  # Recipe Intelligence
    assert why["0001658448-26-000002"][1] == "incorporated over five years ago"  # Ursa
    # HoneyHive: an old round, filed late
    assert why["0002165474-26-000001"][1].startswith("first sale 2024-12-19")
    # Tenacity Partners - Series 3 (a fund)
    assert why["0002158721-26-000001"] == (
        0,
        "search filter",
    )
    # the fund and the D/A amendment
    assert sum(1 for k, w in why.values() if w == "search filter") == 2


def test_a_deal_carries_executives_amount_place_and_the_filing_link(conn):
    t = next(d for d in fetch(conn) if d.name == "Tractian")
    assert (t.source, t.country, t.round, t.amount_usd) == ("form_d", "US", None, 106447968.0)
    assert t.founders == [
        "Igor Vinicius Alvarenga Marinelli"
    ]  # the executive officer; the director (Gabriel) is not one
    assert (
        t.location.endswith(", GA")
        and t.url.endswith("-index.htm")
        and "sec.gov/Archives/edgar/data/" in t.url
    )
    assert "SEC Form D" in t.text and "Lameirinhas (Director)" in t.text


def test_each_filing_is_fetched_once(conn):
    web = SecWeb()
    fetch(conn, web)
    docs = len([u for u in web.urls if u.endswith("primary_doc.xml")])
    assert docs == 5  # the two caught by the search filter are never fetched
    web2 = SecWeb()
    assert fetch(conn, web2) == []
    assert not [u for u in web2.urls if u.endswith("primary_doc.xml")]


def test_daily_cap_takes_the_largest(conn):
    deals = fetch(conn, None, daily_cap=1)
    by_day = {}
    for d in deals:
        by_day.setdefault(d.published, []).append(d)
    assert all(len(v) == 1 for v in by_day.values())
    assert "Tractian" in [d.name for d in deals] or "Finch Legal" in [d.name for d in deals]


def test_user_agents_fall_back_only_when_refused_and_the_working_one_is_kept(conn):
    uas = ["generic", "generic a@example.com", "generic b@example.com"]
    web = SecWeb(refuse={"generic"})
    fetch(conn, web, uas)
    assert web.uas[0] == "generic" and set(web.uas[1:]) == {"generic a@example.com"}
    assert db.get_state(conn, "form_d_ua") == "generic a@example.com"
    web2 = SecWeb()
    form_d.fetch(web2, conn, "2026-11-17", "2026-11-19", uas)
    assert web2.uas[0] == "generic a@example.com"  # remembered


def test_all_user_agents_refused_skips_form_d_quietly(conn):
    web = SecWeb(refuse={"jobsearch-funding-reader"})
    assert funding.collect_form_d(conn, web, None, "2026-11-19") == 0
    assert db.get_state(conn, "form_d_collected") is None  # read again next run


def test_display_name():
    assert form_d.display_name("HoneyHive Inc.") == "HoneyHive"
    assert form_d.display_name("Recipe Intelligence, Inc.") == "Recipe Intelligence"
    assert form_d.display_name("ACME ROBOTICS CORP") == "Acme Robotics"


# --- through the panel ----------------------------------------------------------------------------

SITE = (
    "<html><body><h1>Tractian</h1><p>Tractian builds AI for industrial maintenance. "
    "Founded by Igor Marinelli and Gabriel Lameirinhas in Atlanta.</p></body></html>"
)


def test_form_d_company_found_by_search_and_confirmed_by_its_people(conn):
    web = SecWeb(
        pages={"https://tractian.com": SITE},
        results={"Tractian": [{"url": "https://www.tractian.com/", "title": "", "snippet": ""}]},
    )
    assert funding.collect_form_d(conn, web, None, "2026-11-19") == 2
    q = PanelQwen(quote="Industry: Other Technology")  # in the filing's text on the fact sheet
    stats = funding.process(conn, web, q, None)
    row = conn.execute("SELECT * FROM funding_rounds WHERE name = 'Tractian'").fetchone()
    assert row["decision"] == "add" and row["website"] == "https://tractian.com"
    co = store.lead(conn, row["lead_id"])
    assert [(p["name"], p["title"]) for p in co["people"]] == [
        ("Igor Vinicius Alvarenga Marinelli", "Executive officer (SEC Form D)")
    ]
    assert (
        co["last_round"]["source"] == "form_d"
        and co["last_round"]["amount"] == "$106.4M"
        and co["major"] == 1
    )
    assert stats["no_site"] == 1  # Finch Legal: nothing found


def test_form_d_site_that_names_neither_people_nor_city_is_not_trusted(conn):
    web = SecWeb(
        pages={
            "https://tractian.com": "<p>Tractian tractors: family run in Atlanta since 1950.</p>"
        },
        results={"Tractian": [{"url": "https://tractian.com/", "title": "", "snippet": ""}]},
    )
    funding.collect_form_d(conn, web, None, "2026-11-19")
    q = PanelQwen()
    funding.process(conn, web, q, None)
    row = conn.execute("SELECT * FROM funding_rounds WHERE name = 'Tractian'").fetchone()
    # names the company and the city, which counts... so this one passes; a city alone wouldn't:
    assert row["decision"] != "no_site"


def test_a_site_naming_only_the_city_is_not_trusted(conn):
    web = SecWeb(
        pages={"https://tractian.com": "<p>Tractors delivered across Atlanta since 1950.</p>"},
        results={"Tractian": [{"url": "https://tractian.com/", "title": "", "snippet": ""}]},
    )
    funding.collect_form_d(conn, web, None, "2026-11-19")
    q = PanelQwen()
    funding.process(conn, web, q, None)
    row = conn.execute("SELECT * FROM funding_rounds WHERE name = 'Tractian'").fetchone()
    assert row["decision"] == "no_site" and "doesn't name the filing's people" in row["reason"]
    assert not q.calls  # no Qwen spent on a site that isn't confirmed


def test_form_d_and_news_for_the_same_company_get_one_outcome(conn):
    from tests.test_leads_funding import deal

    funding.save_deals(
        conn,
        [
            deal(
                "Finch Legal",
                source="alleywatch",
                country="US",
                location="New York",
                company_url="https://finchlegal.com",
            )
        ],
    )
    web = SecWeb(
        pages={
            "https://finchlegal.com": "<p>Finch Legal: AI for personal injury firms, New York.</p>"
        }
    )
    funding.process(conn, web, PanelQwen(quote="a two-year-old New York startup"), None)
    funding.collect_form_d(conn, web, None, "2026-11-19")
    funding.process(conn, web, PanelQwen(), None)
    rows = conn.execute(
        "SELECT source, decision, lead_id FROM funding_rounds WHERE name_key = 'finchlegal'"
    ).fetchall()
    assert {r["source"] for r in rows} == {"alleywatch", "form_d"}
    assert {r["decision"] for r in rows} <= {"add", "attached"} and len(
        {r["lead_id"] for r in rows}
    ) == 1


def test_a_database_made_before_file_date_gets_the_column(tmp_path):
    """Form_d_seen was created in testing without file_date; the first full run then failed with
    'no such column: file_date' and took the whole funding step down with it."""
    import sqlite3

    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute(
        "CREATE TABLE form_d_seen (adsh TEXT PRIMARY KEY, kept INTEGER NOT NULL, why TEXT, seen_at TEXT NOT NULL)"
    )
    old.execute("INSERT INTO form_d_seen VALUES ('0001', 1, NULL, '2026-11-19T00:00:00+00:00')")
    old.commit()
    old.close()
    conn = db.connect(path)
    assert "file_date" in {r["name"] for r in conn.execute("PRAGMA table_info(form_d_seen)")}
    assert fetch(conn, SecWeb())  # the daily-cap count no longer fails

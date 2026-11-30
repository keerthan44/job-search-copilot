"""A review of stage 2 (SEC Form D): each test is a finding, now fixed. No network, no
Ollama, no Claude."""

import copy
import json
import logging

import httpx
import pytest

from jobsearch import db
from jobsearch.leads import funding, store
from jobsearch.leads.sources import form_d
from tests.test_leads_form_d import SEARCH, SecWeb, filing
from tests.test_leads_funding import FundWeb, PanelQwen, Resp

FINCH, TRACTIAN, HONEYHIVE = "0001231919-26-001591", "0002165237-26-000001", "0002165474-26-000001"


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "t.db")


def search_of(adshes, file_date="2026-11-17", total=None):
    hits = [copy.deepcopy(h) for h in SEARCH["hits"]["hits"] if h["_source"]["adsh"] in adshes]
    for h in hits:
        h["_source"]["file_date"] = file_date
    return {"hits": {"total": {"value": total if total is not None else len(hits)}, "hits": hits}}


class ScriptedSec(SecWeb):
    """SecWeb with a chosen search result, a doc that fails, or a rate limit."""

    def __init__(self, search=None, fail_doc=None, rate_limited=False, **kw):
        super().__init__(**kw)
        self.search_json, self.fail_doc, self.rate_limited = search, fail_doc, rate_limited

    def raw(self, url, accept_json=False, headers=None):
        if "sec.gov" in url:
            ua = (headers or {}).get("User-Agent")
            if self.rate_limited:
                self.uas.append(ua)
                self.urls.append(url)
                return Resp(403, "<html><h1>Request Rate Threshold Exceeded</h1></html>")
            if self.fail_doc and self.fail_doc in url:
                self.uas.append(ua)
                self.urls.append(url)
                raise httpx.ConnectError("connection reset")
            if "search-index" in url and self.search_json is not None:
                self.uas.append(ua)
                self.urls.append(url)
                d = self.search_json if "from=0" in url else {"hits": {"hits": []}}
                return Resp(200, json.dumps(d), d)
        return super().raw(url, accept_json, headers)


def names(conn):
    return {r["name"] for r in conn.execute("SELECT name FROM funding_rounds")}


# --- 1. a read that breaks part-way loses nothing -----------------------------------------------------


def test_a_failure_mid_read_keeps_what_was_read_and_reads_the_rest_next_run(conn):
    # Search order: Finch first, then Tractian, whose filing fetch fails.
    web = ScriptedSec(search=search_of({FINCH, TRACTIAN}), fail_doc="2165237")
    assert funding.collect_form_d(conn, web, None, "2026-11-19") == 1
    assert names(conn) == {"Finch Legal"} and db.get_state(conn, "form_d_collected") is None
    assert not conn.execute("SELECT 1 FROM form_d_seen WHERE adsh = ?", (TRACTIAN,)).fetchone()
    funding.collect_form_d(
        conn, ScriptedSec(search=search_of({FINCH, TRACTIAN})), None, "2026-11-20"
    )
    assert names(conn) == {"Finch Legal", "Tractian"}


def test_a_rate_limit_mid_read_keeps_what_was_read(conn):
    web = ScriptedSec(search=search_of({FINCH, TRACTIAN}))
    orig, n = web.raw, {"docs": 0}

    def raw(url, accept_json=False, headers=None):
        if url.endswith("primary_doc.xml"):
            n["docs"] += 1
            if n["docs"] > 1:
                return Resp(403, "<html>Request Rate Threshold Exceeded</html>")
        return orig(url, accept_json, headers)

    web.raw = raw
    funding.collect_form_d(conn, web, None, "2026-11-19")
    funding.collect_form_d(
        conn, ScriptedSec(search=search_of({FINCH, TRACTIAN})), None, "2026-11-20"
    )
    assert names(conn) == {"Finch Legal", "Tractian"}


# --- 2. a rate limit is not a refused User-Agent --------------------------------------------------------


def test_a_rate_limit_stops_the_read_without_trying_other_user_agents(conn):
    uas = ["generic", "generic a@example.com", "generic b@example.com"]
    web = ScriptedSec(rate_limited=True)
    deals, seen, complete = form_d.fetch(web, conn, "2026-11-17", "2026-11-18", uas)
    assert (deals, seen, complete) == ([], [], False) and web.uas == ["generic"]
    assert db.get_state(conn, "form_d_ua") is None


def test_one_throttled_request_does_not_switch_the_user_agent(conn):
    uas = ["generic", "generic a@example.com"]
    web = ScriptedSec(search=search_of({FINCH}))
    orig, n = web.raw, {"i": 0}

    def raw(url, accept_json=False, headers=None):
        n["i"] += 1
        if n["i"] == 1:
            return Resp(403, "<html>Request Rate Threshold Exceeded</html>")
        return orig(url, accept_json, headers)

    web.raw = raw
    form_d.fetch(web, conn, "2026-11-17", "2026-11-18", uas)
    form_d.fetch(ScriptedSec(search=search_of({FINCH})), conn, "2026-11-17", "2026-11-18", uas)
    assert db.get_state(conn, "form_d_ua") == "generic"


def test_user_agents_wrap_around_after_the_remembered_last_one_is_refused(conn):
    uas = ["generic", "generic a@example.com", "generic b@example.com"]
    db.set_state(conn, "form_d_ua", uas[2])
    web = SecWeb(refuse={uas[2]})
    deals, _, complete = form_d.fetch(web, conn, "2026-11-17", "2026-11-18", uas)
    assert (
        complete and web.uas[:2] == [uas[2], uas[0]] and db.get_state(conn, "form_d_ua") == uas[0]
    )


def test_every_user_agent_refused_stops_without_marking_the_window_read(conn):
    uas = ["a", "b"]
    _, _, complete = form_d.fetch(SecWeb(refuse=set(uas)), conn, "2026-11-17", "2026-11-18", uas)
    assert complete is False


# --- 3. the daily cap holds across runs -----------------------------------------------------------------


def test_daily_cap_holds_across_runs_for_the_same_filing_day(conn):
    run1 = ScriptedSec(search=search_of({FINCH}))
    funding.collect_form_d(conn, run1, None, "2026-11-18")
    run2 = ScriptedSec(search=search_of({FINCH, TRACTIAN}))
    deals, seen, _ = form_d.fetch(run2, conn, "2026-11-16", "2026-11-18", daily_cap=1)
    assert deals == [] and seen == [(TRACTIAN, 0, "over the daily cap", "2026-11-17")]


# --- 4. the age rule is "within five years"; stale rounds are dropped -----------------------------------


def test_over_five_years_and_stale_rounds_are_dropped():
    # Ursa
    assert form_d.keep(filing("0001658448-26-000002")) == (
        False,
        "incorporated over five years ago",
    )
    ok, why = form_d.keep(filing(HONEYHIVE), "2026-11-17")
    assert not ok and why.startswith("first sale 2024-12-19")
    assert form_d.keep(filing(FINCH), "2026-11-17") == (True, "")


# --- 5. a searched domain must be confirmed before anything is attached to it ----------------------------


def test_unconfirmed_search_domain_does_not_attach_a_form_d_round_to_another_company(conn):
    lid, _ = store.upsert_company(
        conn,
        store.CompanyRecord(
            source="yc", source_key="t", name="Tractian", website="https://tractian.com"
        ),
    )
    web = ScriptedSec(
        search=search_of({TRACTIAN}),
        pages={"https://tractian.com": "<p>Tractian tractors, family run since 1950.</p>"},
        results={"Tractian": [{"url": "https://tractian.com/", "title": "", "snippet": ""}]},
    )
    funding.collect_form_d(conn, web, None, "2026-11-19")
    funding.process(conn, web, PanelQwen(), None)
    row = conn.execute(
        "SELECT decision, lead_id FROM funding_rounds WHERE name='Tractian'"
    ).fetchone()
    assert row["decision"] == "no_site" and store.lead(conn, lid)["last_round"] is None


# --- 6. the site check needs a person, or company and city -----------------------------------------------


def test_site_check_needs_more_than_a_big_city():
    d = form_d.to_deal(filing(FINCH), {"file_date": "2026-11-17"}, "u")
    assert not funding.form_d_site_ok(
        [d], [{"url": "x", "text": "Raw honey, delivered across New York since 1950."}]
    )
    assert funding.form_d_site_ok([d], [{"url": "x", "text": "Finch Legal is based in New York."}])
    assert funding.form_d_site_ok([d], [{"url": "x", "text": "Our team: Viraj Bindra, CEO"}])


def test_site_check_skips_name_suffixes():
    d = form_d.to_deal(filing(FINCH), {"file_date": "2026-11-17"}, "u")
    d.founders, d.location = ["John Smith Jr."], "Nowhere, NY"
    assert funding.form_d_site_ok([d], [{"url": "x", "text": "Our team: John Smith, CEO"}])


# --- 7. the fund-name filter only catches funds ------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "Series Entertainment Inc.",
        "Foundation Robotics Labs Inc.",
        "Trust & Will Inc.",
        "Kin Insurance Technology Hub, LLC",
        "Capital Rx, Inc.",
        "Gas Station TV, Inc.",
    ],
)
def test_startups_with_fund_like_words_pass(name):
    assert not form_d.NOT_A_STARTUP.search(name)


@pytest.mark.parametrize(
    "name",
    [
        "Tenacity Partners, LLC - Series 3",
        "Acme Growth Fund II, L.P.",
        "XYZ SPV LLC",
        "Blue Ventures Capital Partners",
        "Oak Realty Holdings",
    ],
)
def test_funds_are_filtered(name):
    assert form_d.NOT_A_STARTUP.search(name)


# --- 8. search failures and truncation ---------------------------------------------------------------------


def test_failed_search_does_not_mark_the_window_read(conn):
    class Down(ScriptedSec):
        def raw(self, url, accept_json=False, headers=None):
            return Resp(503, "busy")

    assert funding.collect_form_d(conn, Down(), None, "2026-11-19") == 0
    assert db.get_state(conn, "form_d_collected") is None


def test_search_truncation_is_logged(conn, caplog):
    page = search_of({FINCH}, total=9000)

    class Many(ScriptedSec):
        def raw(self, url, accept_json=False, headers=None):
            d = copy.deepcopy(page)
            d["hits"]["hits"] = d["hits"]["hits"] * 100
            return Resp(200, "{}", d)

    caplog.set_level(logging.WARNING)
    hits = form_d.search_hits(form_d.Edgar(Many(), conn), "2026-11-05", "2026-11-19", max_pages=3)
    assert len(hits) == 300 and "page limit" in caplog.text


# --- 9. directors aren't executives --------------------------------------------------------------------------


def test_directors_are_not_taken_as_executives():
    f = filing(FINCH)
    for p in f["people"]:
        p["roles"] = ["Director"]
    assert form_d.to_deal(f, {"file_date": "2026-11-17"}, "u").founders == []


# --- 10. stage-1 fakes take the headers argument now ----------------------------------------------------------


def test_stage1_fake_web_handles_the_form_d_step(conn, caplog):
    caplog.set_level(logging.WARNING)
    assert funding.collect_form_d(conn, FundWeb(), None, "2026-11-19") == 0
    assert "TypeError" not in caplog.text and "EDGAR search HTTP 404" in caplog.text

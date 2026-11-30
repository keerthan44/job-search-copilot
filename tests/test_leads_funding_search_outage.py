"""Fixes to the funding step: a search outage that answered with no results (DuckDuckGo captcha) was
read as "no website"; AlleyWatch's www.funding links don't resolve; AlleyWatch sign-up boxes became deals."""

import httpx
import pytest

from jobsearch import db
from jobsearch.leads import funding
from jobsearch.leads.sources import funding as feeds
from jobsearch.leads.web import SearchDown, Web
from tests.test_leads_funding import FundWeb, PanelQwen, deal


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "t.db")


def searx(body):
    return Web(
        None,
        "http://searx",
        search_gap=(0, 0),
        client=httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body))
        ),
    )


def test_no_results_while_engines_failed_is_an_outage_not_an_empty_search():
    web = searx({"results": [], "unresponsive_engines": [["duckduckgo", "CAPTCHA"]]})
    assert web.search("x") == []
    with pytest.raises(SearchDown):
        web.search("x", strict=True)
    # really nothing
    assert searx({"results": [], "unresponsive_engines": []}).search("x", strict=True) == []


def test_unreachable_searxng_raises_with_strict():
    def boom(r):
        raise httpx.ConnectError("refused")

    web = Web(
        None,
        "http://searx",
        search_gap=(0, 0),
        client=httpx.Client(transport=httpx.MockTransport(boom)),
    )
    with pytest.raises(SearchDown):
        web.search("x", strict=True)


class CaptchaWeb(FundWeb):
    def search(self, q, n=8, strict=False):
        raise SearchDown("engines failed: duckduckgo CAPTCHA")


def test_a_captcha_leaves_the_company_waiting_without_using_a_try(conn):
    funding.save_deals(conn, [deal("Voxly", country="US")])
    stats = funding.process(conn, CaptchaWeb(), PanelQwen(), None)
    row = conn.execute("SELECT decision, tries FROM funding_rounds").fetchone()
    assert stats["no_site"] == 0 and row["decision"] is None and row["tries"] == 0


class AlleyPage(FundWeb):
    def __init__(self):
        super().__init__()
        self.asked = []

    def raw(self, url, **k):
        self.asked.append(url)
        return httpx.Response(200, text='{"url": "https://imprint.co"}')


def test_www_funding_alleywatch_link_is_rewritten(conn):
    web = AlleyPage()
    d = deal(
        "Imprint", country="US", company_url="https://www.funding.alleywatch.com/companies/imprint"
    )
    site, how, _ = funding.find_website(web, [d], funding.YCIndex([]))
    assert web.asked == ["https://funding.alleywatch.com/companies/imprint"]
    assert (site, how) == ("https://imprint.co", "AlleyWatch company page")


WEEKLY = """<?xml version="1.0"?><rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><item><title>The Weekly Notable Startup Funding Report: 11/16/26</title>
<link>https://www.alleywatch.com/2026/11/weekly/</link><pubDate>Mon, 16 Nov 2026 10:00:00 +0000</pubDate>
<content:encoded><![CDATA[
<h3>Bay – $12M</h3><p>Wilmington-based Bay develops an AI security platform. Founded by Aner Morag in 2024, Bay has now raised
a total of $12M. <a href="https://www.alleywatch.com/tag/bay">Bay</a></p>
<h3>Imprint – $130M</h3><p>New York-based Imprint builds loyalty. <a href="https://www.funding.alleywatch.com/companies/imprint">more</a></p>
<h3>You are seconds away from signing up for the hottest list in NYC Tech!</h3><p><a href="https://email.alleywatch.com">Sign Up Free</a></p>
<h3>Join thousands of NYC tech leaders who start their day with AlleyWatch</h3><p>Sign Up Free</p>
]]></content:encoded></item></channel></rss>"""


def test_alleywatch_sign_up_boxes_are_not_deals_and_tag_pages_are_not_company_links():
    deals = {
        d.name: d
        for d in feeds.parse_alleywatch(WEEKLY.replace("<content:encoded>", "<content:encoded>"))
    }
    assert set(deals) == {"Bay", "Imprint"}
    assert deals["Bay"].company_url is None
    assert deals["Imprint"].company_url == "https://funding.alleywatch.com/companies/imprint"


def test_hosts_ending_in_t_co_or_x_com_are_companies():
    for host in ("imprint.co", "box.com", "netflix.com"):
        assert not feeds.NOT_COMPANY_HOSTS.search(host), host
    for host in ("t.co", "x.com", "www.x.com"):
        assert feeds.NOT_COMPANY_HOSTS.search(host), host


def test_searches_are_spaced_out():
    import time

    web = Web(
        None,
        "http://searx",
        search_gap=(0.3, 0.3),
        client=httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"results": []}))
        ),
    )
    t = time.time()
    web.search("a"), web.search("b")
    assert time.time() - t >= 0.3

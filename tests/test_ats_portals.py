"""Teamtailor, Breezy HR, Rippling, BambooHR and Gem boards. Fixtures are trimmed real answers
(tests/fixtures/ats_portals); no network."""

import json
import logging
from pathlib import Path

import pytest

from jobsearch import db
from jobsearch.ats import boards as B
from jobsearch.ats.discover import register, seed_commoncrawl
from jobsearch.ats.pipeline import Settings, _description, poll, score_pending
from jobsearch.urls import posting_key

FIX = Path(__file__).parent / "fixtures" / "ats_portals"


def fix(name):
    text = (FIX / name).read_text()
    return json.loads(text) if name.endswith(".json") else text


class Cfg:
    def get(self, key, default=None):
        return default


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "t.db")


@pytest.fixture
def s():
    return Settings(Cfg())


def test_teamtailor_feed():
    jobs = B.parse("teamtailor", "bluprintx", fix("teamtailor_bluprintx.json"))
    by = {j["title"]: j for j in jobs}
    fde = by["Forward Deployed Engineer"]
    assert fde["native_id"] == "8638470" and fde["company"] == "Bluprintx"
    # TELECOMMUTE is the only remote signal; the applicant requirement replaces the office address.
    assert fde["remote"] and fde["location"] == "United Kingdom"
    assert fde["description"].startswith("Bluprintx (BPX)") and "<" not in fde["description"]
    assert by["Data 360 Consultant (Salesforce)"]["remote"] is False
    assert by["Data 360 Consultant (Salesforce)"]["location"] == "Sydney, AU"


def test_breezy_list():
    jobs = B.parse("breezy", "zero-hash", fix("breezy_list.json"))
    arch, mgr, founding = jobs
    assert arch["remote"] and arch["company"] == "zerohash" and arch["desc_url"] == arch["url"]
    assert mgr["remote"] is False
    # no is_remote flag, but "Worldwide"
    assert founding["location"] == "Worldwide" and founding["remote"]


def test_rippling_list_merges_one_item_per_location():
    jobs = B.parse("rippling", "rippling", fix("rippling_list.json"), "Rippling")
    ops, eng = jobs
    assert (
        ops["location"] == "San Francisco, CA; New York, NY"
        and ops["remote"] is False
        and ops["workplace"] == "On-site"
    )
    assert eng["remote"] and eng["workplace"] == "Remote"
    assert (
        eng["desc_url"]
        == f"https://api.rippling.com/platform/api/ats/v1/board/rippling/jobs/{eng['native_id']}"
    )


def test_gem_list():
    jobs = B.parse("gem", "agora", fix("gem_list.json"), "Agora")
    lead, sec, vp = jobs
    assert lead["remote"] is False and lead["workplace"] == "Hybrid"
    assert (
        sec["remote"]
        and sec["workplace"] == "Remote"
        and sec["location"] == "United States - Remote"
    )
    assert (
        sec["url"] == f"https://jobs.gem.com/agora/{sec['native_id']}" and sec["company"] == "Agora"
    )
    assert sec["department"] and sec["posted_at"] and sec["description"].startswith("ABOUT AGORA")
    # no content_plain: the HTML is turned to text
    assert vp["workplace"] == "On-site" and vp["description"].startswith("ABOUT AGORA")
    assert "<" not in vp["description"]


def test_bamboohr_list():
    jobs = B.parse("bamboohr", "1valet", fix("bamboohr_list.json"), "1Valet")
    by = {j["title"]: j for j in jobs}
    assert (
        by["Channel Sales Coordinator"]["workplace"] == "Hybrid"
        and by["Channel Sales Coordinator"]["remote"] is False
    )
    tech = by["Field Technician Support"]
    assert tech["remote"] and tech["location"] == "Vancouver, British Columbia, Canada"
    assert tech["native_id"] == "1valet:168"  # BambooHR ids count from 1 in every company
    assert tech["url"] == "https://1valet.bamboohr.com/careers/168" and tech["desc_url"].endswith(
        "/careers/168/detail"
    )
    assert by["Software Quality Assurance Engineer"]["remote"] is False


def test_descriptions():
    assert B.description("breezy", fix("breezy_job.html")).startswith(
        "About the Job\n\nzerohash's Applied AI team"
    )
    no_ld = '<div class="description"><p>Build agents.</p></div><div class="apply-container">'
    assert B.description("breezy", no_ld) == "Build agents."
    assert B.description("rippling", fix("rippling_job.json")).startswith("About Rippling")
    assert B.description("bamboohr", fix("bamboohr_job.json")).startswith(
        "As a Senior Software Development Engineer in Test"
    )


@pytest.mark.parametrize(
    "url, found",
    [
        (
            "https://bluprintx.teamtailor.com/jobs/8638470-forward-deployed-engineer",
            ("teamtailor", "bluprintx"),
        ),
        (
            "https://arborealmanagement.na.teamtailor.com/jobs",
            ("teamtailor", "arborealmanagement.na"),
        ),
        ("https://www.teamtailor.com/en/", None),
        ("https://zero-hash.breezy.hr/p/cd390cdcd5ca-core-architect", ("breezy", "zero-hash")),
        ("https://app.breezy.hr/signin", None),
        (
            "https://ats.rippling.com/en-GB/xcures-inc/jobs/c552d765-fce3-4e2c-acb0-f7544850d298/apply",
            ("rippling", "xcures-inc"),
        ),
        ("https://ats.rippling.com/paper-careers/jobs", ("rippling", "paper-careers")),
        ("https://instabug.bamboohr.com/careers/124?source=LinkedIn", ("bamboohr", "instabug")),
        ("https://instabug.bamboohr.com/login", None),  # the HR app, not the careers site
        ("https://www.bamboohr.com/careers/scam", None),
        ("https://jobs.gem.com/agora/am9icG9zdDoxt66pB6mvVDH0kCIS4bLF", ("gem", "agora")),
        ("https://jobs.gem.com/11x-ai", ("gem", "11x-ai")),
        ("https://www.gem.com/careers", None),
    ],
)
def test_board_slugs(url, found):
    assert B.slug_from_url(url) == found


@pytest.mark.parametrize(
    "urls",
    [
        [
            "https://bluprintx.teamtailor.com/jobs/8638470-forward-deployed-engineer",
            "https://bluprintx.teamtailor.com/jobs/8638470",
        ],
        [
            "https://zero-hash.breezy.hr/p/cd390cdcd5ca-core-architect",
            "https://zero-hash.breezy.hr/p/cd390cdcd5ca-core-architect/apply",
        ],
        [
            "https://ats.rippling.com/xcures-inc/jobs/c552d765-fce3-4e2c-acb0-f7544850d298",
            "https://ats.rippling.com/en-GB/xcures-inc/jobs/c552d765-fce3-4e2c-acb0-f7544850d298/apply?step=confirmation",
        ],
        [
            "https://instabug.bamboohr.com/careers/124",
            "https://instabug.bamboohr.com/careers/124?source=LinkedIn",
        ],
        [
            "https://jobs.gem.com/11x-ai/am9icG9zdDrE3s-7KSqyy2t3exE2ALuL",
            "https://jobs.gem.com/11x-ai/am9icG9zdDrE3s-7KSqyy2t3exE2ALuL?utm_source=LinkedIn",
        ],
    ],
)
def test_one_posting_one_key(urls):
    assert len({posting_key(u) for u in urls}) == 1


def test_bamboohr_keys_differ_across_companies():
    assert posting_key("https://a.bamboohr.com/careers/12") != posting_key(
        "https://b.bamboohr.com/careers/12"
    )


class FakeFetcher:
    def __init__(self, answers):
        self.answers, self.asked = answers, []

    def get_many(self, urls):
        return [self.answers.get(u, (404, None)) for u in urls]

    def get(self, url, as_text=False):
        self.asked.append((url, as_text))
        return self.answers.get(url, (404, None))


def test_poll_reads_new_portals_and_a_gone_bamboohr_board_dies(conn, s):
    register(conn, "teamtailor", "bluprintx", "manual")
    register(conn, "bamboohr", "gone", "manual")
    # A gone BambooHR board redirects to bamboohr.com's home page: 200, but no JSON.
    f = FakeFetcher(
        {
            B.api_url("teamtailor", "bluprintx"): (200, fix("teamtailor_bluprintx.json")),
            B.api_url("bamboohr", "gone"): (200, None),
        }
    )
    for _ in range(2):
        conn.execute("UPDATE ats_boards SET last_polled = NULL")
        out = poll(conn, s, f)
    assert out["ok"] == 1 and out["missing"] == 1 and out["jobs"] == 3
    assert conn.execute("SELECT status FROM ats_boards WHERE slug = 'gone'").fetchone()[0] == "dead"


def test_a_greenhouse_page_without_json_is_not_a_missing_board(conn, s):
    register(conn, "greenhouse", "acme", "manual")
    f = FakeFetcher({B.api_url("greenhouse", "acme"): (200, None)})  # a maintenance page, say
    out = poll(conn, s, f)
    assert out["missing"] == 0 and out["failed"] == 1
    assert conn.execute("SELECT misses, status FROM ats_boards WHERE slug = 'acme'").fetchone()[
        :
    ] == (0, "active")


def test_rippling_warns_when_there_is_a_second_page(caplog):
    data = {**fix("rippling_list.json"), "totalItems": 1500, "totalPages": 2}
    with caplog.at_level(logging.WARNING):
        assert B.parse("rippling", "rippling", data)
    assert "only the first is read" in caplog.text


def test_an_old_bamboohr_posting_is_dropped_when_its_detail_arrives(conn, s):
    job = B.parse("bamboohr", "abstra", fix("bamboohr_list.json"))[1]
    db.set_state(conn, f"ats_desc:ats:bamboohr:{job['native_id']}", job["desc_url"])
    conn.execute(
        "INSERT INTO found_jobs(id, source, url, company, role, status, found_at, updated_at) "
        "VALUES(?, 'ats', ?, 'Abstra', ?, 'found', '2026-11-25', '2026-11-25')",
        (f"ats:bamboohr:{job['native_id']}", job["url"], job["title"]),
    )
    f = FakeFetcher({job["desc_url"]: (200, fix("bamboohr_job.json"))})  # datePosted 2025-09-04
    out = score_pending(conn, llm=None, profile_text="", s=s, fetcher=f)
    assert out["filtered"] == 1 and out["scored"] == 0
    row = conn.execute(
        "SELECT status, reason FROM found_jobs WHERE id = ?", (f"ats:bamboohr:{job['native_id']}",)
    ).fetchone()
    assert row["status"] == "filtered" and row["reason"].startswith("posted over 30 days")


def test_breezy_text_is_fetched_from_the_job_page(conn):
    job = B.parse("breezy", "zero-hash", fix("breezy_list.json"))[0]
    row = {
        "id": f"ats:breezy:{job['native_id']}",
        "url": job["url"],
        "company": job["company"],
        "role": job["title"],
    }
    # as ingest() leaves it for a job that passed the rules
    db.set_state(conn, f"ats_desc:{row['id']}", job["desc_url"])
    f = FakeFetcher({job["desc_url"]: (200, fix("breezy_job.html"))})
    assert _description(conn, row, f).startswith("About the Job")
    assert f.asked == [(job["desc_url"], True)]


class FakeCdx:
    """The Common Crawl index: one page of one crawl for teamtailor.com, nothing for the other hosts."""

    class R:
        def __init__(self, text, status=200):
            self.text, self.status_code = text, status

        def json(self):
            return json.loads(self.text)

    def get(self, url, params=None):
        if url.endswith("collinfo.json"):
            return self.R('[{"id": "CC-1", "cdx-api": "https://cdx/CC-1"}]')
        if params.get("url") != "teamtailor.com":
            return self.R("", 404)
        if params.get("showNumPages"):
            return self.R('{"pages": 1}')
        lines = [
            {
                "url": "https://www.teamtailor.com/?utm_campaign=poweredby&utm_content=bloqit.teamtailor.com&utm_medium=referral"
            },
            {"url": "https://www.teamtailor.com/?utm_content=exceedmedical.na.teamtailor.com"},
            {"url": "https://ciliatech.teamtailor.com/jobs/123-x"},
        ]
        return self.R("\n".join(json.dumps(x) for x in lines))


def test_new_portals_read_at_most_five_common_crawl_pages(conn):
    class Many(FakeCdx):
        def get(self, url, params=None):
            if params and params.get("url") == "teamtailor.com" and params.get("showNumPages"):
                return self.R('{"pages": 40}')
            r = super().get(url, params)
            if params and "page" in params:
                self.pages = getattr(self, "pages", 0) + 1
            return r

    cdx = Many()
    seed_commoncrawl(conn, cdx, collections=1, gap=(0, 0))
    assert cdx.pages == 5


def test_common_crawl_finds_teamtailor_sites_behind_powered_by_links(conn):
    assert seed_commoncrawl(conn, FakeCdx(), collections=1, gap=(0, 0)) == 3
    slugs = {r[0] for r in conn.execute("SELECT slug FROM ats_boards WHERE kind = 'teamtailor'")}
    assert slugs == {"bloqit", "exceedmedical.na", "ciliatech"}

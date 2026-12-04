"""Where ATS boards come from. Every seed adds (kind, slug) rows to ats_boards; polling
then reads each board's whole job list through its API, so search only has to find boards once.

  known        boards in URLs we already hold: applications, found_jobs company links, lead_jobs
  sheet        board links in Google Sheets the user shares (ats.seed_sheets), read as public CSV
  commoncrawl  the Common Crawl URL index for each portal host (free; thousands of boards at once)
  search       SearXNG site: queries (paced, capped per day). Hits on a host with no API reader
               are returned as pages for messy.py (Claude, a few calls each).

Google isn't among the engines: it refused SearXNG every time (see SESSION.md)."""

import json
import logging
import random
import re
import time
from datetime import datetime, timedelta

import httpx

from ..timeutil import now_utc
from ..urls import prettify
from .boards import slug_from_url

log = logging.getLogger(__name__)

CC_HOSTS = [  # (CDX url pattern, matchType); no "*" with prefix: the index reads it literally and finds 0 captures
    ("jobs.ashbyhq.com/", "prefix"),
    ("job-boards.greenhouse.io/", "prefix"),
    ("boards.greenhouse.io/", "prefix"),
    ("jobs.lever.co/", "prefix"),
    ("apply.workable.com/", "prefix"),
    ("jobs.smartrecruiters.com/", "prefix"),
    ("recruitee.com", "domain"),
    # The newer portals hold fewer boards that fit; capped lower (CC_PAGES) to keep the weekly pass short.
    ("teamtailor.com", "domain"),
    ("breezy.hr", "domain"),
    ("bamboohr.com", "domain"),
    ("ats.rippling.com/", "prefix"),
    ("jobs.gem.com/", "prefix"),
]
CC_PAGES = {
    "teamtailor.com": 5,
    "breezy.hr": 5,
    "bamboohr.com": 5,
    "ats.rippling.com/": 5,
    "jobs.gem.com/": 5,
}
SEARCH_SITES = [
    "jobs.ashbyhq.com",
    "job-boards.greenhouse.io",
    "boards.greenhouse.io",
    "jobs.lever.co",
    "apply.workable.com",
    "jobs.smartrecruiters.com",
    "teamtailor.com",
    "breezy.hr",
    "bamboohr.com",
    "ats.rippling.com",
    "jobs.gem.com",
]
# Teamtailor career sites link "Powered by Teamtailor" to www.teamtailor.com/?utm_content={site host}: most of what
# Common Crawl holds for teamtailor.com is those links (204 boards on the first index page).
POWERED_BY = re.compile(r"utm_content=([a-z0-9-]+(?:\.na)?\.teamtailor\.com)", re.I)
DEFAULT_QUERIES = [
    'remote "software engineer"',
    'remote "backend engineer"',
    'remote "full stack engineer"',
    'remote "voice AI"',
    'remote "AI engineer"',
    'remote "conversational AI"',
    'remote "LLM engineer"',
    'remote "junior software engineer"',
    'remote "mid level" engineer',
    'remote "founding engineer"',
    'remote "product engineer"',
    'remote "applied AI engineer"',
    'remote "QA engineer"',
    'remote "test automation" engineer',
    "remote SDET",  # Testing roles wanted too
]
# Searches without site:, for company careers pages and ATSs with no API reader (messy.py).
DEFAULT_OPEN_QUERIES = [
    '"voice AI" engineer remote careers',
    '"backend engineer" remote startup careers apply',
    '"full stack engineer" remote startup careers apply',
]
JOB_PAGE = re.compile(r"/(careers?|jobs?|positions?|openings?|roles?|join|vacanc)", re.I)
NOT_JOBS = re.compile(
    r"(indeed|glassdoor|ziprecruiter|wellfound|angel\.co|builtin|levels\.fyi|reddit|medium\.com|youtube|"
    r"twitter|x\.com|facebook|ycombinator\.com/companies/[^/]+$|news\.|blog\.)",
    re.I,
)


def register(conn, kind: str, slug: str, via: str, company: str | None = None) -> bool:
    """Adds a board; True when it's new. Slugs are case-insensitive on every portal but Ashby and
    SmartRecruiters' APIs accept any case, so the first spelling seen is kept."""
    if conn.execute(
        "SELECT 1 FROM ats_boards WHERE kind = ? AND lower(slug) = lower(?)", (kind, slug)
    ).fetchone():
        return False
    conn.execute(
        "INSERT INTO ats_boards(kind, slug, company, found_via, first_seen) VALUES(?, ?, ?, ?, ?)",
        (kind, slug, company or prettify(slug), via, now_utc()),
    )
    return True


def register_urls(conn, urls, via: str) -> int:
    added = 0
    for url in urls:
        found = slug_from_url(url)
        if found:
            added += register(conn, *found, via)
    return added


def seed_known(conn) -> int:
    """Boards behind URLs already in the DB: jobs applied to, LinkedIn jobs' company links, leads' jobs."""
    urls = [
        r[0] for r in conn.execute("SELECT job_url FROM applications WHERE job_url IS NOT NULL")
    ]
    urls += [
        r[0] for r in conn.execute("SELECT apply_url FROM found_jobs WHERE apply_url IS NOT NULL")
    ]
    try:
        urls += [r[0] for r in conn.execute("SELECT url FROM lead_jobs WHERE url IS NOT NULL")]
    except Exception:
        pass
    return register_urls(conn, urls, "known")


def sheet_csv_url(url: str) -> str | None:
    """A Google Sheets link → its CSV export (the tab in gid=, else the first). Needs "anyone with the link"."""
    m = re.search(r"docs\.google\.com/spreadsheets/d/([\w-]+)", url or "")
    if not m:
        return None
    gid = re.search(r"[#&?]gid=(\d+)", url)
    return f"https://docs.google.com/spreadsheets/d/{m.group(1)}/export?format=csv&gid={gid.group(1) if gid else 0}"


def seed_sheets(conn, sheets: list[str], client: httpx.Client | None = None) -> int:
    """Boards from sheets the user shared (a list of ~350 Ashby boards). A sheet that can't be
    read (not public, or gone) is logged and skipped."""
    client = client or httpx.Client(timeout=60, follow_redirects=True)
    added = 0
    for sheet in sheets or []:
        csv_url = sheet_csv_url(sheet)
        if not csv_url:
            log.warning("ATS seed: not a Google Sheets link: %s", sheet)
            continue
        try:
            r = client.get(csv_url)
        except httpx.HTTPError as e:
            log.warning("ATS seed: sheet unreadable (%s): %s", e, sheet)
            continue
        if r.status_code != 200 or "text/csv" not in r.headers.get("content-type", ""):
            log.warning("ATS seed: sheet not public or gone (HTTP %s): %s", r.status_code, sheet)
            continue
        added += register_urls(conn, re.findall(r"https?://[^\s\",]+", r.text), "sheet")
    return added


def seed_commoncrawl(
    conn,
    client: httpx.Client | None = None,
    collections: int = 2,
    max_pages: int = 30,
    gap: tuple = (2.0, 4.0),
) -> int:
    """Board slugs from the Common Crawl URL index, the latest `collections` crawls. The index
    answers 502/503 now and then: each page gets 3 tries, sequential, with a gap."""
    client = client or httpx.Client(
        timeout=90, headers={"User-Agent": "jobsearch-ats/0.1 (personal job search)"}
    )

    def get(endpoint, **params):
        for attempt in range(3):
            try:
                r = client.get(endpoint, params=params)
                if r.status_code == 200:
                    return r
                if r.status_code == 404:
                    return None
            except httpx.HTTPError as e:
                log.info("common crawl: %s", e)
            time.sleep(random.uniform(*gap) * (attempt + 2))
        return None

    info = get("https://index.commoncrawl.org/collinfo.json")
    if not info:
        return 0
    added = 0
    for coll in info.json()[:collections]:
        api = coll["cdx-api"]
        for pattern, match in CC_HOSTS:
            pages_r = get(api, url=pattern, matchType=match, output="json", showNumPages="true")
            try:
                pages = (
                    min(
                        json.loads(pages_r.text.splitlines()[0])["pages"],
                        CC_PAGES.get(pattern, max_pages),
                        max_pages,
                    )
                    if pages_r
                    else 0
                )
            except (ValueError, KeyError, IndexError):
                pages = 1
            for page in range(pages):
                r = get(api, url=pattern, matchType=match, output="json", fl="url", page=page)
                if not r:
                    continue
                urls = []
                for line in r.text.splitlines():
                    try:
                        url = json.loads(line)["url"]
                    except (ValueError, KeyError):
                        continue
                    m = POWERED_BY.search(url)
                    urls.append(f"https://{m.group(1)}" if m else url)
                added += register_urls(conn, urls, "commoncrawl")
                time.sleep(random.uniform(*gap))
        log.info("common crawl %s: %d new boards so far", coll["id"], added)
    return added


def _due_queries(conn, queries: list[str], every_days: float, cap: int, now: str) -> list[str]:
    """Queries not run in the last `every_days`, never-run first, at most `cap` minus today's count."""
    since = (datetime.fromisoformat(now) - timedelta(days=1)).isoformat(timespec="seconds")
    today = conn.execute(
        "SELECT COUNT(*) FROM ats_searches WHERE ran_at >= ?", (since,)
    ).fetchone()[0]
    left = max(0, cap - today)
    cutoff = (datetime.fromisoformat(now) - timedelta(days=every_days)).isoformat(
        timespec="seconds"
    )
    last = {r["query"]: r["ran_at"] for r in conn.execute("SELECT query, ran_at FROM ats_searches")}
    due = [q for q in queries if last.get(q, "") < cutoff]
    due.sort(key=lambda q: last.get(q, ""))
    return due[:left]


def search_queries(sites: list[str], queries: list[str], open_queries: list[str]) -> list[str]:
    return [f"site:{s} {q}" for q in queries for s in sites] + list(open_queries)


def seed_search(
    conn,
    web,
    queries: list[str],
    every_days: float = 3,
    cap: int = 300,
    n: int = 20,
    now: str | None = None,
    should_stop=lambda: False,
) -> tuple[int, list[dict]]:
    """Runs the due queries through SearXNG (Web.search keeps its own 3-6 s gap). Returns (new boards,
    pages for messy.py [{url, title, snippet}]). Stops early when the search engines are down."""
    from ..leads.web import SearchDown

    now = now or now_utc()
    added, pages, seen = 0, [], set()
    for q in _due_queries(conn, queries, every_days, cap, now):
        if should_stop():
            break
        try:
            results = web.search(q, n=n, strict=True)
        except SearchDown as e:
            log.warning("ATS search stopped, search is down: %s", e)
            break
        conn.execute(
            "INSERT INTO ats_searches(query, ran_at, results) VALUES(?, ?, ?) "
            "ON CONFLICT(query) DO UPDATE SET ran_at = excluded.ran_at, results = excluded.results",
            (q, now_utc(), len(results)),
        )
        for r in results:
            url = r.get("url") or ""
            found = slug_from_url(url)
            if found:
                added += register(conn, *found, "search")
            elif url not in seen and JOB_PAGE.search(url) and not NOT_JOBS.search(url):
                seen.add(url)
                pages.append(r)
    return added, pages

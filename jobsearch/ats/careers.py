"""Companies' own careers pages. For companies with no board we know of, their own site is read,
politely:

Inputs (companies(), one per host):
  leads         the leads' companies (YC and funding news): website and name. A lead whose lead_jobs already
                link a board on a portal with a reader is skipped (seed_known registered that board).
  applications  jobs applied to, and feed jobs (found_jobs, board "{feed}:feed"), whose link is on a
  feed jobs     company's own host (not a portal, an aggregator or LinkedIn): that link is the first page read.

Per company, at most `max_pages` (4) pages to find the careers page: the hint's parent page, the home page,
careers links on it (yc.careers_links), else /careers and /jobs. Then:
  a. a board on a portal with a reader linked or embedded there → registered (discover.register); polling
     reads it from then on, so nothing else is read for that company
  b. else schema.org JobPosting JSON-LD on the careers page, or on up to `max_job_pages` (20) job pages it
     links → jobs in boards._job's shape, ingested as kind "careers" (id "ats:careers:{host}:{hash}"), through
     the same dedup, rules, Qwen score and routing as board jobs
  c. else the careers page is only remembered ("page:{url}"); ats.careers.messy hands those to messy.py
     within the existing ats.pages_per_run ration (no Claude calls of its own; off by default)

Politeness: robots.txt is read once per scheme+host and checked on every redirect hop (the hop's host's file),
with urllib.robotparser: the first matching rule wins, which is stricter than RFC 9309's longest match. A 4xx
robots.txt allows all; a 5xx, a timeout or no answer, nothing is read from that host. Crawl-delay is honoured up
to 10 s, 1-2 s between requests to one host (charged to the host each hop actually hits), one request at a time
per starting host, pages cut at 2 MB / 20 s, at most `company_seconds` per company, companies streamed through
`workers` threads. The project's guarded fetcher (ats.fetch.Fetcher → leads.web.guarded_send) refuses private
addresses on every redirect hop. Relative links are resolved against the URL after redirects.
A 403/429/503 or a bot-check page (Cloudflare, DataDome, PerimeterX...) is recorded and not retried before
`blocked_days`; it is listed in the run's stats ("needs_human") and never worked around.

What was found is kept in sync_state as ats_careers:{host} = "{checked_at} {result}" (as ats/yc.py does: one
row per company, no migration, the same _due shape). Recheck: jobs found 7 days, a board 90, nothing (or only
postings older than ats.max_age_days) 30, a refusal or bot check 30, unreachable 3."""

import hashlib
import html as htmlmod
import json
import logging
import random
import re
import threading
import time
import urllib.robotparser
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote, urlparse

import httpx

from .. import db
from ..leads.web import UA, html_to_text
from ..timeutil import now_utc
from ..urls import posting_key
from . import boards as B
from .discover import NOT_JOBS, register
from .fetch import Fetcher
from .relevance import TITLE_INCLUDE
from .yc import CAREERS, boards_in, careers_links

log = logging.getLogger(__name__)

STATE = "ats_careers:"
KIND = "careers"
MAX_BYTES = 2 * 1024 * 1024
BEAT_SECONDS = 30
PATHS = ("/careers", "/jobs")

# Hosts that are not one company's own site: aggregators, portals without a reader, social sites.
NOT_COMPANY = re.compile(
    r"(^|\.)(linkedin\.com|lnkd\.in|ycombinator\.com|workatastartup\.com|wellfound\.com|angel\.co|indeed\.\w+|"
    r"glassdoor\.\w+|ziprecruiter\.com|weworkremotely\.com|himalayas\.app|remoteok\.com|jobicy\.com|"
    r"workingnomads\.com|aidevboard\.com|builtin\w*\.com|otta\.com|welcometothejungle\.com|google\.com|"
    r"github\.com|notion\.site|notion\.so|docs\.google\.com|forms\.gle|typeform\.com|medium\.com|"
    r"twitter\.com|x\.com|facebook\.com|instagram\.com|youtube\.com|"
    # portals with no reader here: their pages are messy.py's, not a company site
    r"workable\.com|greenhouse\.io|lever\.co|ashbyhq\.com|smartrecruiters\.com|dayforcehcm\.com|adp\.com|"
    r"paylocity\.com|zohorecruit\.\w+|appcast\.io|hiring\.com|gem\.com|myworkdayjobs\.com|workday\.com|"
    r"icims\.com|jobvite\.com|taleo\.net|successfactors\.\w+|bamboohr\.com|breezy\.hr|recruitee\.com|"
    r"teamtailor\.com|rippling\.com|personio\.\w+|join\.com|pinpointhq\.com|homerun\.co|jazzhr\.com|"
    r"applytojob\.com|keka\.com|darwinbox\.\w+|freshteam\.com|talentlyft\.com|manatal\.com|salesforce-sites\.com|"
    r"talentglade\.com|jobsoid\.com|careerplug\.com|oorwin\.ai|careerpage\.co|jobs\.gusto\.com|hirehive\.com|"
    r"jobdiva\.com|ceipal\.com|zoho\.\w+|ultipro\.com|ukg\.\w+|oraclecloud\.com|brassring\.com)$",
    re.I,
)

# Embeds that name a board only through its API or script URL (boards.slug_from_url reads board pages).
EMBEDS = [
    ("lever", re.compile(r"api\.(?:eu\.)?lever\.co/v0/postings/([A-Za-z0-9._-]+)", re.I)),
    ("greenhouse", re.compile(r"boards-api\.greenhouse\.io/v1/boards/([A-Za-z0-9._-]+)", re.I)),
    (
        "greenhouse",
        re.compile(
            r"greenhouse\.io/embed/job_board(?:/js)?\?(?:[^\"'\s]*&(?:amp;)?)?for=([A-Za-z0-9._-]+)",
            re.I,
        ),
    ),
    ("ashby", re.compile(r"api\.ashbyhq\.com/posting-api/job-board/([A-Za-z0-9._%-]+)", re.I)),
    (
        "workable",
        re.compile(r"apply\.workable\.com/api/v[13]/(?:widget/)?accounts/([A-Za-z0-9._-]+)", re.I),
    ),
]
# A challenge page, not a page with a captcha on its newsletter form (climb.ai loads Turnstile for one):
# a title that says so, or a challenge script on a short page (challenge pages are a few KB).
BOT_TITLE = re.compile(
    r"<title>\s*(just a moment\.*|attention required! \| cloudflare|access denied|are you a robot\??|"
    r"security check|ddos-guard|pardon our interruption)\s*</title>",
    re.I,
)
BOT_SCRIPT = re.compile(
    r"_cf_chl_opt|cf-browser-verification|captcha-delivery\.com|px-captcha|/_incapsula_resource|"
    r"sgcaptcha|why have i been blocked",
    re.I,
)


def bot_check(page: str) -> bool:
    return bool(BOT_TITLE.search(page[:20_000]) or (len(page) < 30_000 and BOT_SCRIPT.search(page)))


JOB_SEGMENT = re.compile(
    r"/(careers?|jobs?|positions?|openings?|roles?|vacanc\w*|opportunities|join(?:-us)?|o|p|"
    r"job-openings|open-positions|work-with-us)/[^/?#]{3,}",
    re.I,
)
NOT_A_JOB = re.compile(
    r"\.(pdf|png|jpe?g|gif|svg|webp|zip|docx?)$|/(benefits|culture|life|values|teams?|faq|"
    r"locations?|students?|university|internships?|events?|blog|news|press|privacy|terms|"
    r"search|login|sign-?in|apply-?now|talent-?(network|community|pool))/?$",
    re.I,
)
NOT_BOARDS = {
    "careers-analytics",
    "cdn",
    "static",
    "assets",
}  # portal subdomains that aren't boards (Recruitee's analytics)
ENGINEERING = re.compile(
    TITLE_INCLUDE + r"|backend|back-end|full[- ]?stack|software|\bai\b|\bml\b|platform|infra", re.I
)

DAYS = {
    "board": "board_days",
    "jobs": "jobs_days",
    "none": "recheck_days",
    "stale": "recheck_days",
    "page": "recheck_days",
    "robots": "recheck_days",
    "refused": "blocked_days",
    "bot": "blocked_days",
    "unreachable": "unsure_days",
}


class Settings:
    """ats.careers.* from config.yaml."""

    def __init__(self, cfg):
        g = lambda k, d: cfg.get(f"ats.careers.{k}", d)
        self.enabled = g("enabled", False)  # off until the user switches it on
        self.per_run = g("per_run", 60)  # companies looked at in one ATS run
        self.jobs_days = g("jobs_days", 7)  # recheck when JobPosting jobs were read
        # ... when a board was registered (polling reads it meanwhile)
        self.board_days = g("board_days", 90)
        # ... when nothing was found (or robots.txt said no)
        self.recheck_days = g("recheck_days", 30)
        self.blocked_days = g("blocked_days", 30)  # ... after a 403/429 or a bot check
        self.unsure_days = g("unsure_days", 3)  # ... when the site didn't answer
        self.max_pages = g("max_pages", 4)  # pages read to find the careers page
        self.max_job_pages = g("max_job_pages", 20)  # job pages read for their JobPosting
        # companies at once (each its own host, one request at a time)
        self.workers = g("workers", 8)
        self.gap = tuple(g("gap_seconds", [1.0, 2.0]))
        self.company_seconds = g("company_seconds", 120)
        # careers pages with no board or JobPosting → messy.py's ration
        self.messy = g("messy", False)


# ---- inputs ---------------------------------------------------------------------------------------


def host_of(url: str | None) -> str:
    return (urlparse(url or "").hostname or "").lower().removeprefix("www.")


def _company_site(url: str | None) -> bool:
    h = host_of(url)
    return bool(
        h
        and "." in h
        and urlparse(url).scheme in ("http", "https")
        and not NOT_COMPANY.search(h)
        and not B.slug_from_url(url)
    )


def _parent(url: str) -> str | None:
    """A job page's listing page: its path with the last segment dropped (/en/careers/role → /en/careers/)."""
    p = urlparse(url)
    segs = [s for s in p.path.split("/") if s]
    if len(segs) < 2:
        return None
    return f"{p.scheme}://{p.netloc}/{'/'.join(segs[:-1])}/"


def companies(conn) -> list[dict]:
    """[{host, name, website, hint, via}], one per host: leads first (hiring, then best scored), then the
    company hosts behind jobs applied to and feed jobs."""
    out: dict[str, dict] = {}
    try:
        boarded = set()
        for lid, url in conn.execute("SELECT lead_id, url FROM lead_jobs WHERE url IS NOT NULL"):
            if B.slug_from_url(url):
                boarded.add(lid)
        rows = conn.execute(
            "SELECT id, name, website FROM leads WHERE website IS NOT NULL AND hidden_at IS NULL "
            "ORDER BY is_hiring DESC, final_score IS NULL, final_score DESC, id"
        ).fetchall()
    except Exception:  # no leads tables yet
        rows, boarded = [], set()
    for lid, name, website in rows:
        if lid in boarded or not _company_site(website):
            continue
        out.setdefault(
            host_of(website),
            {
                "host": host_of(website),
                "name": name,
                "website": website,
                "hint": None,
                "via": "leads",
            },
        )
    hints = [
        (r[0], r[1], "applications")
        for r in conn.execute(
            "SELECT job_url, company FROM applications WHERE job_url IS NOT NULL ORDER BY applied_at DESC"
        )
    ]
    hints += [
        (r[0], r[1], "feed")
        for r in conn.execute(
            "SELECT apply_url, company FROM found_jobs WHERE board LIKE '%:feed' AND apply_url IS NOT NULL ORDER BY found_at DESC"
        )
    ]
    for url, name, via in hints:
        if not _company_site(url):
            continue
        h = host_of(url)
        if h in out:
            out[h]["hint"] = out[h]["hint"] or url
            continue
        p = urlparse(url)
        out[h] = {
            "host": h,
            "name": name or h,
            "website": f"{p.scheme}://{p.netloc}/",
            "hint": url,
            "via": via,
        }
    return list(out.values())


def _due(conn, cos: list[dict], s: Settings, now: str) -> list[dict]:
    """Never looked at first, then the longest ago, each after its result's wait."""
    now_dt = datetime.fromisoformat(now)
    like = STATE.replace("_", "\\_") + "%"
    done = {
        r["key"][len(STATE) :]: r["value"]
        for r in conn.execute(
            "SELECT key, value FROM sync_state WHERE key LIKE ? ESCAPE '\\'", (like,)
        )
    }
    new, old = [], []
    for c in cos:
        last = done.get(c["host"])
        if last is None:
            new.append(c)
            continue
        at, _, result = last.partition(" ")
        kind = result.split(":", 1)[0].split(" ", 1)[0]
        wait = float(getattr(s, DAYS.get(kind, "unsure_days")))
        if datetime.fromisoformat(at) <= now_dt - timedelta(days=wait):
            old.append((at, c))
    return new + [c for _, c in sorted(old, key=lambda x: x[0])]


# ---- polite fetching --------------------------------------------------------------------------------


def html_fetcher() -> Fetcher:
    """The guarded Fetcher, for company sites: one request at a time per host, HTML only (Site reads robots.txt
    itself, with no content-type filter),
    2 MB / 20 s per page, one retry on a 429/5xx."""
    return Fetcher(
        per_host=1,
        retries=1,
        max_bytes=MAX_BYTES,
        deadline=20,
        text_types=("html",),
        client=httpx.Client(
            timeout=15,
            follow_redirects=False,
            headers={
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en",
            },
        ),
    )


ROBOTS_BYTES = 512 * 1024
ROBOTS_SECONDS = 10


class Site:
    """robots.txt and pacing in front of a Fetcher, on every redirect hop. get(url) → (status, text, final URL):
    status "robots" when robots.txt disallows the URL or a hop it redirects to (that hop isn't requested).
    Each hop waits its own host's gap; robots.txt is read once per scheme+host."""

    def __init__(self, fetcher, gap=(1.0, 2.0), check_robots: bool = True, sleep=time.sleep):
        self.fetcher, self.gap, self.check_robots, self.sleep = fetcher, gap, check_robots, sleep
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()
        self._host_locks: dict[str, threading.RLock] = {}
        self._robots_locks: dict[
            str, threading.Lock
        ] = {}  # separate: never held while waiting on a request lock
        # per worker thread: requests made, and why the last get was refused
        self._mine = threading.local()
        self.requests = 0

    def mine(self) -> int:
        return getattr(self._mine, "n", 0)

    def _host_lock(self, root: str) -> threading.RLock:
        with self._lock:
            return self._host_locks.setdefault(root, threading.RLock())

    def _wait(self, root: str, delay: float = 0) -> None:
        with self._lock:
            due = self._last.get(root, 0.0) + max(random.uniform(*self.gap), delay)
            pause = max(0.0, due - time.monotonic())
            self._last[root] = time.monotonic() + pause
            self.requests += 1
        self._mine.n = self.mine() + 1
        if pause:
            self.sleep(pause)

    def _read_robots(self, root: str) -> tuple[int, str | None]:
        """robots.txt, guarded (blocked_reason on every hop) but with no content-type filter: a text/html or
        missing type is still read. Capped at 512 KB / 10 s; 408 past the deadline, 0 on a network error."""
        from ..leads.web import Blocked, guarded_send

        self._wait(root)
        start = time.monotonic()
        try:
            r = guarded_send(
                self.fetcher.client,
                "GET",
                root + "/robots.txt",
                check=self.fetcher._check,
                stream=True,
            )
        except (Blocked, httpx.HTTPError) as e:
            log.info("robots.txt %s: %s", root, e)
            return 0, None
        try:
            if r.status_code != 200:
                return r.status_code, None
            body = b""
            for chunk in r.iter_bytes():
                body += chunk
                if len(body) >= ROBOTS_BYTES:
                    break
                if time.monotonic() - start > ROBOTS_SECONDS:
                    return 408, None
            return 200, body[:ROBOTS_BYTES].decode("utf-8", "replace")
        except httpx.HTTPError as e:
            log.info("robots.txt %s: %s", root, e)
            return 0, None
        finally:
            r.close()

    def robots(self, url: str) -> urllib.robotparser.RobotFileParser | None:
        """The host's parsed robots.txt; None when it couldn't be read (5xx, 408 past the deadline, a network
        error): nothing is fetched from that host then. A 4xx: no rules."""
        p = urlparse(url)
        root = f"{p.scheme}://{p.netloc}"
        with self._lock:
            lock = self._robots_locks.setdefault(root, threading.Lock())
        with lock:
            if root not in self._robots:
                status, text = self.fetcher_robots(root)
                rp = urllib.robotparser.RobotFileParser()
                if status == 200:
                    # an HTML page here holds no rule lines: allow all
                    rp.parse((text or "").splitlines())
                elif isinstance(status, int) and 400 <= status < 500 and status != 408:
                    rp.parse([])
                else:
                    rp = None
                self._robots[root] = rp
            return self._robots[root]

    def fetcher_robots(self, root: str) -> tuple:
        """How robots.txt is read: the fetcher's own robots() when it has one (tests), else _read_robots."""
        own = getattr(self.fetcher, "robots_txt", None)
        if own:
            self._wait(root)
            return own(root + "/robots.txt")
        return self._read_robots(root)

    def _hop(self, url: str) -> str | None:
        """Runs before each request, the first URL and every redirect hop: robots.txt for that hop's host,
        then that host's gap (and Crawl-delay). A reason string refuses the hop."""
        p = urlparse(url)
        root = f"{p.scheme}://{p.netloc}"
        delay = 0.0
        if self.check_robots:
            rp = self.robots(url)
            if rp is None:
                self._mine.refused = "unreachable"
                return "robots.txt unreadable"
            if not rp.can_fetch(UA, url):
                self._mine.refused = "robots"
                return "robots.txt disallows it"
            delay = min(float(rp.crawl_delay(UA) or 0), 10.0)
        self._wait(root, delay)
        return None

    def get(self, url: str) -> tuple:
        p = urlparse(url)
        root = f"{p.scheme}://{p.netloc}"
        self._mine.refused = None
        with self._host_lock(root):  # one request at a time per starting host
            status, text, final = self.fetcher.get(
                url, as_text=True, check=self._hop, with_url=True
            )
        if self._mine.refused == "robots":
            return "robots", None, final
        return status, text, final


# ---- reading pages --------------------------------------------------------------------------------

_LD = re.compile(
    r"<script[^>]*type\s*=\s*[\"']?application/ld\+json[^>]*>(.*?)</script>", re.S | re.I
)


def _types(d: dict) -> list[str]:
    t = d.get("@type")
    return [
        str(x).rsplit("/", 1)[-1].rsplit(":", 1)[-1]
        for x in (t if isinstance(t, list) else [t])
        if x
    ]


def _walk(node, out: list, depth: int = 0) -> None:
    if depth > 6:
        return
    if isinstance(node, list):
        for x in node:
            _walk(x, out, depth + 1)
    elif isinstance(node, dict):
        if "JobPosting" in _types(node):
            out.append(node)
            return
        for k in ("@graph", "itemListElement", "item", "mainEntity", "hasPart", "about"):
            if k in node:
                _walk(node[k], out, depth + 1)


def json_ld(page: str) -> list[dict]:
    """Every JobPosting object in a page's JSON-LD blocks (a list, an @graph, an ItemList...)."""
    found = []
    for m in _LD.finditer(page or ""):
        raw = m.group(1).strip()
        raw = re.sub(r"^\s*(<!--|<!\[CDATA\[)|(-->|\]\]>)\s*$", "", raw).strip()
        for text in (raw, htmlmod.unescape(raw)):
            try:
                data = json.loads(text, strict=False)
            except ValueError:
                continue
            _walk(data, found)
            break
    return found


def _name(x) -> str | None:
    if isinstance(x, list):
        return next((n for n in map(_name, x) if n), None)
    if isinstance(x, dict):
        v = x.get("name") or x.get("legalName")
        return str(v).strip() if v else None
    return str(x).strip() if x else None


def _place(loc) -> str | None:
    if isinstance(loc, str):
        return loc.strip() or None
    if not isinstance(loc, dict):
        return None
    a = loc.get("address", loc)
    if isinstance(a, list):
        a = a[0] if a else {}
    if isinstance(a, str):
        return a.strip() or None
    if not isinstance(a, dict):
        return _name(loc)
    parts = [a.get("addressLocality"), a.get("addressRegion"), _name(a.get("addressCountry"))]
    parts = [str(p).strip() for p in parts if p and str(p).strip()]
    return ", ".join(dict.fromkeys(parts)) or _name(loc)


def _as_list(x) -> list:
    return x if isinstance(x, list) else [x] if x else []


def _text(x) -> str:
    return x if isinstance(x, str) else ""


def _apply_url(p: dict) -> str | None:
    for a in _as_list(p.get("potentialAction")):
        if isinstance(a, dict) and "ApplyAction" in _types(a):
            t = a.get("target")
            t = t.get("urlTemplate") or t.get("url") if isinstance(t, dict) else t
            if isinstance(t, str) and t.startswith("http"):
                return t
    return None


def _expired(p: dict, now_dt: datetime) -> bool:
    v = p.get("validThrough")
    if not isinstance(v, str) or not v:
        return False
    try:
        dt = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
    except ValueError:
        return False
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)) < now_dt


def to_job(
    p: dict, page_url: str, host: str, company: str | None, single: bool, now_dt: datetime
) -> dict | None:
    """One JobPosting → boards._job's shape; None when it has no title or has expired. single: the page holds
    only this posting, so the page's URL is the job's."""
    title = B.plain(_text(p.get("title")) or _text(p.get("name"))).strip()
    if not title or _expired(p, now_dt):
        return None
    own = p.get("url") if isinstance(p.get("url"), str) and p["url"].startswith("http") else None
    url = _apply_url(p) or own or (page_url if single else None)
    if not url:
        return None
    lt = [str(x).upper() for x in _as_list(p.get("jobLocationType"))]
    remote = any("TELECOMMUTE" in x for x in lt)
    places = [x for x in (_place(l) for l in _as_list(p.get("jobLocation"))) if x]
    reqs = [x for x in (_name(r) for r in _as_list(p.get("applicantLocationRequirements"))) if x]
    # A remote job's applicant requirement ("India") says more than its office address (as Teamtailor's reader).
    loc = "; ".join(dict.fromkeys(reqs if remote and reqs else places)) or (
        "Remote" if remote else None
    )
    ident = p.get("identifier")
    ident = (ident.get("value") or ident.get("@id")) if isinstance(ident, dict) else ident
    key = (
        own
        or (page_url if single else None)
        or (f"{ident}" if ident not in (None, "") else f"{title}|{loc}")
    )
    return B._job(
        native_id=f"{host}:{hashlib.sha1(str(posting_key(key) or key).encode()).hexdigest()[:16]}",
        url=url,
        title=title,
        company=_name(p.get("hiringOrganization")) or company,
        location=loc,
        remote=True if remote else (True if B._has_remote(loc, title) else None),
        workplace="Remote" if remote else None,
        department=_text(p.get("occupationalCategory")) or None,
        # an empty text would read as "no description" when scoring: the title stands in
        description=B.plain(_text(p.get("description"))) or f"{title}\n{loc or ''}".strip(),
        posted_at=_text(p.get("datePosted")) or None,
    )


def embedded_boards(page: str, base: str) -> list[tuple[str, str]]:
    """(kind, slug) of boards linked (yc.boards_in) or embedded through a portal's API/script URL."""
    text = (page or "").replace("\\/", "/")
    found = []
    for kind, slug in boards_in(page, base):
        # Ashby board names may hold spaces ("Gray Swan"): boards_in stops at the first one
        if kind == "ashby":
            m = re.search(rf"jobs\.ashbyhq\.com/({re.escape(slug)}(?:%20| )[^/?#\"'<>\\]*)", text)
            slug = unquote(m.group(1)).strip() if m else slug
        if slug.lower() not in NOT_BOARDS and (kind, slug) not in found:
            found.append((kind, slug))
    for kind, rx in EMBEDS:
        for m in rx.finditer(text):
            slug = m.group(1).strip(".")
            if (
                slug.lower() not in B.SKIP_SLUGS | NOT_BOARDS
                and len(slug) >= 2
                and (kind, slug) not in found
            ):
                found.append((kind, slug))
    return found


def job_links(page: str, base: str, n: int = 20) -> list[str]:
    """Links on the company's own host (or a subdomain) that look like one job's page, engineering-looking first."""
    host = host_of(base)
    root = host.split(".", host.count(".") - 1)[-1] if host.count(".") >= 2 else host
    here = urlparse(base).path.rstrip("/")
    _, links = html_to_text(page or "", base)
    scored = []
    for text, href in links:
        href = href.split("#", 1)[0]
        p = urlparse(href)
        h = (p.hostname or "").lower().removeprefix("www.")
        if (
            p.scheme not in ("http", "https")
            or not (h == host or h.endswith("." + root))
            or NOT_COMPANY.search(h)
        ):
            continue
        path = p.path.rstrip("/")
        if not path or path == here or NOT_A_JOB.search(path):
            continue
        if not (JOB_SEGMENT.search(path + "/") or (here and path.startswith(here + "/"))):
            continue
        scored.append((0 if ENGINEERING.search(f"{text} {path}") else 1, href))
    out = list(dict.fromkeys(h for _, h in sorted(scored, key=lambda x: x[0])))
    return out[:n]


def _careersish(url: str, home: str) -> bool:
    """A careers page: not the home page (unless the whole host is one: careers.x.com, jobs.x.com), and a path
    that reads like one (/careers, /jobs, /join-us, /open-roles...)."""
    p = urlparse(url)
    if url.rstrip("/") == home.rstrip("/"):
        return bool(
            re.match(
                r"(careers?|jobs|join|work)\.", (p.hostname or "").lower().removeprefix("www.")
            )
        )
    return bool(CAREERS.search(p.path.replace("/", " ").replace("-", " ").replace("_", " ")))


# ---- one company ------------------------------------------------------------------------------------


def check(site: Site, c: dict, s: Settings, now_dt: datetime, should_stop=lambda: False) -> dict:
    """Reads one company's site. Returns {result, boards, jobs, careers, requests, blocked}; no DB writes
    (it runs in a worker thread)."""
    start, before = time.monotonic(), site.mine()
    out = {
        "host": c["host"],
        "boards": [],
        "jobs": [],
        "careers": None,
        "blocked": None,
        "robots": False,
        "pages": 0,
        "job_pages": 0,
        "errors": 0,
    }
    late = lambda: should_stop() or time.monotonic() - start > s.company_seconds
    home, hint = c["website"], c.get("hint")
    queue = list(dict.fromkeys(u for u in (hint and _parent(hint), hint, home) if u))
    tried, listed = set(), []
    added_paths, home_ok = False, False
    while queue and out["pages"] < s.max_pages and not late():
        url = queue.pop(0)
        if url.rstrip("/") in tried:
            continue
        tried.add(url.rstrip("/"))
        status, page, base = site.get(url)
        if status == "robots":
            out["robots"] = True
            continue
        out["pages"] += 1
        if status in (401, 403, 429, 503) and url in (home, hint):
            out["blocked"] = (f"HTTP {status}", url)
        if status != 200 or not isinstance(page, str):
            out["errors"] += 1
        elif bot_check(page):
            out["blocked"] = ("bot check", url)
            break
        else:
            home_ok = home_ok or url == home
            found = embedded_boards(page, base)
            if found:
                out["boards"] += [b for b in found if b not in out["boards"]]
                out["careers"] = base
                break
            posts = json_ld(page)
            jobs = [
                j
                for j in (
                    to_job(p, base, c["host"], c.get("name"), len(posts) == 1, now_dt)
                    for p in posts
                )
                if j
            ]
            if jobs:
                have = {j["native_id"] for j in out["jobs"]}
                out["jobs"] += [j for j in jobs if j["native_id"] not in have]
                out["careers"] = out["careers"] or url
                if url != hint or len(posts) > 1:  # a page listing its postings: that's all of them
                    break
                continue  # the hint is one job's page: its listing may hold more
            links = job_links(page, base, s.max_job_pages)
            if links and _careersish(base, home):
                out["careers"], listed = base, links
                break
            if url in (home, hint):
                queue = [
                    u for u in careers_links(page, base, n=2) if u.rstrip("/") not in tried
                ] + queue
            strict = [l for l in links if JOB_SEGMENT.search(urlparse(l).path + "/")]
            if strict and not listed:
                listed = strict
        if not queue and not added_paths and home_ok and not out["careers"]:
            added_paths = True
            p = urlparse(home)
            queue += [
                f"{p.scheme}://{p.netloc}{path}"
                for path in PATHS
                if f"{p.scheme}://{p.netloc}{path}" not in tried
            ]
    if not out["boards"] and not out["jobs"] and listed and not out["blocked"]:
        out["careers"] = out["careers"] or home
        for url in listed[: s.max_job_pages]:
            if late():
                break
            status, page, base = site.get(url)
            if status == "robots":
                out["robots"] = True
                continue
            out["job_pages"] += 1
            if status != 200 or not isinstance(page, str):
                out["errors"] += 1
                continue
            if bot_check(page):
                out["blocked"] = ("bot check", url)
                break
            posts = json_ld(page)
            jobs = [
                j
                for j in (
                    to_job(p, base, c["host"], c.get("name"), len(posts) == 1, now_dt)
                    for p in posts
                )
                if j
            ]
            ats = [B.slug_from_url(j["url"]) for j in jobs if B.slug_from_url(j["url"])]
            if ats:  # the job's apply link is on a portal with a reader: its board lists them all
                out["boards"] += [b for b in ats if b not in out["boards"]]
                out["jobs"] = []
                break
            if not jobs and (found := embedded_boards(page, base)):
                out["boards"] += [b for b in found if b not in out["boards"]]
                out["jobs"] = []
                break
            out["jobs"] += [
                j for j in jobs if j["native_id"] not in {x["native_id"] for x in out["jobs"]}
            ]
            if not posts and out["job_pages"] >= 3 and not out["jobs"]:
                break  # three job pages with no JobPosting: the rest won't have one either
    # A JobPosting whose apply link is on a portal with a reader: register the board, skip the job.
    keep = []
    for j in out["jobs"]:
        hit = B.slug_from_url(j["url"])
        if hit:
            out["boards"] += [hit] if hit not in out["boards"] else []
        else:
            keep.append(j)
    out["jobs"] = keep
    out["requests"] = site.mine() - before
    out["seconds"] = round(time.monotonic() - start, 1)
    out["result"] = _result(out)
    return out


def _result(o: dict) -> str:
    if o["boards"]:
        return " ".join(f"board:{k}:{s}" for k, s in o["boards"])
    if o["jobs"]:
        return f"jobs:{len(o['jobs'])}"
    if o["blocked"]:
        return f"{'bot' if o['blocked'][0] == 'bot check' else 'refused'}:{o['blocked'][1]}"
    if o["careers"]:
        return f"page:{o['careers']}"
    if o["robots"] and not o["pages"]:
        return "robots"
    if o["pages"] and o["errors"] >= o["pages"]:
        return "unreachable"
    return "none"


# ---- the run step -------------------------------------------------------------------------------------


def seed_careers(
    conn,
    s: Settings,
    ats_settings,
    site: Site | None = None,
    now: str | None = None,
    cos: list[dict] | None = None,
    beat=lambda: None,
    should_stop=lambda: False,
) -> dict:
    """Looks at up to s.per_run due companies, `workers` at once; registers boards and ingests JobPosting
    jobs (pipeline.ingest, kind "careers"). Returns counts; "left" is how many were due and not reached."""
    now = now or now_utc()
    now_dt = datetime.fromisoformat(now)
    own = site is None
    site = site or Site(html_fetcher(), gap=s.gap)
    cos = companies(conn) if cos is None else cos
    all_due = _due(conn, cos, s, now)
    due = all_due[: s.per_run]
    stats = {
        "companies": len(cos),
        "due": len(all_due),
        "checked": 0,
        "careers_pages": 0,
        "boards_added": 0,
        "with_board": 0,
        "with_jobs": 0,
        "jobs": 0,
        "passed": 0,
        "filtered": 0,
        "duplicate": 0,
        "old_or_seen": 0,
        "none": 0,
        "blocked": 0,
        "robots": 0,
        "unreachable": 0,
        "requests": 0,
        "needs_human": [],
    }
    # Streamed: every company is submitted at once and saved as it finishes, so one slow site
    # holds up only its own worker; the heartbeat and the stop check run at least every BEAT_SECONDS.
    pool = ThreadPoolExecutor(max_workers=max(1, s.workers))
    try:
        pending = {pool.submit(_safe_check, site, c, s, now_dt, should_stop): c for c in due}
        while pending:
            done, _ = wait(pending, timeout=BEAT_SECONDS, return_when=FIRST_COMPLETED)
            for f in done:
                c = pending.pop(f)
                o = f.result()
                if o is not None:  # None: the stop came before it started
                    _save(conn, c, o, ats_settings, now, stats)
            beat()
            if should_stop():
                for f in list(pending):
                    if f.cancel():
                        pending.pop(f)
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        if own:
            site.fetcher.close()
    stats["left"] = len(all_due) - stats["checked"]
    if stats["needs_human"]:
        log.warning(
            "careers pages refused or behind a bot check (not worked around): %s",
            stats["needs_human"],
        )
    return stats


def _safe_check(site, c, s, now_dt, should_stop):
    if should_stop():
        return None
    try:
        return check(site, c, s, now_dt, should_stop)
    except Exception as e:
        log.warning("careers %s failed: %s", c["host"], e)
        return {
            "host": c["host"],
            "boards": [],
            "jobs": [],
            "careers": None,
            "blocked": None,
            "robots": False,
            "pages": 0,
            "errors": 1,
            "requests": 0,
            "result": "unreachable",
        }


def _save(conn, c: dict, o: dict, ats_settings, now: str, stats: dict) -> None:
    from .pipeline import _old, ingest

    now_dt = datetime.fromisoformat(now)
    stats["checked"] += 1
    stats["requests"] += o.get("requests", 0)
    stats["careers_pages"] += bool(o.get("careers"))
    if o["boards"]:
        stats["with_board"] += 1
        for kind, slug in o["boards"]:
            stats["boards_added"] += register(conn, kind, slug, "careers", c.get("name"))
    elif o["jobs"]:
        stats["with_jobs"] += 1
        stats["jobs"] += len(o["jobs"])
        counts = ingest(conn, KIND, c["host"], o["jobs"], ats_settings, now)
        for k in ("passed", "filtered", "duplicate"):
            stats[k] += counts[k]
        stats["old_or_seen"] += (
            len(o["jobs"]) - counts["passed"] - counts["filtered"] - counts["duplicate"]
        )
        if all(_old(j.get("posted_at"), ats_settings.max_age_days, now_dt) for j in o["jobs"]):
            o["result"] = (
                f"stale:{len(o['jobs'])}"  # only postings past max_age_days: looked at like "none"
            )
    kind = o["result"].split(":", 1)[0]
    if kind in ("refused", "bot"):
        stats["blocked"] += 1
        if len(stats["needs_human"]) < 20:
            stats["needs_human"].append(f"{o['blocked'][0]}: {o['blocked'][1]}")
    elif kind in ("none", "page"):
        stats["none"] += 1
    elif kind in ("robots", "unreachable"):
        stats[kind] += 1
    db.set_state(conn, STATE + c["host"], f"{now} {o['result']}")


def pages_for_messy(conn, limit: int) -> list[dict]:
    """Careers pages where no board or JobPosting was found, not yet judged by messy.py, newest first."""
    like = STATE.replace("_", "\\_") + "%"
    rows = conn.execute(
        "SELECT value FROM sync_state WHERE key LIKE ? ESCAPE '\\' AND value LIKE '% page:%' "
        "ORDER BY value DESC",
        (like,),
    ).fetchall()
    out = []
    for (value,) in rows:
        url = value.split(" page:", 1)[1].strip()
        if (
            NOT_JOBS.search(url)
            or conn.execute("SELECT 1 FROM ats_pages WHERE url = ?", (url,)).fetchone()
        ):
            continue
        out.append({"url": url, "title": "", "snippet": ""})
        if len(out) >= limit:
            break
    return out

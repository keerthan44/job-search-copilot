"""The ATS job source, end to end: find boards → read the due ones in parallel → rules →
Qwen score → route. Jobs live in found_jobs with source "ats" and id "ats:{kind}:{native id}":

  found     passed the rules, waiting for its score
  queued    scored 8+: the runner opens it without LinkedIn's bursts (GET /jobs/ats/next)
  review    scored 5-7: the user queues or drops it on /ats or in Slack
  filtered  out by a rule or a score under 5 (reason says which); scored again only if its text changes
  dropped   the user said no

The runner claims each job just before opening it (finder.claim), so nothing applied to is opened,
and the same job from LinkedIn and from a board opens once."""

import logging
import re
import threading
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

from .. import db
from ..finder import already_applied, job_key
from ..form_record import job_text, save_job_text
from ..timeutil import now_utc
from ..urls import posting_key, prettify
from . import boards as B
from .discover import (
    DEFAULT_OPEN_QUERIES,
    DEFAULT_QUERIES,
    SEARCH_SITES,
    search_queries,
    seed_commoncrawl,
    seed_known,
    seed_search,
    seed_sheets,
)
from .fetch import Fetcher
from .relevance import desc_hash, regions_of, route, rules, score_job
from .yc import seed_yc

log = logging.getLogger(__name__)

LOCK = "ats_running"
LOCK_STALE = timedelta(minutes=20)
HOT_DAYS = 14


# Job pages with no application form, always review-only: an HN post; a Jobicy listing, whose
# Apply button needs a Jobicy sign-in before it shows the employer's link.
# Jobicy.com was here until the user signed in to Jobicy in Chrome; signed in, its Apply leads to the
# employer's site (the page pilot follows it). Signed out, the pilot's login-page rule stops on the sign-in page.
BUILTIN_REVIEW_ONLY = ("news.ycombinator.com",)


class Settings:
    """ats.* from config.yaml, with defaults."""

    def __init__(self, cfg):
        g = lambda k, d: cfg.get(f"ats.{k}", d)
        self.enabled = g("enabled", False)
        self.every_minutes = g("every_minutes", 120)  # how often a run starts
        # boards with a passing job in the last 14 days
        self.hot_poll_hours = g("hot_poll_hours", 4)
        self.cold_poll_hours = g("cold_poll_hours", 24)
        self.boards_per_run = g("boards_per_run", 4000)
        self.per_host = g("concurrency", 8)
        self.queries = g("queries", DEFAULT_QUERIES)
        self.open_queries = g("open_queries", DEFAULT_OPEN_QUERIES)
        self.sites = g("search_sites", SEARCH_SITES)
        self.search_daily_cap = g("search_daily_cap", 300)
        self.search_every_days = g("search_every_days", 3)
        self.commoncrawl_every_days = g("commoncrawl_every_days", 7)
        self.rules = g("rules", {}) or {}
        self.queue_min = g("queue_min", 8)
        self.review_min = g("review_min", 5)
        self.score_per_run = g("score_per_run", 300)
        self.max_age_days = g("max_age_days", 30)  # postings older than this are skipped
        self.reopen_after_days = g("reopen_after_days", 3)
        self.max_opens = g("max_opens", 2)
        self.claude_calls_per_page = g("claude_calls_per_page", 6)
        self.pages_per_run = g("pages_per_run", 20)
        self.searxng_url = cfg.get("leads.searxng_url", "http://127.0.0.1:8888")
        # Google Sheets links holding board URLs (public CSV)
        self.seed_sheets = g("seed_sheets", []) or []
        self.feeds = g("feeds", []) or []  # job feeds switched on (ats/feeds/), by NAME
        self.feed_options = g("feed_options", {}) or {}  # per feed, by NAME
        # Pages with no application form (an HN comment): a job there is never queued for the runner
        # to open; a score high enough for the queue goes to review instead. the built-ins
        # always apply; ats.review_only_hosts adds to them.
        self.review_only_hosts = sorted(
            set(g("review_only_hosts", []) or []) | set(BUILTIN_REVIEW_ONLY)
        )
        # YC companies' boards (ats/yc.py); off until the user switches it on
        self.yc_enabled = g("yc.enabled", False)
        self.yc_every_days = g("yc.every_days", 1)
        self.yc_per_run = g("yc.per_run", 600)
        self.yc_recheck_days = g("yc.recheck_days", 30)
        self.yc_unsure_days = g("yc.unsure_days", 3)
        self.yc_years_back = g("yc.batches_back_years", 0)
        self.yc_hiring_only = g("yc.hiring_only", True)
        self.yc_guess = g("yc.guess", True)
        self.yc_portals = tuple(g("yc.portals", ["ashby", "greenhouse", "lever"]))
        # Companies' own careers pages (ats/careers.py); off until the user switches it on
        from .careers import Settings as CareersSettings

        self.careers = CareersSettings(cfg)


# ---- boards ---------------------------------------------------------------------------------


def due_boards(conn, s: Settings, now: str | None = None) -> list[dict]:
    now_dt = datetime.fromisoformat(now or now_utc())
    hot_since = (now_dt - timedelta(days=HOT_DAYS)).isoformat(timespec="seconds")
    hot_before = (now_dt - timedelta(hours=s.hot_poll_hours)).isoformat(timespec="seconds")
    cold_before = (now_dt - timedelta(hours=s.cold_poll_hours)).isoformat(timespec="seconds")
    rows = conn.execute(
        "SELECT kind, slug, company FROM ats_boards WHERE status = 'active' AND (last_polled IS NULL "
        "OR (last_relevant >= ? AND last_polled < ?) OR last_polled < ?) "
        "ORDER BY last_polled IS NOT NULL, last_relevant IS NULL, last_polled LIMIT ?",
        (hot_since, hot_before, cold_before, s.boards_per_run),
    )
    return [dict(r) for r in rows]


def _old(posted_at, max_days: float, now_dt: datetime) -> bool:
    if not posted_at or not max_days:
        return False
    try:
        if isinstance(posted_at, (int, float)) or str(posted_at).isdigit():
            dt = datetime.fromtimestamp(int(posted_at) / 1000, UTC)  # Lever: ms since epoch
        else:
            dt = datetime.fromisoformat(
                str(posted_at).replace("Z", "+00:00").replace(" UTC", "+00:00")
            )
            dt = dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        return False
    return dt < now_dt - timedelta(days=max_days)


def ingest(
    conn, kind: str, slug: str, jobs: list[dict], s: Settings, now: str | None = None
) -> dict:
    """Listed jobs → found_jobs. New ones go through the dedup and the rules; ones seen before are
    looked at again only when their text changed or they may be reopened. Returns counts."""
    now = now or now_utc()
    now_dt = datetime.fromisoformat(now)
    counts = {"new": 0, "passed": 0, "filtered": 0, "duplicate": 0, "reopened": 0}
    board = f"{kind}:{slug}"
    for job in jobs:
        jid = f"ats:{kind}:{job['native_id']}"
        h = desc_hash(job)
        row = conn.execute(
            "SELECT status, desc_hash, score, opens, last_opened_at FROM found_jobs WHERE id = ?",
            (jid,),
        ).fetchone()
        if row:
            if row["status"] == "filtered" and row["desc_hash"] != h and not row["score"]:
                pass  # a rule dropped it and its text changed: judged again below
            elif row["status"] in ("opened", "skipped", "ready") and reopenable(row, s, now_dt):
                conn.execute(
                    "UPDATE found_jobs SET status = 'queued', reason = 'listed again; not applied', updated_at = ? "
                    "WHERE id = ?",
                    (now, jid),
                )
                counts["reopened"] += 1
                continue
            else:
                continue
        if _old(job.get("posted_at"), s.max_age_days, now_dt):
            continue
        company = job.get("company")
        if job.get("description"):
            save_job_text(conn, job["url"], company, job["title"], job["description"])
        status, reason = "found", None
        jkey = job_key(company, job["title"])
        twin = (
            conn.execute(
                "SELECT id FROM found_jobs WHERE board = ? AND job_key = ? AND id != ? AND status IN "
                "('found', 'queued', 'review', 'opened', 'applied')",
                (board, jkey, jid),
            ).fetchone()
            if jkey
            else None
        )
        if already_applied(conn, job["url"], company, job["title"]):
            status, reason = "duplicate", "already applied"
        elif twin:  # the same role listed once per city (Harvey, 3 of each)
            status, reason = "duplicate", f"same role as {twin['id']}"
        elif why := rules({**job, "description": job.get("description") or ""}, s.rules):
            status, reason = "filtered", why
        counts[{"found": "passed", "filtered": "filtered", "duplicate": "duplicate"}[status]] += 1
        counts["new"] += not row
        conn.execute(
            "INSERT INTO found_jobs(id, source, url, company, role, easy_apply, status, reason, apply_url, found_at, updated_at, "
            "posting_key, job_key, board, desc_hash, location) VALUES(?, 'ats', ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET status = excluded.status, reason = excluded.reason, desc_hash = excluded.desc_hash, "
            "location = excluded.location, updated_at = excluded.updated_at",
            (
                jid,
                job["url"],
                company,
                job["title"],
                status,
                reason,
                job["url"],
                now,
                now,
                posting_key(job["url"]) if kind != "recruitee" else f"recruitee:{job['native_id']}",
                jkey,
                board,
                h,
                job.get("location"),
            ),
        )
        if status == "found" and job.get("desc_url") and not job.get("description"):
            conn.execute(
                "INSERT INTO sync_state(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (f"ats_desc:{jid}", job["desc_url"]),
            )
    if counts["passed"]:
        conn.execute(
            "UPDATE ats_boards SET last_relevant = ? WHERE kind = ? AND slug = ?", (now, kind, slug)
        )
    return counts


# Titles the testing-roles scoring change is about: jobs scored low before it are scored again.
TESTING_TITLE = re.compile(
    r"\b(sdet|qa|qe|quality|tests?|tester|testing|automation|playwright|selenium|cypress)\b", re.I
)


def refilter(conn, s: Settings, dry_run: bool = False) -> dict:
    """Filtered jobs judged again after the rules change (bring back everything that was thrown
    off). A job a rule dropped goes through today's rules; one that passes is "found" again and gets scored on
    the next run. A job scored too low is scored again only when its title is a testing role, the part of the
    rubric that changed. Jobs too old to keep, and ones dropped for asking too many years, stay as they are
    unless today's rules pass them."""
    out = {
        "checked": 0,
        "back": 0,
        "rescore": 0,
        "duplicate": 0,
        "still_filtered": 0,
        "recheck_on_poll": 0,
    }
    now = now_utc()
    rows = conn.execute(
        "SELECT id, url, company, role, location, board, job_key, reason FROM found_jobs "
        "WHERE source = 'ats' AND status = 'filtered'"
    ).fetchall()
    for row in rows:
        why_before = row["reason"] or ""
        if why_before.startswith("posted over"):
            continue
        out["checked"] += 1
        if why_before.startswith("score"):
            if TESTING_TITLE.search(row["role"] or ""):
                out["rescore"] += 1
                if not dry_run:
                    conn.execute(
                        "UPDATE found_jobs SET status = 'found', score = NULL, score_reason = NULL, "
                        "reason = 'rescored: testing roles wanted (27-Nov)', updated_at = ? WHERE id = ?",
                        (now, row["id"]),
                    )
            else:
                out["still_filtered"] += 1
            continue
        # The remote flag a feed gave isn't kept: a job dropped after the remote check had passed it.
        remote = (
            False
            if why_before.startswith("not remote")
            else (True if why_before.startswith(("location", "asks", "US only")) else None)
        )
        job = {
            "title": row["role"] or "",
            "location": row["location"] or "",
            "remote": remote,
            "description": job_text(conn, row["url"]),
        }
        why = rules(job, s.rules)
        if why:
            out["still_filtered"] += 1
            if remote is None:
                # Its feed's remote flag and full listing aren't kept: the next poll judges it again from the
                # feed itself (ingest re-judges a filtered job whose desc_hash differs), if it's still listed.
                out["recheck_on_poll"] += 1
            if not dry_run:
                conn.execute(
                    "UPDATE found_jobs SET reason = ?, desc_hash = CASE WHEN ? THEN NULL ELSE desc_hash END, "
                    "updated_at = ? WHERE id = ?",
                    (why, remote is None, now, row["id"]),
                )
            continue
        twin = (
            conn.execute(
                "SELECT id FROM found_jobs WHERE board = ? AND job_key = ? AND id != ? AND status IN "
                "('found', 'queued', 'review', 'opened', 'applied')",
                (row["board"], row["job_key"], row["id"]),
            ).fetchone()
            if row["job_key"]
            else None
        )
        if already_applied(conn, row["url"], row["company"], row["role"]):
            status, reason = "duplicate", "already applied"
        elif twin:
            status, reason = "duplicate", f"same role as {twin['id']}"
        else:
            status, reason = "found", f"back after the 27-Nov rules change (was {why_before})"
        out["back" if status == "found" else "duplicate"] += 1
        if not dry_run:
            conn.execute(
                "UPDATE found_jobs SET status = ?, reason = ?, updated_at = ? WHERE id = ?",
                (status, reason, now, row["id"]),
            )
    return out


def reopenable(row, s: Settings, now_dt: datetime) -> bool:
    """An opened job never applied to may open again, at most max_opens times, and not
    within reopen_after_days of the last time. Only jobs that were queued (score high enough) come back."""
    if (
        (row["opens"] or 0) >= s.max_opens
        or (row["score"] or 0) < s.queue_min
        or not row["last_opened_at"]
    ):
        return False
    return datetime.fromisoformat(row["last_opened_at"]) < now_dt - timedelta(
        days=s.reopen_after_days
    )


def poll(
    conn,
    s: Settings,
    fetcher: Fetcher | None = None,
    boards: list[dict] | None = None,
    should_stop=lambda: False,
) -> dict:
    """Reads the boards due (or the ones given) through their APIs, many at once."""
    fetcher = fetcher or Fetcher(per_host=s.per_host)
    boards = due_boards(conn, s) if boards is None else boards
    totals = {
        "boards": 0,
        "ok": 0,
        "missing": 0,
        "failed": 0,
        "jobs": 0,
        "new": 0,
        "passed": 0,
        "filtered": 0,
        "duplicate": 0,
        "reopened": 0,
    }
    # in chunks, so a stop request is seen and the DB writes stay short
    for i in range(0, len(boards), 200):
        if should_stop():
            break
        chunk = boards[i : i + 200]
        results = fetcher.get_many([B.api_url(b["kind"], b["slug"]) for b in chunk])
        now = now_utc()
        for b, (status, data) in zip(chunk, results):
            totals["boards"] += 1
            if status == 200 and data is not None:
                jobs = B.parse(b["kind"], b["slug"], data, b.get("company"))
                conn.execute(
                    "UPDATE ats_boards SET last_polled = ?, last_ok = ?, misses = 0, open_jobs = ? "
                    "WHERE kind = ? AND slug = ?",
                    (now, now, len(jobs), b["kind"], b["slug"]),
                )
                named = next((j["company"] for j in jobs if j.get("company")), None)
                # the board's own name beats the slug's
                if named and b.get("company") in (
                    None,
                    prettify(b["slug"]),
                ):
                    conn.execute(
                        "UPDATE ats_boards SET company = ? WHERE kind = ? AND slug = ?",
                        (named, b["kind"], b["slug"]),
                    )
                    b["company"] = named
                for j in jobs:
                    j["company"] = j.get("company") or b.get("company")
                c = ingest(conn, b["kind"], b["slug"], jobs, s, now)
                totals["ok"] += 1
                totals["jobs"] += len(jobs)
                for k in ("new", "passed", "filtered", "duplicate", "reopened"):
                    totals[k] += c[k]
            elif status == 404 or (status == 200 and data is None and b["kind"] == "bamboohr"):
                # A gone BambooHR board redirects to bamboohr.com's home page: 200, no JSON. Elsewhere a 200
                # without JSON is a maintenance or rate-limit page, not a gone board.
                conn.execute(
                    "UPDATE ats_boards SET last_polled = ?, misses = misses + 1, "
                    "status = CASE WHEN misses + 1 >= 2 THEN 'dead' ELSE status END WHERE kind = ? AND slug = ?",
                    (now, b["kind"], b["slug"]),
                )
                totals["missing"] += 1
            else:
                conn.execute(
                    "UPDATE ats_boards SET last_polled = ? WHERE kind = ? AND slug = ?",
                    (now, b["kind"], b["slug"]),
                )
                totals["failed"] += 1
    return totals


# ---- scoring ---------------------------------------------------------------------------------


def _description(conn, row, fetcher: Fetcher | None, max_age_days: float = 0) -> str | None:
    """The job's text, fetched from its desc_url the first time. None: the posting turned out older than
    max_age_days (BambooHR's list has no date; its detail does)."""
    text = job_text(conn, row["url"])
    if text:
        return text
    desc_url = db.get_state(conn, f"ats_desc:{row['id']}")
    if desc_url and fetcher:
        kind = row["id"].split(":")[1]
        status, data = (
            fetcher.get(desc_url, as_text=True) if kind in B.HTML_DESC else fetcher.get(desc_url)
        )
        if status == 200:
            if kind == "bamboohr":
                posted = (((data or {}).get("result") or {}).get("jobOpening") or {}).get(
                    "datePosted"
                )
                if _old(posted, max_age_days, datetime.now(UTC)):
                    conn.execute("DELETE FROM sync_state WHERE key = ?", (f"ats_desc:{row['id']}",))
                    return None
            text = B.description(kind, data)
            save_job_text(conn, row["url"], row["company"], row["role"], text)
            conn.execute("DELETE FROM sync_state WHERE key = ?", (f"ats_desc:{row['id']}",))
    return text


def score_pending(
    conn,
    llm,
    profile_text: str,
    s: Settings,
    fetcher: Fetcher | None = None,
    limit: int | None = None,
    should_stop=lambda: False,
    wait_for_gpu=None,
) -> dict:
    """Scores the jobs that passed the rules, newest boards' jobs first, and routes each."""
    rows = conn.execute(
        "SELECT id, url, company, role, location, board FROM found_jobs WHERE source = 'ats' AND status = 'found' "
        "ORDER BY found_at DESC LIMIT ?",
        (limit or s.score_per_run,),
    ).fetchall()
    out = {"scored": 0, "queued": 0, "review": 0, "filtered": 0, "failed": 0}
    # Descriptions that need a request (SmartRecruiters, Rippling, Breezy,
    # BambooHR) are fetched ahead by 4 threads, each on its own connection, while the model scores one at a
    # time (one GPU: the model itself stays serial).
    from concurrent.futures import ThreadPoolExecutor

    path, local, conns = _db_path(conn), threading.local(), []

    def ahead(row):
        if not path:
            return _description(conn, row, fetcher, s.max_age_days)
        if not hasattr(local, "c"):
            local.c = db.connect(path)
            conns.append(local.c)
        return _description(local.c, row, fetcher, s.max_age_days)

    pool = ThreadPoolExecutor(max_workers=4 if path else 1, thread_name_prefix="ats-desc")
    descs = pool.map(ahead, rows)
    try:
        for row, desc in zip(rows, descs):
            if should_stop():
                break
            if wait_for_gpu:
                wait_for_gpu()
            _score_one(conn, llm, profile_text, s, row, desc, out)
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        for c in conns:
            c.close()
    return out


def _score_one(conn, llm, profile_text: str, s: Settings, row, desc, out: dict) -> None:
    if True:
        if desc is None:
            conn.execute(
                "UPDATE found_jobs SET status = 'filtered', reason = ?, updated_at = ? WHERE id = ?",
                (f"posted over {s.max_age_days} days ago", now_utc(), row["id"]),
            )
            out["filtered"] += 1
            return
        job = {
            "title": row["role"],
            "company": row["company"],
            "location": row["location"],
            "description": desc,
        }
        # SmartRecruiters', Rippling's, Breezy's and BambooHR's text arrives only now: the rules run again on it.
        why = rules({**job, "remote": True}, s.rules) if desc else None
        if why:
            conn.execute(
                "UPDATE found_jobs SET status = 'filtered', reason = ?, updated_at = ? WHERE id = ?",
                (why, now_utc(), row["id"]),
            )
            out["filtered"] += 1
            return
        try:
            score, reason = score_job(llm, profile_text, job, regions=regions_of(s.rules))
        except Exception as e:
            log.warning("scoring %s failed: %s", row["id"], e)
            out["failed"] += 1
            return
        status, why = review_only(route(score, s.queue_min, s.review_min), row["url"], s)
        conn.execute(
            "UPDATE found_jobs SET status = ?, score = ?, score_reason = ?, reason = ?, updated_at = ? "
            "WHERE id = ? AND status = 'found'",
            (
                status,
                score,
                reason,
                f"score {score}" if status == "filtered" else why,
                now_utc(),
                row["id"],
            ),
        )
        log.info(
            "ats score %s %s (%s): %d → %s", row["company"], row["role"], row["id"], score, status
        )
        out["scored"] += 1
        out[status] += 1


def review_only(status: str, url: str | None, s: Settings) -> tuple[str, str | None]:
    """(status, reason): "queued" becomes "review" when the job's page has no form to fill
    (ats.review_only_hosts), so the runner never opens it; the user decides from the review list."""
    host = (urlparse(url or "").hostname or "").lower()
    if status == "queued" and any(host == h or host.endswith("." + h) for h in s.review_only_hosts):
        return "review", f"review only: no form at {host}"
    return status, None


# ---- the user's decisions and the runner's queue --------------------------------------------


def decide(conn, jid: str, action: str) -> dict:
    """queue | drop | reopen, from /ats or a Slack button. An applied job never moves."""
    status = {"queue": "queued", "drop": "dropped", "reopen": "queued"}.get(action)
    if not status:
        raise ValueError(f"unknown action {action}")
    row = conn.execute(
        "SELECT status, company, role FROM found_jobs WHERE id = ?", (jid,)
    ).fetchone()
    if not row:
        return {"ok": False, "reason": "no such job"}
    if row["status"] == "applied":
        return {"ok": False, "reason": "already applied", "status": "applied"}
    conn.execute(
        "UPDATE found_jobs SET status = ?, reason = ?, updated_at = ? WHERE id = ?",
        (status, "you queued it" if status == "queued" else "you dropped it", now_utc(), jid),
    )
    return {"ok": True, "status": status, "company": row["company"], "role": row["role"]}


# Ashby first, then Greenhouse, then everything else. A feed job counts by its link.
PORTAL_ORDER = (
    ("ashby", re.compile(r"^https?://jobs\.ashbyhq\.com/", re.I)),
    (
        "greenhouse",
        re.compile(
            r"^https?://(?:job-)?boards(?:\.eu)?\.greenhouse\.io/|^https?://grnh\.se/", re.I
        ),
    ),
)


def portal_rank(board: str | None, url: str | None) -> int:
    """0 = Ashby, 1 = Greenhouse, 2 = anything else; by the board's kind, else the job's link."""
    kind = (board or "").split(":", 1)[0].lower()
    for i, (name, rx) in enumerate(PORTAL_ORDER):
        if kind == name or rx.search(url or ""):
            return i
    return len(PORTAL_ORDER)


def next_jobs(conn, limit: int = 1, prefer=None) -> list[dict]:
    """Queued ATS jobs for the runner: Ashby, then Greenhouse, then the rest; within each,
    India / worldwide first, then bare "Remote", then US / UK; then best score, then newest."""
    from .relevance import DEFAULT_PREFER, region_tier

    rows = conn.execute(
        "SELECT id, url, board, company, role, score, location, found_at, url AS apply_url FROM found_jobs "
        "WHERE source = 'ats' AND status = 'queued' ORDER BY found_at DESC"
    ).fetchall()
    prefer = tuple(prefer or DEFAULT_PREFER)
    # stable: newest first in a tie
    rows = sorted(
        rows,
        key=lambda r: (
            portal_rank(r["board"], r["url"]),
            region_tier(r["location"], prefer),
            -(r["score"] or 0),
        ),
    )
    return [
        {k: r[k] for k in ("id", "url", "company", "role", "score", "apply_url")}
        for r in rows[:limit]
    ]


def opened_today(conn, tz: str) -> int:
    from zoneinfo import ZoneInfo

    local = datetime.now(ZoneInfo(tz)).replace(hour=0, minute=0, second=0, microsecond=0)
    since = local.astimezone(UTC).isoformat(timespec="seconds")
    return conn.execute(
        "SELECT COUNT(*) FROM found_jobs WHERE source = 'ats' AND last_opened_at >= ?", (since,)
    ).fetchone()[0]


def counts(conn) -> dict:
    return {
        r["status"]: r["n"]
        for r in conn.execute(
            "SELECT status, COUNT(*) AS n FROM found_jobs WHERE source = 'ats' GROUP BY status"
        )
    }


# ---- one run, and when to start it ---------------------------------------------------------------


def _claim(conn) -> bool:
    now = datetime.now(UTC)
    stale = (now - LOCK_STALE).isoformat(timespec="seconds")
    cur = conn.execute(
        "INSERT INTO sync_state(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value "
        "WHERE sync_state.value <= ?",
        (LOCK, now.isoformat(timespec="seconds"), stale),
    )
    return cur.rowcount == 1


def _beat(conn) -> None:
    db.set_state(conn, LOCK, now_utc())


def _db_path(conn) -> str:
    """The file behind a connection ("" for an in-memory DB), so side threads open their own."""
    row = conn.execute("PRAGMA database_list").fetchone()
    return row[2] if row else ""


def _join(conn, futures) -> None:
    """Waits for side work, keeping the run's lock fresh (it goes stale after LOCK_STALE)."""
    from concurrent.futures import wait

    pending = {f for f in futures if f is not None}
    while pending:
        _, pending = wait(pending, timeout=60)
        _beat(conn)


def _result(name: str, fut, default=None):
    if fut is None:
        return default
    try:
        return fut.result()
    except Exception:
        log.exception("ATS: %s failed", name)
        return default


def _release(conn) -> None:
    conn.execute("DELETE FROM sync_state WHERE key = ?", (LOCK,))


def _days_since(conn, key: str) -> float:
    last = db.get_state(conn, key)
    if not last:
        return 1e9
    return (datetime.now(UTC) - datetime.fromisoformat(last)).total_seconds() / 86400


def run(
    svc,
    conn=None,
    search: bool = True,
    commoncrawl: bool | None = None,
    score: bool = True,
    should_stop=lambda: False,
    yc: bool | None = None,
) -> dict:
    """One pass: seeds (known boards always; sheet, Common Crawl weekly and capped searches together) →
    boards and feeds together → scoring, with messy pages, YC companies' boards and companies' careers
    pages (ats.careers) beside it."""
    from concurrent.futures import ThreadPoolExecutor

    from ..gpu import pilot_claims_gpu
    from ..leads.pipeline import _profile_paths
    from ..leads.profile import profile
    from ..leads.web import Web

    conn = conn or svc.conn
    s = Settings(svc.cfg)
    path = _db_path(conn)
    # Independent network-bound steps run
    # at the same time, each on its own DB connection (WAL); the model scores one job at a time (one GPU).
    pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="ats")

    def side(fn):
        def go():
            c = db.connect(path) if path else conn
            try:
                return fn(c)
            finally:
                if c is not conn:
                    c.close()

        return pool.submit(go)

    try:
        stats: dict = {"known": seed_known(conn)}
        # 1. Seeds together: sheet, Common Crawl (weekly), searches. Boards they add are polled in step 2.
        sheets = side(lambda c: seed_sheets(c, s.seed_sheets)) if s.seed_sheets else None
        cc = None
        if commoncrawl or (
            commoncrawl is None
            and _days_since(conn, "ats_commoncrawl_at") >= s.commoncrawl_every_days
        ):

            def _cc(c):
                n = seed_commoncrawl(c)
                db.set_state(c, "ats_commoncrawl_at", now_utc())
                return n

            cc = side(_cc)
        found = (
            side(
                lambda c: seed_search(
                    c,
                    Web(c, s.searxng_url),
                    search_queries(s.sites, s.queries, s.open_queries),
                    s.search_every_days,
                    s.search_daily_cap,
                    should_stop=should_stop,
                )
            )
            if search
            else None
        )
        _join(conn, [sheets, cc, found])
        if sheets:
            stats["sheets"] = _result("sheet seed", sheets)
        if cc:
            stats["commoncrawl"] = _result("Common Crawl seed", cc)
        pages = []
        if found:
            stats["searched"], pages = _result("search seed", found, (0, []))
        # 2. Boards and feeds together (one shared Fetcher: it is thread-safe and paces each host).
        fetcher = Fetcher(per_host=s.per_host)
        feeds = None
        if s.feeds:  # Remote job boards, HN and the like (ats/feeds/)
            from .feeds import poll_feeds
            from .review import notifier

            feeds = side(
                lambda c: poll_feeds(
                    c,
                    s,
                    fetcher,
                    s.feeds,
                    tell=lambda t: notifier(svc).post(t),
                    should_stop=should_stop,
                )
            )
        stats["poll"] = poll(conn, s, fetcher, should_stop=should_stop)
        _join(conn, [feeds])
        if feeds:
            stats["feeds"] = _result("feeds", feeds)
        # WWR's Apply is paywalled; find the ATS copy
        if "weworkremotely" in s.feeds and not should_stop():
            from .wwr_alt import run as wwr_alt

            try:
                stats["wwr_alt"] = wwr_alt(conn, s, fetcher, should_stop=should_stop)
            except Exception:
                log.exception("WWR → ATS lookup failed; the run goes on")
        # 3. Scoring here, while Claude's career pages and the YC pass run beside it.
        extra = {}
        claude_pages = pages[: s.pages_per_run]
        if s.careers.enabled and s.careers.messy and s.pages_per_run > len(claude_pages):
            # careers pages with no board or JobPosting share the same ration (no Claude calls of their own)
            from .careers import pages_for_messy

            claude_pages += pages_for_messy(conn, s.pages_per_run - len(claude_pages))
        if score and claude_pages:
            from .messy import judge_pages

            resume, journeys = _profile_paths(svc.cfg)
            page_profile = profile(conn, None, resume, journeys, refresh=False)
            extra["pages"] = side(
                lambda c: judge_pages(
                    c, svc, claude_pages, page_profile, s, should_stop=should_stop
                )
            )
        if s.yc_enabled and (
            yc or (yc is None and _days_since(conn, "ats_yc_at") >= s.yc_every_days)
        ):

            def _yc(c):
                out = seed_yc(
                    c,
                    fetcher,
                    years_back=s.yc_years_back,
                    hiring_only=s.yc_hiring_only,
                    per_run=s.yc_per_run,
                    recheck_days=s.yc_recheck_days,
                    unsure_days=s.yc_unsure_days,
                    portals=s.yc_portals,
                    guess=s.yc_guess,
                    beat=lambda: _beat(c),
                    should_stop=should_stop,
                )
                if not out[
                    "left"
                ]:  # a first pass over ~1,500 companies takes a few runs; the clock starts after it
                    db.set_state(c, "ats_yc_at", now_utc())
                return out

            extra["yc"] = side(_yc)
        # Companies' own careers pages; their jobs are scored next run
        if s.careers.enabled and not should_stop():
            from .careers import seed_careers

            extra["careers"] = side(
                lambda c: seed_careers(
                    c, s.careers, s, beat=lambda: _beat(c), should_stop=should_stop
                )
            )
        if score:
            resume, journeys = _profile_paths(svc.cfg)
            profile_text = profile(conn, None, resume, journeys, refresh=False)

            def gpu_wait():
                _beat(conn)
                while pilot_claims_gpu():
                    time.sleep(30)

            stats["score"] = score_pending(
                conn,
                svc.llm,
                profile_text,
                s,
                fetcher,
                should_stop=should_stop,
                wait_for_gpu=gpu_wait,
            )
        _join(conn, list(extra.values()))
        for k, f in extra.items():
            stats[k] = _result(k, f)
    finally:
        pool.shutdown(wait=True)
    stats["counts"] = counts(conn)
    return stats


def background(svc) -> dict | None:
    """The scheduled run: takes the lock, runs on its own DB connection, posts new review jobs."""
    conn = db.connect(svc.cfg.db_path)
    try:
        if not _claim(conn):
            return None
        try:
            stats = run(svc, conn)
            db.set_state(conn, "ats_run_at", now_utc())
        except Exception as e:
            log.exception("ATS run failed")
            try:
                svc.notifier.post(
                    f":warning: ATS jobs run failed: {type(e).__name__}: {e}. It tries again at the next run."
                )
            except Exception:
                log.exception("Slack note failed")
            return None
        finally:
            _release(conn)
        log.info("ATS run: %s", stats)
        try:
            from .review import post_new_reviews

            post_new_reviews(svc, conn)
        except Exception:
            log.exception("ATS review post failed")
        return stats
    finally:
        conn.close()


def start_if_due(svc) -> threading.Thread | None:
    s = Settings(svc.cfg)
    if not s.enabled or _days_since(svc.conn, "ats_run_at") * 1440 < s.every_minutes:
        return None
    if getattr(svc, "_ats_thread", None) and svc._ats_thread.is_alive():
        return None
    t = threading.Thread(target=background, args=(svc,), name="ats", daemon=True)
    svc._ats_thread = t
    t.start()
    return t

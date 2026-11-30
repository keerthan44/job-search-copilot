"""We Work Remotely jobs → the same job on the company's own ATS board.
WWR's Apply needs a paid plan (pilot_rules.WWR_PAYWALL), but most WWR posters (Descript, CircleCI,
Customer.io...) also list the job on Ashby, Greenhouse, Lever or Workable, which are read for free.

Per WWR job still waiting (found / queued / review / deferred), once, then again after `recheck_days`:
  1. known   the same company and role among the ATS jobs already read (any status: the board's own
             listing and the rules decide, not WWR's copy).
  2. guess   (also when the board is known but the job was skipped as old) else slugs from the company name (yc.candidates) on each portal's API. A board counts only
             when it lists this same role (a name guess alone picked other companies before: yc.py); it is
             registered and its jobs ingested now, so step 1 finds the job this run.
A match turns the WWR row into a `duplicate` naming the ATS link; the ATS job is opened instead. No match:
the WWR row stays as it was (a review-only host: it's never opened behind the paywall)."""

import logging
import re
from datetime import datetime, timedelta

from rapidfuzz import fuzz

from .. import db
from ..timeutil import now_utc
from . import boards as B
from .discover import register

log = logging.getLogger(__name__)

STATE = "ats_wwr_alt:"
PORTALS = ("ashby", "greenhouse", "lever", "workable")
WAITING = ("found", "queued", "review", "deferred")
ROLE_MIN = 90  # token_sort_ratio of the normalised titles
SUFFIX = re.compile(
    r"\b(inc|llc|l\.l\.c|ltd|limited|corp|corporation|co|gmbh|ab|bv|plc|sa|pty|technologies|technology|"
    r"software|labs?|hq|group|holdings)\b\.?",
    re.I,
)


def company_key(name: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", SUFFIX.sub(" ", (name or "").lower()))


def role_key(title: str | None) -> str:
    t = re.sub(
        r"\((?:[^)]*remote[^)]*|[^)]*only)\)|[-–|,]\s*(us |usa |)remote.*$",
        " ",
        (title or "").lower(),
    )
    t = re.sub(r"\bsr\b\.?", "senior", t)
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


def same_role(a: str | None, b: str | None) -> bool:
    x, y = role_key(a), role_key(b)
    return bool(x and y) and fuzz.token_sort_ratio(x, y) >= ROLE_MIN


def waiting(conn, limit: int) -> list:
    return conn.execute(
        "SELECT id, url, company, role FROM found_jobs WHERE url LIKE '%weworkremotely.com/%' AND status IN "
        f"({','.join('?' * len(WAITING))}) ORDER BY found_at DESC LIMIT ?",
        (*WAITING, limit),
    ).fetchall()


def known(conn, w) -> dict | None:
    """The ATS job (not a WWR copy) with the same company and role, or None."""
    ck = company_key(w["company"])
    if len(ck) < 2:
        return None
    for r in conn.execute(
        "SELECT id, url, company, role, status FROM found_jobs WHERE source = 'ats' AND id != ? AND "
        "url NOT LIKE '%weworkremotely.com/%' AND url NOT LIKE '%himalayas.app/%' AND url NOT LIKE '%remoteok.com/%' "
        "AND url NOT LIKE '%jobicy.com/%' AND url NOT LIKE '%news.ycombinator.com/%'",
        (w["id"],),
    ):
        if company_key(r["company"]) == ck and same_role(r["role"], w["role"]):
            return dict(r)
    return None


def _due(conn, jid: str, now: str, recheck_days: float) -> bool:
    last = db.get_state(conn, STATE + jid)
    return not last or last.split(" ")[0] < (
        datetime.fromisoformat(now) - timedelta(days=recheck_days)
    ).isoformat(timespec="seconds")


def _no_age_limit(s):
    import copy

    s2 = copy.copy(s)
    s2.max_age_days = 100000
    return s2


def guess(conn, fetcher, w, s, portals=PORTALS) -> tuple[str, str] | None:
    """Registers and ingests the first guessed board that lists this role; (kind, slug) or None."""
    from .pipeline import ingest
    from .yc import candidates

    asks = [(kind, slug) for slug in candidates({"name": w["company"]}) for kind in portals]
    for (kind, slug), (status, data) in zip(
        asks, fetcher.get_many([B.api_url(k, sl) for k, sl in asks])
    ):
        if status != 200 or data is None:
            continue
        try:
            jobs = B.parse(kind, slug, data, company=w["company"])
        except Exception:  # an unexpected answer on one portal isn't this company's board
            log.info("wwr_alt: %s %r answered something unreadable", kind, slug)
            continue
        same = [j for j in jobs if same_role(j.get("title"), w["role"])]
        if same:
            register(conn, kind, slug, "wwr", w["company"])
            ingest(conn, kind, slug, jobs, s)
            # The board's date is often the first posting (Descript's: 3 months back), so ingest's max_age_days
            # skips it; WWR listing it now shows it's open, so the matching job goes in whatever its age.
            ingest(conn, kind, slug, same, _no_age_limit(s))
            return kind, slug
    return None


def run(
    conn,
    s,
    fetcher,
    now: str | None = None,
    recheck_days: float = 7,
    limit: int = 60,
    should_stop=lambda: False,
) -> dict:
    now = now or now_utc()
    out = {"looked": 0, "matched": 0, "boards": 0, "none": 0}
    for w in waiting(conn, limit):
        if should_stop():
            break
        if not _due(conn, w["id"], now, recheck_days):
            continue
        out["looked"] += 1
        m = known(conn, w)
        if not m and (b := guess(conn, fetcher, w, s)):
            out["boards"] += 1
            log.info("wwr_alt: %s → %s:%s", w["company"], *b)
            m = known(conn, w)
        if m:
            out["matched"] += 1
            conn.execute(
                "UPDATE found_jobs SET status = 'duplicate', reason = ?, updated_at = ? WHERE id = ?",
                (
                    f"same job on the company's own board ({m['status']} there): {m['url']}",
                    now,
                    w["id"],
                ),
            )
        else:
            out["none"] += 1
        db.set_state(conn, STATE + w["id"], f"{now} {'matched' if m else 'none'}")
    return out

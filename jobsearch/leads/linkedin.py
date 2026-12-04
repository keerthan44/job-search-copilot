"""Founders' X and LinkedIn profiles, read by the extension in the user's Chrome.

X goes first: founders often put an email or their own site in the
bio. Then LinkedIn, with what is left of the day's cap; the cap counts both.

The server hands out one profile at a time (`next_profile`); the extension opens it in a
background tab at the runner's pace, reads About, the Contact info overlay and the profile's
links, and posts them back (`save_result`). At most `daily_cap` a day. Founders of companies with
no founder email yet go first, then by rank."""

import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from ..timeutil import now_utc
from .contacts import clean_email, clean_phone
from .enrich import _store_email
from .store import add_contact, lead

STALE = timedelta(minutes=30)  # a profile handed out and never answered goes back in the queue
# X asked "are you a bot?". After X_FAILS failed X reads in a row, X waits this long
X_BACKOFF = timedelta(hours=48)
X_FAILS = 3


def _today_start(tz: str) -> str:
    local = datetime.now(ZoneInfo(tz)).replace(hour=0, minute=0, second=0, microsecond=0)
    return local.astimezone(UTC).isoformat(timespec="seconds")


def visits_today(conn, tz: str) -> dict:
    """{x, x_follows, linkedin, follows, sends}: X profiles opened, X follows tried, LinkedIn profiles
    opened (reads + follow-only visits), LinkedIn follows tried, /outreach LinkedIn messages, since
    local midnight."""
    start = _today_start(tz)
    one = lambda q: conn.execute(q, (start,) * q.count("?")).fetchone()[0]
    return {
        "x": one(
            "SELECT COUNT(*) FROM lead_people WHERE x_status IN ('sent', 'done', 'failed') AND x_at >= ?"
        ),
        "x_follows": one(
            "SELECT COUNT(*) FROM lead_people WHERE x_follow IS NOT NULL AND x_follow_at >= ?"
        ),
        "linkedin": one(
            "SELECT COUNT(*) FROM lead_people WHERE (linkedin_status IN ('sent', 'done', 'failed') AND linkedin_at >= ?) "
            "OR (li_follow IS NOT NULL AND li_follow_at >= ? AND (linkedin_at IS NULL OR linkedin_at < ?))"
        ),
        "follows": one(
            "SELECT COUNT(*) FROM lead_people WHERE li_follow IS NOT NULL AND li_follow_at >= ?"
        ),
        # /outreach LinkedIn messages share the LinkedIn budget
        "sends": one(
            "SELECT COUNT(*) FROM outreach_drafts WHERE channel = 'linkedin' "
            "AND status IN ('sending', 'sent') AND send_at >= ?"
        ),
    }


def read_today(conn, tz: str) -> int:
    v = visits_today(conn, tz)
    return v["x"] + v["linkedin"]


ORDER = (
    "ORDER BY EXISTS(SELECT 1 FROM lead_contacts c WHERE c.lead_id = l.id AND c.kind = 'email' AND c.label = 'founder'), "
    "l.final_score IS NULL, l.final_score DESC, q.s DESC, l.batch_date DESC, p.id LIMIT 1"
)
FROM = (
    "FROM lead_people p JOIN leads l ON l.id = p.lead_id "
    "LEFT JOIN (SELECT lead_id, SUM(score) s FROM lead_scores GROUP BY lead_id) q ON q.lead_id = l.id "
    "WHERE l.contacted_at IS NULL AND l.hidden_at IS NULL "
)


def x_url(url: str | None) -> str | None:
    """'https://twitter.com/Asha/' -> 'https://x.com/Asha'; anything that isn't a profile -> None."""
    m = re.match(
        r"https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/(?!(?:i|intent|share|home|search|hashtag)\b)@?([A-Za-z0-9_]{1,15})/?(?:[?#].*)?$",
        (url or "").strip(),
    )
    return f"https://x.com/{m.group(1)}" if m else None


def x_paused(
    conn, pause_until: str | None = None, tz: str = "UTC", now: datetime | None = None
) -> str | None:
    """Why X is off right now, or None. `pause_until` (a local date, config `leads.x.pause_until`): off
    before it. And off for X_BACKOFF after X_FAILS failed X reads in a row (X's sign-in or bot wall)."""
    now = now or datetime.now(UTC)
    if pause_until and now.astimezone(ZoneInfo(tz)).date().isoformat() < str(pause_until):
        return f"paused until {pause_until}"
    last = conn.execute(
        "SELECT x_status, x_at FROM lead_people WHERE x_status IN ('done', 'failed') AND x_at IS NOT NULL "
        "ORDER BY x_at DESC LIMIT ?",
        (X_FAILS,),
    ).fetchall()
    if len(last) == X_FAILS and all(r["x_status"] == "failed" for r in last):
        until = datetime.fromisoformat(last[0]["x_at"]) + X_BACKOFF
        if now < until:
            return f"{X_FAILS} failed X reads in a row: off until {until.isoformat(timespec='minutes')}"
    return None


def _next_x(conn, stale: str) -> dict | None:
    for row in conn.execute(
        f"SELECT p.id, p.twitter, p.name, l.name AS company {FROM}"
        "AND p.twitter IS NOT NULL AND p.twitter != '' "
        "AND (p.x_status IS NULL OR (p.x_status = 'sent' AND p.x_at < ?)) "
        + ORDER.replace(" LIMIT 1", ""),
        (stale,),
    ):
        url = x_url(row["twitter"])
        if url:
            conn.execute(
                "UPDATE lead_people SET x_status = 'sent', x_at = ? WHERE id = ?",
                (now_utc(), row["id"]),
            )
            return {
                "person_id": row["id"],
                "url": url,
                "name": row["name"],
                "company": row["company"],
                "site": "x",
            }
        # not a profile link
        conn.execute("UPDATE lead_people SET x_status = 'none' WHERE id = ?", (row["id"],))
    return None


def next_profile(
    conn,
    tz: str,
    daily_cap: int = 80,
    x_cap: int = 20,
    follow_cap: int = 20,
    x_follow_cap: int = 5,
    x_pause_until: str | None = None,
) -> dict | None:
    """{person_id, url, name, company, site, mode, follow} or None (caps reached, or nothing to do).
    X first (`x_cap` reads a day, following while fewer than `x_follow_cap` X follows were tried today;
    none while `x_paused`), then LinkedIn reads (`daily_cap`), each also following while fewer than
    `follow_cap` follows were tried today; then LinkedIn profiles read earlier, revisited only to follow
    (they count as LinkedIn visits too)."""
    v = visits_today(conn, tz)
    stale = (datetime.now(UTC) - STALE).isoformat(timespec="seconds")
    if v["x"] < x_cap and not x_paused(conn, x_pause_until, tz) and (x := _next_x(conn, stale)):
        return {**x, "mode": "read", "follow": v["x_follows"] < x_follow_cap}
    if v["linkedin"] + v["sends"] >= daily_cap:
        return None
    follow = v["follows"] < follow_cap
    row = conn.execute(
        f"SELECT p.id, p.linkedin, p.name, l.name AS company {FROM}"
        "AND p.linkedin IS NOT NULL AND p.linkedin != '' "
        "AND (p.linkedin_status = 'todo' OR (p.linkedin_status = 'sent' AND p.linkedin_at < ?)) "
        + ORDER,
        (stale,),
    ).fetchone()
    mode = "read"
    if not row and follow:
        mode = "follow"
        row = conn.execute(
            f"SELECT p.id, p.linkedin, p.name, l.name AS company {FROM}"
            "AND p.linkedin IS NOT NULL AND p.linkedin != '' AND p.linkedin_status = 'done' "
            "AND (p.li_follow IS NULL OR (p.li_follow = 'sent' AND p.li_follow_at < ?)) " + ORDER,
            (stale,),
        ).fetchone()
    if not row:
        return None
    if mode == "read":
        conn.execute(
            "UPDATE lead_people SET linkedin_status = 'sent', linkedin_at = ? WHERE id = ?",
            (now_utc(), row["id"]),
        )
    if follow:
        conn.execute(
            "UPDATE lead_people SET li_follow = 'sent', li_follow_at = ? WHERE id = ? AND "
            "(li_follow IS NULL OR li_follow = 'sent')",
            (now_utc(), row["id"]),
        )
    return {
        "person_id": row["id"],
        "url": row["linkedin"],
        "name": row["name"],
        "company": row["company"],
        "site": "linkedin",
        "mode": mode,
        "follow": follow,
    }


FOLLOWED = {"done", "already", "failed"}


def _save_follow(conn, person_id: int, data: dict, col: str) -> None:
    got = data.get("followed")
    if got in FOLLOWED:
        conn.execute(
            f"UPDATE lead_people SET {col} = ?, {col}_at = ? WHERE id = ?",
            (got, now_utc(), person_id),
        )
    elif col == "li_follow":  # asked but not tried (the read failed): back in the follow queue
        conn.execute(
            "UPDATE lead_people SET li_follow = NULL WHERE id = ? AND li_follow = 'sent'",
            (person_id,),
        )


def save_result(conn, person_id: int, data: dict) -> dict:
    """Stores what the extension read. `data`: {ok, about, emails, phones, websites, twitter, github, error}."""
    p = conn.execute("SELECT * FROM lead_people WHERE id = ?", (person_id,)).fetchone()
    if not p:
        return {"ok": False, "error": "unknown person"}
    p = dict(p)
    if data.get("site") == "x":
        _save_follow(conn, person_id, data, "x_follow")
        return save_x(conn, p, data)
    _save_follow(conn, person_id, data, "li_follow")
    if data.get("mode") == "follow":
        return {"ok": True, "new": 0}
    if not data.get("ok", True):
        conn.execute(
            "UPDATE lead_people SET linkedin_status = 'failed', linkedin_at = ? WHERE id = ?",
            (now_utc(), person_id),
        )
        return {"ok": True, "new": 0}
    co = lead(conn, p["lead_id"])
    url = p["linkedin"]
    new = 0
    for e in data.get("emails") or []:
        if e := clean_email(e):
            new += _store_email(conn, co, e, "linkedin", url, {**p})
    for ph in data.get("phones") or []:
        if ph := clean_phone(ph):
            new += add_contact(
                conn, co["id"], "phone", ph, "linkedin", url, "founder", person_id, 0.9
            )
    sites = [
        w for w in data.get("websites") or [] if w.startswith("http") and "linkedin.com" not in w
    ]
    twitter = next(
        (w for w in sites if re.search(r"//(?:www\.)?(?:x|twitter)\.com/", w)), None
    ) or data.get("twitter")
    github = next((w for w in sites if "github.com/" in w), None) or data.get("github")
    site = next((w for w in sites if w not in (twitter, github)), None)
    about = (data.get("about") or "").strip()
    conn.execute(
        "UPDATE lead_people SET linkedin_status = 'done', linkedin_at = ?, twitter = COALESCE(twitter, ?), "
        "github = COALESCE(github, ?), site = COALESCE(site, ?), "
        "bio = CASE WHEN bio IS NULL OR bio = '' THEN ? ELSE bio END WHERE id = ?",
        (now_utc(), twitter, github, site, about[:2000] or None, person_id),
    )
    if (site and not p.get("site")) or (github and not p.get("github")):
        # read them next run
        conn.execute("UPDATE leads SET enriched_at = NULL WHERE id = ?", (p["lead_id"],))
    return {"ok": True, "new": new}


def untco(url: str, client=None) -> str:
    """X wraps links as t.co/...; one redirect hop gives the real address (not followed further)."""
    if not re.match(r"https?://t\.co/", url or ""):
        return url
    import httpx

    try:
        r = (client or httpx).head(url, follow_redirects=False, timeout=10)
        return r.headers.get("location") or url
    except Exception:
        return url


def save_x(conn, p: dict, data: dict, client=None) -> dict:
    """An X profile: {ok, about (the bio), emails, websites (profile link and bio links, maybe t.co)}."""
    from .contacts import emails_in

    if not data.get("ok", True):
        conn.execute(
            "UPDATE lead_people SET x_status = 'failed', x_at = ? WHERE id = ?",
            (now_utc(), p["id"]),
        )
        return {"ok": True, "new": 0}
    co = lead(conn, p["lead_id"])
    url = x_url(p["twitter"]) or p["twitter"]
    bio = (data.get("about") or "").strip()
    new = 0
    for e in dict.fromkeys([*(data.get("emails") or []), *emails_in(bio)]):
        if e := clean_email(e):
            new += _store_email(conn, co, e, "x", url, {**p})
    sites = [untco(w, client) for w in data.get("websites") or []]
    sites = [
        w
        for w in sites
        if w.startswith("http") and not re.search(r"//(?:www\.)?(?:x|twitter|t)\.(?:com|co)/", w)
    ]
    github = next((w for w in sites if "github.com/" in w), None)
    linkedin_ = next((w for w in sites if "linkedin.com/" in w), None)
    site = next((w for w in sites if w not in (github, linkedin_)), None)
    if site and co.get("domain") and co["domain"] in site:
        site = None  # the company's own site is read already
    conn.execute(
        "UPDATE lead_people SET x_status = 'done', x_at = ?, github = COALESCE(github, ?), site = COALESCE(site, ?), "
        "bio = CASE WHEN bio IS NULL OR bio = '' THEN ? ELSE bio END WHERE id = ?",
        (now_utc(), github, site, bio[:2000] or None, p["id"]),
    )
    if (site and not p.get("site")) or (github and not p.get("github")):
        # read them next run
        conn.execute("UPDATE leads SET enriched_at = NULL WHERE id = ?", (p["lead_id"],))
    return {"ok": True, "new": new}

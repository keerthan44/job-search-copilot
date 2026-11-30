"""Jobs the runner finds: drop ones already seen or applied to, track what happens to the rest."""

import sqlite3

from rapidfuzz import fuzz

from .matcher import norm_company
from .timeutil import now_utc
from .urls import normalize_url, posting_key, role_tokens

# saved: an Easy Apply draft. deferred: a company-site job seen in Easy Apply only mode, kept with its
# link to open first once the mode is off; discarded: a deferred one that waited too long.
# ATS source: queued (scored 8+, opened by the runner without bursts), review (5-7, the user
# decides on /ats or Slack), filtered (the rules or a low score; reason says which), dropped (the user said no).
STATUSES = {
    "found",
    "opened",
    "ready",
    "skipped",
    "applied",
    "duplicate",
    "shared",
    "saved",
    "deferred",
    "discarded",
    "queued",
    "review",
    "filtered",
    "dropped",
}
# How long an opened job blocks the same job (another id, another queue) from opening too.
CLAIM_HOURS = 24

DEFAULT_SEARCHES = [
    "voice AI engineer",
    "conversational AI engineer",
    "backend engineer",
    "full stack engineer",
    "applied AI engineer",
    "LLM engineer",
]


def runner_config(cfg) -> dict:
    """What the extension's runner needs: default searches and pace, all overridable in config.yaml.
    Every search is United States + Remote; the extension sets that, so there's no location here."""
    get = lambda key, default: cfg.get(f"runner.{key}", default)
    return {
        "searches": get("searches", DEFAULT_SEARCHES),
        "burst": get("burst", [3, 7]),
        "gap_seconds": get("gap_seconds", [30, 60]),
        "break_minutes": get("break_minutes", [5, 15]),
        "daily_cap": get("daily_cap", 300),
        "skip_workplace": get("skip_workplace", ["On-site", "Hybrid"]),
        # fill (the default): Easy Apply jobs are opened and filled up to the review step; slack: sent to Slack to apply by hand.
        "easy_apply": get("easy_apply", "fill"),
        # Easy Apply applications the runner may submit itself per day (only all-Claude answers).
        "easy_apply_daily_cap": get("easy_apply_daily_cap", 30),
        # Jobs filling in their own windows at once; the runner waits when this many are open.
        "max_fill_windows": get("max_fill_windows", 5),
        # Job tabs open at once, filling or waiting for Submit, LinkedIn and ATS (RAM ran out at ~30+).
        "max_open_jobs": get("max_open_jobs", 30),
        # Company-site jobs saved in Easy Apply only mode older than this (days since found) are discarded, not opened.
        "deferred_max_days": get("deferred_max_days", 3),
        # ATS board jobs: opened as fill windows free up, no bursts (bursts are for LinkedIn only).
        "ats": {
            "enabled": cfg.get("ats.enabled", False),
            "daily_cap": cfg.get("ats.daily_cap", 150),
            "gap_seconds": cfg.get("ats.gap_seconds", [5, 15]),
        },
    }


def job_key(company: str | None, role: str | None) -> str | None:
    name = norm_company(company)
    tokens = role_tokens(role)
    return f"{name}|{tokens}" if name and tokens else None


def _fill_posting_keys(conn: sqlite3.Connection) -> None:
    """Applications logged since the last call get their posting key ('' when there's no URL)."""
    rows = conn.execute("SELECT id, job_url FROM applications WHERE posting_key IS NULL").fetchall()
    for r in rows:
        conn.execute(
            "UPDATE applications SET posting_key = ? WHERE id = ?",
            (posting_key(r["job_url"]) or "", r["id"]),
        )


_applied_cache: dict = {}


def _applied_roles(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """Applied roles by normalized company, rebuilt only when applications change."""
    stamp = tuple(conn.execute("SELECT COUNT(*), MAX(last_updated) FROM applications").fetchone())
    key = id(conn)
    if _applied_cache.get(key, (None,))[0] != stamp:
        roles: dict[str, list[str]] = {}
        for app in conn.execute("SELECT company, role FROM applications WHERE role IS NOT NULL"):
            roles.setdefault(norm_company(app["company"]), []).append(app["role"].lower())
        _applied_cache[key] = (stamp, roles)
    return _applied_cache[key][1]


def already_applied(
    conn: sqlite3.Connection,
    url: str,
    company: str | None,
    role: str | None,
    other_urls: tuple = (),
) -> bool:
    """Applied before: the same URL, the same posting on another host (posting_key), or the same
    company with a 90%-similar title. `other_urls`: e.g. a LinkedIn job's company link."""
    urls = [u for u in (url, *other_urls) if u]
    for u in urls:
        if conn.execute(
            "SELECT 1 FROM applications WHERE job_url = ?", (normalize_url(u),)
        ).fetchone():
            return True
    _fill_posting_keys(conn)
    for u in urls:
        key = posting_key(u)
        if (
            key
            and conn.execute("SELECT 1 FROM applications WHERE posting_key = ?", (key,)).fetchone()
        ):
            return True
    name = norm_company(company)
    if not name or not role:
        return False
    return any(
        fuzz.token_set_ratio(role.lower(), applied) >= 90
        for applied in _applied_roles(conn).get(name, ())
    )


def claim(
    conn: sqlite3.Connection,
    jid: str,
    apply_url: str | None = None,
    hours: float = CLAIM_HOURS,
    now: str | None = None,
) -> dict:
    """Called just before the runner opens any job, from LinkedIn or an ATS board, so a job listed in
    both queues opens only once. Refused when it was applied to, or the same job under another id (posting key, company + title) is open or was opened in
    the last `hours`. A refused one is marked duplicate. A job opened before but never applied to
    can be claimed again. Returns {ok, reason}."""
    from datetime import datetime, timedelta

    now = now or now_utc()
    row = conn.execute("SELECT * FROM found_jobs WHERE id = ?", (jid,)).fetchone()
    if not row:
        return {"ok": True, "reason": "not tracked"}
    if row["status"] == "applied":
        return {"ok": False, "reason": "already applied"}
    link = apply_url or row["apply_url"]
    pkey = posting_key(link) if row["source"] == "linkedin" and link else posting_key(row["url"])
    jkey = row["job_key"] or job_key(row["company"], row["role"])
    conn.execute(
        "UPDATE found_jobs SET posting_key = ?, job_key = ?, apply_url = COALESCE(?, apply_url) WHERE id = ?",
        (pkey, jkey, apply_url, jid),
    )

    def refuse(reason: str) -> dict:
        conn.execute(
            "UPDATE found_jobs SET status = 'duplicate', reason = ?, updated_at = ? WHERE id = ? AND status != 'applied'",
            (reason, now, jid),
        )
        return {"ok": False, "reason": reason}

    if already_applied(conn, row["url"], row["company"], row["role"], (link,) if link else ()):
        return refuse("already applied")
    cutoff = (datetime.fromisoformat(now) - timedelta(hours=hours)).isoformat(timespec="seconds")
    name = norm_company(row["company"])
    others = conn.execute(
        "SELECT id, status, company, role, posting_key, job_key, COALESCE(last_opened_at, updated_at) AS at FROM found_jobs "
        "WHERE id != ? AND (status = 'applied' OR (status IN ('opened', 'ready') AND COALESCE(last_opened_at, updated_at) >= ?)) "
        "AND (posting_key = ? OR job_key = ? OR company IS NOT NULL)",
        (jid, cutoff, pkey or "", jkey or ""),
    )
    for other in others:
        same = (
            (pkey and other["posting_key"] == pkey)
            or (jkey and other["job_key"] == jkey)
            or (
                name
                and row["role"]
                and other["role"]
                and norm_company(other["company"]) == name
                and fuzz.token_set_ratio(row["role"].lower(), other["role"].lower()) >= 90
            )
        )
        if same:
            what = "applied as" if other["status"] == "applied" else "already open as"
            return refuse(f"{what} {other['id']}")
    conn.execute(
        "UPDATE found_jobs SET status = 'opened', reason = NULL, opens = opens + 1, last_opened_at = ?, updated_at = ? "
        "WHERE id = ?",
        (now, now, jid),
    )
    return {"ok": True, "reason": None}


def candidates(conn: sqlite3.Connection, source: str, jobs: list[dict]) -> list[dict]:
    """The jobs not seen before, plus ones seen but never looked at (still "found": the runner
    was stopped, or the search page changed, before their turn). Already-applied ones are
    recorded as duplicates and dropped."""
    new, now = [], now_utc()
    for job in jobs:
        jid = f"{source}:{job['id']}"
        row = conn.execute("SELECT status FROM found_jobs WHERE id = ?", (jid,)).fetchone()
        if row:
            if row["status"] == "found":
                new.append({**job, "id": jid})
            continue
        dup = already_applied(conn, job["url"], job.get("company"), job.get("role"))
        conn.execute(
            "INSERT INTO found_jobs(id, source, url, company, role, easy_apply, status, reason, found_at, updated_at, "
            "posting_key, job_key) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                jid,
                source,
                job["url"],
                job.get("company"),
                job.get("role"),
                int(bool(job.get("easy_apply"))),
                "duplicate" if dup else "found",
                "already applied" if dup else None,
                now,
                now,
                None if source == "linkedin" else posting_key(job["url"]),
                job_key(job.get("company"), job.get("role")),
            ),
        )
        if not dup:
            new.append({**job, "id": jid})
    return new


def backlog(conn: sqlite3.Connection, limit: int = 1) -> list[dict]:
    """Easy Apply jobs found earlier and still waiting ("found"), newest first: the runner fills
    these before searching. They're no longer in a 24-hour search, so nothing else would."""
    rows = conn.execute(
        "SELECT id, url, company, role FROM found_jobs WHERE status = 'found' AND easy_apply = 1 "
        "ORDER BY found_at DESC LIMIT ?",
        (limit,),
    )
    return [{**dict(r), "easy_apply": True} for r in rows]


def defer(conn: sqlite3.Connection, jid: str, apply_url: str) -> None:
    """A company-site job seen in Easy Apply only mode: kept with its company link for later."""
    conn.execute(
        "UPDATE found_jobs SET status = 'deferred', apply_url = ?, reason = 'Easy Apply only mode', updated_at = ? "
        "WHERE id = ? AND status NOT IN ('applied', 'duplicate')",
        (apply_url, now_utc(), jid),
    )


def deferred(
    conn: sqlite3.Connection, max_days: float, limit: int = 10, now: str | None = None
) -> list[dict]:
    """The saved company-site jobs to open first once Easy Apply only mode is off, oldest first.
    Ones found more than `max_days` ago are marked discarded first and never returned."""
    from datetime import datetime, timedelta

    now = now or now_utc()
    cutoff = (datetime.fromisoformat(now) - timedelta(days=max_days)).isoformat(timespec="seconds")
    conn.execute(
        "UPDATE found_jobs SET status = 'discarded', reason = ?, updated_at = ? "
        "WHERE status = 'deferred' AND found_at < ?",
        (f"saved in Easy Apply only mode over {max_days:g} days ago", now, cutoff),
    )
    rows = conn.execute(
        "SELECT id, url, company, role, apply_url FROM found_jobs WHERE status = 'deferred' "
        "ORDER BY found_at LIMIT ?",
        (limit,),
    )
    return [dict(r) for r in rows]


def set_status(conn: sqlite3.Connection, jid: str, status: str, reason: str | None = None) -> None:
    if status not in STATUSES:
        raise ValueError(f"unknown status {status}")
    # An applied job stays applied, whatever the tab does afterwards.
    conn.execute(
        "UPDATE found_jobs SET status = ?, reason = ?, updated_at = ? WHERE id = ? AND status != 'applied'",
        (status, reason, now_utc(), jid),
    )


SHARE_LABELS = {
    "easy_apply": "Easy Apply",
    "no_link": "Apply by hand (LinkedIn shows no company link)",
}


def saved(conn: sqlite3.Connection, notifier, jid: str, reason: str | None) -> bool:
    """An Easy Apply application the runner filled and saved as a LinkedIn draft instead of
    submitting (not every answer was Claude's, or one is missing): posted once, with the reason."""
    row = conn.execute(
        "SELECT url, company, role, status FROM found_jobs WHERE id = ?", (jid,)
    ).fetchone()
    if not row or row["status"] in ("saved", "applied"):
        return False
    what = f"{row['role'] or 'A job'}{' at ' + row['company'] if row['company'] else ''}"
    notifier.post(
        f":floppy_disk: Easy Apply saved, not submitted ({reason or 'needs a check'}): <{row['url']}|{what}>. "
        "Finish it from My Jobs on LinkedIn, or this link."
    )
    set_status(conn, jid, "saved", reason)
    return True


def share(conn: sqlite3.Connection, notifier, jid: str, kind: str = "easy_apply") -> bool:
    """Post a job to Slack, once, for the user to apply to by hand: an Easy Apply job, or one
    whose company link the runner couldn't read."""
    row = conn.execute(
        "SELECT url, company, role, status FROM found_jobs WHERE id = ?", (jid,)
    ).fetchone()
    if not row or row["status"] in ("shared", "applied"):
        return False
    what = f"{row['role'] or 'A job'}{' at ' + row['company'] if row['company'] else ''}"
    notifier.post(f"{SHARE_LABELS.get(kind, SHARE_LABELS['easy_apply'])}: <{row['url']}|{what}>")
    set_status(conn, jid, "shared")
    return True

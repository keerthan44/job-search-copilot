"""Jobs saved for later: the popup's "Save for later" and the /saved page.

A saved job is one the user means to apply to by hand. It leaves the list when they apply (a logged
application with the same URL, or the same role at the same company) or press Applied / Remove.
Each morning one Slack message lists the ones still waiting."""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime

from .urls import normalize_url

SCHEMA = """
CREATE TABLE IF NOT EXISTS saved_jobs (
    id        INTEGER PRIMARY KEY,
    url       TEXT NOT NULL,                 -- as saved (the link the user opens)
    job_url   TEXT NOT NULL UNIQUE,          -- normalized, for matching applications
    company   TEXT,
    role      TEXT,
    note      TEXT,
    status    TEXT NOT NULL DEFAULT 'saved', -- saved | applied | removed
    saved_at  TEXT NOT NULL,
    done_at   TEXT,
    application_id INTEGER                   -- the application that matched it, if any
);
"""

STATUSES = ("saved", "applied", "removed")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def ensure(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def _words(s: str | None) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", (s or "").lower())) - {
        "inc",
        "llc",
        "ltd",
        "the",
        "ai",
        "co",
    }


def _same_job(saved: sqlite3.Row | dict, app: sqlite3.Row | dict) -> bool:
    """Same role at the same company: the role words match and the company names share a word
    (a board shows "Berry Virtual | MedVirtual", the employer's form says "MedVirtual")."""
    if not saved["role"] or not app["role"]:
        return False
    if _words(saved["role"]) != _words(app["role"]):
        return False
    return bool(_words(saved["company"]) & _words(app["company"]))


def _row(r: sqlite3.Row) -> dict:
    return {k: r[k] for k in r.keys()}  # noqa: SIM118  (iterating a sqlite3.Row gives values)


def sync_applied(conn: sqlite3.Connection) -> int:
    """Mark saved jobs applied when a logged application matches them. Returns how many changed."""
    ensure(conn)
    waiting = conn.execute("SELECT * FROM saved_jobs WHERE status = 'saved'").fetchall()
    if not waiting:
        return 0
    apps = conn.execute(
        "SELECT id, job_url, company, role, applied_at FROM applications"
    ).fetchall()
    by_url = {a["job_url"]: a for a in apps}
    changed = 0
    for s in waiting:
        app = by_url.get(s["job_url"]) or next((a for a in apps if _same_job(s, a)), None)
        if app:
            conn.execute(
                "UPDATE saved_jobs SET status = 'applied', done_at = ?, application_id = ? WHERE id = ?",
                (app["applied_at"] or _now(), app["id"], s["id"]),
            )
            changed += 1
    return changed


def save(
    conn: sqlite3.Connection,
    url: str,
    company: str | None = None,
    role: str | None = None,
    note: str | None = None,
) -> tuple[dict, str]:
    """Save a job. Returns (row, outcome): outcome is saved | updated | already_applied.
    Saving one that was removed or marked applied brings it back to the list."""
    ensure(conn)
    url = url.strip()
    if not re.match(r"https?://", url, re.I):
        raise ValueError("the link must start with http:// or https://")
    job_url = normalize_url(url)
    company = (company or "").strip() or None
    role = (role or "").strip() or None
    note = (note or "").strip() or None
    old = conn.execute("SELECT * FROM saved_jobs WHERE job_url = ?", (job_url,)).fetchone()
    if old:
        conn.execute(
            "UPDATE saved_jobs SET company = COALESCE(?, company), role = COALESCE(?, role), "
            "note = COALESCE(?, note), status = 'saved', done_at = NULL, application_id = NULL WHERE id = ?",
            (company, role, note, old["id"]),
        )
        outcome, sid = "updated", old["id"]
    else:
        sid = conn.execute(
            "INSERT INTO saved_jobs(url, job_url, company, role, note, saved_at) VALUES(?, ?, ?, ?, ?, ?)",
            (url, job_url, company, role, note, _now()),
        ).lastrowid
        outcome = "saved"
    sync_applied(conn)
    row = _row(conn.execute("SELECT * FROM saved_jobs WHERE id = ?", (sid,)).fetchone())
    if row["status"] == "applied":
        outcome = "already_applied"
    return row, outcome


def mark(conn: sqlite3.Connection, sid: int, status: str) -> dict | None:
    """Applied / Remove / Put back (status saved). None when there's no such job."""
    ensure(conn)
    if status not in STATUSES:
        raise ValueError(f"status must be one of {', '.join(STATUSES)}")
    done = None if status == "saved" else _now()
    cur = conn.execute(
        "UPDATE saved_jobs SET status = ?, done_at = ? WHERE id = ?", (status, done, sid)
    )
    if not cur.rowcount:
        return None
    return _row(conn.execute("SELECT * FROM saved_jobs WHERE id = ?", (sid,)).fetchone())


def data(conn: sqlite3.Connection, done_limit: int = 50) -> dict:
    """The /saved page: jobs still to apply to (oldest first), then recent applied and removed ones."""
    sync_applied(conn)
    waiting = conn.execute(
        "SELECT * FROM saved_jobs WHERE status = 'saved' ORDER BY saved_at, id"
    ).fetchall()
    done = {
        s: conn.execute(
            "SELECT * FROM saved_jobs WHERE status = ? ORDER BY done_at DESC, id DESC LIMIT ?",
            (s, done_limit),
        ).fetchall()
        for s in ("applied", "removed")
    }
    return {
        "saved": [_row(r) for r in waiting],
        "applied": [_row(r) for r in done["applied"]],
        "removed": [_row(r) for r in done["removed"]],
    }


def nudge_text(conn: sqlite3.Connection, page_url: str | None = None) -> str | None:
    """The morning Slack message: saved jobs not applied to yet, oldest first. None when there are none."""
    sync_applied(conn)
    rows = conn.execute(
        "SELECT * FROM saved_jobs WHERE status = 'saved' ORDER BY saved_at, id"
    ).fetchall()
    if not rows:
        return None
    n = len(rows)
    lines = [
        f":bookmark: *Saved for later* · {n} job{'s' if n != 1 else ''} you haven't applied to yet"
    ]
    for r in rows:
        what = " at ".join(x for x in (r["role"], r["company"]) if x) or r["url"]
        what = what.replace("<", "").replace(">", "").replace("|", "/")
        lines.append(f"• <{r['url']}|{what}> (saved {r['saved_at'][:10]})")
    if page_url:
        lines.append(f"Mark them applied or remove them on <{page_url}|the saved jobs page>.")
    return "\n".join(lines)

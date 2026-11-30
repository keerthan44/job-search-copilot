"""Application records: create from the extension, update from emails."""

import secrets
import sqlite3
from dataclasses import dataclass

from . import status
from .timeutil import now_utc
from .urls import company_from_url, detect_ats, normalize_url


def new_id() -> str:
    return "JS-" + secrets.token_hex(3).upper()


def _row(conn: sqlite3.Connection, app_id: str) -> dict:
    return dict(conn.execute("SELECT * FROM applications WHERE id = ?", (app_id,)).fetchone())


def all_apps(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM applications")]


def linkedin_post(url: str | None) -> str | None:
    """https://www.linkedin.com/jobs/view/<id>/ for a LinkedIn job link, else None."""
    import re

    m = re.match(r"^https?://(?:[a-z]+\.)?linkedin\.com/jobs/view/(\d+)", (url or "").strip(), re.I)
    return f"https://www.linkedin.com/jobs/view/{m.group(1)}/" if m else None


def record_application(
    conn: sqlite3.Connection,
    url: str,
    company: str | None = None,
    role: str | None = None,
    ats: str | None = None,
    source: str = "extension",
    applied_at: str | None = None,
    correct: bool = False,
    easy_apply: bool = False,
    linkedin_url: str | None = None,
) -> tuple[dict, bool]:
    """Upsert by normalized URL. Returns (application, created). `correct`: the user typed the
    company and role (the popup), so they replace what an earlier log saved."""
    job_url = normalize_url(url)
    typed = (company or "").strip()
    company = typed or company_from_url(url) or "Unknown"
    role = (role or "").strip() or None
    now = now_utc()

    existing = conn.execute(
        "SELECT id, status, company, role FROM applications WHERE job_url = ?", (job_url,)
    ).fetchone()
    if (
        existing
        and correct
        and typed
        and (typed != existing["company"] or (role and role != existing["role"]))
    ):
        conn.execute(
            "UPDATE applications SET company = ?, role = COALESCE(?, role), last_updated = ?, dirty = 1 WHERE id = ?",
            (typed, role, now, existing["id"]),
        )
        corrected = True
    else:
        corrected = False
    linkedin_url = linkedin_post(linkedin_url or (job_url if easy_apply else None))
    if existing and linkedin_url:
        conn.execute(
            "UPDATE applications SET linkedin_url = ?, dirty = 1 WHERE id = ? AND linkedin_url IS NULL",
            (linkedin_url, existing["id"]),
        )
    if existing and easy_apply:
        conn.execute(
            "UPDATE applications SET easy_apply = 1 WHERE id = ? AND easy_apply = 0",
            (existing["id"],),
        )
    if existing:
        new_status = status.advance(existing["status"], status.APPLIED)
        if new_status:
            conn.execute(
                "UPDATE applications SET status = ?, last_updated = ?, dirty = 1 WHERE id = ?",
                (new_status, now, existing["id"]),
            )
        return {**_row(conn, existing["id"]), "corrected": corrected}, False

    app_id = new_id()
    conn.execute(
        "INSERT INTO applications(id, company, role, job_url, ats, source, status, applied_at, last_updated, easy_apply, "
        "linkedin_url) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            app_id,
            company,
            role,
            job_url,
            ats or detect_ats(url) or "careers",
            source,
            status.APPLIED,
            applied_at or now,
            now,
            int(bool(easy_apply)),
            linkedin_url,
        ),
    )
    return _row(conn, app_id), True


@dataclass
class EmailOutcome:
    app: dict | None
    changed: bool
    created: bool


def apply_email(
    conn: sqlite3.Connection,
    gmail_id: str,
    category: str,
    company: str | None,
    role: str | None,
    sender: str,
    subject: str,
    received_at: str,
    app_id: str | None = None,
    ats: str | None = None,
) -> EmailOutcome:
    """Record an email and move the matched application's status forward.

    `app_id` is the application the classifier matched, or None. An unmatched confirmation
    creates a row; any other unmatched email (rejection, interview, ...) is only reported, since
    all mail is read and a job board or platform can look like an employer.
    """
    app = None
    changed = created = False
    implied = status.CATEGORY_STATUS.get(category)

    if implied:
        row = (
            conn.execute("SELECT * FROM applications WHERE id = ?", (app_id,)).fetchone()
            if app_id
            else None
        )
        if row:
            app = dict(row)
            new_status = status.advance(app["status"], implied)
            if new_status:
                conn.execute(
                    "UPDATE applications SET status = ?, ats = COALESCE(ats, ?), last_updated = ?, dirty = 1 WHERE id = ?",
                    (new_status, ats, now_utc(), app["id"]),
                )
                changed = True
                app = _row(conn, app["id"])
        elif category == "confirmation" and company:
            # Applied somewhere the extension didn't see: the email creates the row.
            new = new_id()
            now = now_utc()
            conn.execute(
                "INSERT INTO applications(id, company, role, ats, source, status, applied_at, last_updated) "
                "VALUES(?, ?, ?, ?, 'email', ?, ?, ?)",
                (new, company, role, ats, implied, received_at or now, now),
            )
            app, changed, created = _row(conn, new), True, True

    conn.execute(
        "INSERT OR IGNORE INTO email_events"
        "(gmail_id, application_id, category, company, role, sender, subject, received_at, processed_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            gmail_id,
            app["id"] if app else None,
            category,
            company,
            role,
            sender,
            subject,
            received_at,
            now_utc(),
        ),
    )
    # every linked email adds a line to the sheet's Emails cell, even if the status didn't move
    if app:
        conn.execute("UPDATE applications SET dirty = 1 WHERE id = ?", (app["id"],))
    return EmailOutcome(app, changed, created)


def seen_email(conn: sqlite3.Connection, gmail_id: str) -> bool:
    return (
        conn.execute("SELECT 1 FROM email_events WHERE gmail_id = ?", (gmail_id,)).fetchone()
        is not None
    )

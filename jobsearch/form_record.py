"""The full record of each submitted form: every field, who filled it, what was sent.

The page filler notes each field's value when the form first shows, once Simplify is done, and
what the tracker wrote; at submit (or when logged from the popup) it reads the final value. Kept
here with the job text, so any new answering model can be run on the same questions and its
answers compared with what Keerthan actually submitted (`jobs dataset`).
"""

import json
import sqlite3
from pathlib import Path

from .timeutil import now_utc
from .urls import normalize_url

FILLERS = ("prefilled", "simplify", "tracker", "you", "empty")


def _squash(text) -> str:
    return " ".join(str(text or "").split()).lower()


def who_filled(f: dict) -> tuple[str, int]:
    """(filled_by, changed) for one field of the extension's record."""
    page, simplify, tool, final = (f.get(k) or "" for k in ("page", "simplify", "tool", "final"))
    if tool:
        by, first = "tracker", tool
    elif page:
        by, first = "prefilled", page
    elif simplify:
        by, first = "simplify", simplify
    elif final:
        return "you", 0
    else:
        return "empty", 0
    return by, int(_squash(final) != _squash(first))


def save_job_text(
    conn: sqlite3.Connection,
    url: str,
    company: str | None,
    role: str | None,
    description: str | None,
) -> None:
    """Keep the longest job text seen for a URL."""
    if not url or not (description or "").strip():
        return
    conn.execute(
        "INSERT INTO job_texts(job_url, company, role, description, updated_at) VALUES(?, ?, ?, ?, ?) "
        "ON CONFLICT(job_url) DO UPDATE SET company = COALESCE(excluded.company, company), "
        "role = COALESCE(excluded.role, role), updated_at = excluded.updated_at, "
        "description = CASE WHEN length(excluded.description) > length(description) THEN excluded.description ELSE description END",
        (normalize_url(url), company, role, description.strip(), now_utc()),
    )


def job_text(conn: sqlite3.Connection, url: str) -> str:
    """The longest job text saved for a URL, or ""."""
    row = (
        conn.execute(
            "SELECT description FROM job_texts WHERE job_url = ?", (normalize_url(url),)
        ).fetchone()
        if url
        else None
    )
    return (row["description"] or "") if row else ""


FLAG_RANK = {"weak": 1, "form": 2, "strong": 3}


def save_eligibility(
    conn: sqlite3.Connection,
    url: str,
    company: str | None,
    role: str | None,
    flag: dict | None,
    recheck: bool = False,
) -> None:
    """Keep the clearest US-only sign seen for a job (a form is read step by step). recheck: the
    job's whole saved text was checked again (jobs eligibility), so its result replaces the old one."""
    if recheck and url:
        conn.execute(
            "UPDATE job_texts SET eligibility = ? WHERE job_url = ?",
            (json.dumps(flag) if flag else None, normalize_url(url)),
        )
        return
    if not url or not flag:
        return
    url = normalize_url(url)
    row = conn.execute("SELECT eligibility FROM job_texts WHERE job_url = ?", (url,)).fetchone()
    old = json.loads(row["eligibility"]) if row and row["eligibility"] else None
    if old and FLAG_RANK.get(old.get("level"), 0) >= FLAG_RANK.get(flag["level"], 0):
        return
    conn.execute(
        "INSERT INTO job_texts(job_url, company, role, description, updated_at, eligibility) VALUES(?, ?, ?, '', ?, ?) "
        "ON CONFLICT(job_url) DO UPDATE SET eligibility = excluded.eligibility",
        (url, company, role, now_utc(), json.dumps(flag)),
    )


def save_fields(conn: sqlite3.Connection, app: dict, fields: list[dict]) -> int:
    """Replace the application's field record. Returns how many fields were saved."""
    rows = []
    for f in fields or []:
        if not (f.get("label") or "").strip():
            continue
        by, changed = who_filled(f)
        rows.append(
            (
                app["id"],
                app["job_url"],
                f["label"].strip(),
                f.get("type"),
                int(bool(f.get("required"))),
                json.dumps(f.get("options") or []),
                f.get("max_len"),
                f.get("page"),
                f.get("simplify"),
                f.get("tool"),
                f.get("by") if f.get("tool") else None,
                f.get("final"),
                by,
                changed,
                now_utc(),
            )
        )
    if not rows:
        return 0
    conn.execute("DELETE FROM form_fields WHERE application_id = ?", (app["id"],))
    conn.executemany(
        "INSERT INTO form_fields(application_id, job_url, label, type, required, options, max_len, prefilled, "
        "simplify_value, tool_value, tool_source, final_value, filled_by, changed, created_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    return len(rows)


def summary(conn: sqlite3.Connection) -> dict:
    """{filled_by: (fields, changed)} over every recorded form, plus the number of forms."""
    out = {
        r["filled_by"]: (r["n"], r["changed"])
        for r in conn.execute(
            "SELECT filled_by, COUNT(*) n, SUM(changed) changed FROM form_fields GROUP BY filled_by"
        )
    }
    out["forms"] = conn.execute(
        "SELECT COUNT(DISTINCT application_id) FROM form_fields"
    ).fetchone()[0]
    return out


def export(conn: sqlite3.Connection, out: Path) -> int:
    """One JSON line per submitted form: the job and every field. Older applications, recorded
    before form recording existed, come from answer_log and answer_edits (the tracker's answers only). Returns the count."""
    n = 0
    with open(out, "w") as fh:
        apps = conn.execute(
            "SELECT a.id, a.company, a.role, a.job_url, a.applied_at, t.description FROM applications a "
            "LEFT JOIN job_texts t ON t.job_url = a.job_url WHERE a.job_url IN "
            "(SELECT job_url FROM form_fields UNION SELECT job_url FROM answer_log) ORDER BY a.applied_at"
        )
        for a in apps:
            fields = [
                dict(r)
                for r in conn.execute(
                    "SELECT label, type, required, options, max_len, prefilled, simplify_value, tool_value, tool_source, "
                    "final_value, filled_by, changed FROM form_fields WHERE application_id = ? ORDER BY id",
                    (a["id"],),
                )
            ]
            for f in fields:
                f["options"] = json.loads(f["options"] or "[]")
            kind = "full"
            # before the full record: the tracker's answers, and your edits where logged
            if not fields:
                kind = "tracker_only"
                edits = {
                    r["label"]: r["final_answer"]
                    for r in conn.execute(
                        "SELECT label, final_answer FROM answer_edits WHERE job_url = ?",
                        (a["job_url"],),
                    )
                }
                for r in conn.execute(
                    "SELECT label, answer, source FROM answer_log WHERE job_url = ?",
                    (a["job_url"],),
                ):
                    final = edits.get(r["label"])
                    fields.append(
                        {
                            "label": r["label"],
                            "tool_value": r["answer"],
                            "tool_source": r["source"],
                            "final_value": final,
                            "filled_by": "tracker",
                            "changed": None
                            if final is None
                            else int(_squash(final) != _squash(r["answer"])),
                        }
                    )
            fh.write(
                json.dumps(
                    {
                        "record": kind,
                        "application_id": a["id"],
                        "company": a["company"],
                        "role": a["role"],
                        "url": a["job_url"],
                        "applied_at": a["applied_at"],
                        "description": a["description"],
                        "fields": fields,
                    }
                )
                + "\n"
            )
            n += 1
    return n

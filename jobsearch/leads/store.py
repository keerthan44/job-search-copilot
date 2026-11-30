"""Reads and writes for the leads tables (db.py has the schema)."""

import hashlib
import json
from dataclasses import dataclass, field
from urllib.parse import urlparse

from ..timeutil import now_utc


@dataclass
class CompanyRecord:
    """A company as a source gives it (sources/*.py)."""

    source: str
    source_key: str
    name: str
    website: str | None = None
    source_url: str | None = None
    batch: str | None = None
    batch_date: str | None = None
    one_liner: str | None = None
    description: str | None = None
    team_size: int | None = None
    location: str | None = None
    tags: list = field(default_factory=list)
    is_hiring: bool = False


def domain_of(url: str | None) -> str | None:
    if not url:
        return None
    if "://" not in url:
        url = "https://" + url
    host = (urlparse(url).hostname or "").lower().removeprefix("www.")
    return host or None


def upsert_company(conn, rec: CompanyRecord) -> tuple[int, bool]:
    """(lead id, new?). Source fields are refreshed; our own fields are kept."""
    now = now_utc()
    row = conn.execute(
        "SELECT id FROM leads WHERE source = ? AND source_key = ?", (rec.source, rec.source_key)
    ).fetchone()
    vals = (
        rec.name,
        domain_of(rec.website),
        rec.website,
        rec.source_url,
        rec.batch,
        rec.batch_date,
        rec.one_liner,
        rec.description,
        rec.team_size,
        rec.location,
        json.dumps(rec.tags or []),
        int(bool(rec.is_hiring)),
    )
    if row:
        conn.execute(
            "UPDATE leads SET name=?, domain=?, website=?, source_url=?, batch=?, batch_date=?, one_liner=?, "
            "description=?, team_size=?, location=?, tags=?, is_hiring=?, updated_at=? WHERE id=?",
            (*vals, now, row["id"]),
        )
        return row["id"], False
    cur = conn.execute(
        "INSERT INTO leads(source, source_key, name, domain, website, source_url, batch, batch_date, "
        "one_liner, description, team_size, location, tags, is_hiring, first_seen, updated_at, yc) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (rec.source, rec.source_key, *vals, now, now, int(rec.source == "yc")),
    )
    return cur.lastrowid, True


def upsert_person(conn, lead_id: int, name: str, **fields) -> int:
    row = conn.execute(
        "SELECT id FROM lead_people WHERE lead_id = ? AND name = ?", (lead_id, name)
    ).fetchone()
    cols = {
        k: v
        for k, v in fields.items()
        if k in {"title", "bio", "linkedin", "twitter", "github", "site"}
    }
    if row:
        if cols:
            sets = ", ".join(f"{k} = COALESCE(?, {k})" for k in cols)
            conn.execute(f"UPDATE lead_people SET {sets} WHERE id = ?", (*cols.values(), row["id"]))
        return row["id"]
    status = "todo" if cols.get("linkedin") else "none"
    keys = ["lead_id", "name", "linkedin_status", *cols]
    cur = conn.execute(
        f"INSERT INTO lead_people({', '.join(keys)}) VALUES({', '.join('?' * len(keys))})",
        (lead_id, name, status, *cols.values()),
    )
    return cur.lastrowid


def add_contact(
    conn,
    lead_id: int,
    kind: str,
    value: str,
    source: str,
    source_url: str | None = None,
    label: str | None = None,
    person_id: int | None = None,
    confidence: float | None = None,
) -> bool:
    """True when it's new. A known contact keeps its first source but takes a higher confidence."""
    known = conn.execute(
        "SELECT 1 FROM lead_contacts WHERE lead_id=? AND kind=? AND value=?", (lead_id, kind, value)
    ).fetchone()
    conn.execute(
        "INSERT INTO lead_contacts(lead_id, person_id, kind, value, label, source, source_url, confidence, found_at) "
        "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(lead_id, kind, value) DO UPDATE SET "
        "confidence = MAX(COALESCE(confidence, 0), COALESCE(excluded.confidence, 0)), "
        "person_id = COALESCE(person_id, excluded.person_id), "
        "label = CASE WHEN label = 'founder' OR excluded.label = 'unverified' THEN label ELSE COALESCE(excluded.label, label) END",
        (lead_id, person_id, kind, value, label, source, source_url, confidence, now_utc()),
    )
    return not known


def replace_jobs(conn, lead_id: int, jobs: list[dict]) -> None:
    conn.execute("DELETE FROM lead_jobs WHERE lead_id = ?", (lead_id,))
    for j in jobs:
        conn.execute(
            "INSERT OR IGNORE INTO lead_jobs(lead_id, title, location, visa, salary, kind, url) VALUES(?,?,?,?,?,?,?)",
            (
                lead_id,
                j.get("title") or "",
                j.get("location"),
                j.get("visa"),
                j.get("salary"),
                j.get("kind"),
                j.get("url"),
            ),
        )


def lead(conn, lead_id: int) -> dict:
    return leads(conn, [lead_id])[0]


def leads(conn, ids: list[int]) -> list[dict]:
    """Several leads with their people, contacts, jobs and scores, in the order of `ids`. Five queries in
    all, not five per lead (the dashboard's 702 leads took 3,500 queries)."""
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    rows = {}
    for r in conn.execute(f"SELECT * FROM leads WHERE id IN ({marks})", ids):
        row = dict(r)
        for k in ("tags", "links", "news", "momentum"):
            row[k] = (
                json.loads(row[k]) if row.get(k) else ({} if k in ("links", "momentum") else [])
            )
        row["oss"] = json.loads(row["oss"]) if row.get("oss") else None
        row["last_round"] = json.loads(row["last_round"]) if row.get("last_round") else None
        row.update(people=[], contacts=[], jobs=[], scores={})
        rows[row["id"]] = row
    for r in conn.execute(f"SELECT * FROM lead_people WHERE lead_id IN ({marks}) ORDER BY id", ids):
        rows[r["lead_id"]]["people"].append(dict(r))
    for r in conn.execute(
        f"SELECT * FROM lead_contacts WHERE lead_id IN ({marks}) ORDER BY CASE label WHEN 'founder' THEN 0 "
        "WHEN 'person' THEN 1 WHEN 'generic' THEN 2 ELSE 3 END, confidence DESC, id",
        ids,
    ):
        rows[r["lead_id"]]["contacts"].append(dict(r))
    for r in conn.execute(f"SELECT * FROM lead_jobs WHERE lead_id IN ({marks}) ORDER BY id", ids):
        rows[r["lead_id"]]["jobs"].append(dict(r))
    for r in conn.execute(f"SELECT * FROM lead_scores WHERE lead_id IN ({marks})", ids):
        rows[r["lead_id"]]["scores"][r["param"]] = dict(r)
    return [rows[i] for i in ids]


def set_status(conn, lead_id: int, status: str, **cols) -> None:
    sets = ", ".join(["status = ?", "updated_at = ?", *(f"{k} = ?" for k in cols)])
    conn.execute(
        f"UPDATE leads SET {sets} WHERE id = ?", (status, now_utc(), *cols.values(), lead_id)
    )


def text_hash(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()[:16]


def mark_contacted(conn, address: str, when: str | None = None) -> list[int]:
    """Leads emailed at `address` (exact contact, or the company's own domain). Returns their ids."""
    address = (address or "").strip().lower()
    if "@" not in address:
        return []
    domain = address.split("@")[1]
    ids = {
        r["lead_id"]
        for r in conn.execute(
            "SELECT lead_id FROM lead_contacts WHERE kind='email' AND value = ?", (address,)
        )
    }
    ids |= {
        r["id"]
        for r in conn.execute(
            "SELECT id FROM leads WHERE domain = ? OR ? LIKE '%.' || domain", (domain, domain)
        )
    }
    when = when or now_utc()
    for i in ids:
        conn.execute(
            "UPDATE leads SET contacted_at = COALESCE(contacted_at, ?) WHERE id = ?", (when, i)
        )
    return sorted(ids)


def mark_lead_contacted(conn, lead_id: int | None, when: str | None = None) -> bool:
    """The lead an email written for it on /outreach went to, whatever the address (a
    founder's personal Gmail found by hand matches no contact or domain)."""
    if not lead_id:
        return False
    cur = conn.execute(
        "UPDATE leads SET contacted_at = COALESCE(contacted_at, ?) WHERE id = ?",
        (when or now_utc(), lead_id),
    )
    return cur.rowcount == 1


def mark_from_sent(conn) -> int:
    """Leads already emailed before they were fetched (outreach logged earlier). Returns how many."""
    n = 0
    for r in conn.execute(
        "SELECT address, MIN(sent_at) sent_at FROM sent_emails WHERE address IS NOT NULL GROUP BY address"
    ).fetchall():
        n += len([i for i in mark_contacted(conn, r["address"], r["sent_at"])])
    return n

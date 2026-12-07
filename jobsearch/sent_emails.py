"""Cold outreach emails: templates to insert in Gmail, logging a sent email, and follow-up reminders.

Used by the separate Outreach Email extension (email-extension/). Nothing here sends email: the
user inserts a template, clicks Send in Gmail, then presses Log on the sent message. Only that
press logs it. The one exception is Backdoor AI, which sends from the user's Gmail through the Gmail
API: its emails are picked up from Sent on their own (import_backdoor) and counted as one more
template, "Backdoor AI", in the A/B numbers. An outreach email isn't tied to an application; it's linked to one only when the
recipient's company domain matches one already in the tracker.
"""

import logging
import re
import threading
from datetime import UTC, datetime, timedelta
from email.utils import getaddresses
from zoneinfo import ZoneInfo

from . import db, matcher
from .digest import followup_lines, gmail_link
from .gmail import RETRIES, extract_body
from .sheet_tabs import BACKDOOR_TEMPLATE, OUTREACH_FOLLOWUPS
from .sheets import Links, rich_links, sheet_date_pattern
from .timeutil import now_utc
from .tracker import all_apps

log = logging.getLogger(__name__)

# A recipient at one of these says nothing about the company.
PERSONAL_DOMAINS = {
    "gmail",
    "googlemail",
    "outlook",
    "hotmail",
    "live",
    "yahoo",
    "icloud",
    "me",
    "proton",
    "protonmail",
    "aol",
    "zoho",
    "gmx",
    "yandex",
    "rediffmail",
}
_push_lock = threading.Lock()  # two quick clicks mustn't append the same row twice
SHEETS_EPOCH = datetime(1899, 12, 30)  # day 0 of a Sheets date serial


def templates(svc) -> dict:
    """The Email Templates rows, and the values the extension can't know for the placeholders."""
    return {"templates": svc.tabs.templates(), "my_name": svc.cfg.get("email.my_name", "Test User")}


# -- logging a sent email -------------------------------------------------------


def fetch_sent(gmail_api, message_id: str) -> dict:
    """{to, subject, body, sent_at, sent, thread_id} for one message."""
    msg = (
        gmail_api.users()
        .messages()
        .get(userId="me", id=message_id, format="full")
        .execute(num_retries=RETRIES)
    )
    headers = {h["name"].lower(): h["value"] for h in msg.get("payload", {}).get("headers", [])}
    sent_at = datetime.fromtimestamp(int(msg["internalDate"]) / 1000, UTC).isoformat(
        timespec="seconds"
    )
    return {
        "to": headers.get("to", ""),
        "cc": headers.get("cc", ""),
        "subject": headers.get("subject", ""),
        "body": extract_body(msg.get("payload", {})),
        "sent_at": sent_at,
        "sent": "SENT" in (msg.get("labelIds") or []),
        "thread_id": msg.get("threadId"),
    }


def company_domain(to: str) -> str | None:
    """The first recipient's company domain label (jane@soundwave.example -> soundwave), None for a personal address."""
    for _, addr in getaddresses([to]):
        labels = addr.rpartition("@")[2].lower().split(".")
        core = labels[-2] if len(labels) >= 2 else labels[0]
        if core and core not in PERSONAL_DOMAINS:
            return core
    return None


def recipient_name(to: str) -> str:
    people = getaddresses([to])
    return people[0][0].strip() if people else ""


MATCH_MIN_SCORE = 50  # below this the LLM's match isn't used; the popup's pick (if any) is
MATCH_SYSTEM = """You compare a cold outreach email someone sent with their email templates. Templates have
placeholders like {company}, {companyName}, {first_name}, {role}, {my_name}; the sent email has them filled
in, and the person may have edited, shortened or added to it. Say which template it was written from,
going by structure and wording, not by the company or name. Answer "none" if it wasn't written from any."""


def match_template(llm, subject: str, body: str, tpls: list[dict]) -> dict | None:
    """{template, score} from the local LLM: which Email Templates row the sent email came from
    (template None when none), or None when there are no templates or the LLM failed."""
    if not tpls or not (subject or body).strip():
        return None
    names = [t["name"] for t in tpls]
    schema = {
        "type": "object",
        "properties": {
            "template": {"type": "string", "enum": [*names, "none"]},
            "score": {"type": "integer", "minimum": 0, "maximum": 100},
        },
        "required": ["template", "score"],
    }
    listing = "\n\n".join(
        f"### {t['name']} ({t['kind']})\nSubject: {t['subject']}\n{t['body']}" for t in tpls
    )
    prompt = (
        f"TEMPLATES\n\n{listing}\n\nSENT EMAIL\nSubject: {subject}\n{body[:4000]}\n\n"
        "Which template is it from, and how sure are you (score 0-100)?"
    )
    try:
        out = llm.json(MATCH_SYSTEM, prompt, schema)
    except Exception:
        log.exception("template matching failed")
        return None
    name = out.get("template")
    return {"template": name if name in names else None, "score": int(out.get("score") or 0)}


def company_key(company: str | None, address: str | None) -> str:
    """One company however many people there were emailed: its name, else the work email's
    domain, else the address itself (a personal address with no company is its own)."""
    return (company or "").strip().lower() or company_domain(address or "") or (address or "")


def template_stats(conn) -> dict[str, dict]:
    """Template name -> {sent, responded, ghosted, waiting, companies} (the template_stats view, plus
    the unique companies emailed with it)."""
    out = {r["template"]: dict(r) for r in conn.execute("SELECT * FROM template_stats")}
    seen: dict[str, set] = {}
    for r in conn.execute(
        "SELECT COALESCE(template, '(no template)') t, company, address FROM sent_emails"
    ):
        seen.setdefault(r["t"], set()).add(company_key(r["company"], r["address"]))
    for t, st in out.items():
        st["companies"] = len(seen.get(t, ()))
    return out


def push_template_stats(svc) -> None:
    """Write the counts next to each row of the Email Templates tab (columns E onwards)."""
    try:
        svc.tabs.put_template_stats(template_stats(svc.conn))
    except BaseException:  # SystemExit when Google isn't set up yet
        log.exception("Email Templates stats write failed")


def first_address(to: str) -> str:
    """The first recipient's address, lower case: the person a Cold Outreach row is for."""
    people = [a for _, a in getaddresses([to]) if "@" in a]
    return people[0].strip().lower() if people else to.strip().lower()


def _time_cell(iso: str, tz: str, date_format: str) -> dict:
    """A real date-time cell in local time, in the sheet's date format plus hh:mm."""
    local = datetime.fromisoformat(iso).astimezone(ZoneInfo(tz)).replace(tzinfo=None)
    return {
        "userEnteredValue": {"numberValue": (local - SHEETS_EPOCH).total_seconds() / 86400},
        "userEnteredFormat": {
            "numberFormat": {
                "type": "DATE_TIME",
                "pattern": f"{sheet_date_pattern(date_format)} hh:mm",
            }
        },
    }


LINKEDIN_VIA = {"message": "message", "note": "connection note", "inmail": "InMail"}


def linkedin_cell(li: dict | None, tz: str, date_format: str) -> dict:
    """'https://www.linkedin.com/in/ana/ (connection note, 02-Dec-2026)', the URL linked: the
    profile is the cell's text so the row can be found again by it (SheetTabs.put_outreach)."""
    if not li:
        return {}  # {} clears it
    day = datetime.fromisoformat(li["send_at"]).astimezone(ZoneInfo(tz)).strftime(date_format)
    cell = rich_links(Links([(li["address"], li["address"])]))
    cell["userEnteredValue"]["stringValue"] += f" ({LINKEDIN_VIA.get(li['via'], 'message')}, {day})"
    cell["textFormatRuns"].append({"startIndex": len(li["address"]), "format": {}})
    return cell


def outreach_row(
    recs: list[dict],
    tz: str,
    date_format: str,
    gmail_account: int = 0,
    sequence: str = "",
    linkedin: dict | None = None,
    company: str = "",
) -> list[dict]:
    """One person's Cold Outreach row as CellData, from their logged emails (oldest first) and their
    sent LinkedIn message (an outreach_drafts row), either may be missing:
    Company | Email | LinkedIn | Status | Sent by | Link | Receiver responded? | Sequence |
    First interacted | Last interacted | Follow-up 1 … n. Status is SENT (draft_rows writes the
    unsent ones).

    `sequence` is where their follow-ups stand (outreach.sequence_text); `company` (typed in the
    tab) wins over the logged one. LinkedIn replies aren't watched, so a LinkedIn-only row leaves
    Receiver responded? empty rather than saying No."""
    text = lambda v: {"userEnteredValue": {"stringValue": v or ""}}
    times = [r["sent_at"] for r in recs] + ([linkedin["send_at"]] if linkedin else [])
    first_at, last_at = min(times), max(times)
    company = (
        company
        or next((r["company"] for r in reversed(recs) if r["company"]), "")
        or ((linkedin or {}).get("company") or "")
    )
    senders = {r.get("sender") or "me" for r in recs} or {"me"}
    sent_by = "Both" if len(senders) > 1 else ("Backdoor" if senders == {"backdoor"} else "You")
    cells = [
        text(company),
        text(recs[0]["address"] if recs else ""),
        linkedin_cell(linkedin, tz, date_format),
        text("SENT"),
        text(sent_by),
        rich_links(Links([("Open thread", gmail_link(recs[-1]["message_id"], gmail_account))]))
        if recs
        else text(""),
        text(("Yes" if any(r["replied"] for r in recs) else "No") if recs else ""),
        text(sequence),
        _time_cell(first_at, tz, date_format),
        _time_cell(last_at, tz, date_format),
    ]
    followups = recs[1:]
    cells += [
        _time_cell(followups[i]["sent_at"], tz, date_format)
        if i < len(followups)
        else {}  # {} clears it
        for i in range(OUTREACH_FOLLOWUPS)
    ]
    return cells


def _result(rec: dict, duplicate: bool, interaction: int) -> dict:
    return {
        "logged": True,
        "duplicate": duplicate,
        "message_id": rec["message_id"],
        "company": rec["company"],
        "name": rec["name"],
        "to": rec["recipient"],
        "address": rec["address"],
        "subject": rec["subject"],
        "template": rec["template"],
        "template_source": rec["template_source"],
        "sent_at": rec["sent_at"],
        "followup_due": rec["followup_due"],
        "interaction": interaction,
        "in_sheet": bool(rec["in_sheet"]),
        "sender": rec.get("sender") or "me",
    }


def _interaction(conn, rec: dict) -> int:
    """Which email to this person it is: 1 for the first."""
    return conn.execute(
        "SELECT COUNT(*) FROM sent_emails WHERE address = ? AND sent_at <= ?",
        (rec["address"], rec["sent_at"]),
    ).fetchone()[0]


def push_outreach(svc) -> int:
    """Rewrite the Cold Outreach row of every person with an email not yet in it (a failed write is
    retried on the next log), then the rows of /outreach drafts not sent yet. Returns the number of
    rows written."""
    with _push_lock:
        return _push_outreach(svc) + _push_unsent(svc)


DRAFTS_STATE = "outreach_sheet_unsent"  # {key: [address, linkedin, cells hash]} as last written


def unsent_rows(svc) -> dict[str, dict]:
    """The Cold Outreach rows for /outreach drafts not sent yet, one per person (a lead founder's
    email and LinkedIn drafts share one): {key: {address, linkedin, cells}}. Status is DRAFT,
    SCHEDULED or FAILED; Sequence says when or what went wrong.
    shortcut: a person who already has a sent row gets no draft row (the next sent one updates it);
    show their pending draft on the sent row if that matters."""
    from .outreach_send import clock, settings, zone

    conn = svc.conn
    drafts = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM outreach_drafts WHERE status IN ('draft', 'scheduled', 'sending', 'failed') "
            "ORDER BY id"
        )
    ]
    if not drafts:
        return {}
    emailed = {r[0] for r in conn.execute("SELECT DISTINCT address FROM sent_emails")}
    sent = [dict(r) for r in conn.execute("SELECT * FROM outreach_drafts WHERE status = 'sent'")]
    sent_li = {d["address"] for d in sent if d["channel"] == "linkedin"}
    sent_people = {d["person_id"] for d in sent if d["person_id"]}
    groups: dict[str, list[dict]] = {}
    for d in drafts:
        if d["address"] in (emailed if d["channel"] == "email" else sent_li):
            continue
        if d["person_id"] in sent_people:
            continue
        key = f"p{d['person_id']}" if d["person_id"] else f"{d['channel']}:{d['address']}"
        groups.setdefault(key, []).append(d)
    my_tz = ZoneInfo(svc.cfg.tz)
    text = lambda v: {"userEnteredValue": {"stringValue": v or ""}}
    out = {}
    for key, ds in groups.items():
        email = next((d["address"] for d in ds if d["channel"] == "email"), "")
        li = next((d["address"] for d in ds if d["channel"] == "linkedin"), "")
        notes = []
        for d in ds:
            what = "Email" if d["channel"] == "email" else "LinkedIn"
            if d["status"] == "failed":
                notes.append(f"{what} failed: {d['error'] or 'unknown'}")
            elif d["status"] in ("scheduled", "sending") and d["send_at"]:
                at = datetime.fromisoformat(d["send_at"])
                there = at.astimezone(ZoneInfo(settings(svc, d["channel"])["tz"]))
                mine = at.astimezone(my_tz)
                notes.append(
                    f"{what} {there:%a %d %b} {clock(there)} {zone(there)} ({clock(mine)} {zone(mine)})"
                )
            else:
                notes.append(f"{what} draft" + ("" if d["enabled"] else " (switched off)"))
        statuses = {d["status"] for d in ds}
        status = (
            "FAILED"
            if "failed" in statuses
            else "SCHEDULED"
            if statuses & {"scheduled", "sending"}
            else "DRAFT"
        )
        cells = [
            text(next((d["company"] for d in ds if d["company"]), "")),
            text(email),
            rich_links(Links([(li, li)])) if li else {},
            text(status),
            text(""),
            text(""),
            text(""),
            text("; ".join(notes)),
        ] + [{}] * (2 + OUTREACH_FOLLOWUPS)
        out[key] = {"address": email, "linkedin": li, "cells": cells}
    return out


def _unsent_state(rows: dict[str, dict]) -> dict[str, list]:
    import hashlib
    import json

    return {
        k: [
            r["address"],
            r["linkedin"],
            hashlib.sha1(json.dumps(r["cells"], sort_keys=True).encode()).hexdigest(),
        ]
        for k, r in rows.items()
    }


def unsent_changed(svc) -> bool:
    """Whether the draft rows differ from what was last written: no Sheets call when they don't."""
    import json

    with svc.lock:
        now = _unsent_state(unsent_rows(svc))
        was = json.loads(db.get_state(svc.conn, DRAFTS_STATE) or "{}")
    return now != was


def _push_unsent(svc) -> int:
    """Write the draft rows that changed and delete the ones whose drafts were sent or deleted
    (a sent one has already been turned into its SENT row by _push_outreach)."""
    import json

    with svc.lock:
        rows = unsent_rows(svc)
        was = json.loads(db.get_state(svc.conn, DRAFTS_STATE) or "{}")
    now, done = _unsent_state(rows), 0
    try:
        for key in [k for k in was if k not in now]:
            address, linkedin, _ = was[key]
            svc.tabs.drop_unsent_outreach(address, linkedin)
            del was[key]
        for key, r in rows.items():
            if was.get(key) == now[key]:
                continue
            old = was.get(key)
            if old and (old[0], old[1]) != (
                r["address"],
                r["linkedin"],
            ):  # the email or profile changed
                svc.tabs.drop_unsent_outreach(old[0], old[1])
            svc.tabs.put_outreach(r["address"], r["cells"], r["linkedin"] or None)
            was[key] = now[key]
            done += 1
    except BaseException:  # SystemExit when Google isn't set up yet
        log.exception("Cold Outreach draft rows: write failed; retried on the next check")
    with svc.lock:
        db.set_state(svc.conn, DRAFTS_STATE, json.dumps(was))
    return done


def linkedin_pairs(conn) -> tuple[dict[str, dict], list[dict]]:
    """Sent LinkedIn messages from /outreach: ({email address: message} for people who were also
    emailed, [messages to people who weren't]). Same person = an email draft for the same lead
    founder, or the same name at the same company.
    shortcut: matched by founder id or name + company; a person written up by hand under two
    spellings gets two rows. Add an explicit link on /outreach if that happens."""
    lis = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM outreach_drafts WHERE channel = 'linkedin' AND status = 'sent' ORDER BY id"
        )
    ]
    paired, alone = {}, []
    for li in lis:
        name, co = (li["name"] or "").lower(), (li["company"] or "").lower()
        row = (
            li["person_id"]
            and conn.execute(
                "SELECT d.address FROM outreach_drafts d JOIN sent_emails s ON s.address = d.address "
                "WHERE d.channel = 'email' AND d.person_id = ? ORDER BY d.id DESC LIMIT 1",
                (li["person_id"],),
            ).fetchone()
        ) or (
            name
            and conn.execute(
                "SELECT address FROM sent_emails WHERE lower(name) = ? AND lower(COALESCE(company, '')) = ? "
                "AND address IS NOT NULL ORDER BY id DESC LIMIT 1",
                (name, co),
            ).fetchone()
        )
        if row:
            paired[row[0]] = li
        else:
            alone.append(li)
    return paired, alone


def _push_outreach(svc) -> int:
    try:
        typed = svc.tabs.outreach_companies()  # read before a layout rewrite clears the tab
        if svc.tabs.outreach_layout_changed():
            with svc.lock:
                svc.conn.execute("UPDATE sent_emails SET in_sheet = 0")
                svc.conn.execute("UPDATE outreach_drafts SET in_sheet = 0")
                db.set_state(svc.conn, DRAFTS_STATE, "{}")  # the tab was cleared
    except BaseException:  # SystemExit when Google isn't set up yet
        log.exception("couldn't check the Cold Outreach header")
        return 0
    with svc.lock:
        addresses = [
            r[0]
            for r in svc.conn.execute(
                "SELECT DISTINCT address FROM sent_emails WHERE in_sheet = 0 AND address IS NOT NULL"
            )
        ]
        paired, alone = linkedin_pairs(svc.conn)
        addresses += [a for a, li in paired.items() if not li["in_sheet"] and a not in addresses]
        alone = [li for li in alone if not li["in_sheet"]]
    tz, fmt, account = (
        svc.cfg.tz,
        svc.cfg.get("sheet.date_format", "%Y-%m-%d"),
        svc.cfg.get("gmail.account_index", 0),
    )
    done = 0
    for address in addresses:
        with svc.lock:
            recs = [
                dict(r)
                for r in svc.conn.execute(
                    "SELECT * FROM sent_emails WHERE address = ? ORDER BY sent_at", (address,)
                )
            ]
            seq = svc.conn.execute(
                "SELECT * FROM outreach_sequences WHERE address = ?", (address,)
            ).fetchone()
        from .outreach import sequence_text

        li = paired.get(address)
        try:
            svc.tabs.put_outreach(
                address,
                outreach_row(
                    recs,
                    tz,
                    fmt,
                    account,
                    sequence_text(dict(seq) if seq else None),
                    li,
                    typed.get(address, ""),
                ),
                li and li["address"],
            )
        except BaseException:  # SystemExit when Google isn't set up yet
            log.exception("Cold Outreach write failed; row stays queued")
            return done
        with svc.lock:
            svc.conn.execute(
                "UPDATE sent_emails SET in_sheet = 1 WHERE address = ? AND id <= ?",
                (address, max(r["id"] for r in recs)),
            )
            if li:
                svc.conn.execute(
                    "UPDATE outreach_drafts SET in_sheet = 1 WHERE id = ?", (li["id"],)
                )
        done += 1
    for li in alone:  # messaged on LinkedIn only: Email stays empty
        try:
            svc.tabs.put_outreach(
                "", outreach_row([], tz, fmt, account, linkedin=li), li["address"]
            )
        except BaseException:
            log.exception("Cold Outreach write failed; LinkedIn row stays queued")
            return done
        with svc.lock:
            svc.conn.execute("UPDATE outreach_drafts SET in_sheet = 1 WHERE id = ?", (li["id"],))
        done += 1
    return done


def _check_replies(svc, address: str) -> None:
    """Mark the person's emails replied when anyone else wrote in one of their threads."""
    with svc.lock:
        threads = {
            r[0]
            for r in svc.conn.execute(
                "SELECT thread_id FROM sent_emails WHERE address = ? AND replied = 0 AND thread_id IS NOT NULL",
                (address,),
            )
        }
    for thread in threads:
        try:
            replied = has_reply(svc.gmail_api, thread)
        except Exception:
            log.exception("couldn't check thread %s for a reply", thread)
            continue
        if replied:
            with svc.lock:
                svc.conn.execute(
                    "UPDATE sent_emails SET replied = 1, in_sheet = 0 WHERE thread_id = ?",
                    (thread,),
                )


def refresh_replies(svc) -> int:
    """Look for replies from everyone who hasn't answered yet, and update their rows (nightly)."""
    with svc.lock:
        waiting = [
            r[0]
            for r in svc.conn.execute(
                "SELECT address FROM sent_emails WHERE address IS NOT NULL GROUP BY address HAVING MAX(replied) = 0"
            )
        ]
    for address in waiting:
        _check_replies(svc, address)
    written = push_outreach(svc)
    push_template_stats(svc)  # ghosted counts move with the date, so always
    return written


def log_sent(
    svc,
    message_id: str,
    company: str | None = None,
    name: str | None = None,
    template: str | None = None,
    sender: str = "me",
) -> dict:
    """Log one outreach email the user sent. A message logged before is returned as it was.

    `company` and `name` are what the extension shows (typed or read from the recipient); without
    them they come from the recipient's address and display name. `sender` is "backdoor" for an
    email Backdoor AI sent (import_backdoor): no template matching, it counts as "Backdoor AI".
    Raises ValueError for a message the user didn't send."""
    conn = svc.conn
    old = conn.execute("SELECT * FROM sent_emails WHERE message_id = ?", (message_id,)).fetchone()
    if old:
        return _result(dict(old), duplicate=True, interaction=_interaction(conn, dict(old)))

    msg = fetch_sent(svc.gmail_api, message_id)
    if not msg["sent"]:
        raise ValueError("this message isn't one you sent")
    domain = company_domain(msg["to"])
    company = (company or "").strip() or (domain.capitalize() if domain else "")
    name = (name or "").strip() or recipient_name(msg["to"])
    # Linked to an application only when the recipient works at a company already applied to.
    app = matcher.best_match(None, None, all_apps(conn), sender_domain=domain) if domain else None

    # Which template it was, from what was actually sent (the local LLM), for the A/B counts.
    picked, source, score = (template or None), ("popup" if template else None), None
    tpls = []
    if sender == "backdoor":  # it writes each email fresh: nothing to match
        picked, source = BACKDOOR_TEMPLATE, "backdoor"
    else:
        try:
            tpls = svc.tabs.templates()
        except BaseException:
            log.exception("couldn't read Email Templates to match the email")
    if tpls and (m := match_template(svc.llm, msg["subject"], msg["body"], tpls)) is not None:
        score = m["score"]
        if m["score"] >= MATCH_MIN_SCORE:
            picked, source = m["template"], "llm"
        elif not template:
            source = "llm"  # not sure enough to name one
    days = svc.cfg.get("email.followup_days", 7)
    due = (datetime.fromisoformat(msg["sent_at"]) + timedelta(days=days)).isoformat(
        timespec="seconds"
    )
    with svc.lock:
        conn.execute(
            "INSERT OR IGNORE INTO sent_emails(message_id, thread_id, application_id, company, name, recipient, address, "
            "subject, template, template_source, template_score, sent_at, followup_due, logged_at, sender) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                message_id,
                msg["thread_id"],
                app["id"] if app else None,
                company,
                name,
                msg["to"],
                first_address(msg["to"]),
                msg["subject"],
                picked,
                source,
                score,
                msg["sent_at"],
                due,
                now_utc(),
                sender,
            ),
        )
    _check_replies(svc, first_address(msg["to"]))
    try:  # an emailed startup leaves the leads dashboard; it stays in the DB
        from email.utils import getaddresses

        from .leads.store import mark_contacted

        for _, addr in getaddresses([msg["to"]]):
            mark_contacted(conn, addr, msg["sent_at"])
    except Exception:
        log.exception("couldn't mark the lead as contacted")
    push_outreach(svc)
    push_template_stats(svc)
    rec = dict(
        conn.execute("SELECT * FROM sent_emails WHERE message_id = ?", (message_id,)).fetchone()
    )
    return _result(rec, duplicate=False, interaction=_interaction(conn, rec))


# -- Backdoor AI ----------------------------------------------------------------

BACKDOOR_PROJECTS = ["511566560828"]  # Backdoor's Google Cloud project, from one of its emails
BACKDOOR_LOOKBACK_DAYS = 45  # how far back the first run looks
_API_RECEIVED = re.compile(r"from (\d+) .*by gmailapi\.google\.com", re.I)
_unknown_projects: set[str] = set()


def api_project(received: list[str]) -> str | None:
    """The Google Cloud project number of the app that sent the email through the Gmail API, from its
    Received header ("from 511566560828 named unknown by gmailapi.google.com with HTTPREST"); None
    for an email sent from Gmail itself."""
    for value in received:
        if m := _API_RECEIVED.search(value):
            return m.group(1)
    return None


def is_backdoor(received: list[str], projects: list[str]) -> bool:
    project = api_project(received)
    if project and project not in projects and project not in _unknown_projects:
        _unknown_projects.add(project)
        log.warning(
            "a sent email came through the Gmail API from project %s, which isn't in backdoor.api_projects; "
            "if Backdoor sent it, add the number there",
            project,
        )
    return project is not None and project in projects


def import_backdoor(svc) -> int:
    """Log the emails Backdoor AI sent from the user's Gmail since the last run; returns how many.
    Each is read as headers only first, and only Backdoor's are fetched in full and logged."""
    if not svc.cfg.get("backdoor.enabled", True):
        return 0
    projects = [str(p) for p in svc.cfg.get("backdoor.api_projects", BACKDOOR_PROJECTS)]
    after = db.get_state(svc.conn, "backdoor_after")
    after = (
        int(after) if after else int(datetime.now(UTC).timestamp()) - BACKDOOR_LOOKBACK_DAYS * 86400
    )
    ids, token = [], None
    while True:
        resp = (
            svc.gmail_api.users()
            .messages()
            .list(userId="me", q=f"in:sent after:{after}", pageToken=token, maxResults=500)
            .execute(num_retries=RETRIES)
        )
        ids += [m["id"] for m in resp.get("messages", [])]
        if not (token := resp.get("nextPageToken")):
            break
    with svc.lock:
        known = {r[0] for r in svc.conn.execute("SELECT message_id FROM sent_emails")}
    logged, newest = 0, after
    for msg_id in reversed(ids):  # oldest first, so follow-ups land after first emails
        if msg_id in known:
            continue
        meta = (
            svc.gmail_api.users()
            .messages()
            .get(userId="me", id=msg_id, format="metadata", metadataHeaders=["Received"])
            .execute(num_retries=RETRIES)
        )
        newest = max(newest, int(meta.get("internalDate", 0)) // 1000)
        received = [
            h["value"]
            for h in meta.get("payload", {}).get("headers", [])
            if h["name"].lower() == "received"
        ]
        if is_backdoor(received, projects):
            log_sent(svc, msg_id, sender="backdoor")
            logged += 1
    db.set_state(svc.conn, "backdoor_after", str(newest))
    return logged


# -- follow-ups -----------------------------------------------------------------


def due_followups(conn, now: str | None = None) -> list[dict]:
    """The latest logged email per thread, past its follow-up date, with no logged email after it.

    Replies are checked against Gmail by followup_text (has_reply); this also drops threads whose
    linked application got an email since."""
    rows = conn.execute(
        """SELECT s.* FROM sent_emails s
           WHERE s.followup_due <= ?
             AND NOT EXISTS (SELECT 1 FROM sent_emails l
                             WHERE l.sent_at > s.sent_at AND (l.thread_id = s.thread_id OR l.recipient = s.recipient))
             AND NOT EXISTS (SELECT 1 FROM outreach_sequences q WHERE q.address = s.address) -- drafted for you instead
             AND NOT EXISTS (SELECT 1 FROM email_events e
                             WHERE s.application_id IS NOT NULL AND e.application_id = s.application_id
                               AND e.received_at > s.sent_at)
           ORDER BY s.followup_due""",
        (now or now_utc(),),
    )
    return [dict(r) for r in rows]


def has_reply(gmail_api, thread_id: str | None) -> bool:
    """Whether anyone answered in the email's Gmail thread: a message there that isn't yours, a bounce
    or an out-of-office reply (outreach.classify)."""
    from .outreach import classify

    if not gmail_api or not thread_id:
        return False
    thread = (
        gmail_api.users()
        .threads()
        .get(
            userId="me",
            id=thread_id,
            format="metadata",
            metadataHeaders=["From", "Subject", "Auto-Submitted", "X-Autoreply"],
        )
        .execute(num_retries=RETRIES)
    )
    return any(classify(m) == "reply" for m in thread.get("messages", []))


def followup_text(conn, gmail_account: int = 0, now: str | None = None, gmail=None) -> str | None:
    """The follow-up part of the nightly Slack summary, or None when nothing is due.

    `gmail` returns the Gmail client; it's only called when something is due."""
    due = []
    for r in due_followups(conn, now):
        try:
            if gmail and has_reply(gmail(), r["thread_id"]):
                continue
        except Exception:
            log.exception("couldn't check the thread for a reply; listing it anyway")
        due.append(r)
    lines = followup_lines(due, gmail_account, now)
    return "\n".join(lines) if lines else None

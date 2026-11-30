"""First emails written on the /outreach page, sent spread over US mornings.

The user writes each email (to a lead's founder, or an address they found), and it's saved as a
Gmail draft too, so it can be read and edited in Gmail. "Send all unsent drafts" gives every draft
a time: weekdays 8-11 am US Eastern, at most `daily_cap` a day, 6-15 minutes apart. `tick` (every
background loop) sends the ones that are due with drafts.send, logs them like any first email
(sent_emails.log_sent, which also takes the lead off the leads dashboard) and starts follow-ups.

This is the only code that sends email, and it sends only these first emails, only after the user
pressed Send all. Follow-ups stay Gmail drafts the user sends.
"""

import logging
import random
import re
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from zoneinfo import ZoneInfo

from . import db
from .gmail import RETRIES
from .outreach import draft_exists, make_draft, raw_message, search_sent, start_sequence
from .timeutil import now_utc

log = logging.getLogger(__name__)

OPEN = ("draft", "scheduled", "failed")  # not sent yet
LATE_MINUTES = 30  # a slot missed by more than this (server off) moves to the next window
FAILS_TO_PAUSE = 3
LEFTOVER = re.compile(r"\{[A-Za-z_]+\}")
EMAIL = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+\.[A-Za-z]{2,}$")
DEFAULTS = {
    "tz": "America/New_York",
    "start": "08:00",
    "end": "11:00",
    "daily_cap": 15,
    "gap_minutes": [6, 15],
    "weekdays_only": True,
}


class DraftError(ValueError):
    """What's wrong with a draft, in words for the page, and the field it's about."""

    def __init__(self, message: str, field: str | None = None):
        super().__init__(message)
        self.field = field


def settings(svc) -> dict:
    return {**DEFAULTS, **(svc.cfg.get("outreach.send", {}) or {})}


def _gmail(svc):
    return svc.gmail_api


def _rows(conn, where: str = "1", args: tuple = ()) -> list[dict]:
    return [
        dict(r)
        for r in conn.execute(f"SELECT * FROM outreach_drafts WHERE {where} ORDER BY id", args)
    ]


# -- the send times ---------------------------------------------------------------------


def _hm(text: str) -> dtime:
    h, m = text.split(":")
    return dtime(int(h), int(m))


def plan_slots(
    n: int,
    now: datetime,
    s: dict,
    used: dict[date, int] | None = None,
    rng: random.Random | None = None,
) -> list[datetime]:
    """`n` send times (UTC) from `now` on: inside the daily window, at most daily_cap a day (minus
    `used`, what already went out that day), a random 6-15 minute gap between two."""
    rng = rng or random.Random()
    tz = ZoneInfo(s["tz"])
    lo, hi = s["gap_minutes"]
    cap, used = int(s["daily_cap"]), used or {}
    local = now.astimezone(tz)
    day, out = local.date(), []
    while len(out) < n:
        if not (s["weekdays_only"] and day.weekday() >= 5):
            start = datetime.combine(day, _hm(s["start"]), tz)
            end = datetime.combine(day, _hm(s["end"]), tz)
            t = max(start, local) + timedelta(minutes=rng.uniform(0, lo))
            room = cap - used.get(day, 0)
            while room > 0 and t < end and len(out) < n:
                out.append(t.astimezone(UTC).replace(microsecond=0))
                room -= 1
                t += timedelta(minutes=rng.uniform(lo, hi))
        day += timedelta(days=1)
        if day > local.date() + timedelta(days=366):  # a window that can't hold anything (cap 0)
            break
    return out


def sent_per_day(conn, s: dict) -> dict[date, int]:
    tz = ZoneInfo(s["tz"])
    out: dict[date, int] = {}
    for r in conn.execute(
        "SELECT send_at FROM outreach_drafts WHERE status = 'sent' AND send_at IS NOT NULL"
    ):
        d = datetime.fromisoformat(r["send_at"]).astimezone(tz).date()
        out[d] = out.get(d, 0) + 1
    return out


def plan_days(times: list[str], s: dict, my_tz: str) -> list[dict]:
    """Per day: {day: 'Mon 23 Nov', count, text: '15 emails, 8:04 am to 10:51 am ET (6:34 pm to 9:21 pm IST)'}."""
    tz, mine = ZoneInfo(s["tz"]), ZoneInfo(my_tz)
    days: dict[date, list[datetime]] = {}
    for t in times:
        dt = datetime.fromisoformat(t).astimezone(tz)
        days.setdefault(dt.date(), []).append(dt)
    out = []
    for d, ts in sorted(days.items()):
        a, b = min(ts), max(ts)
        am, bm = a.astimezone(mine), b.astimezone(mine)
        n = len(ts)
        out.append(
            {
                "day": f"{d:%a %d %b}",
                "count": n,
                "text": f"{n} email{'s' if n != 1 else ''}, {clock(a)} to {clock(b)} {zone(a)} "
                f"({clock(am)} to {clock(bm)} {zone(am)})",
            }
        )
    return out


def plan_text(times: list[str], s: dict, my_tz: str) -> str:
    """'Mon 23 Nov: 15 emails, 8:04 am to 10:51 am ET (6:34 pm to 9:21 pm IST); Tue 24 Nov: ...'."""
    return "; ".join(f"{d['day']}: {d['text']}" for d in plan_days(times, s, my_tz))


def clock(dt: datetime) -> str:
    return dt.strftime("%I:%M %p").lstrip("0").lower()


def zone(dt: datetime) -> str:
    name = dt.tzname() or ""
    return {"EST": "ET", "EDT": "ET", "PST": "PT", "PDT": "PT"}.get(name, name)


# -- drafts -----------------------------------------------------------------------------


def check(data: dict) -> dict:
    address = (data.get("address") or "").strip().lower()
    if not EMAIL.match(address):
        raise DraftError(
            f'Error: "{address or "To"}" is not a full email address, e.g. name@company.com.', "to"
        )
    subject, body = (data.get("subject") or "").strip(), (data.get("body") or "").strip()
    if not subject:
        raise DraftError("Error: the subject line is empty.", "subject")
    if not body:
        raise DraftError("Error: the email body is empty.", "body")
    left = sorted(set(LEFTOVER.findall(subject + "\n" + body)))
    if left:
        hint = {"{company}": "Company", "{first_name}": "Recipient first name"}
        named = [hint[t] for t in left if t in hint]
        fix = f"Fill in {' and '.join(named)} or remove " if named else "Replace or remove "
        raise DraftError(
            f"Error: the email still has {', '.join(left)}. {fix}{', '.join(left)}.",
            "company"
            if "{company}" in left
            else "first_name"
            if "{first_name}" in left
            else "body",
        )
    return {"address": address, "subject": subject, "body": body}


def save_draft(svc, data: dict) -> dict:
    """Create or update a draft (and its Gmail draft). Raises DraftError for a bad one, LookupError
    for an unknown id."""
    clean = check(data)
    lead_id, person_id = data.get("lead_id") or None, data.get("person_id") or None
    row = None
    if data.get("id"):
        with svc.lock:
            found = _rows(svc.conn, "id = ?", (data["id"],))
        if not found:
            raise LookupError("no such draft")
        row = found[0]
        if row["status"] not in OPEN:
            raise DraftError("This email has already gone out or was deleted in Gmail.")
    gmail = _gmail(svc)
    did = row and row["gmail_draft_id"]
    payload = {"message": {"raw": raw_message(clean["address"], clean["subject"], clean["body"])}}
    if did:
        try:
            gmail.users().drafts().update(userId="me", id=did, body={"id": did, **payload}).execute(
                num_retries=RETRIES
            )
        except Exception as e:
            if getattr(getattr(e, "resp", None), "status", None) != 404:
                raise
            did = None  # deleted in Gmail meanwhile: make a new one
    if not did:
        did = make_draft(gmail, clean["address"], clean["subject"], clean["body"])["id"]
    now = now_utc()
    vals = {
        **clean,
        "lead_id": lead_id,
        "person_id": person_id,
        "name": (data.get("name") or "").strip() or None,
        "company": (data.get("company") or "").strip() or None,
        "variant": data.get("variant") or None,
        "subject_pick": data.get("subject_pick") or None,
        "gmail_draft_id": did,
        "updated_at": now,
    }
    with svc.lock:
        if row:
            sets = ", ".join(f"{k} = ?" for k in vals)
            status = "draft" if row["status"] == "failed" else row["status"]
            svc.conn.execute(
                f"UPDATE outreach_drafts SET {sets}, status = ?, error = NULL WHERE id = ?",
                (*vals.values(), status, row["id"]),
            )
            rid = row["id"]
        else:
            vals["created_at"] = now
            cur = svc.conn.execute(
                f"INSERT INTO outreach_drafts({', '.join(vals)}) VALUES({', '.join('?' * len(vals))})",
                tuple(vals.values()),
            )
            rid = cur.lastrowid
        # an address found by hand is this lead's from now on (replies, Backdoor imports)
        if lead_id:
            from .leads.store import add_contact

            add_contact(
                svc.conn,
                lead_id,
                "email",
                clean["address"],
                "you",
                None,
                "founder" if person_id else "person",
                person_id,
                1.0,
            )
        return _rows(svc.conn, "id = ?", (rid,))[0]


def delete_draft(svc, draft_id: int) -> None:
    with svc.lock:
        found = _rows(svc.conn, "id = ?", (draft_id,))
    if not found:
        raise LookupError("no such draft")
    row = found[0]
    if row["status"] == "sent":
        raise DraftError("This email has already gone out.")
    if row["gmail_draft_id"]:
        try:
            _gmail(svc).users().drafts().delete(userId="me", id=row["gmail_draft_id"]).execute(
                num_retries=RETRIES
            )
        except Exception as e:
            if getattr(getattr(e, "resp", None), "status", None) != 404:
                raise
    with svc.lock:
        svc.conn.execute("DELETE FROM outreach_drafts WHERE id = ?", (draft_id,))


# -- Send all / Stop ----------------------------------------------------------------------


def schedule_all(svc, now: datetime | None = None, rng: random.Random | None = None) -> dict:
    """Every unsent draft gets a send time (the ones already scheduled get new ones too, so the
    queue stays in order). Returns {count, plan, first}."""
    now = now or datetime.now(UTC)
    s = settings(svc)
    with svc.lock:
        rows = _rows(svc.conn, f"status IN {OPEN}")
        times = [
            t.isoformat() for t in plan_slots(len(rows), now, s, sent_per_day(svc.conn, s), rng)
        ]
        for row, t in zip(rows, times):
            svc.conn.execute(
                "UPDATE outreach_drafts SET status = 'scheduled', send_at = ?, error = NULL, updated_at = ? "
                "WHERE id = ?",
                (t, now_utc(), row["id"]),
            )
        db.set_state(svc.conn, "outreach_send_paused", "")
        db.set_state(svc.conn, "outreach_send_fails", "0")
    return {
        "count": len(times),
        "plan": plan_text(times, s, svc.cfg.tz),
        "days": plan_days(times, s, svc.cfg.tz),
        "first": times[0] if times else None,
    }


def unschedule_all(svc) -> int:
    with svc.lock:
        cur = svc.conn.execute(
            "UPDATE outreach_drafts SET status = 'draft', send_at = NULL, updated_at = ? "
            "WHERE status = 'scheduled'",
            (now_utc(),),
        )
    return cur.rowcount


def paused(conn) -> str:
    return db.get_state(conn, "outreach_send_paused") or ""


# -- sending ----------------------------------------------------------------------------


def _logged(svc, row: dict, message_id: str) -> None:
    """A sent first email: logged like any other, the lead marked emailed, follow-ups started."""
    from .leads.store import mark_lead_contacted
    from .sent_emails import log_sent

    out = log_sent(svc, message_id, row["company"], row["name"], row["variant"])
    with svc.lock:
        mark_lead_contacted(svc.conn, row["lead_id"], out.get("sent_at"))
        svc.conn.execute(
            "UPDATE outreach_drafts SET status = 'sent', sent_message_id = ?, error = NULL, updated_at = ? "
            "WHERE id = ?",
            (message_id, now_utc(), row["id"]),
        )
        rec = svc.conn.execute(
            "SELECT * FROM sent_emails WHERE message_id = ?", (message_id,)
        ).fetchone()
    if rec:
        try:
            start_sequence(svc, dict(rec), row["variant"], row["subject_pick"])
        except Exception:
            log.exception("outreach send: couldn't start follow-ups for %s", row["address"])


def send_one(svc, row: dict) -> str:
    """'sent' | 'gone'. Raises when Gmail fails."""
    gmail = _gmail(svc)
    if not row["gmail_draft_id"] or not draft_exists(gmail, row["gmail_draft_id"]):
        # Deleted in Gmail, or sent from Gmail by hand: look for it in Sent.
        after = int(datetime.fromisoformat(row["created_at"]).timestamp()) - 60
        ids = search_sent(gmail, row["address"], after)
        if ids:
            _logged(svc, row, ids[0])
            return "sent"
        with svc.lock:
            svc.conn.execute(
                "UPDATE outreach_drafts SET status = 'gone', updated_at = ? WHERE id = ?",
                (now_utc(), row["id"]),
            )
        return "gone"
    resp = gmail.users().drafts().send(userId="me", body={"id": row["gmail_draft_id"]}).execute()
    _logged(svc, row, resp["id"])
    return "sent"


def tick(svc, now: datetime | None = None) -> dict:
    """Send what's due. A slot missed by over LATE_MINUTES (the server was off) moves the queue to
    the next window instead of everything going out at once, late."""
    now = now or datetime.now(UTC)
    done = {"sent": 0, "gone": 0, "failed": 0, "replanned": 0}
    with svc.lock:
        if paused(svc.conn):
            return done
        due = _rows(
            svc.conn, "status = 'scheduled' AND send_at <= ?", (now.isoformat(timespec="seconds"),)
        )
    if not due:
        return done
    late = now - timedelta(minutes=LATE_MINUTES)
    if any(datetime.fromisoformat(r["send_at"]) < late for r in due):
        done["replanned"] = schedule_all(svc, now)["count"]
        with svc.lock:
            due = _rows(
                svc.conn,
                "status = 'scheduled' AND send_at <= ?",
                (now.isoformat(timespec="seconds"),),
            )
    for row in due[:1]:  # one per tick: the gaps stay real even after a pause
        try:
            done[send_one(svc, row)] += 1
            with svc.lock:
                db.set_state(svc.conn, "outreach_send_fails", "0")
        except Exception as e:
            log.exception("outreach send failed for %s", row["address"])
            done["failed"] += 1
            with svc.lock:
                svc.conn.execute(
                    "UPDATE outreach_drafts SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
                    (f"{type(e).__name__}: {e}"[:300], now_utc(), row["id"]),
                )
                fails = int(db.get_state(svc.conn, "outreach_send_fails") or 0) + 1
                db.set_state(svc.conn, "outreach_send_fails", str(fails))
                if fails >= FAILS_TO_PAUSE:
                    db.set_state(svc.conn, "outreach_send_paused", now_utc())
            _post(
                svc,
                f"Couldn't send the email to {row['address']}: {type(e).__name__}."
                + (
                    f" {FAILS_TO_PAUSE} failures in a row, so sending is paused; press Send all on /outreach to "
                    "start again."
                    if fails >= FAILS_TO_PAUSE
                    else " The rest go on."
                ),
            )
    if done["sent"]:
        _day_summary(svc, now)
    return done


def _post(svc, text: str) -> None:
    try:
        svc.outreach_notifier.post(text)
    except Exception:
        log.exception("outreach send: Slack post failed")


def _day_summary(svc, now: datetime) -> None:
    """One Slack line once a day's last scheduled email has gone out."""
    s = settings(svc)
    tz = ZoneInfo(s["tz"])
    today = now.astimezone(tz).date()
    with svc.lock:
        left = _rows(svc.conn, "status = 'scheduled'")
        if any(datetime.fromisoformat(r["send_at"]).astimezone(tz).date() == today for r in left):
            return
        if db.get_state(svc.conn, "outreach_send_summary") == today.isoformat():
            return
        db.set_state(svc.conn, "outreach_send_summary", today.isoformat())
        sent = sent_per_day(svc.conn, s).get(today, 0)
    text = f"Sent {sent} first email{'s' if sent != 1 else ''} today."
    if left:
        nxt = min(datetime.fromisoformat(r["send_at"]) for r in left)
        mine = nxt.astimezone(ZoneInfo(svc.cfg.tz))
        text += (
            f" {len(left)} scheduled, next {nxt.astimezone(tz):%a} {clock(nxt.astimezone(tz))} {zone(nxt.astimezone(tz))}"
            f" ({clock(mine)} {zone(mine)})."
        )
    else:
        text += " Nothing left in the queue."
    _post(svc, text)


# -- the page's data ----------------------------------------------------------------------


def page_data(svc) -> dict:
    from .leads.dashboard import visible
    from .outreach import popup_data, versions
    from .sent_emails import templates

    out = {
        "drafts": [],
        "versions": [],
        "subjects": [],
        "my_name": svc.cfg.get("email.my_name", ""),
        "leads": [],
        "paused": "",
        "window": settings(svc),
        "my_tz": svc.cfg.tz,
        "templates_error": None,
    }
    try:
        t = templates(svc)
        out["my_name"] = t["my_name"]
        out["versions"] = [
            {"name": v["name"], "subject": v.get("subject") or "", "body": v.get("body") or ""}
            for v in versions(t["templates"])
        ]
        pd = popup_data(svc)
        out["variant"], out["subjects"] = pd["variant"], pd["subjects"]
    except BaseException as e:  # SystemExit when Google isn't set up yet
        log.exception("outreach page: couldn't read Email Templates")
        out["templates_error"] = type(e).__name__
    with svc.lock:
        out["drafts"] = _rows(
            svc.conn,
            "status != 'sent' OR updated_at >= ?",
            ((datetime.now(UTC) - timedelta(days=7)).isoformat(timespec="seconds"),),
        )
        out["paused"] = paused(svc.conn)
        for co in visible(svc.conn):
            emails = [c for c in co["contacts"] if c["kind"] == "email"]
            out["leads"].append(
                {
                    "id": co["id"],
                    "name": co["name"],
                    "domain": co.get("domain"),
                    "website": co.get("website"),
                    "founders": [
                        {
                            "id": p["id"],
                            "name": p["name"],
                            "title": p.get("title"),
                            "email": next(
                                (
                                    c["value"]
                                    for c in emails
                                    if c.get("person_id") == p["id"] and c["label"] != "unverified"
                                ),
                                None,
                            )
                            or next(
                                (c["value"] for c in emails if c.get("person_id") == p["id"]), None
                            ),
                        }
                        for p in co["people"]
                    ],
                    "email": next((c["value"] for c in emails if c["label"] != "unverified"), None)
                    or (emails[0]["value"] if emails else None),
                }
            )
    return out


def lead_drafts(conn) -> dict[int, dict]:
    """lead id -> its open draft (for the leads dashboard's "Draft saved" note)."""
    return {
        r["lead_id"]: {"status": r["status"], "send_at": r["send_at"], "id": r["id"]}
        for r in conn.execute(
            f"SELECT * FROM outreach_drafts WHERE lead_id IS NOT NULL AND status IN {OPEN} ORDER BY id"
        )
    }

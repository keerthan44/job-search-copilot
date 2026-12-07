"""First emails written on the /outreach page, sent spread over US mornings.

The user writes each email (to a lead's founder, or an address they found), and it's saved as a
Gmail draft too, so it can be read and edited in Gmail. "Send all unsent drafts" gives every draft
a time: weekdays 8-11 am US Eastern, at most `daily_cap` a day, 6-15 minutes apart. `tick` (every
background loop) sends the ones that are due with drafts.send, logs them like any first email
(sent_emails.log_sent, which also takes the lead off the leads dashboard) and starts follow-ups.

This is the only code that sends email, and it sends only these first emails, only after the user
pressed Send all. Follow-ups stay Gmail drafts the user sends.

LinkedIn drafts (channel 'linkedin', address = the profile URL, no subject) are first messages only:
no follow-ups, no reply watching. Send all schedules them in the same window with their own cap
(`outreach.linkedin_send`); the extension asks for the due one with the founder-profile jobs
(`next_linkedin`), sends it from the user's Chrome (free message, else connection note, else InMail)
and reports back (`linkedin_result`). Each channel has an on/off switch, and so does each draft: a
draft goes out only when both are on.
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
LINKEDIN = re.compile(
    r"^(?:https?://)?(?:[a-z]{2,3}\.)?linkedin\.com/in/([^/?#\s]+)/?(?:[?#]\S*)?$", re.I
)
CHANNELS = ("email", "linkedin")
SENDING_STALE = timedelta(minutes=30)  # a LinkedIn send handed out and never answered
NO_ANSWER = "No answer from the extension"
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


def settings(svc, channel: str = "email") -> dict:
    s = {**DEFAULTS, **(svc.cfg.get("outreach.send", {}) or {})}
    if channel == "linkedin":  # same window, its own cap (outreach.linkedin_send overrides)
        s.update(svc.cfg.get("outreach.linkedin_send", {}) or {})
    return s


def channel_on(conn, channel: str) -> bool:
    return db.get_state(conn, f"outreach_{channel}_on") != "0"


def set_channel(svc, channel: str, on: bool) -> dict:
    if channel not in CHANNELS:
        raise DraftError(f"Unknown channel {channel!r}.")
    with svc.lock:
        db.set_state(svc.conn, f"outreach_{channel}_on", "1" if on else "0")
        if on and channel == "linkedin":
            db.set_state(svc.conn, "outreach_linkedin_fails", "0")
    return switches(svc)


def switches(svc) -> dict:
    with svc.lock:
        return {c: channel_on(svc.conn, c) for c in CHANNELS}


def set_enabled(svc, draft_id: int, on: bool) -> dict:
    with svc.lock:
        cur = svc.conn.execute(
            "UPDATE outreach_drafts SET enabled = ?, updated_at = ? WHERE id = ?",
            (1 if on else 0, now_utc(), draft_id),
        )
        if not cur.rowcount:
            raise LookupError("no such draft")
        return _rows(svc.conn, "id = ?", (draft_id,))[0]


# a draft that may go out now: its own switch and its channel's are on
SENDABLE = "enabled = 1 AND channel = ?"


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


def sent_per_day(conn, s: dict, channel: str = "email") -> dict[date, int]:
    tz = ZoneInfo(s["tz"])
    out: dict[date, int] = {}
    for r in conn.execute(
        "SELECT send_at FROM outreach_drafts WHERE status = 'sent' AND send_at IS NOT NULL AND channel = ?",
        (channel,),
    ):
        d = datetime.fromisoformat(r["send_at"]).astimezone(tz).date()
        out[d] = out.get(d, 0) + 1
    return out


def plan_days(times: list[str], s: dict, my_tz: str, noun: str = "email") -> list[dict]:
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
                "text": f"{n} {noun}{'s' if n != 1 else ''}, {clock(a)} to {clock(b)} {zone(a)} "
                f"({clock(am)} to {clock(bm)} {zone(am)})",
            }
        )
    return out


def plan_text(times: list[str], s: dict, my_tz: str, noun: str = "email") -> str:
    """'Mon 23 Nov: 15 emails, 8:04 am to 10:51 am ET (6:34 pm to 9:21 pm IST); Tue 24 Nov: ...'."""
    return "; ".join(f"{d['day']}: {d['text']}" for d in plan_days(times, s, my_tz, noun))


def clock(dt: datetime) -> str:
    return dt.strftime("%I:%M %p").lstrip("0").lower()


def zone(dt: datetime) -> str:
    name = dt.tzname() or ""
    return {"EST": "ET", "EDT": "ET", "PST": "PT", "PDT": "PT"}.get(name, name)


# -- drafts -----------------------------------------------------------------------------


def check(data: dict) -> dict:
    if (data.get("channel") or "email") == "linkedin":
        m = LINKEDIN.match((data.get("address") or "").strip())
        if not m:
            raise DraftError(
                f'Error: "{data.get("address") or "To"}" is not a LinkedIn profile link, e.g. '
                "https://www.linkedin.com/in/their-name/.",
                "to",
            )
        body = (data.get("body") or "").strip()
        if not body:
            raise DraftError("Error: the message is empty.", "body")
        _no_leftovers("", body)
        return {
            "address": f"https://www.linkedin.com/in/{m.group(1)}/",
            "subject": "",
            "body": body,
            "channel": "linkedin",
        }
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
    _no_leftovers(subject, body)
    return {"address": address, "subject": subject, "body": body, "channel": "email"}


def _no_leftovers(subject: str, body: str) -> None:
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
            raise DraftError("This message has already gone out or was deleted in Gmail.")
        if row["channel"] != clean["channel"]:
            raise DraftError("A draft can't change channel. Delete it and write a new one.")
    did = clean["channel"] == "email" and _gmail_draft(svc, row, clean)
    now = now_utc()
    vals = {
        **clean,
        "lead_id": lead_id,
        "person_id": person_id,
        "name": (data.get("name") or "").strip() or None,
        "company": (data.get("company") or "").strip() or None,
        "variant": data.get("variant") or None,
        "subject_pick": data.get("subject_pick") or None,
        "gmail_draft_id": did or None,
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
        if (
            person_id and clean["channel"] == "linkedin"
        ):  # a profile found by hand is theirs from now on
            svc.conn.execute(
                "UPDATE lead_people SET linkedin = ? WHERE id = ? AND COALESCE(linkedin, '') = ''",
                (clean["address"], person_id),
            )
        # an address found by hand is this lead's from now on (replies, Backdoor imports)
        if lead_id and clean["channel"] == "email":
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


def _gmail_draft(svc, row: dict | None, clean: dict) -> str:
    """The Gmail draft's id, updated (or made, if it's new or was deleted in Gmail)."""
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
    return did or make_draft(gmail, clean["address"], clean["subject"], clean["body"])["id"]


def delete_draft(svc, draft_id: int) -> None:
    with svc.lock:
        found = _rows(svc.conn, "id = ?", (draft_id,))
    if not found:
        raise LookupError("no such draft")
    row = found[0]
    if row["status"] in ("sent", "sending"):
        raise DraftError("This message has already gone out.")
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


NOUN = {"email": "email", "linkedin": "LinkedIn message"}


def _schedule(
    svc, channel: str, now: datetime, rng: random.Random | None, replan: bool = False
) -> list[str]:
    """Send times for the channel's unsent drafts whose switch is on (already scheduled ones get new
    ones too, so the queue stays in order). Caller holds the lock. None while the channel is off.

    `replan` (a missed slot): only re-time what's already scheduled. A failed draft (one that may
    have gone out on LinkedIn, or had no credits) or a new one waits for the user's Send all."""
    if not channel_on(svc.conn, channel):
        return []
    s = settings(svc, channel)
    which = "status = 'scheduled'" if replan else f"status IN {OPEN}"
    rows = _rows(svc.conn, f"{which} AND {SENDABLE}", (channel,))
    used = sent_per_day(svc.conn, s, channel)
    times = [t.isoformat() for t in plan_slots(len(rows), now, s, used, rng)]
    for row, t in zip(rows, times):
        svc.conn.execute(
            "UPDATE outreach_drafts SET status = 'scheduled', send_at = ?, error = NULL, updated_at = ? "
            "WHERE id = ?",
            (t, now_utc(), row["id"]),
        )
    return times


def schedule_all(svc, now: datetime | None = None, rng: random.Random | None = None) -> dict:
    """Every unsent draft that may go out (its switch and its channel's are on) gets a send time,
    each channel with its own daily cap. Returns {count, plan, days, first}."""
    now = now or datetime.now(UTC)
    with svc.lock:
        planned = {c: _schedule(svc, c, now, rng) for c in CHANNELS}
        db.set_state(svc.conn, "outreach_send_paused", "")
        db.set_state(svc.conn, "outreach_send_fails", "0")
    days, texts = [], []
    for c, times in planned.items():
        s = settings(svc, c)
        days += plan_days(times, s, svc.cfg.tz, NOUN[c])
        if times:
            texts.append(plan_text(times, s, svc.cfg.tz, NOUN[c]))
    every = sorted(t for times in planned.values() for t in times)
    return {
        "count": len(every),
        "plan": "; ".join(texts),
        "days": days,
        "first": every[0] if every else None,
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
    due_now = "status = 'scheduled' AND send_at <= ? AND " + SENDABLE
    args = (now.isoformat(timespec="seconds"), "email")
    with svc.lock:
        if paused(svc.conn) or not channel_on(svc.conn, "email"):
            return done
        due = _rows(svc.conn, due_now, args)
    if not due:
        return done
    late = now - timedelta(minutes=LATE_MINUTES)
    if any(datetime.fromisoformat(r["send_at"]) < late for r in due):
        with svc.lock:
            done["replanned"] = len(_schedule(svc, "email", now, None, replan=True))
            due = _rows(svc.conn, due_now, args)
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
        left = _rows(svc.conn, "status = 'scheduled' AND channel = 'email'")
        if any(datetime.fromisoformat(r["send_at"]).astimezone(tz).date() == today for r in left):
            return
        if db.get_state(svc.conn, "outreach_send_summary") == today.isoformat():
            return
        db.set_state(svc.conn, "outreach_send_summary", today.isoformat())
        sent = sent_per_day(svc.conn, s, "email").get(today, 0)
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


# -- LinkedIn: sent by the extension -------------------------------------------------------

NOTE_MAX = 300  # LinkedIn's connection-note limit on Premium (the page's maxlength wins if lower)


def next_linkedin(svc, now: datetime | None = None) -> tuple[dict | None, int | None]:
    """(job, wait_s): the due LinkedIn message for the extension, marked 'sending', or None and the
    seconds until the next one is due (None if nothing is scheduled)."""
    now = now or datetime.now(UTC)
    iso = now.isoformat(timespec="seconds")
    with svc.lock:
        # handed out and never answered: it may have gone out, so it's never handed out again by itself
        svc.conn.execute(
            "UPDATE outreach_drafts SET status = 'failed', error = ?, updated_at = ? "
            "WHERE channel = 'linkedin' AND status = 'sending' AND updated_at < ?",
            (
                NO_ANSWER + ". Check the profile on LinkedIn before sending again",
                iso,
                (now - SENDING_STALE).isoformat(timespec="seconds"),
            ),
        )
        if not channel_on(svc.conn, "linkedin"):
            return None, None
        where = "status = 'scheduled' AND send_at <= ? AND " + SENDABLE
        due = _rows(svc.conn, where, (iso, "linkedin"))
        late = now - timedelta(minutes=LATE_MINUTES)
        if any(datetime.fromisoformat(r["send_at"]) < late for r in due):
            _schedule(
                svc, "linkedin", now, None, replan=True
            )  # Chrome or the server was off: no late burst
            due = _rows(svc.conn, where, (iso, "linkedin"))
        if not due:
            nxt = svc.conn.execute(
                "SELECT MIN(send_at) FROM outreach_drafts WHERE status = 'scheduled' AND "
                + SENDABLE,
                ("linkedin",),
            ).fetchone()[0]
            wait = (datetime.fromisoformat(nxt) - now).total_seconds() if nxt else None
            return None, max(60, int(wait)) if wait is not None else None
        row = due[0]
        svc.conn.execute(
            "UPDATE outreach_drafts SET status = 'sending', updated_at = ? WHERE id = ?",
            (iso, row["id"]),
        )
    return {
        "draft_id": row["id"],
        "person_id": row["person_id"],
        "url": row["address"],
        "text": row["body"],
        "name": row["name"] or "",
        "company": row["company"] or "",
        "site": "linkedin",
        "mode": "message",
        "note_max": NOTE_MAX,
    }, None


VIA = {"message": "message", "note": "connection note", "inmail": "InMail"}


def linkedin_result(svc, draft_id: int, data: dict) -> dict:
    """What the extension did: {ok, via: message|note|inmail, error}. Sent: the lead is marked
    contacted and a Cold Outreach row is written. FAILS_TO_PAUSE failures in a row switch LinkedIn off."""
    with svc.lock:
        # also a send that answers after the 30-min cut-off: it went out, so it counts as sent
        found = _rows(
            svc.conn,
            "id = ? AND (status = 'sending' OR (status = 'failed' AND error LIKE ?))",
            (draft_id, NO_ANSWER + "%"),
        )
        if not found:
            return {"ok": False, "error": "not waiting for this draft"}
        row = found[0]
        if not data.get("ok") and row["status"] == "failed":
            return {"ok": True, "status": "failed"}  # already failed at the cut-off: counted once
        if not data.get("ok"):
            err = (data.get("error") or "LinkedIn page didn't work as expected")[:300]
            svc.conn.execute(
                "UPDATE outreach_drafts SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
                (err, now_utc(), draft_id),
            )
            fails = int(db.get_state(svc.conn, "outreach_linkedin_fails") or 0) + 1
            db.set_state(svc.conn, "outreach_linkedin_fails", str(fails))
            if fails >= FAILS_TO_PAUSE:
                db.set_state(svc.conn, "outreach_linkedin_on", "0")
        else:
            via = data.get("via") if data.get("via") in VIA else "message"
            sent_at = now_utc()
            svc.conn.execute(
                "UPDATE outreach_drafts SET status = 'sent', via = ?, send_at = ?, error = NULL, "
                "updated_at = ? WHERE id = ?",
                (via, sent_at, sent_at, draft_id),
            )
            db.set_state(svc.conn, "outreach_linkedin_fails", "0")
            from .leads.store import mark_lead_contacted

            mark_lead_contacted(svc.conn, row["lead_id"], sent_at)
    who = row["name"] or row["address"]
    if not data.get("ok"):
        _post(
            svc,
            f"Couldn't send the LinkedIn message to {who}: {err}."
            + (
                f" {FAILS_TO_PAUSE} failures in a row, so LinkedIn sending is switched off; switch it on "
                "again on /outreach."
                if fails >= FAILS_TO_PAUSE
                else ""
            ),
        )
        return {"ok": True, "status": "failed"}
    from .sent_emails import push_outreach

    try:  # the person's Cold Outreach row gains the LinkedIn column (one row per person)
        push_outreach(svc)
    except Exception:
        log.exception("Cold Outreach write failed after the LinkedIn message to %s", who)
    return {"ok": True, "status": "sent"}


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
        "switches": switches(svc),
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
                            "linkedin": p.get("linkedin") or None,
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


def person_drafts(conn) -> dict[int, list[dict]]:
    """lead id -> its open drafts, one per person and channel (the leads page's per-founder buttons)."""
    out: dict[int, list[dict]] = {}
    for r in conn.execute(
        f"SELECT * FROM outreach_drafts WHERE lead_id IS NOT NULL AND status IN {OPEN} ORDER BY id"
    ):
        d = {k: r[k] for k in ("id", "person_id", "channel", "status", "send_at")}
        if not d["person_id"]:  # written by hand: whose is it, by their email or profile
            hit = conn.execute(
                "SELECT person_id FROM lead_contacts WHERE lead_id = ? AND kind = 'email' "
                "AND lower(value) = lower(?) AND person_id IS NOT NULL",
                (r["lead_id"], r["address"]),
            ).fetchone() or next(
                (
                    (p["id"],)
                    for p in conn.execute(
                        "SELECT id, linkedin FROM lead_people WHERE lead_id = ?", (r["lead_id"],)
                    )
                    if p["linkedin"] and _slug(p["linkedin"]) == _slug(r["address"])
                ),
                None,
            )
            d["person_id"] = hit[0] if hit else None
        out.setdefault(r["lead_id"], []).append(d)
    return out


def _slug(url: str) -> str:
    m = LINKEDIN.match((url or "").strip())
    return m.group(1).lower() if m else ""


def lead_drafts(conn) -> dict[int, dict]:
    """lead id -> its open draft (for the leads dashboard's "Draft saved" note)."""
    return {
        r["lead_id"]: {"status": r["status"], "send_at": r["send_at"], "id": r["id"]}
        for r in conn.execute(
            f"SELECT * FROM outreach_drafts WHERE lead_id IS NOT NULL AND status IN {OPEN} ORDER BY id"
        )
    }

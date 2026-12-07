"""Cold outreach follow-ups: the first email's A/B version and subject, then follow-ups as Gmail drafts.

The flow:
1. The Outreach popup inserts a first-email version (the one sent least, for an even A/B) and the
   subject the user picks from the Subjects tab. The user types the company where {company} is, and
   presses Send in Gmail. The popup tells the tracker what it inserted (record_insert).
2. Each email check, match_inserts finds that email in Sent, logs it (sent_emails.log_sent) and starts
   the person's sequence: follow-ups 1-3 in the same thread on business days 4, 10 and 15, then a fresh
   thread with a new subject 38 days after follow-up 3 (about 2 months in), then nothing more.
3. When a step is due, Qwen writes it from the follow-up templates and the whole thread, and it's saved
   as a Gmail DRAFT, with a message in the outreach Slack channel. The user reads it and sends it, or
   deletes the draft, which stops that person's follow-ups.
4. A reply stops the follow-ups and is posted to the channel with a Resume button; only that button
   restarts them. A bounce ends them. An out-of-office reply only moves the next one back.

Nothing here sends email: the Gmail API is only asked to create drafts (users.drafts.create).
"""

import base64
import json
import logging
import re
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage
from zoneinfo import ZoneInfo

from . import db
from .config import ROOT
from .digest import gmail_link
from .gmail import RETRIES, extract_body
from .sheet_tabs import FOLLOWUP_SEEDS
from .slack import button, section
from .timeutil import add_business_days, local_date, now_utc

log = logging.getLogger(__name__)

STEPS = [
    4,
    10,
    15,
]  # business days after the first email: follow-ups 1, 2 and 3 (founder-persona review)
FRESH_AFTER_DAYS = 38  # after follow-up 3: the fresh thread, about 2 months after the first email
FRESH, DONE = 4, 5  # step numbers after the follow-ups
INSERT_MATCH_DAYS = 3  # an inserted email not seen in Sent by then is forgotten
START_WINDOW_DAYS = 14  # a first email logged by hand starts follow-ups only if this recent
WATCH_DONE_DAYS = 30  # replies are still looked for this long after the last step
COMPANY_TOKEN = re.compile(r"\{(?:company|companyName)\}")
PLACEHOLDER = re.compile(r"\{(company|companyName|first_name|role|my_name)\}")
BOUNCE_FROM = re.compile(r"mailer-daemon|postmaster", re.I)
BOUNCE_SUBJECT = re.compile(
    r"delivery status notification|undeliver|delivery (has )?failed|failure notice|returned mail|"
    r"address not found|message not delivered",
    re.I,
)
OOO_SUBJECT = re.compile(
    r"^\s*(automatic reply|auto[- ]?reply|autoreply|out of (the )?office|ooo\b|away from)", re.I
)
URL = re.compile(r"https?://\S+|www\.\S+", re.I)


def step_label(step: int) -> str:
    return f"Follow-up {step} of 3" if step <= 3 else "Fresh thread"


def cfg_steps(svc) -> list[int]:
    return list(svc.cfg.get("outreach.steps", STEPS))[:3]


def channel(svc) -> str:
    return svc.cfg.get("outreach.slack_channel", "#job_keerthan_cold_reachouts")


def _today(svc, now: datetime | None) -> datetime:
    return (now or datetime.now(UTC)).astimezone(ZoneInfo(svc.cfg.tz))


# -- templates and subjects ---------------------------------------------------------


def versions(tpls: list[dict]) -> list[dict]:
    """The first email's A/B versions: the Email Templates rows of kind "first"."""
    return [t for t in tpls if t["kind"] == "first"]


def sends(conn) -> dict[str, int]:
    """Template name -> first emails sent with it."""
    return {
        r[0]: r[1]
        for r in conn.execute(
            "SELECT template, COUNT(*) FROM sent_emails WHERE template IS NOT NULL AND COALESCE(step, 0) = 0 GROUP BY 1"
        )
    }


def pick_variant(conn, tpls: list[dict]) -> str | None:
    """The version sent least so far (sheet order breaks ties), so the A/B split stays even."""
    vs = versions(tpls)
    if not vs:
        return None
    counts = sends(conn)
    return min(vs, key=lambda t: counts.get(t["name"], 0))["name"]


def subject_stats(conn) -> dict[str, dict]:
    """Subjects-tab subject (lower case) -> {sent, responded}, over the first and fresh-thread emails."""
    rows = conn.execute(
        "SELECT LOWER(subject_pick) s, COUNT(*) sent, SUM(replied) responded FROM sent_emails "
        "WHERE subject_pick IS NOT NULL GROUP BY 1"
    )
    return {r["s"]: {"sent": r["sent"], "responded": r["responded"] or 0} for r in rows}


def subjects_ranked(conn, subjects: list[str]) -> list[dict]:
    """Least used first, so every subject gets its turn; then the best reply rate; then sheet order."""
    stats = subject_stats(conn)
    out = []
    for i, s in enumerate(subjects):
        st = stats.get(s.lower(), {"sent": 0, "responded": 0})
        rate = round(100 * st["responded"] / st["sent"]) if st["sent"] else None
        out.append(
            {"subject": s, "sent": st["sent"], "responded": st["responded"], "rate": rate, "_i": i}
        )
    out.sort(key=lambda r: (r["sent"], -(r["rate"] or 0), r["_i"]))
    return [{k: v for k, v in r.items() if k != "_i"} for r in out]


def popup_data(svc) -> dict:
    """What the Outreach popup needs on top of the templates: the version to insert and the subjects."""
    tpls = svc.tabs.templates()
    out = {"variant": pick_variant(svc.conn, tpls), "subjects": []}
    try:
        out["subjects"] = subjects_ranked(svc.conn, svc.tabs.subjects())
    # SystemExit when Google isn't set up yet; the popup falls back to the template's subject
    except BaseException:
        log.exception("couldn't read the Subjects tab")
    return out


def push_subject_stats(svc) -> None:
    try:
        svc.tabs.put_subject_stats(subject_stats(svc.conn))
    except BaseException:
        log.exception("Subjects stats write failed")


def seed_templates(svc) -> None:
    """Once: add starter follow-up and fresh-thread rows to Email Templates (yours to edit), and make
    the Subjects tab, when there are none yet."""
    if db.get_state(svc.conn, "outreach_seeded"):
        return
    tpls = svc.tabs.templates()
    if not any(t["kind"].startswith("follow-up") or t["kind"] == "fresh" for t in tpls):
        svc.tabs.add_template_rows(FOLLOWUP_SEEDS)
    svc.tabs.subjects()
    db.set_state(svc.conn, "outreach_seeded", now_utc())


def fill(text: str, values: dict) -> str:
    """Placeholders from `values`; unknown ones (an empty company) are left for the user to see."""

    def one(m):
        key = "company" if m.group(1) == "companyName" else m.group(1)
        return values.get(key) or m.group(0)

    return PLACEHOLDER.sub(one, text or "")


# -- the first email: what was inserted, and the company typed into it ---------------------


def record_insert(svc, data: dict) -> int:
    with svc.lock:
        cur = svc.conn.execute(
            "INSERT INTO outreach_inserts(address, name, subject, body, variant, subject_pick, inserted_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?)",
            (
                (data.get("address") or "").strip().lower() or None,
                (data.get("name") or "").strip() or None,
                data.get("subject") or "",
                data.get("body") or "",
                data.get("variant") or None,
                data.get("subject_pick") or None,
                now_utc(),
            ),
        )
    return cur.lastrowid


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace(" ", " ")).strip()


def company_from_typed(inserted: str, sent: str) -> str | None:
    """What the user typed in place of {company}: the text between the words around each {company} in
    the inserted text, found in the sent text. Every {company} must give the same answer."""
    inserted, sent = _norm(inserted), _norm(sent)
    parts = COMPANY_TOKEN.split(inserted)
    if len(parts) < 2:
        return None
    found = []
    for before, after in zip(parts, parts[1:]):
        hit = None
        for n in (40, 25, 12, 6):
            left, right = before[-n:], after[:n]
            pattern = (
                (re.escape(left) if left else "^")
                + r"\s*(.{1,60}?)\s*"
                + (re.escape(right) if right else "$")
            )
            m = re.search(pattern, sent)
            if m and (left or right):
                hit = m.group(1).strip(" ,.!?;:'\"")
                break
        if not hit or COMPANY_TOKEN.search(hit) or "\n" in hit:
            return None
        found.append(hit)
    return found[0] if len({f.lower() for f in found}) == 1 else None


COMPANY_SYSTEM = """You read a cold email a software engineer sent to a startup. Say which company it was written to,
as the email names it. Answer "" if the email doesn't name one. Score your confidence 0-100."""


def guess_company(svc, ins: dict | None, sent: dict) -> str:
    """The company an outreach email went to: what the user typed for {company}, else the recipient's
    domain, else Qwen (when sure), else ""."""
    from .sent_emails import company_domain

    if ins:
        for inserted, actual in ((ins["body"], sent["body"]), (ins["subject"], sent["subject"])):
            if company := company_from_typed(inserted, actual):
                return company
    if domain := company_domain(sent["to"]):
        return domain.capitalize()
    try:
        out = svc.llm.json(
            COMPANY_SYSTEM,
            f"Subject: {sent['subject']}\n\n{sent['body'][:3000]}",
            {
                "type": "object",
                "properties": {
                    "company": {"type": "string"},
                    "score": {"type": "integer", "minimum": 0, "maximum": 100},
                },
                "required": ["company", "score"],
            },
        )
        if (out.get("company") or "").strip() and int(out.get("score") or 0) >= 70:
            return out["company"].strip()
    except Exception:
        log.exception("couldn't ask the LLM for the company")
    return ""


def _subject_pattern(inserted_subject: str) -> re.Pattern:
    parts = [re.escape(_norm(p)) for p in COMPANY_TOKEN.split(inserted_subject)]
    return re.compile(r"^\s*" + r"\s*.{1,60}?\s*".join(parts) + r"\s*$", re.I)


# -- Gmail ------------------------------------------------------------------------------


def _headers(msg: dict) -> dict:
    return {h["name"].lower(): h["value"] for h in msg.get("payload", {}).get("headers", [])}


def classify(msg: dict) -> str:
    """sent | draft | bounce | ooo | reply, for one message in a thread."""
    labels = msg.get("labelIds") or []
    if "DRAFT" in labels:
        return "draft"
    if "SENT" in labels:
        return "sent"
    h = _headers(msg)
    subject = h.get("subject", "")
    if BOUNCE_FROM.search(h.get("from", "")) or BOUNCE_SUBJECT.search(subject):
        return "bounce"
    if (
        h.get("auto-submitted", "no").strip().lower() not in ("", "no")
        or "x-autoreply" in h
        or OOO_SUBJECT.search(subject)
    ):
        return "ooo"
    return "reply"


def thread_messages(gmail, thread_id: str) -> list[dict]:
    t = (
        gmail.users()
        .threads()
        .get(userId="me", id=thread_id, format="full")
        .execute(num_retries=RETRIES)
    )
    return sorted(t.get("messages", []), key=lambda m: int(m.get("internalDate", 0)))


def search_sent(gmail, address: str | None, after_epoch: int, limit: int = 50) -> list[str]:
    """Ids of emails you sent (to `address`, when given) since `after_epoch`, oldest first."""
    q = f"in:sent to:{address} after:{after_epoch}" if address else f"in:sent after:{after_epoch}"
    resp = (
        gmail.users()
        .messages()
        .list(userId="me", q=q, maxResults=limit)
        .execute(num_retries=RETRIES)
    )
    return [m["id"] for m in reversed(resp.get("messages", []))]


def _reply_text(msg: dict) -> str:
    """A reply's own words: the quoted email below it cut off."""
    lines = []
    for line in extract_body(msg.get("payload", {})).splitlines():
        if line.startswith(">") or re.match(r"^\s*On .+ wrote:\s*$", line):
            break
        lines.append(line)
    return _norm("\n".join(lines))


def thread_text(msgs: list[dict]) -> str:
    """The thread for Qwen, oldest first, each email with who wrote it."""
    out = []
    for m in msgs:
        kind = classify(m)
        if kind == "draft":
            continue
        h = _headers(m)
        who = "ME" if kind == "sent" else f"THEM ({h.get('from', '')})"
        body = extract_body(m.get("payload", {})) if kind == "sent" else _reply_text(m)
        out.append(f"--- {who}, subject: {h.get('subject', '')}\n{body.strip()}")
    return "\n\n".join(out)


def raw_message(
    to: str, subject: str, body: str, reply_to: str | None = None, references: str | None = None
) -> str:
    """A plain-text email, base64url-encoded the way the Gmail API wants it."""
    msg = EmailMessage()
    msg["To"] = to
    msg["Subject"] = subject
    if reply_to:
        msg["In-Reply-To"] = reply_to
        msg["References"] = references or reply_to
    msg.set_content(body)
    return base64.urlsafe_b64encode(msg.as_bytes()).decode()


def make_draft(
    gmail,
    to: str,
    subject: str,
    body: str,
    thread_id: str | None = None,
    reply_to: str | None = None,
    references: str | None = None,
) -> dict:
    """Save an email as a Gmail draft (in `thread_id` when given) and return {id, message_id}.
    Only drafts.create is called: the user sends it, or deletes it."""
    payload = {"message": {"raw": raw_message(to, subject, body, reply_to, references)}}
    if thread_id:
        payload["message"]["threadId"] = thread_id
    d = gmail.users().drafts().create(userId="me", body=payload).execute(num_retries=RETRIES)
    return {"id": d["id"], "message_id": (d.get("message") or {}).get("id")}


def draft_exists(gmail, draft_id: str) -> bool:
    try:
        gmail.users().drafts().get(userId="me", id=draft_id, format="minimal").execute(
            num_retries=RETRIES
        )
        return True
    except Exception as e:
        if getattr(getattr(e, "resp", None), "status", None) == 404:
            return False
        raise


def drafts_allowed(svc) -> bool:
    """Whether the Google sign-in lets the tracker save drafts (`jobs auth` once after this was added)."""
    if svc._gmail is not None:  # injected (tests)
        return True
    from .google_auth import COMPOSE, granted

    return granted(COMPOSE)


# -- Qwen writes the follow-up -------------------------------------------------------------

FOLLOWUP_SYSTEM = """You write one short follow-up email for a software engineer who cold-emailed a startup founder
about working with them. You get the step that's due, the template for that step, their other follow-up
templates, the whole email thread so far, and their resume.

Rules:
- Follow the step's template: its purpose, length and tone. You may borrow lines from the other templates.
- Write it as a reply in the same thread unless the step is a fresh thread; then it must read on its own.
- Use only facts from the thread, the templates and the resume. Never invent projects, numbers, links or news.
- Where a template has a <...> part, fill it from the resume, picking what fits the company best.
- Under 120 words. Plain text. No subject line. Start with the greeting and end with the sign-off.
- Don't repeat the earlier emails word for word."""


def _resume(svc) -> str:
    path = svc.cfg.get("outreach.resume_txt") or (
        ROOT.parent / "keerthan_gopalakrishnan_resume.txt"
    )
    try:
        return open(path, encoding="utf-8").read()
    except OSError:
        log.warning("resume text not found at %s; follow-ups are written without it", path)
        return ""


def step_templates(tpls: list[dict], step: int) -> list[dict]:
    """The templates for a step: its own kind, else (for 1-3) the plain "follow-up" rows."""
    kind = f"follow-up {step}" if step <= 3 else "fresh"
    own = [t for t in tpls if t["kind"] == kind]
    return own or ([t for t in tpls if t["kind"] == "follow-up"] if step <= 3 else [])


def write_followup(
    llm, step: int, tpls: list[dict], thread: str, resume: str, values: dict
) -> dict | None:
    """{body, used, by_qwen, note} for a step, or None when there's no template for it."""
    guide = step_templates(tpls, step)
    if not guide:
        return None
    others = [
        t
        for t in tpls
        if (t["kind"].startswith("follow-up") or t["kind"] == "fresh") and t not in guide
    ]
    fallback = {
        "body": fill(guide[0]["body"], values),
        "used": [guide[0]["name"]],
        "by_qwen": False,
    }
    show = lambda ts: (
        "\n\n".join(f"### {t['name']} ({t['kind']})\n{fill(t['body'], values)}" for t in ts)
        or "(none)"
    )
    who = ", ".join(f"{k}: {v}" for k, v in values.items() if v) or "(unknown)"
    prompt = (
        f"STEP DUE: {step_label(step)}\n\nNAMES TO USE: {who}"
        f"{'' if values.get('company') else ' (company unknown: do not name one)'}\n\n"
        f"TEMPLATE FOR THIS STEP\n{show(guide)}\n\nOTHER FOLLOW-UP TEMPLATES\n{show(others)}\n\n"
        f"THE EMAIL THREAD SO FAR (oldest first)\n{thread[-6000:]}\n\n"
        f"MY RESUME (the only source of facts about me)\n{resume[:5000]}\n\n"
        "Write the email body."
    )
    schema = {
        "type": "object",
        "properties": {
            "templates_used": {"type": "array", "items": {"type": "string"}},
            "body": {"type": "string"},
        },
        "required": ["templates_used", "body"],
    }
    try:
        out = llm.json(FOLLOWUP_SYSTEM, prompt, schema)
    except Exception:
        log.exception("Qwen couldn't write %s", step_label(step))
        return {
            **fallback,
            "note": "Qwen wasn't reachable, so this is the template as written. Fill in any <...> parts.",
        }
    body = fill((out.get("body") or "").strip(), values)
    known = " ".join([thread, resume, *(t["body"] for t in tpls)]).lower()
    problem = (
        "it was empty"
        if not body
        else "it was too long"
        if len(body.split()) > 180
        else "it left a placeholder in"
        if re.search(r"<[^>]{3,}>", body)
        else "it added a link that isn't in your emails or resume"
        if any(u.rstrip(".,)").lower() not in known for u in URL.findall(body))
        else None
    )
    if problem:
        log.warning("Qwen's %s was not used: %s", step_label(step), problem)
        return {
            **fallback,
            "note": f"Qwen's version wasn't used ({problem}), so this is the template as written.",
        }
    used = [n for n in (out.get("templates_used") or []) if any(t["name"] == n for t in tpls)] or [
        guide[0]["name"]
    ]
    return {"body": body, "used": used, "by_qwen": True, "note": ""}


# -- sequences ------------------------------------------------------------------------------


def _seq(conn, address: str) -> dict | None:
    row = conn.execute("SELECT * FROM outreach_sequences WHERE address = ?", (address,)).fetchone()
    return dict(row) if row else None


def _update(svc, address: str, **fields) -> None:
    fields["updated_at"] = now_utc()
    with svc.lock:
        svc.conn.execute(
            f"UPDATE outreach_sequences SET {', '.join(f'{k} = ?' for k in fields)} WHERE address = ?",
            (*fields.values(), address),
        )
        # its Sequence cell
        svc.conn.execute("UPDATE sent_emails SET in_sheet = 0 WHERE address = ?", (address,))


def due_on(svc, seq: dict, step: int, today: date | None = None) -> str | None:
    """The local date a step's draft is made: the schedule from the first email, but never sooner
    after the last email than the gap between the steps. With `today` (Resume), counted from then."""
    steps = cfg_steps(svc)
    tz = svc.cfg.tz
    if step > FRESH:
        return None
    if step == FRESH:
        start = today or local_date(seq["last_sent_at"] or seq["first_sent_at"], tz)
        return (
            start + timedelta(days=svc.cfg.get("outreach.fresh_after", FRESH_AFTER_DAYS))
        ).isoformat()
    gap = steps[step - 1] - (steps[step - 2] if step >= 2 else 0)
    if today:
        return add_business_days(today, gap).isoformat()
    first = local_date(seq["first_sent_at"], tz)
    last = local_date(seq["last_sent_at"] or seq["first_sent_at"], tz)
    return max(add_business_days(first, steps[step - 1]), add_business_days(last, gap)).isoformat()


def start_sequence(
    svc, rec: dict, variant: str | None = None, subject_pick: str | None = None
) -> dict | None:
    """Follow-ups for the person a logged first email (a sent_emails row) went to, unless they have them."""
    address = rec["address"]
    if not address or rec.get("sender") == "backdoor" or _seq(svc.conn, address):
        return None
    ms = int(datetime.fromisoformat(rec["sent_at"]).timestamp() * 1000)
    seq = {
        "address": address,
        "company": rec["company"] or "",
        "name": rec["name"] or "",
        "thread_id": rec["thread_id"],
        "threads": json.dumps([rec["thread_id"]] if rec["thread_id"] else []),
        "first_message_id": rec["message_id"],
        "first_sent_at": rec["sent_at"],
        "last_sent_at": rec["sent_at"],
        "variant": variant or rec.get("template"),
        "subjects_used": json.dumps([subject_pick] if subject_pick else []),
        "step": 1,
        "status": "active",
        "seen_ms": ms,
        "updated_at": now_utc(),
    }
    seq["next_due"] = due_on(svc, seq, 1)
    with svc.lock:
        svc.conn.execute(
            f"INSERT OR IGNORE INTO outreach_sequences({', '.join(seq)}) VALUES({', '.join('?' * len(seq))})",
            tuple(seq.values()),
        )
        svc.conn.execute(
            "UPDATE sent_emails SET step = 0, subject_pick = COALESCE(?, subject_pick), in_sheet = 0 "
            "WHERE message_id = ?",
            (subject_pick, rec["message_id"]),
        )
    log.info("outreach: follow-ups start for %s (first due %s)", address, seq["next_due"])
    return seq


def start_from_log(svc, result: dict) -> None:
    """A first email logged with the popup's Log button (no insert seen): start its follow-ups if it's recent."""
    if result.get("duplicate") or result.get("interaction") != 1:
        return
    sent = datetime.fromisoformat(result["sent_at"])
    if datetime.now(UTC) - sent > timedelta(days=START_WINDOW_DAYS):
        return
    rec = svc.conn.execute(
        "SELECT * FROM sent_emails WHERE message_id = ?", (result["message_id"],)
    ).fetchone()
    if rec:
        start_sequence(svc, dict(rec))


def match_inserts(svc, now: datetime | None = None) -> int:
    """Find inserted first emails in Sent, log them, and start their follow-ups. Returns how many."""
    from .sent_emails import fetch_sent, log_sent

    now = now or datetime.now(UTC)
    cutoff = (now - timedelta(days=INSERT_MATCH_DAYS)).isoformat(timespec="seconds")
    with svc.lock:
        svc.conn.execute(
            "DELETE FROM outreach_inserts WHERE message_id IS NULL AND inserted_at < ?", (cutoff,)
        )
        waiting = [
            dict(r)
            for r in svc.conn.execute(
                "SELECT * FROM outreach_inserts WHERE message_id IS NULL ORDER BY id"
            )
        ]
    matched = 0
    for ins in waiting:
        after = int(datetime.fromisoformat(ins["inserted_at"]).timestamp()) - 120
        pattern = _subject_pattern(ins["subject"])
        for msg_id in search_sent(svc.gmail_api, ins["address"], after):
            with svc.lock:
                taken = svc.conn.execute(
                    "SELECT 1 FROM outreach_inserts WHERE message_id = ?", (msg_id,)
                ).fetchone()
            if taken:
                continue
            sent = fetch_sent(svc.gmail_api, msg_id)
            if not sent["sent"]:
                continue
            if not (
                pattern.match(_norm(sent["subject"]))
                or (ins["address"] and company_from_typed(ins["body"], sent["body"]))
            ):
                continue
            company = guess_company(svc, ins, sent)
            rec = log_sent(svc, msg_id, company or None, ins["name"], ins["variant"])
            with svc.lock:
                svc.conn.execute(
                    "UPDATE outreach_inserts SET message_id = ? WHERE id = ?", (msg_id, ins["id"])
                )
                if company:  # what the user typed beats an earlier guess from the domain
                    svc.conn.execute(
                        "UPDATE sent_emails SET company = ?, in_sheet = 0 WHERE message_id = ?",
                        (company, msg_id),
                    )
                row = dict(
                    svc.conn.execute(
                        "SELECT * FROM sent_emails WHERE message_id = ?", (msg_id,)
                    ).fetchone()
                )
            if seq := start_sequence(svc, row, ins["variant"], ins["subject_pick"]):
                if not seq["company"]:
                    notify(
                        svc,
                        f"Follow-ups started for {row['address']}. Company unknown: type it in the Cold Outreach tab's "
                        "Company column and the follow-ups will use it.",
                    )
            elif ins["subject_pick"]:
                with svc.lock:
                    svc.conn.execute(
                        "UPDATE sent_emails SET subject_pick = ? WHERE message_id = ?",
                        (ins["subject_pick"], msg_id),
                    )
            matched += 1
            log.info("outreach: inserted email to %s found in Sent (%s)", rec["address"], msg_id)
            break
    if matched:
        push_subject_stats(svc)
    return matched


def _on_sent(svc, seq: dict, msg: dict) -> dict:
    """An email of yours to them since the last look: a follow-up sent (from the draft or not)."""
    from .sent_emails import log_sent

    step = seq["draft_step"] or seq["step"]
    # Qwen matches the template, as for any email
    log_sent(svc, msg["id"], seq["company"] or None, seq["name"] or None)
    sent_at = datetime.fromtimestamp(int(msg["internalDate"]) / 1000, UTC).isoformat(
        timespec="seconds"
    )
    threads = json.loads(seq["threads"])
    if msg.get("threadId") and msg["threadId"] not in threads:
        threads.append(msg["threadId"])
    picks = json.loads(seq["subjects_used"])
    with svc.lock:
        svc.conn.execute(
            "UPDATE sent_emails SET step = ?, subject_pick = ? WHERE message_id = ?",
            (step, picks[-1] if step == FRESH and picks else None, msg["id"]),
        )
    nxt = step + 1
    seq.update(
        step=nxt,
        last_sent_at=sent_at,
        threads=json.dumps(threads),
        thread_id=msg.get("threadId") or seq["thread_id"],
        draft_id=None,
        draft_message_id=None,
        draft_step=None,
        draft_made_at=None,
    )
    seq["next_due"] = due_on(svc, seq, nxt)
    seq["status"] = "done" if nxt >= DONE else "active"
    _update(
        svc,
        seq["address"],
        step=nxt,
        last_sent_at=sent_at,
        threads=seq["threads"],
        thread_id=seq["thread_id"],
        draft_id=None,
        draft_message_id=None,
        draft_step=None,
        draft_made_at=None,
        next_due=seq["next_due"],
        status=seq["status"],
    )
    return seq


def check_sequence(svc, seq: dict, now: datetime | None = None) -> dict:
    """Look at the person's threads and Sent since the last look: replies, bounces, out-of-office,
    follow-ups you sent, and a draft you deleted. Returns the updated sequence."""
    gmail = svc.gmail_api
    today = _today(svc, now).date()
    events, seen_ids = [], set()
    for thread in json.loads(seq["threads"]):
        for m in thread_messages(gmail, thread):
            seen_ids.add(m["id"])
            if int(m.get("internalDate", 0)) > seq["seen_ms"] and (kind := classify(m)) != "draft":
                events.append((int(m["internalDate"]), kind, m))
    for msg_id in search_sent(gmail, seq["address"], seq["seen_ms"] // 1000):
        if msg_id in seen_ids:
            continue
        m = (
            gmail.users()
            .messages()
            .get(userId="me", id=msg_id, format="full")
            .execute(num_retries=RETRIES)
        )
        if int(m.get("internalDate", 0)) > seq["seen_ms"] and "SENT" in (m.get("labelIds") or []):
            events.append((int(m["internalDate"]), "sent", m))
    sent_any = False
    newest = seq["seen_ms"]
    for ms, kind, m in sorted(events, key=lambda e: e[0]):
        newest = max(newest, ms)
        if kind == "sent":
            if m["id"] != seq["first_message_id"] and seq["status"] == "active":
                seq = _on_sent(svc, seq, m)
                sent_any = True
        elif kind == "bounce":
            _update(svc, seq["address"], status="bounced", seen_ms=newest)
            notify(
                svc,
                f":no_entry: *{who(seq)}*: your email bounced, so the follow-ups have ended. "
                f"Check the address ({seq['address']}).",
                link=("Open the bounce", gmail_link(m["id"], _account(svc))),
            )
            return {**seq, "status": "bounced", "seen_ms": newest}
        elif kind == "ooo":
            if seq["status"] == "active" and seq["step"] < DONE:
                later = add_business_days(today, 3).isoformat()
                if not seq["next_due"] or later > seq["next_due"]:
                    seq["next_due"] = later
                    _update(svc, seq["address"], next_due=later)
                notify(
                    svc,
                    f":palm_tree: *{who(seq)}* is out of office. The next follow-up moves to {_day(seq['next_due'])}.",
                    address=seq["address"],
                    active=True,
                )
        elif kind == "reply":  # noqa: SIM102  (other kinds follow; a reply must not fall through to them)
            if seq["status"] in ("active", "done"):
                had_draft = seq["draft_id"]
                _update(
                    svc,
                    seq["address"],
                    status="replied",
                    seen_ms=newest,
                    draft_id=None,
                    draft_message_id=None,
                    draft_step=None,
                    draft_made_at=None,
                )
                with svc.lock:
                    svc.conn.execute(
                        "UPDATE sent_emails SET replied = 1, in_sheet = 0 WHERE thread_id = ?",
                        (m.get("threadId"),),
                    )
                text = _reply_text(m)
                note = (
                    "\n_Your open follow-up draft is still in Gmail; delete it if you don't want it._"
                    if had_draft
                    else ""
                )
                stopped = []
                for o in colleagues(svc.conn, seq):  # one reply from the company is enough
                    stop(svc, o["address"])
                    stopped.append(o["name"] or o["address"])
                if stopped:
                    note += (
                        f"\nFollow-ups to {', '.join(stopped)} at the same company are stopped too."
                    )
                notify(
                    svc,
                    f":tada: *{who(seq)} replied*\n>{text[:300]}{'…' if len(text) > 300 else ''}\n"
                    f"Follow-ups are stopped. Press Resume to start them again.{note}",
                    link=("Open the reply", gmail_link(m["id"], _account(svc))),
                    address=seq["address"],
                    active=False,
                    record=True,
                )
                return {**seq, "status": "replied", "seen_ms": newest}
    if newest != seq["seen_ms"]:
        _update(svc, seq["address"], seen_ms=newest)
        seq["seen_ms"] = newest
    if (
        seq["status"] == "active"
        and seq["draft_id"]
        and not sent_any
        and not draft_exists(gmail, seq["draft_id"])
    ):
        _update(
            svc,
            seq["address"],
            status="stopped",
            draft_id=None,
            draft_message_id=None,
            draft_step=None,
            draft_made_at=None,
        )
        notify(
            svc,
            f":octagonal_sign: *{who(seq)}*: you deleted the {step_label(seq['draft_step'] or seq['step']).lower()} "
            "draft, so the follow-ups are stopped. Press Resume to start them again.",
            address=seq["address"],
            active=False,
            record=True,
        )
        return {**seq, "status": "stopped", "draft_id": None}
    return seq


def make_draft_for(svc, seq: dict, now: datetime | None = None) -> bool:
    """Write the due step with Qwen, save it as a Gmail draft, and tell Slack. False when it couldn't."""
    step = seq["step"]
    try:
        tpls = svc.tabs.templates()
    except BaseException:
        log.exception("couldn't read Email Templates for %s", seq["address"])
        return False
    values = {
        "first_name": (seq["name"] or "").split(" ")[0],
        "company": seq["company"] or "",
        "my_name": svc.cfg.get("email.my_name", "Keerthan Gopalakrishnan"),
    }
    gmail = svc.gmail_api
    msgs = [m for t in json.loads(seq["threads"]) for m in thread_messages(gmail, t)]
    msgs.sort(key=lambda m: int(m.get("internalDate", 0)))
    out = write_followup(svc.llm, step, tpls, thread_text(msgs), _resume(svc), values)
    if out is None:
        key = f"outreach_no_template_{step}"
        if db.get_state(svc.conn, key) != _today(svc, now).date().isoformat():
            db.set_state(svc.conn, key, _today(svc, now).date().isoformat())
            kind = f"follow-up {step}" if step <= 3 else "fresh"
            notify(
                svc,
                f":memo: {step_label(step)} is due for {who(seq)}, but Email Templates has no row of kind "
                f'"{kind}". Add one and the draft is made on the next email check.',
            )
        return False
    picks = json.loads(seq["subjects_used"])
    current = [m for m in msgs if m.get("threadId") == seq["thread_id"] and classify(m) != "draft"]
    if step == FRESH:
        try:
            ranked = subjects_ranked(svc.conn, svc.tabs.subjects())
        except BaseException:
            ranked = []
        pick = next((r["subject"] for r in ranked if r["subject"] not in picks), None)
        first_subject = _headers(current[0]).get("subject", "") if current else ""
        subject = fill(pick, values) if pick else (first_subject or "Following up")
        thread_id = reply_to = refs = None
        if pick:
            picks.append(pick)
    else:
        first_subject = _headers(current[0]).get("subject", "") if current else ""
        subject = (
            first_subject if first_subject.lower().startswith("re:") else f"Re: {first_subject}"
        )
        ids = [_headers(m).get("message-id") for m in current if _headers(m).get("message-id")]
        thread_id, reply_to, refs = (
            seq["thread_id"],
            (ids[-1] if ids else None),
            (" ".join(ids) or None),
        )
    if not drafts_allowed(svc):
        _no_drafts(svc, now)
        return False
    try:
        draft = make_draft(gmail, seq["address"], subject, out["body"], thread_id, reply_to, refs)
    except Exception as e:
        log.exception("couldn't save the draft for %s", seq["address"])
        if getattr(getattr(e, "resp", None), "status", None) == 403:
            _no_drafts(svc, now)
        return False
    _update(
        svc,
        seq["address"],
        draft_id=draft["id"],
        draft_message_id=draft["message_id"],
        draft_step=step,
        draft_made_at=now_utc(),
        subjects_used=json.dumps(picks),
    )
    link = (
        f"https://mail.google.com/mail/u/{_account(svc)}/#drafts?compose={draft['message_id']}"
        if draft["message_id"]
        else f"https://mail.google.com/mail/u/{_account(svc)}/#drafts"
    )
    quoted = "\n".join(f">{line}" for line in out["body"].splitlines())
    by = f"Written by Qwen from {', '.join(out['used'])}." if out["by_qwen"] else out["note"]
    where = "in the same thread" if step <= 3 else f'as a new email, subject "{subject}"'
    notify(
        svc,
        f":email: *{who(seq)}*: {step_label(step)} is in your Gmail drafts, {where}. Read it, then send it or "
        f"delete it (deleting stops the follow-ups).\n{quoted}\n_{by}_",
        link=("Open the draft", link),
        address=seq["address"],
        active=True,
        record=True,
    )
    return True


def _no_drafts(svc, now) -> None:
    day = _today(svc, now).date().isoformat()
    if db.get_state(svc.conn, "outreach_no_drafts") != day:
        db.set_state(svc.conn, "outreach_no_drafts", day)
        notify(
            svc,
            ":key: A follow-up is due, but Google hasn't allowed the tracker to save Gmail drafts yet. "
            "Run `uv run jobs auth` once and allow it; the drafts are made on the next email check.",
        )


def fix_companies(svc) -> None:
    """Companies typed in the Cold Outreach tab win over the guesses (and fill unknown ones)."""
    with svc.lock:
        seqs = [
            dict(r)
            for r in svc.conn.execute(
                "SELECT address, company FROM outreach_sequences WHERE status = 'active'"
            )
        ]
    if not seqs:
        return
    try:
        typed = svc.tabs.outreach_companies()
    except BaseException:
        log.exception("couldn't read companies from Cold Outreach")
        return
    for s in seqs:
        company = typed.get(s["address"])
        if company and company != (s["company"] or ""):
            with svc.lock:
                svc.conn.execute(
                    "UPDATE outreach_sequences SET company = ? WHERE address = ?",
                    (company, s["address"]),
                )
                svc.conn.execute(
                    "UPDATE sent_emails SET company = ? WHERE address = ?", (company, s["address"])
                )


def tick(svc, now: datetime | None = None) -> dict:
    """One pass, after each email check: inserts → sequences, threads checked, due drafts made."""
    done = {"matched": 0, "checked": 0, "drafts": 0}
    if not svc.cfg.get("outreach.enabled", True):
        return done
    try:
        seed_templates(svc)
    except BaseException:
        log.exception("couldn't add the starter follow-up templates")
    done["matched"] = match_inserts(svc, now)
    fix_companies(svc)
    since = ((now or datetime.now(UTC)) - timedelta(days=WATCH_DONE_DAYS)).isoformat(
        timespec="seconds"
    )
    with svc.lock:
        seqs = [
            dict(r)
            for r in svc.conn.execute(
                "SELECT * FROM outreach_sequences WHERE status = 'active' OR (status = 'done' AND updated_at >= ?)",
                (since,),
            )
        ]
    local = _today(svc, now)
    for seq in seqs:
        try:
            seq = check_sequence(svc, seq, now)
            done["checked"] += 1
            due = (
                seq["status"] == "active"
                and seq["step"] <= FRESH
                and not seq["draft_id"]
                and seq["next_due"]
                and seq["next_due"] <= local.date().isoformat()
                and local.hour >= svc.cfg.get("outreach.draft_hour", 9)
            )
            if due and make_draft_for(svc, seq, now):
                done["drafts"] += 1
        except Exception:
            log.exception("outreach: couldn't check %s", seq["address"])
    from .sent_emails import push_outreach

    push_outreach(svc)
    return done


# -- Slack ------------------------------------------------------------------------------


def _account(svc) -> int:
    return svc.cfg.get("gmail.account_index", 0)


def _day(iso: str | None) -> str:
    return datetime.fromisoformat(iso).strftime("%a %d %b") if iso else "?"


def who(seq: dict) -> str:
    first = " · ".join(x for x in (seq.get("company"), seq.get("name")) if x)
    return first or seq["address"]


def controls(address: str, active: bool) -> dict:
    """The toggle: Stop while follow-ups run, Resume once they're stopped."""
    b = (
        button("Stop following up", "outreach_stop", address, "danger")
        if active
        else button("Resume follow-ups", "outreach_resume", address, "primary")
    )
    return {"type": "actions", "elements": [b]}


def notify(
    svc,
    text: str,
    link: tuple[str, str] | None = None,
    address: str | None = None,
    active: bool | None = None,
    record: bool = False,
) -> None:
    """A message in the outreach channel, with a link button and the Stop/Resume toggle when given."""
    blocks = [section(text)]
    elements = []
    if link:
        elements.append(
            {
                "type": "button",
                "text": {"type": "plain_text", "text": link[0]},
                "url": link[1],
                "action_id": "outreach_open",
            }
        )
    if address and active is not None:
        elements += controls(address, active)["elements"]
    if elements:
        blocks.append({"type": "actions", "elements": elements})
    ts = svc.outreach_notifier.post(re.sub(r"[*_>]", "", text)[:300], blocks=blocks)
    if record and address and ts:
        with svc.lock:
            svc.conn.execute(
                "UPDATE outreach_sequences SET slack_ts = ? WHERE address = ?", (ts, address)
            )


def colleagues(conn, seq: dict) -> list[dict]:
    """Other people at the same company with follow-ups running: same lead (their /outreach drafts),
    same company name, or the same work email domain."""
    from .sent_emails import company_domain

    me = seq["address"]
    leads = {
        r[0]
        for r in conn.execute(
            "SELECT lead_id FROM outreach_drafts WHERE address = ? AND lead_id IS NOT NULL", (me,)
        )
    }
    co = (seq.get("company") or "").strip().lower()
    dom = company_domain(me)
    out = []
    for o in conn.execute(
        "SELECT * FROM outreach_sequences WHERE status = 'active' AND address != ?", (me,)
    ):
        o = dict(o)
        theirs = {
            r[0]
            for r in conn.execute(
                "SELECT lead_id FROM outreach_drafts WHERE address = ? AND lead_id IS NOT NULL",
                (o["address"],),
            )
        }
        if (
            (leads & theirs)
            or (co and (o["company"] or "").strip().lower() == co)
            or (dom and company_domain(o["address"]) == dom)
        ):
            out.append(o)
    return out


def stop(svc, address: str) -> tuple[str, bool]:
    """The Stop button. Returns (note, active) for the updated message."""
    seq = _seq(svc.conn, address)
    if not seq:
        return "They're no longer tracked.", False
    if seq["status"] != "active":
        return f"Already {seq['status']}.", False
    _update(
        svc,
        address,
        status="stopped",
        draft_id=None,
        draft_message_id=None,
        draft_step=None,
        draft_made_at=None,
    )
    note = (
        " Their open draft is still in Gmail; delete it if you don't want it."
        if seq["draft_id"]
        else ""
    )
    return f":octagonal_sign: Follow-ups stopped.{note}", False


def resume(svc, address: str, now: datetime | None = None) -> tuple[str, bool]:
    """The Resume button: the next step again, counted from today."""
    seq = _seq(svc.conn, address)
    if not seq:
        return "They're no longer tracked.", False
    if seq["status"] == "active":
        return "Follow-ups are already running.", True
    if seq["status"] == "bounced":
        return "Their address bounced, so there's nothing to resume.", False
    if seq["step"] > FRESH:
        return "Every follow-up has already gone out; nothing left to resume.", False
    today = _today(svc, now).date()
    due = due_on(svc, seq, seq["step"], today=today)
    _update(
        svc,
        address,
        status="active",
        next_due=due,
        seen_ms=max(seq["seen_ms"], int(_today(svc, now).timestamp() * 1000)),
    )
    return (
        f":arrow_forward: Follow-ups resumed: {step_label(seq['step']).lower()} draft on {_day(due)}.",
        True,
    )


def sequence_text(seq: dict | None) -> str:
    """The Cold Outreach tab's Sequence cell."""
    if not seq:
        return ""
    status = seq["status"]
    if status == "active":
        what = f"FU{seq['step']}" if seq["step"] <= 3 else "Fresh thread"
        return f"{what} draft ready" if seq["draft_id"] else f"{what} due {_day(seq['next_due'])}"
    return {
        "replied": "Replied",
        "bounced": "Bounced",
        "stopped": "Stopped",
        "done": "Done (no reply)",
    }.get(status, status)


def summary_line(conn) -> str | None:
    counts = {
        r[0]: r[1]
        for r in conn.execute("SELECT status, COUNT(*) FROM outreach_sequences GROUP BY 1")
    }
    if not counts:
        return None
    order = ["active", "replied", "stopped", "bounced", "done"]
    return ":incoming_envelope: *Outreach follow-ups*: " + ", ".join(
        f"{counts[k]} {k}" for k in order if counts.get(k)
    )

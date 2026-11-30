"""One short line per change from an email sync, sent to Slack as a single message.

Gmail has no link that opens one email in the Android app, so emails that need action
are also posted in full as thread replies, readable on the phone without Gmail.
"""

from dataclasses import dataclass, replace
from datetime import UTC, datetime

# Most important first. Label is what the line says happened.
KINDS = {
    "offer": (":tada:", "Offer"),
    "interview": (":calendar:", "Interview"),
    "assessment": (":keyboard:", "Assessment"),
    "rejection": (":x:", "Rejected"),
    "unknown_offer": (":grey_question:", "Offer, not in sheet"),
    "unknown_interview": (":grey_question:", "Interview, not in sheet"),
    "unknown_assessment": (":grey_question:", "Assessment, not in sheet"),
    "unknown_rejection": (":grey_question:", "Rejection, not in sheet"),
    "outreach": (":wave:", "Outreach"),
    "new": (":heavy_plus_sign:", "New row"),
    "confirmation": (":white_check_mark:", "Confirmed"),
}
SLACK_MAX_LINES = 40
IN_THREAD = {
    "offer",
    "interview",
    "assessment",
    "outreach",
    "unknown_offer",
    "unknown_interview",
    "unknown_assessment",
    "unknown_rejection",
}
THREAD_MAX_CHARS = 3500


@dataclass
class Event:
    kind: str
    company: str | None
    role: str | None
    gmail_id: str
    count: int = 1
    sender: str | None = None
    subject: str | None = None
    body: str | None = None


def gmail_link(gmail_id: str, account: int = 0) -> str:
    return f"https://mail.google.com/mail/u/{account}/#all/{gmail_id}"


def collapse(events: list[Event]) -> list[Event]:
    """Merge repeats (e.g. the same outreach sent three times), keep importance order."""
    merged: dict[tuple, Event] = {}
    for e in events:
        key = (e.kind, (e.company or "").lower(), (e.role or "").lower())
        if key in merged:
            # Link and show the latest.
            merged[key] = replace(e, count=merged[key].count + 1)
        else:
            merged[key] = replace(e, count=1)
    order = list(KINDS)
    return sorted(merged.values(), key=lambda e: order.index(e.kind))


def _what(e: Event) -> str:
    who = e.company or "Unknown company"
    if e.role:
        who += f" · {e.role}"
    return who + (f" (×{e.count})" if e.count > 1 else "")


def slack_lines(events: list[Event], account: int = 0) -> list[str]:
    out = []
    for e in collapse(events):
        emoji, label = KINDS[e.kind]
        line = f"{emoji} *{label}* · {_what(e)} · <{gmail_link(e.gmail_id, account)}|email>"
        if e.kind in IN_THREAD and e.body:
            line += " · full text in thread"
        out.append(line)
    return out


def text_lines(events: list[Event], account: int = 0) -> list[str]:
    return [
        f"{KINDS[e.kind][1]:24} {_what(e)}  {gmail_link(e.gmail_id, account)}"
        for e in collapse(events)
    ]


def slack_messages(events: list[Event], account: int = 0) -> list[str]:
    lines = slack_lines(events, account)
    if not lines:
        return []
    chunks = [lines[i : i + SLACK_MAX_LINES] for i in range(0, len(lines), SLACK_MAX_LINES)]
    head = f":inbox_tray: *Email sync* · {len(events)} update{'s' if len(events) != 1 else ''}"
    return [
        ("\n".join([head] + chunk) if i == 0 else "\n".join(chunk))
        for i, chunk in enumerate(chunks)
    ]


def thread_replies(events: list[Event]) -> list[str]:
    """The full text of each email that needs action, one reply each."""
    out = []
    for e in collapse(events):
        if e.kind not in IN_THREAD or not e.body:
            continue
        body = e.body.strip()
        if len(body) > THREAD_MAX_CHARS:
            body = body[:THREAD_MAX_CHARS].rstrip() + " …(cut; open in Gmail for the rest)"
        out.append(
            f"{KINDS[e.kind][0]} *{e.subject or '(no subject)'}*\nFrom: {e.sender or 'unknown'}\n\n{body}"
        )
    return out


def followup_lines(due: list[dict], account: int = 0, now: str | None = None) -> list[str]:
    """Logged emails past their follow-up date with no reply (sent_emails.due_followups), for the nightly summary."""
    if not due:
        return []
    today = datetime.fromisoformat(now) if now else datetime.now(UTC)
    out = [
        f":hourglass: *Follow up* · {len(due)} email{'s' if len(due) != 1 else ''} with no reply"
    ]
    for r in due[:SLACK_MAX_LINES]:
        days = (today - datetime.fromisoformat(r["sent_at"])).days
        who = " · ".join(x for x in (r.get("company"), r.get("name")) if x) or "?"
        out.append(
            f"• {who} · sent {days} day{'s' if days != 1 else ''} ago to {r['recipient'] or '?'}"
            f" · <{gmail_link(r['message_id'], account)}|email>"
        )
    if len(due) > SLACK_MAX_LINES:
        out.append(f"…and {len(due) - SLACK_MAX_LINES} more (Cold Outreach tab)")
    return out

"""Fetch candidate job emails from Gmail (read-only)."""

import base64
import html
import re
from collections.abc import Iterator
from datetime import UTC, datetime

from .email_classifier import Email

# Reading all mail can hit Gmail's per-minute quota; the client backs off and retries rate-limit errors.
RETRIES = 6


def _decode(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="replace")


def _strip_html(text: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def extract_body(payload: dict) -> str:
    """Prefer text/plain; fall back to stripped text/html."""
    plain, rich = [], []

    def walk(part: dict) -> None:
        mime = part.get("mimeType", "")
        data = part.get("body", {}).get("data")
        if data and mime == "text/plain":
            plain.append(_decode(data))
        elif data and mime == "text/html":
            rich.append(_strip_html(_decode(data)))
        for sub in part.get("parts", []) or []:
            walk(sub)

    walk(payload)
    return "\n".join(plain) if plain else "\n".join(rich)


def to_email(msg: dict) -> Email:
    headers = {h["name"].lower(): h["value"] for h in msg["payload"].get("headers", [])}
    received = datetime.fromtimestamp(int(msg["internalDate"]) / 1000, UTC)
    return Email(
        gmail_id=msg["id"],
        sender=headers.get("from", ""),
        subject=headers.get("subject", ""),
        body=extract_body(msg["payload"]),
        received_at=received.isoformat(timespec="seconds"),
        auth_results=next(
            (
                h["value"]
                for h in msg["payload"].get("headers", [])
                if h["name"].lower() == "authentication-results"
            ),
            "",
        ),
    )


def fetch(service, query: str, after_epoch: int) -> Iterator[Email]:
    """Yield emails matching `query` received after `after_epoch`, oldest first."""
    q = f"{query} after:{after_epoch}"
    ids, token = [], None
    while True:
        resp = (
            service.users()
            .messages()
            .list(userId="me", q=q, pageToken=token, maxResults=500)
            .execute(num_retries=RETRIES)
        )
        ids += [m["id"] for m in resp.get("messages", [])]
        token = resp.get("nextPageToken")
        if not token:
            break
    for msg_id in reversed(ids):
        msg = (
            service.users()
            .messages()
            .get(userId="me", id=msg_id, format="full")
            .execute(num_retries=RETRIES)
        )
        yield to_email(msg)

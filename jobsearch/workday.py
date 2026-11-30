"""Workday applications: the account step and its Slack pings, for the extension (filler.js).

Workday makes you create an account on each company's site. One password, WORKDAY_PASSWORD in
.env, is used for all of them; it's only ever handed to the extension for a Workday host, and never
logged. Companies that ask to verify a new account send a link by email: verify_link finds it in
Gmail (read-only) so the tab can open it. Only links to that same Workday site are returned.
"""

import html
import re

from .gmail import RETRIES, extract_body
from .timeutil import now_utc

HOST_RE = re.compile(r"(^|\.)(myworkdayjobs|myworkdaysite|myworkday)\.com$", re.I)
LINK_RE = re.compile(r"https://[^\s\"'<>)\]]+")
VERIFY_WORDS = re.compile(r"verif|activat|confirm", re.I)


def is_workday_host(host: str) -> bool:
    return bool(HOST_RE.search(host or ""))


def record_account(conn, host: str, kind: str) -> None:
    """Remember a company's Workday site you have (or just made) an account on."""
    now = now_utc()
    conn.execute(
        "INSERT INTO workday_accounts(host, created_at, signed_in_at) VALUES(?, ?, ?) "
        "ON CONFLICT(host) DO UPDATE SET signed_in_at = excluded.signed_in_at",
        (host.lower(), now, now),
    )


def verify_link(gmail_api, host: str, within: str = "1h") -> str | None:
    """The newest verify / activate link to `host` in mail received within `within`, or None."""
    host = host.lower()
    tenant = host.split(".")[0]
    resp = (
        gmail_api.users()
        .messages()
        .list(userId="me", q=f"newer_than:{within} {tenant}", maxResults=10)
        .execute(num_retries=RETRIES)
    )
    for m in resp.get("messages", []):
        msg = (
            gmail_api.users()
            .messages()
            .get(userId="me", id=m["id"], format="full")
            .execute(num_retries=RETRIES)
        )
        body = msg.get("payload", {})
        raw = extract_body(body)
        for part in _parts(body):  # links sit in the HTML's hrefs, which extract_body strips
            raw += " " + part
        for link in LINK_RE.findall(html.unescape(raw)):
            link = link.rstrip(".,;")
            link_host = re.match(r"https://([^/:?#]+)", link)
            if link_host and link_host.group(1).lower() == host and VERIFY_WORDS.search(link):
                return link
    return None


def _parts(payload: dict) -> list[str]:
    from .gmail import _decode

    out = []
    if payload.get("mimeType") == "text/html" and payload.get("body", {}).get("data"):
        out.append(_decode(payload["body"]["data"]))
    for sub in payload.get("parts", []) or []:
        out += _parts(sub)
    return out


def notify_text(
    kind: str, company: str | None, role: str | None, url: str, detail: str | None
) -> str:
    who = " · ".join(x for x in (company, role) if x) or "A Workday application"
    if kind == "submitted":
        return f"*{who}* is submitted on Workday and logged in your tracker: {url}"
    if kind == "review":
        return (
            f"*{who}* is filled and on its Review step. Check it and press Submit yourself: {url}"
        )
    if kind == "password":
        return f"*{who}* needs a Workday account. Set WORKDAY_PASSWORD in the tracker's .env so it can make them for you: {url}"
    return f"*{who}* got stuck on Workday{f': {detail}' if detail else ''}. Please finish that step: {url}"

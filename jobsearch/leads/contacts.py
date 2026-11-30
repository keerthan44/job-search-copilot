"""Email addresses and phone numbers out of page text and links.

Only what a page shows publicly. Every contact keeps the page it came from."""

import re
import unicodedata
from urllib.parse import unquote, urlparse

from .web import EMAIL

GENERIC = {
    "hello",
    "hi",
    "hey",
    "info",
    "contact",
    "contacts",
    "support",
    "help",
    "team",
    "careers",
    "career",
    "jobs",
    "job",
    "hiring",
    "recruiting",
    "talent",
    "press",
    "media",
    "pr",
    "sales",
    "admin",
    "office",
    "founders",
    "founder",
    "partners",
    "partnerships",
    "business",
    "bd",
    "marketing",
    "privacy",
    "legal",
    "security",
    "billing",
    "accounts",
    "feedback",
    "community",
    "investors",
    "ir",
    "ops",
    "operations",
    "general",
    "inquiries",
    "enquiries",
    "people",
    "hr",
    "apply",
    "service",
    "customerservice",
    "success",
    "dev",
    "engineering",
    "abuse",
    "dpo",
    "gdpr",
    "compliance",
    "notifications",
    "newsletter",
    "events",
    "studio",
    "hey-there",
    "mail",
}
JUNK_LOCAL = re.compile(
    r"^(?:no-?reply|do-?not-?reply|mailer-daemon|postmaster|bounce|example|test|user|name|email|you|"
    r"your(?:name|email)?|first(?:name)?|john(?:\.?doe)?|jane(?:\.?doe)?|someone|username)$",
    re.I,
)
JUNK_DOMAIN = re.compile(
    r"(?:^|\.)(?:example\.(?:com|org|net)|sentry(?:\.io|-next\.wixpress\.com)|wixpress\.com|domain\.com|"
    r"email\.com|yourcompany\.com|company\.com|acme\.com|test\.com|users\.noreply\.github\.com|"
    r"noreply\.github\.com|sentry\.io|ingest\.sentry\.io)$",
    re.I,
)
LOCAL_HOST = re.compile(
    r"\.(?:local|localdomain|lan|internal|home|intranet|corp|localhost|invalid|test|example)$", re.I
)
ASSET = re.compile(r"\.(?:png|jpe?g|gif|svg|webp|avif|css|js|ico|woff2?)$", re.I)


def clean_email(raw: str) -> str | None:
    e = unquote(raw).strip().strip(".,;:()[]<>\"'").lower()
    e = e.split("?")[0]
    if not EMAIL.fullmatch(e):
        return None
    local, _, domain = e.partition("@")
    if (
        ASSET.search(e)
        or JUNK_LOCAL.match(local)
        or JUNK_DOMAIN.search(domain)
        or LOCAL_HOST.search(domain)
    ):
        return None
    if re.fullmatch(r"[0-9a-f]{16,}", local):  # tracking ids (Sentry DSNs and the like)
        return None
    return e


def emails_in(text: str, links: list = ()) -> list[str]:
    found = []
    for _, href in links:
        if href.lower().startswith("mailto:"):
            for part in href[7:].split(","):
                if (e := clean_email(part)) and e not in found:
                    found.append(e)
    deob = re.sub(r"\s*[\[(]\s*at\s*[\])]\s*", "@", text, flags=re.I)
    deob = re.sub(r"\s*[\[(]\s*dot\s*[\])]\s*", ".", deob, flags=re.I)
    for m in EMAIL.finditer(deob):
        if (e := clean_email(m.group(0))) and e not in found:
            found.append(e)
    # "Terms & Conditionshello@x.com": link text run into the address. Keep the shorter one.
    return [
        e
        for e in found
        if not any(o != e and e.endswith(o) and len(o.split("@")[0]) >= 2 for o in found)
    ]


PHONE_TEXT = re.compile(r"(?<![\w+])(\+\d{1,3}[\s.-]?\(?\d{1,4}\)?(?:[\s.-]?\d{2,4}){2,4})(?![\w])")


def clean_phone(raw: str) -> str | None:
    digits = re.sub(r"[^\d+]", "", unquote(raw))
    n = len(digits.lstrip("+"))
    if n < 8 or n > 15:
        return None
    return digits if digits.startswith("+") else digits


def phones_in(text: str, links: list = ()) -> list[str]:
    """tel: links, and numbers written with a country code (+1 415 ...). Bare digit runs are left
    alone: on a web page they are far more often ids, dates or prices than phone numbers."""
    found = []
    for _, href in links:
        if href.lower().startswith("tel:") and (p := clean_phone(href[4:])) and p not in found:
            found.append(p)
    for m in PHONE_TEXT.finditer(text):
        if (p := clean_phone(m.group(1))) and p not in found:
            found.append(p)
    return found


def _ascii(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()


def name_parts(full_name: str) -> list[str]:
    return [p for p in re.split(r"[^a-z]+", _ascii(full_name)) if len(p) >= 2]


def match_person(email: str, people: list[dict]) -> dict | None:
    """The person whose name the address's local part spells (first, last, first.last, flast, ...)."""
    local = re.sub(r"[^a-z]", "", email.split("@")[0].lower())
    if not local:
        return None
    best = None
    for p in people:
        parts = name_parts(p.get("name") or "")
        if not parts:
            continue
        first, last = parts[0], parts[-1]
        forms = {first, last, first + last, last + first, first[0] + last, first + last[0]}
        if (
            local in forms
            or (len(first) >= 4 and local.startswith(first))
            or (len(last) >= 4 and last in local)
        ):
            best = p
            if local in forms:
                return p
    return best


def label_email(
    email: str, people: list[dict], domain: str | None
) -> tuple[str, dict | None, float]:
    """(founder | person | generic, matched person, confidence 0-1)."""
    local = email.split("@")[0].lower()
    at_domain = bool(domain) and (email.endswith("@" + domain) or email.endswith("." + domain))
    if local.split("+")[0] in GENERIC or local.replace(".", "").replace("-", "") in GENERIC:
        return "generic", None, 0.9 if at_domain else 0.5
    person = match_person(email, people)
    if person:
        return "founder", person, 0.95 if at_domain else 0.75
    return "person", None, 0.7 if at_domain else 0.4


def same_org(email: str, domain: str | None) -> bool:
    if not domain:
        return False
    d = email.split("@")[-1]
    return d == domain or d.endswith("." + domain)


def personal_mail(email: str) -> bool:
    return email.split("@")[-1] in {
        "gmail.com",
        "googlemail.com",
        "outlook.com",
        "hotmail.com",
        "yahoo.com",
        "icloud.com",
        "me.com",
        "proton.me",
        "protonmail.com",
        "hey.com",
        "fastmail.com",
        "live.com",
    }


def site_pages(website: str, links: list) -> list[str]:
    """The site's own about/team/contact/careers pages linked from its home page (at most 5)."""
    host = (urlparse(website).hostname or "").removeprefix("www.")
    want = re.compile(
        r"\b(?:about|team|company|contact|people|founders?|careers?|jobs|who-we-are|our-story|leadership)\b",
        re.I,
    )
    out = []
    for text, href in links:
        h = (urlparse(href).hostname or "").removeprefix("www.")
        if h != host or href.startswith(("mailto:", "tel:")):
            continue
        path = urlparse(href).path
        if want.search(path.replace("/", " ").replace("-", " ")) or want.search(text or ""):
            url = href.split("#")[0]
            if url.rstrip("/") != website.rstrip("/") and url not in out:
                out.append(url)
        if len(out) >= 5:
            break
    return out

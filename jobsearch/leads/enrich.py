"""Enriching a lead: the source's page, the remote indicator, the company site, GitHub
commit emails, then Qwen's web research (contacts when no founder email turned up; funding and
traction always). Each step stores what it found with where it was found."""

import json
import logging
from datetime import UTC, datetime, timedelta

from ..timeutil import now_utc
from . import remote
from .agent import Toolbox, find_contacts, research_momentum
from .contacts import emails_in, label_email, personal_mail, phones_in, same_org, site_pages
from .github import GitHub, RateLimited, founder_emails, login_of
from .store import add_contact, lead, set_status
from .web import Blocked

log = logging.getLogger(__name__)

SITE_TEXT_CHARS = 4000
REENRICH_DAYS = 30


def due(row: dict, now: datetime | None = None) -> bool:
    if not row.get("enriched_at"):
        return True
    now = now or datetime.now(UTC)
    return datetime.fromisoformat(row["enriched_at"]) < now - timedelta(days=REENRICH_DAYS)


def _store_email(
    conn, co: dict, email: str, source: str, url: str | None, person: dict | None = None
) -> bool:
    label, matched, conf = label_email(email, co["people"], co.get("domain"))
    if label == "generic":
        person = None  # hello@ on a founder's page is still the company's inbox
    else:
        person = person or matched
        if person:
            label = "founder"
    if not same_org(email, co.get("domain")) and not personal_mail(email) and label != "founder":
        return False  # someone else's address on the page (an investor, a vendor)
    return add_contact(
        conn, co["id"], "email", email, source, url, label, person and person.get("id"), conf
    )


def site(conn, web, co: dict) -> int:
    """Home page + its about/team/contact/careers pages. Returns new contacts."""
    if not co.get("website"):
        return 0
    try:
        home = web.page(co["website"])
    except Blocked as e:
        log.info("site skipped %s: %s", co["website"], e)
        return 0
    pages, new = [home], 0
    for url in site_pages(co["website"], home["links"]):
        try:
            pages.append(web.page(url))
        except Blocked:
            continue
    for p in pages:
        if not p["status"] or p["status"] >= 400:
            continue
        for e in emails_in(p["text"], p["links"]):
            new += _store_email(conn, co, e, "site", p["url"])
        for ph in phones_in(p["text"], p["links"]):
            new += add_contact(conn, co["id"], "phone", ph, "site", p["url"], "generic", None, 0.6)
    text = "\n\n".join(
        f"[{p['url']}]\n{p['text'][:1500]}" for p in pages if p["status"] and p["status"] < 400
    )
    conn.execute("UPDATE leads SET site_text = ? WHERE id = ?", (text[:SITE_TEXT_CHARS], co["id"]))
    return new


def founder_sites(conn, web, co: dict) -> int:
    """Each founder's own site (from LinkedIn or the agent): an address there is theirs."""
    new = 0
    for p in co["people"]:
        if not p.get("site"):
            continue
        try:
            page = web.page(p["site"])
        except Blocked:
            continue
        if page["status"] and page["status"] < 400:
            for e in emails_in(page["text"], page["links"]):
                new += _store_email(conn, co, e, "site", page["url"], p)
    return new


def github(conn, gh: GitHub | None, co: dict) -> int:
    if not gh:
        return 0
    logins = [
        l
        for l in [
            login_of((co.get("links") or {}).get("github")),
            *(login_of(p.get("github")) for p in co["people"]),
        ]
        if l
    ]
    new = 0
    for login in dict.fromkeys(logins):
        authors = gh.commit_authors(login)
        for author, person in founder_emails(authors, co["people"]):
            new += _store_email(conn, co, author["email"], "github", author.get("url"), person)
    return new


def has_founder_email(conn, lead_id: int) -> bool:
    return bool(
        conn.execute(
            "SELECT 1 FROM lead_contacts WHERE lead_id = ? AND kind = 'email' AND label = 'founder'",
            (lead_id,),
        ).fetchone()
    )


def enrich(
    conn, web, co_id: int, source=None, llm=None, gh: GitHub | None = None, use_agent: bool = True
) -> dict:
    """Runs every step for one lead; returns counts. A step that fails is logged and the rest go on."""
    from ..llm import ollama_unavailable

    stats = {"contacts": 0, "agent_contacts": 0, "momentum": False, "timed_out": False}
    co = lead(conn, co_id)
    if source and not co.get("detail_at"):
        source.detail(conn, co_id)
        co = lead(conn, co_id)
    badge, quote = remote.company_badge(co["jobs"])
    conn.execute(
        "UPDATE leads SET remote_badge = ?, remote_quote = ? WHERE id = ?", (badge, quote, co_id)
    )
    for step, client in ((site, web), (founder_sites, web), (github, gh)):
        try:
            stats["contacts"] += step(conn, client, co)
        except RateLimited as e:
            log.info("%s: %s", co["name"], e)
        except Exception:
            log.exception("enrich %s failed for %s", step.__name__, co["name"])
        co = lead(conn, co_id)
    if use_agent and llm is not None:
        if not has_founder_email(conn, co_id):
            try:
                tb = Toolbox(web, gh)
                found, _ = find_contacts(llm, tb, co)
                people = {p["name"].lower(): p for p in co["people"]}
                for c in found:
                    person = people.get((c["person"] or "").lower())
                    if c["kind"] == "email" and not c["verified"]:
                        # Only the name links it to the founder: kept, flagged, worth a look first.
                        stats["agent_contacts"] += add_contact(
                            conn,
                            co_id,
                            "email",
                            c["value"],
                            "agent",
                            c["source_url"],
                            "unverified",
                            person and person["id"],
                            0.3,
                        )
                    elif c["kind"] == "email":
                        stats["agent_contacts"] += _store_email(
                            conn, co, c["value"], "agent", c["source_url"], person
                        )
                    else:
                        stats["agent_contacts"] += add_contact(
                            conn,
                            co_id,
                            "phone",
                            c["value"],
                            "agent",
                            c["source_url"],
                            "founder" if person else "generic",
                            person and person["id"],
                            0.6,
                        )
            except Exception as e:
                if ollama_unavailable(e):
                    stats["timed_out"] = True
                    log.warning(
                        "contact search for %s: Qwen timed out or Ollama was down (%s); retried next run",
                        co["name"],
                        type(e).__name__,
                    )
                else:
                    log.exception("contact search failed for %s", co["name"])
        try:
            m, _ = research_momentum(llm, Toolbox(web, None), co)
            conn.execute(
                "UPDATE leads SET momentum = ? WHERE id = ?",
                (json.dumps(m, ensure_ascii=False), co_id),
            )
            stats["momentum"] = True
        except Exception as e:
            if ollama_unavailable(e):
                stats["timed_out"] = True
                log.warning(
                    "funding research for %s: Qwen timed out or Ollama was down (%s); retried next run",
                    co["name"],
                    type(e).__name__,
                )
            else:
                log.exception("momentum research failed for %s", co["name"])
    if stats["timed_out"]:  # what was found is kept; the lead is enriched again on the next run
        return stats
    set_status(conn, co_id, "enriched", enriched_at=now_utc())
    return stats

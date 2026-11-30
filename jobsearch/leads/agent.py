"""Qwen with web access: searches and reads pages on its own to find founders'
contacts and the company's funding and traction.

Tools: web_search (local SearXNG), fetch_url (guarded, cached: web.py), github_emails. An email or
phone Qwen reports only counts when it is written on a page or search result it saw in this run
(checked here), so a made-up contact can't get in."""

import json
import logging
import re

from .contacts import clean_email, clean_phone, emails_in, phones_in
from .web import Blocked, clip

log = logging.getLogger(__name__)

MAX_FETCHES = 8


class Toolbox:
    """The tools for one agent run, and everything they showed (for checking the answer)."""

    def __init__(self, web, github=None, max_fetches: int = MAX_FETCHES):
        self.web, self.github, self.max_fetches = web, github, max_fetches
        self.seen: dict[str, str] = {}  # url -> text shown (pages and search snippets)
        self.fetches = 0

    def web_search(self, query: str, n: int = 8) -> list[dict] | str:
        results = self.web.search(str(query), int(n) if str(n).isdigit() else 8)
        if not results:
            return "no results (or search is down)"
        for r in results:
            self.seen[r["url"]] = self.seen.get(r["url"], "") + f"\n{r['title']}\n{r['snippet']}"
        return results

    def fetch_url(self, url: str) -> str:
        if self.fetches >= self.max_fetches:
            return f"error: fetch limit ({self.max_fetches}) reached; answer with what you have"
        self.fetches += 1
        try:
            page = self.web.page(str(url))
        except Blocked as e:
            return f"error: not allowed ({e})"
        if not page["status"] or page["status"] >= 400:
            return f"error: HTTP {page['status'] or 'failed'}"
        mail = [h for _, h in page["links"] if h.startswith(("mailto:", "tel:"))]
        text = page["text"] + ("\n" + "\n".join(mail) if mail else "")
        self.seen[url] = text
        links = [f"{t} -> {h}" for t, h in page["links"] if t and h.startswith("http")][:40]
        return clip(text, 5000) + ("\n\nLinks:\n" + "\n".join(links) if links else "")

    def github_emails(self, login: str) -> list[dict] | str:
        if not self.github:
            return "error: GitHub not available"
        authors = self.github.commit_authors(str(login).strip("@/ "))
        for a in authors:
            self.seen[a["url"] or f"github:{login}"] = f"{a['name']} {a['email']}"
        return authors or "no public commit emails"

    def tools(self) -> dict:
        def spec(name, desc, props, required):
            return {
                "type": "function",
                "function": {
                    "name": name,
                    "description": desc,
                    "parameters": {"type": "object", "properties": props, "required": required},
                },
            }

        t = {
            "web_search": (
                spec(
                    "web_search",
                    "Search the web. Returns title, url and snippet for each result.",
                    {
                        "query": {"type": "string"},
                        "n": {"type": "integer", "description": "results, 1-10"},
                    },
                    ["query"],
                ),
                self.web_search,
            ),
            "fetch_url": (
                spec(
                    "fetch_url",
                    "Read a web page as text, with its links (mailto/tel included). "
                    "LinkedIn pages are not allowed.",
                    {"url": {"type": "string"}},
                    ["url"],
                ),
                self.fetch_url,
            ),
        }
        if self.github:
            t["github_emails"] = (
                spec(
                    "github_emails",
                    "Names and emails from the public commits of a GitHub user or "
                    "organization login.",
                    {"login": {"type": "string"}},
                    ["login"],
                ),
                self.github_emails,
            )
        return t

    def shown(self, value: str, url: str | None, kind: str) -> str | None:
        """The page (url) that shows `value`: the cited one if it does, else any page seen this run."""

        def has(text: str) -> bool:
            if kind == "email":
                return value in [e for e in emails_in(text)]
            digits = re.sub(r"\D", "", value)
            tel_links = [("", t) for t in re.findall(r"tel:\S+", text)]
            return any(re.sub(r"\D", "", p) == digits for p in phones_in(text, tel_links))

        if url and url in self.seen and has(self.seen[url]):
            return url
        for u, text in self.seen.items():
            if has(text):
                return u
        return None


CONTACTS_SCHEMA = {
    "type": "object",
    "properties": {
        "contacts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "person": {
                        "type": "string",
                        "description": "the founder's name, or '' for a company address",
                    },
                    "kind": {"type": "string", "enum": ["email", "phone"]},
                    "value": {"type": "string"},
                    "source_url": {"type": "string", "description": "the page that shows it"},
                },
                "required": ["person", "kind", "value", "source_url"],
            },
        },
        "notes": {"type": "string"},
    },
    "required": ["contacts", "notes"],
}

CONTACTS_SYSTEM = """You find public contact details for a startup's founders, for a job seeker's cold email.
Use the tools: search the web, read pages (the founder's personal site, blog, X/Twitter bio via search snippets,
GitHub, podcast or talk pages, the company's site), and read GitHub commit emails.
Rules:
- Report only an email or phone number you actually saw in a tool result, with the URL that showed it.
- Never guess an address from a name pattern.
- Prefer a founder's own address over hello@ / info@ style ones.
- Stop when you have one email per founder, or after a few tries that find nothing."""

MOMENTUM_SCHEMA = {
    "type": "object",
    "properties": {
        "funding": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "round": {"type": "string"},
                    "amount": {"type": "string"},
                    "date": {"type": "string"},
                    "investors": {"type": "string"},
                    "source_url": {"type": "string"},
                },
                "required": ["round", "amount", "date", "source_url"],
            },
        },
        "signals": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "what": {
                        "type": "string",
                        "description": "a launch, customer, growth number, hire, award, press",
                    },
                    "date": {"type": "string"},
                    "source_url": {"type": "string"},
                },
                "required": ["what", "source_url"],
            },
        },
        "summary": {
            "type": "string",
            "description": "2-3 sentences on stage, money raised and traction",
        },
    },
    "required": ["funding", "signals", "summary"],
}

MOMENTUM_SYSTEM = """You research a startup's funding and traction for a job seeker deciding whom to email.
Use web_search (and fetch_url for the best 2-3 results): funding announcements, TechCrunch/press, launch posts,
customer stories, growth numbers, hiring news. Report only facts the tool results showed, each with its URL.
Keep it short. If you find nothing, say so."""


def find_contacts(
    llm, toolbox: Toolbox, company: dict, max_steps: int = 10
) -> tuple[list[dict], list[dict]]:
    """([{person, kind, value, source_url}] that were checked on a page, trace)."""
    founders = "\n".join(
        f"- {p['name']} ({p.get('title') or 'founder'})"
        + (f", X: {p['twitter']}" if p.get("twitter") else "")
        + (f", GitHub: {p['github']}" if p.get("github") else "")
        for p in company["people"]
    )
    links = company.get("links") or {}
    prompt = (
        f"Company: {company['name']} ({company.get('website') or 'no website'})\n"
        f"What it does: {company.get('one_liner') or ''}\n"
        f"Company GitHub: {links.get('github') or 'unknown'}; X: {links.get('twitter') or 'unknown'}\n"
        f"Founders:\n{founders or '- unknown'}\n\n"
        "Find each founder's email address (and a phone number if one is public)."
    )
    answer, trace = llm.agent(
        CONTACTS_SYSTEM, prompt, toolbox.tools(), CONTACTS_SCHEMA, max_steps=max_steps
    )
    checked = []
    for c in answer.get("contacts") or []:
        kind = c.get("kind")
        value = (
            clean_email(c.get("value") or "")
            if kind == "email"
            else clean_phone(c.get("value") or "")
        )
        if not value:
            continue
        url = toolbox.shown(value, c.get("source_url"), kind)
        if not url:
            log.info(
                "agent contact dropped, not on any page it saw: %s (%s)", value, company["name"]
            )
            continue
        checked.append(
            {
                "person": c.get("person") or "",
                "kind": kind,
                "value": value,
                "source_url": url,
                "verified": tied_to_company(value, toolbox.seen.get(url, ""), company),
            }
        )
    return checked, trace


def tied_to_company(value: str, page_text: str, company: dict) -> bool:
    """Does the page tie this contact to this company? (a professor who shares a founder's
    name had his university address picked.) Same domain, or the page names the company or its site."""
    domain = (company.get("domain") or "").lower()
    if domain and value.lower().endswith("@" + domain):
        return True
    text = page_text.lower()
    name = (company.get("name") or "").lower().strip()
    return bool(
        (domain and domain in text)
        or (len(name) >= 4 and re.search(rf"\b{re.escape(name)}\b", text))
    )


def research_momentum(
    llm, toolbox: Toolbox, company: dict, max_steps: int = 8
) -> tuple[dict, list[dict]]:
    prompt = (
        f"Company: {company['name']} ({company.get('website') or ''}), YC {company.get('batch') or ''}.\n"
        f"What it does: {company.get('one_liner') or ''}\n"
        "Find its funding (rounds, amounts, dates, investors) and recent traction."
    )
    answer, trace = llm.agent(
        MOMENTUM_SYSTEM, prompt, toolbox.tools(), MOMENTUM_SCHEMA, max_steps=max_steps
    )
    seen = set(toolbox.seen)
    for key in ("funding", "signals"):  # facts must come from a page or result it saw
        answer[key] = [x for x in answer.get(key) or [] if x.get("source_url") in seen]
    return answer, trace


def trace_json(trace: list[dict], limit: int = 400) -> str:
    return json.dumps([{**t, "result": t["result"][:limit]} for t in trace], ensure_ascii=False)

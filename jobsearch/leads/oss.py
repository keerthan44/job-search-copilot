"""Open-source way in: a company's public GitHub repos the candidate could contribute
to before cold-emailing its founders, and Qwen's 0-10 on how good a way in they are.

It is kept out of Sonnet's rank and has its own sort. The score is saved as
lead_scores param "oss", with a hash of the repo facts. Those facts are not part of the dossier,
so adding this doesn't trigger a rescore or rerank of anything else.

Finding the org is tried in this order:
1. GitHub links on the company's home page.
2. Logins named like its domain or name.
3. A GitHub org search.
A candidate counts only when it is tied to the company: its profile website or a repo's homepage
is on the company's domain, or the company's own site links to it and its name matches. This rules
out a stranger with the same name.

GitHub without GITHUB_TOKEN allows 60 requests an hour, and one company takes about 4-8. With a
token (a free one with no scopes is enough) the limit is 5,000. When the limit is hit, the rest
wait for a later run."""

import json
import logging
import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from urllib.parse import quote_plus

from ..timeutil import now_utc
from .github import GitHub, RateLimited, login_of
from .store import lead, text_hash
from .web import Blocked, host_of

log = logging.getLogger(__name__)

PARAM = "oss"
LABEL = "Open-source way in"
RECHECK_DAYS = 14
MAX_CANDIDATES = 5
TOP_REPOS = 5
STARTER_LABELS = 'label:"good first issue","help wanted"'
NOT_LOGINS = {
    "orgs",
    "sponsors",
    "features",
    "about",
    "pricing",
    "login",
    "join",
    "topics",
    "marketplace",
    "apps",
}
SUFFIXES = ("hq", "org", "inc", "labs", "lab", "dev", "app", "ai", "io", "team", "official")

RUBRIC = """How good a way in are this company's public GitHub repos for the candidate? Could they make a real,
merged contribution there soon, one they'd mention in a cold email to the founders?
10 = the core product (or its SDK / framework) is open source, pushed to in the last month, in a language the
     candidate uses in depth, with open issues (good-first or help-wanted ones are a plus), close to their work.
7  = active public repos tied to the product (SDKs, integrations, CLIs, tools) where the candidate's skills fit.
4  = public repos exist, but small, stale (no push in 6+ months), or in a stack far from the candidate's.
1  = only demos, docs, examples or forks.
Today's date is {today}."""

SYSTEM = """You judge one startup's public GitHub repos for a software engineer in India who wants a remote job
with them and plans to contribute to their open source first. Judge only from the repo facts and the candidate
profile. Follow the rubric exactly. Quote the repo facts you rely on."""


def _norm(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _stem(s: str) -> str:
    for suf in SUFFIXES:
        if s.endswith(suf) and len(s) - len(suf) >= 4:
            return s[: -len(suf)]
    return s


def _on_domain(url: str | None, domain: str | None) -> bool:
    if not url or not domain:
        return False
    h = host_of(url if "://" in url else "https://" + url)
    return h == domain or h.endswith("." + domain)


def _named(owner: dict, co: dict) -> bool:
    """The login or display name is the company's name or domain stem (loosely: 'Luce-Org' ~ 'Lucebox')."""
    names = {
        n
        for n in (_norm(co.get("name")), _norm((co.get("domain") or "").split(".")[0]))
        if len(n) >= 4
    }
    for got in (_norm(owner.get("login")), _norm(owner.get("name"))):
        g = _stem(got)
        if len(g) >= 4 and any(g in n or n in g for n in names):
            return True
    return False


def site_owners(web, co: dict) -> list[str]:
    """GitHub owners the company's home page links to, most-linked first."""
    if not co.get("website") or web is None:
        return []
    try:
        home = web.page(co["website"])
    except Blocked:
        return []
    owners = Counter()
    for _, href in home.get("links") or []:
        if (
            host_of(href) == "github.com"
            and (lg := login_of(href))
            and lg.lower() not in NOT_LOGINS
        ):
            owners[lg] += 1
    return [o for o, _ in owners.most_common()]


def guesses(co: dict) -> list[str]:
    raw = [(co.get("domain") or "").split(".")[0], co.get("name") or ""]
    out = []
    for r in raw:
        for g in (re.sub(r"[^A-Za-z0-9-]", "", r.replace(" ", "-")), _norm(r)):
            if len(g) >= 3 and g.lower() not in {x.lower() for x in out}:
                out.append(g)
    return out


def _repo(r: dict) -> dict:
    return {
        "name": r["name"],
        "url": r.get("html_url"),
        "description": (r.get("description") or "")[:200],
        "language": r.get("language"),
        "stars": r.get("stargazers_count") or 0,
        "forks": r.get("forks_count") or 0,
        "pushed": (r.get("pushed_at") or "")[:10],
        "open_issues": r.get("open_issues_count") or 0,
        "homepage": r.get("homepage") or None,
        "topics": (r.get("topics") or [])[:5],
    }


def check_owner(gh: GitHub, login: str, co: dict, via: str) -> dict | None:
    """The owner's repo facts if it's tied to this company, else None."""
    o = gh.owner(login)
    if not o:
        return None
    kind = "orgs" if o.get("type") == "Organization" else "users"
    repos = [r for r in gh.repos(o["login"], kind) if not r.get("fork") and not r.get("archived")]
    domain = (co.get("domain") or "").lower()
    tied = (
        _on_domain(o.get("blog"), domain)
        or any(_on_domain(r.get("homepage"), domain) for r in repos)
        or (via == "site" and (_named(o, co) or kind == "orgs"))
    )
    if not tied:
        return None
    top = sorted(
        repos,
        key=lambda r: (r.get("stargazers_count") or 0, r.get("pushed_at") or ""),
        reverse=True,
    )
    return {
        "login": o["login"],
        "url": o.get("html_url") or f"https://github.com/{o['login']}",
        "kind": kind,
        "via": via,
        "repo_count": len(repos),
        "repos": [_repo(r) for r in top[:TOP_REPOS]],
    }


def find_org(gh: GitHub, web, co: dict) -> dict | None:
    tried: set[str] = set()
    cands = [(lg, "site") for lg in site_owners(web, co)] + [(lg, "name") for lg in guesses(co)]

    def attempt(pairs) -> dict | None:
        for lg, via in pairs:
            if lg.lower() in tried or len(tried) >= MAX_CANDIDATES:
                continue
            tried.add(lg.lower())
            if found := check_owner(gh, lg, co, via):
                return found
        return None

    if found := attempt(cands):
        return found
    if len(tried) < MAX_CANDIDATES and co.get("name"):
        return attempt((lg, "search") for lg in gh.search_orgs(co["name"]))
    return None


def starter_query(org: dict) -> str:
    who = "org" if org["kind"] == "orgs" else "user"
    return f"{who}:{org['login']} is:issue is:open {STARTER_LABELS}"


def lookup(conn, gh: GitHub, web, co_id: int) -> dict:
    """Finds the org and its repos and saves them in leads.oss. Raises RateLimited."""
    co = lead(conn, co_id)
    org = find_org(gh, web, co)
    if org and org["repo_count"]:
        q = starter_query(org)
        org["starter_issues"] = gh.issue_count(q)
        org["starter_url"] = f"https://github.com/search?type=issues&q={quote_plus(q)}"
    facts = org or {"login": None}
    conn.execute(
        "UPDATE leads SET oss = ?, oss_at = ? WHERE id = ?",
        (json.dumps(facts, ensure_ascii=False), now_utc(), co_id),
    )
    return facts


def due(row: dict, now: datetime | None = None) -> bool:
    if not row.get("oss_at"):
        return True
    return datetime.fromisoformat(row["oss_at"]) < (now or datetime.now(UTC)) - timedelta(
        days=RECHECK_DAYS
    )


def facts_text(co: dict) -> str:
    o = co.get("oss") or {}
    lines = [
        f"Company: {co['name']} - {co.get('one_liner') or ''}",
        f"GitHub: {o.get('url')} ({o.get('repo_count', 0)} public repos that aren't forks or archived)",
    ]
    for r in o.get("repos") or []:
        lines.append(
            f"- {r['name']} [{r.get('language') or 'no language'}] {r['stars']} stars, {r['forks']} forks, "
            f"last push {r.get('pushed') or '?'}, {r['open_issues']} open issues/PRs"
            + (f", topics: {', '.join(r['topics'])}" if r.get("topics") else "")
            + (f": {r['description']}" if r.get("description") else "")
        )
    lines.append(
        f"Open good-first-issue / help-wanted issues across the org: {o.get('starter_issues', 0)}"
    )
    return "\n".join(lines)


def score(conn, llm, co_id: int, profile_text: str, today: str, force: bool = False) -> int | None:
    """Qwen's 0-10 from the repo facts (0 without a call when there are none). None if not looked up yet."""
    from .score import SCHEMA, save_score

    co = lead(conn, co_id)
    if co.get("oss") is None:
        return None
    if not (co["oss"].get("login") and co["oss"].get("repos")):
        reason = (
            "No public GitHub repos found for this company."
            if not co["oss"].get("login")
            else f"Their GitHub ({co['oss']['url']}) has no public repos that aren't forks or archived."
        )
        save_score(conn, co_id, PARAM, 0, reason, None, text_hash(reason))
        return 0
    text = facts_text(co)
    h = text_hash(text)
    old = co["scores"].get(PARAM)
    if old and old["dossier_hash"] == h and not force:
        return old["score"]
    prompt = (
        f"RUBRIC ({LABEL}):\n{RUBRIC.format(today=today)}\n\nCANDIDATE PROFILE:\n{profile_text}\n\n"
        f"REPO FACTS:\n{text}"
    )
    ans = llm.json(SYSTEM, prompt, SCHEMA)
    s = max(0, min(10, int(ans.get("score", 0))))
    reason = (ans.get("reason") or "").strip()
    if ans.get("quotes"):
        reason += "\nQuotes: " + " | ".join(q for q in ans["quotes"][:3] if q)
    save_score(conn, co_id, PARAM, s, reason, getattr(llm, "model", None), h)
    return s


__all__ = ["RateLimited", "lookup", "score", "due", "find_org", "LABEL", "PARAM"]

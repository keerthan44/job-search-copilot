"""Founders' emails from public GitHub commits.

A commit carries its author's name and email. For a company's GitHub org, the latest commits of
its most recently pushed public repos are read, and an author email counts when the author's name
(or the address) matches a founder. For a person's login, their public push events are read.
noreply addresses are dropped.

Without a token GitHub allows 60 requests an hour; with GITHUB_TOKEN in .env, 5,000. When the
limit is hit, `RateLimited` is raised and the company is tried again on a later run."""

import logging
import re
import time
from urllib.parse import urlparse

from .contacts import clean_email, match_person, name_parts

log = logging.getLogger(__name__)
API = "https://api.github.com"


class RateLimited(Exception):
    def __init__(self, reset: float):
        super().__init__(f"GitHub rate limit until {time.strftime('%H:%M', time.localtime(reset))}")
        self.reset = reset


def login_of(url: str | None) -> str | None:
    """'https://github.com/acme' -> 'acme'; repo and other paths -> the owner."""
    if not url:
        return None
    p = urlparse(url if "://" in url else "https://" + url)
    if (p.hostname or "").removeprefix("www.") != "github.com":
        return None
    parts = [x for x in p.path.split("/") if x]
    if not parts or parts[0] in {"orgs", "features", "about", "sponsors", "topics", "marketplace"}:
        return parts[1] if len(parts) > 1 and parts[0] == "orgs" else None
    return parts[0]


class GitHub:
    def __init__(self, client, token: str | None = None):
        self.client, self.token = client, token
        self.reset_at = 0.0
        self.on_rejected = None  # called once if GitHub rejects the token (expired or revoked)

    def _get(self, path: str, **params):
        if time.time() < self.reset_at:
            raise RateLimited(self.reset_at)
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        r = self.client.get(API + path, params=params, headers=headers, timeout=20)
        if r.status_code == 401 and self.token:  # Carry on without it (60 an hour) and say so once
            log.warning("GitHub rejected GITHUB_TOKEN (expired or revoked); going on without it")
            self.token = None
            if self.on_rejected:
                try:
                    self.on_rejected()
                except Exception:
                    log.exception("token-rejected note failed")
            return self._get(path, **params)
        if r.status_code in (403, 429) and r.headers.get("x-ratelimit-remaining") == "0":
            self.reset_at = float(r.headers.get("x-ratelimit-reset") or time.time() + 3600)
            raise RateLimited(self.reset_at)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    def owner(self, login: str) -> dict | None:
        return self._get(f"/users/{login}")

    def repos(self, login: str, kind: str = "orgs", n: int = 30) -> list[dict]:
        """Public repos, most recently pushed first. kind: 'orgs' or 'users'."""
        extra = {} if kind == "orgs" else {"type": "owner"}
        return self._get(f"/{kind}/{login}/repos", sort="pushed", per_page=n, **extra) or []

    def search_orgs(self, text: str, n: int = 3) -> list[str]:
        out = self._get("/search/users", q=f"{text} type:org", per_page=n) or {}
        return [i["login"] for i in out.get("items") or []][:n]

    def issue_count(self, query: str) -> int:
        out = self._get("/search/issues", q=query, per_page=1) or {}
        return int(out.get("total_count") or 0)

    def commit_authors(self, login: str, repos: int = 4, per_repo: int = 30) -> list[dict]:
        """[{name, email, url}] from the org's/user's recently pushed repos and public push events."""
        out: dict[str, dict] = {}
        owner = self._get(f"/users/{login}")
        if not owner:
            return []
        if owner.get("email") and (e := clean_email(owner["email"])):
            out[e] = {"name": owner.get("name") or login, "email": e, "url": owner.get("html_url")}
        kind = "orgs" if owner.get("type") == "Organization" else "users"
        for repo in (self._get(f"/{kind}/{login}/repos", sort="pushed", per_page=repos) or [])[
            :repos
        ]:
            if repo.get("fork"):
                continue
            for c in self._get(f"/repos/{repo['full_name']}/commits", per_page=per_repo) or []:
                a = (c.get("commit") or {}).get("author") or {}
                if (e := clean_email(a.get("email") or "")) and e not in out:
                    out[e] = {"name": a.get("name") or "", "email": e, "url": c.get("html_url")}
        if kind == "users":
            for ev in self._get(f"/users/{login}/events/public", per_page=50) or []:
                for c in (ev.get("payload") or {}).get("commits") or []:
                    a = c.get("author") or {}
                    if (e := clean_email(a.get("email") or "")) and e not in out:
                        out[e] = {
                            "name": a.get("name") or "",
                            "email": e,
                            "url": f"https://github.com/{ev.get('repo', {}).get('name', '')}/commit/{c.get('sha', '')}",
                        }
        return list(out.values())


def founder_emails(authors: list[dict], people: list[dict]) -> list[tuple[dict, dict]]:
    """[(author, person)] for commit authors who are founders, by commit name or the address."""
    found = []
    for a in authors:
        person = None
        parts = set(name_parts(a.get("name") or ""))
        for p in people:
            pp = name_parts(p.get("name") or "")
            if pp and len(parts) >= 2 and pp[0] in parts and pp[-1] in parts:
                person = p
                break
        person = person or match_person(a["email"], people)
        if person and not re.search(r"(?:bot|ci|deploy|action)s?\b", a.get("name") or "", re.I):
            found.append((a, person))
    return found

"""Y Combinator companies → their ATS boards. Most YC startups post on Ashby, Greenhouse,
Lever or Workable; once a board is in ats_boards, polling reads it like any other.

The list is yc-oss/api's hiring.json (the leads' YC source reads the same file): public JSON rebuilt
daily from YC's directory, with each company's website, batch and isHiring. YC's own "Work at a
Startup" needs a login and isn't used.

Each company is looked at once, in two steps:
  site   its website's home page, and one careers page linked from it, for links to a board. A board
         the company links to is its own (leads/ats.py's rule), so it's registered as is.
  guess  only when the site shows none: slugs from its YC slug, name and domain, tried on each portal's
         API. A 404 is no board. A hit is registered only when the board shows it's the same company:
         the company's domain in a job post, or its name next to "Y Combinator"/"YC" in one. A board
         name equal to the company's isn't enough: a bare guess once picked another company ("rivet"
         on Ashby was a hardware maker), and Workable had a "Stream" and a "Dover" that weren't.
         An empty board can't show it, so it waits for the recheck.
A company where nothing was found is looked at again after `recheck_days`; one with a board, never;
one where a portal kept erroring ("unsure") after `unsure_days`, so it can't hold up the pass.
What was found is kept in sync_state as ats_yc:{YC slug} = "{checked_at} {result}"."""

import html
import logging
import re
from datetime import datetime, timedelta
from urllib.parse import urljoin, urlparse

import httpx

from .. import db
from ..leads.sources.yc import LIST_URL, batch_date, in_scope
from ..leads.web import MAX_BYTES, UA
from ..timeutil import now_utc
from . import boards as B
from .discover import register
from .fetch import Fetcher

log = logging.getLogger(__name__)

# Portals guessed on. Workable is left out (seen in a dry run): it answered 429 within ~60 requests, and its
# accounts are mostly small firms with plain names ("stream", "dover", "logical" all matched by name).
# A Workable board linked from a company's site is still registered.
PORTALS = ("ashby", "greenhouse", "lever")
STATE = "ats_yc:"
CAREERS = re.compile(
    r"\b(?:careers?|jobs|join(?: us)?|hiring|work with us|open roles|positions)\b", re.I
)
_URL = re.compile(r"https?://[^\s\"'<>\\)]+", re.I)
_HREF = re.compile(r"""href\s*=\s*["']([^"'#]+)""", re.I)
_YC = r"(?:\bY\s?Combinator\b|\bYC\b)"
NEAR = 200  # characters between the company's name and "YC" in one job post


def _domain(website: str | None) -> str:
    host = (urlparse(website or "").hostname or "").lower()
    return host.removeprefix("www.")


def companies(
    fetcher, years_back: float = 0, hiring_only: bool = True, url: str = LIST_URL
) -> list[dict]:
    """The YC companies in scope, newest batch first. years_back 0: every batch."""
    status, data = fetcher.get(url)
    if status != 200 or not isinstance(data, list):
        raise RuntimeError(f"YC list unreadable (HTTP {status}): {url}")
    keep = [
        c
        for c in data
        if c.get("slug")
        and (
            in_scope(c, years_back, hiring_only=hiring_only)
            if years_back
            else c.get("status") == "Active" and (c.get("isHiring") or not hiring_only)
        )
    ]
    return sorted(
        keep,
        key=lambda c: (batch_date(c.get("batch")) or datetime.min.date()).isoformat(),
        reverse=True,
    )


def candidates(c: dict) -> list[str]:
    """Board slugs a company would likely pick: its YC slug, its name run together and hyphenated, its domain's first label."""
    name = (c.get("name") or "").lower()
    name = re.sub(r"\b(inc|llc|ltd|corp|co)\b\.?", "", name).strip()
    out = [
        c.get("slug") or "",
        re.sub(r"[^a-z0-9]", "", name),
        re.sub(r"[^a-z0-9]+", "-", name).strip("-"),
        _domain(c.get("website")).split(".")[0],
    ]
    seen, keep = set(), []
    for s in out:
        if len(s) >= 2 and s not in seen:
            seen.add(s)
            keep.append(s)
    return keep


def boards_in(page: str, base: str) -> list[tuple[str, str]]:
    """(kind, slug) for every board link in a page's HTML."""
    found, page = [], (page or "").replace("\\/", "/")  # JSON in the page (Next.js) escapes slashes
    for url in _URL.findall(html.unescape(page)) + [urljoin(base, h) for h in _HREF.findall(page)]:
        hit = B.slug_from_url(url)
        if hit and hit not in found:  # every portal with a reader; PORTALS is for guessing only
            found.append(hit)
    return found


def careers_links(page: str, base: str, n: int = 1) -> list[str]:
    """Up to n links on the company's own host whose path reads like a careers page."""
    host = _domain(base)
    out = []
    for h in _HREF.findall(page or ""):
        url = urljoin(base, html.unescape(h))
        p = urlparse(url)
        if (
            p.scheme in ("http", "https")
            and _domain(url) == host
            and url.rstrip("/") != base.rstrip("/")
            and CAREERS.search(p.path.replace("/", " ").replace("-", " ").replace("_", " "))
            and url not in out
        ):
            out.append(url)
    return out[:n]


def same_company(c: dict, jobs: list[dict]) -> str | None:
    """Why a guessed board is this company's ("domain", "yc"), or None."""
    domain = _domain(c.get("website"))
    text = "\n".join(f"{j.get('description') or ''}\n{j.get('url') or ''}" for j in jobs)
    if domain and "." in domain and re.search(rf"\b{re.escape(domain)}\b", text, re.I):
        return "domain"
    name = (c.get("name") or "").strip()
    if len(name) >= 3:
        n = rf"\b{re.escape(name)}\b"
        near = re.compile(rf"{n}[\s\S]{{0,{NEAR}}}?{_YC}|{_YC}[\s\S]{{0,{NEAR}}}?{n}", re.I)
        if any(near.search(j.get("description") or "") for j in jobs):
            return "yc"
    return None


def html_fetcher(per_host: int = 2) -> Fetcher:
    """A Fetcher for company sites: asks for HTML, and every site is its own host, so 2 at once each is plenty.
    Pages are cut at 512 KB (MAX_BYTES, as the leads' Web) and dropped after 30 s; only HTML is read."""
    return Fetcher(
        per_host=per_host,
        retries=1,
        max_bytes=MAX_BYTES,
        deadline=30,
        text_types=("html",),
        client=httpx.Client(
            timeout=20,
            follow_redirects=False,
            headers={"User-Agent": UA, "Accept": "text/html,application/xhtml+xml"},
        ),
    )


def _due(conn, cos: list[dict], recheck_days: float, unsure_days: float, now: str) -> list[dict]:
    ago = lambda d: (datetime.fromisoformat(now) - timedelta(days=d)).isoformat(timespec="seconds")
    cutoff = {"none": ago(recheck_days), "unsure": ago(unsure_days)}
    like = STATE.replace("_", "\\_") + "%"
    done = {
        r["key"][len(STATE) :]: r["value"]
        for r in conn.execute(
            "SELECT key, value FROM sync_state WHERE key LIKE ? ESCAPE '\\'", (like,)
        )
    }
    due = []
    for c in cos:
        last = done.get(c["slug"])
        at, _, result = (last or "").partition(" ")
        if last is None or (result in cutoff and at < cutoff[result]):
            due.append(c)
    return due


def _check_sites(fetcher, cos: list[dict]) -> dict[str, list]:
    """YC slug → boards linked from the company's home page or its careers page. None: the site couldn't be read."""
    homes = [c for c in cos if c.get("website")]
    found: dict[str, list | None] = {c["slug"]: [] for c in cos}
    res = fetcher.get_many([c["website"] for c in homes], as_text=True)
    second = []
    for c, (status, page) in zip(homes, res):
        if status != 200 or not isinstance(page, str):
            found[c["slug"]] = None
            continue
        found[c["slug"]] = boards_in(page, c["website"])
        if not found[c["slug"]]:
            second += [(c, u) for u in careers_links(page, c["website"])]
    for (c, url), (status, page) in zip(
        second, fetcher.get_many([u for _, u in second], as_text=True)
    ):
        if status == 200 and isinstance(page, str):
            found[c["slug"]] += [b for b in boards_in(page, url) if b not in found[c["slug"]]]
    return found


def _guess(fetcher, cos: list[dict], portals) -> dict[str, list]:
    """YC slug → [(kind, slug, why)] for guessed boards that show they're the company's. None: a request failed."""
    asks = [(c, kind, s) for c in cos for s in candidates(c) for kind in portals]
    res = fetcher.get_many([B.api_url(kind, s) for _, kind, s in asks])
    out: dict[str, list | None] = {c["slug"]: [] for c in cos}
    for (c, kind, s), (status, data) in zip(asks, res):
        if status in (404, 400, 401, 403, 410) or out[c["slug"]] is None:
            continue
        if status != 200:
            out[c["slug"]] = None  # unsure; looked at again next run
            continue
        if data is None or any(k == kind for k, _, _ in out[c["slug"]]):
            continue
        jobs = B.parse(kind, s, data)
        why = same_company(c, jobs)
        if why:
            out[c["slug"]].append((kind, s, why))
        else:
            log.info(
                "YC %s: %s board %r (%d jobs) doesn't show it's theirs",
                c["slug"],
                kind,
                s,
                len(jobs),
            )
    return out


def seed_yc(
    conn,
    fetcher,
    site_fetcher=None,
    years_back: float = 0,
    hiring_only: bool = True,
    per_run: int = 600,
    recheck_days: float = 30,
    unsure_days: float = 3,
    portals=PORTALS,
    guess: bool = True,
    chunk: int = 50,
    now: str | None = None,
    cos: list[dict] | None = None,
    beat=lambda: None,
    should_stop=lambda: False,
) -> dict:
    """Boards for YC companies not looked at yet (or found with none `recheck_days` ago), at most `per_run`.
    fetcher reads the portals' APIs; site_fetcher the companies' sites (HTML). Returns counts; "left" is
    how many were due and not reached (per_run or a stop)."""
    now = now or now_utc()
    own = site_fetcher is None
    site_fetcher = site_fetcher or html_fetcher()
    try:
        return _seed(
            conn,
            fetcher,
            site_fetcher,
            years_back,
            hiring_only,
            per_run,
            recheck_days,
            unsure_days,
            portals,
            guess,
            chunk,
            now,
            cos,
            beat,
            should_stop,
        )
    finally:
        if own:
            site_fetcher.close()


def _seed(
    conn,
    fetcher,
    site_fetcher,
    years_back,
    hiring_only,
    per_run,
    recheck_days,
    unsure_days,
    portals,
    guess,
    chunk,
    now,
    cos,
    beat,
    should_stop,
) -> dict:
    cos = companies(fetcher, years_back, hiring_only) if cos is None else cos
    all_due = _due(conn, cos, recheck_days, unsure_days, now)
    due = all_due[:per_run]
    stats = {
        "companies": len(cos),
        "due": len(all_due),
        "checked": 0,
        "site": 0,
        "guessed": 0,
        "none": 0,
        "unsure": 0,
        "added": 0,
    }
    for i in range(0, len(due), chunk):
        if should_stop():
            break
        part = due[i : i + chunk]
        sites = _check_sites(site_fetcher, part)
        rest = [c for c in part if not sites[c["slug"]]]
        guesses = _guess(fetcher, rest, portals) if guess else {}
        for c in part:
            on_site, guessed = sites[c["slug"]] or [], guesses.get(c["slug"])
            found = [(k, s, "site") for k, s in on_site] or guessed or []
            # a portal errored: tried again after unsure_days
            unsure = not found and guessed is None and guess
            for kind, slug, _ in found:
                stats["added"] += register(conn, kind, slug, "yc", c.get("name"))
            stats["checked"] += 1
            stats[
                "unsure" if unsure else "site" if on_site else "guessed" if found else "none"
            ] += 1
            result = " ".join(f"{why}:{k}:{s}" for k, s, why in found) or (
                "unsure" if unsure else "none"
            )
            db.set_state(conn, STATE + c["slug"], f"{now} {result}")
        beat()
    stats["left"] = len(all_due) - stats["checked"]
    return stats

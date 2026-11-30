"""A company's open jobs from its public job board (for funding-news leads).

The board is found from links on the company's own site (home page, then its careers/jobs page),
never by guessing a board name from the company name: a validation run found guesses picked
other companies ("rivet" on Ashby was a hardware maker). Public JSON endpoints, no key:
  Ashby       https://api.ashbyhq.com/posting-api/job-board/{name}
  Greenhouse  https://boards-api.greenhouse.io/v1/boards/{token}/jobs
  Lever       https://api.lever.co/v0/postings/{company}?mode=json
  Workable    https://apply.workable.com/api/v1/widget/accounts/{account}
  YC          https://www.ycombinator.com/companies/{slug}/jobs (the page's data-page JSON)
Jobs come back in lead_jobs' shape; "Remote" is added to the location when the board flags it, so
remote.py's badge reads it."""

import logging
import re
from urllib.parse import urlparse

from .web import Blocked

log = logging.getLogger(__name__)

BOARDS = [
    ("ashby", re.compile(r"https?://jobs\.ashbyhq\.com/([^/?#\"']+)", re.I)),
    (
        "greenhouse",
        re.compile(
            r"https?://(?:job-)?boards(?:\.eu)?\.greenhouse\.io/(?:embed/job_board\?for=)?([^/?#&\"']+)",
            re.I,
        ),
    ),
    ("lever", re.compile(r"https?://jobs\.(?:eu\.)?lever\.co/([^/?#\"']+)", re.I)),
    ("workable", re.compile(r"https?://apply\.workable\.com/([^/?#\"']+)", re.I)),
    ("yc", re.compile(r"https?://(?:www\.)?ycombinator\.com/companies/([^/?#\"']+)/jobs", re.I)),
]
CAREERS = re.compile(
    r"\b(?:careers?|jobs|join(?:-us| us)?|hiring|work-with-us|open-roles|positions)\b", re.I
)
SKIP_SLUGS = {"embed", "api", "v1", "jobs", "careers", "boards"}


def board_in(links: list) -> tuple[str, str] | None:
    """(kind, slug) of the first job board among a page's links [(text, href)]."""
    for _, href in links:
        for kind, rx in BOARDS:
            m = rx.match(href or "")
            if m and m.group(1).lower() not in SKIP_SLUGS:
                return kind, m.group(1)
    return None


def _remote(loc: str | None, flag: bool) -> str | None:
    if flag and not re.search(r"remote", loc or "", re.I):
        return f"{loc} (Remote)" if loc else "Remote"
    return loc


def jobs_from(web, kind: str, slug: str) -> list[dict]:
    if kind == "ashby":
        d = web.raw(
            f"https://api.ashbyhq.com/posting-api/job-board/{slug}", accept_json=True
        ).json()
        return [
            {
                "title": j.get("title") or "",
                "kind": j.get("department") or j.get("team"),
                "location": _remote(
                    j.get("location"), j.get("isRemote") or j.get("workplaceType") == "Remote"
                ),
                "url": j.get("jobUrl"),
            }
            for j in d.get("jobs") or []
            if j.get("isListed", True)
        ]
    if kind == "greenhouse":
        d = web.raw(
            f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", accept_json=True
        ).json()
        return [
            {
                "title": j.get("title") or "",
                "location": (j.get("location") or {}).get("name"),
                "url": j.get("absolute_url"),
            }
            for j in d.get("jobs") or []
        ]
    if kind == "lever":
        d = web.raw(f"https://api.lever.co/v0/postings/{slug}?mode=json", accept_json=True).json()
        return [
            {
                "title": j.get("text") or "",
                "kind": (j.get("categories") or {}).get("team"),
                "location": _remote(
                    (j.get("categories") or {}).get("location"), j.get("workplaceType") == "remote"
                ),
                "url": j.get("hostedUrl"),
            }
            for j in d or []
        ]
    if kind == "workable":
        d = web.raw(
            f"https://apply.workable.com/api/v1/widget/accounts/{slug}", accept_json=True
        ).json()
        return [
            {
                "title": j.get("title") or "",
                "kind": j.get("department"),
                "location": _remote(
                    ", ".join(x for x in (j.get("city"), j.get("country")) if x) or None,
                    bool(j.get("telecommuting")),
                ),
                "url": j.get("url") or j.get("shortlink"),
            }
            for j in d.get("jobs") or []
        ]
    if kind == "yc":
        from .sources.yc import page_props, parse_page

        r = web.raw(f"https://www.ycombinator.com/companies/{slug}/jobs")
        props = page_props(r.text) if r.status_code == 200 else None
        return parse_page(props)["jobs"] if props else []
    return []


def find_jobs(web, website: str, name: str = "") -> tuple[str | None, list[dict]]:
    """(board URL, jobs). Looks at the home page's links, then at its careers pages' links."""
    try:
        home = web.page(website)
    except Blocked:
        return None, []
    found = board_in(home["links"])
    if not found:
        host = (urlparse(website).hostname or "").removeprefix("www.")
        careers = [
            h
            for t, h in home["links"]
            if (urlparse(h).hostname or "").removeprefix("www.") == host
            and (
                CAREERS.search(urlparse(h).path.replace("/", " ").replace("-", " "))
                or CAREERS.search(t or "")
            )
        ]
        for url in list(dict.fromkeys(careers))[:2]:
            try:
                page = web.page(url)
            except Blocked:
                continue
            if found := board_in(page["links"]):
                break
    if not found:
        return None, []
    kind, slug = found
    try:
        jobs = jobs_from(web, kind, slug)
    except Exception as e:
        log.info("%s board %s for %s unreadable: %s", kind, slug, name or website, e)
        return None, []
    board = {
        "ashby": f"https://jobs.ashbyhq.com/{slug}",
        "greenhouse": f"https://boards.greenhouse.io/{slug}",
        "lever": f"https://jobs.lever.co/{slug}",
        "workable": f"https://apply.workable.com/{slug}",
        "yc": f"https://www.ycombinator.com/companies/{slug}/jobs",
    }[kind]
    return board, [j for j in jobs if j.get("title")]

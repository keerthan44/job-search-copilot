"""Jobicy (jobicy.com), a remote-only job board, through its free public Jobs API.

Docs: https://jobicy.com/jobs-rss-feed (checked Nov 2026). GET https://jobicy.com/api/jobs answers up to 100
jobs published in the last 7 days (each shows up 3 hours after it is posted), newest first, with
nextCursor for the next page. No key: the paid Commercial key is what swaps `url` for the employer's ATS
link, so without it url is always the Jobicy listing. Their fair use: credit Jobicy and keep the
application button on the Jobicy URL as given (so url is that listing), at most 1 request per second
per IP (429 carries Retry-After: 1), and don't schedule at minute :00. robots.txt doesn't
touch /api/; it disallows /go/ and /away.php, which this never requests.

jobGeo is where the candidate may live ("Anywhere", "APAC", "USA", "Canada,  USA", "Philippines"...).
India is not one of Jobicy's locations, so the default search is geo=apac: it returns the "Anywhere"
jobs as well as the APAC ones (61 of the first 100 were "Anywhere"). jobGeo goes into
`location` ("Anywhere" as "Worldwide", a list as "APAC; EMEA; USA"), and poll_feeds keeps only the
allowed regions: "Philippines" or "Canada; USA" is dropped, "APAC" and "Worldwide" kept.

The Jobicy listing has no application form: its "Apply Now" opens Jobicy's own sign-in before it shows
the employer's link. So jobicy.com belongs in ats.review_only_hosts.

Options (ats.feed_options.jobicy): geos, industries, max_pages.
"""

import logging
import re
import time
from urllib.parse import urlencode, urlparse

from .. import boards
from . import NeedsHuman

log = logging.getLogger(__name__)

NAME = "jobicy"
EVERY_HOURS = 6  # a 7-day window that moves 3 h behind; 6 h misses nothing

API = "https://jobicy.com/api/jobs"
GEOS = [
    "apac"
]  # Jobicy location slugs; apac includes "Anywhere". Add "usa" once US-only roles are wanted.
INDUSTRIES = []  # category slugs (engineering, admin = DevOps, data-science); [] = every category
MAX_PAGES = 5  # 100 jobs a page; geo=apac filled 3 pages (215 jobs) in the 7-day window
GAP = 1.1  # seconds between requests: their limit is 1 a second per IP
SKIP_TYPES = {"Part-Time", "Internship", "Temporary"}
_sleep = time.sleep  # tests replace it
_now = time.time  # and this

_HREF = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.I)


def _location(geo: str | None) -> str | None:
    parts = [p.strip() for p in (geo or "").split(",") if p.strip()]
    return "; ".join("Worldwide" if p.lower() == "anywhere" else p for p in parts) or None


def to_job(j: dict) -> dict | None:
    """One API job → boards._job's shape, or None for a part-time or internship-only role."""
    types = {t for t in j.get("jobType") or [] if t}
    if types and types <= SKIP_TYPES:
        return None
    html = j.get("jobDescription") or ""
    links = [
        u
        for u in dict.fromkeys(_HREF.findall(html))
        if u.startswith("http") and not (urlparse(u).hostname or "").lower().endswith("jobicy.com")
    ]
    return {
        **boards._job(
            native_id=str(j["id"]) if j.get("id") else None,
            url=j.get("url") or None,
            title=(j.get("jobTitle") or "").strip(),
            company=(j.get("companyName") or "").strip() or None,
            location=_location(j.get("jobGeo")),
            remote=True,
            workplace="Remote",
            department=", ".join(j.get("jobIndustry") or []) or None,
            description=boards.plain(html),
            posted_at=j.get("pubDate") or None,
        ),
        "links": links,
    }


def _page(ctx, url: str, first: bool):
    """The page's answer, or None to end this search. The very first request failing fails the feed."""
    status, data = ctx.fetcher.get(url)
    if status == 403 or (status == 200 and not isinstance(data, dict)):
        raise NeedsHuman(
            f"Jobicy's jobs API answered HTTP {status} with no job list (a bot check?)", url
        )
    if status == 200 and data.get("success") is not False:
        return data
    why = (
        f"Jobicy answered success:false: {data.get('error') or data.get('message') or 'no message'}"
        if status == 200
        else f"Jobicy API: HTTP {status}"
    )
    if first:
        raise RuntimeError(why)
    log.warning("jobicy: %s on %s; this search ends here", why, url)
    return None


def _off_the_hour() -> None:
    """Their fair use: no requests at minute :00, when most integrations run. Waits until :01."""
    now = _now()
    if int(now // 60) % 60 == 0:
        _sleep(60 - now % 60)


def fetch(ctx) -> list[dict]:
    _off_the_hour()
    opt = ctx.options or {}
    geos = opt.get("geos") or GEOS
    industries = opt.get("industries") or [None]
    pages = int(opt.get("max_pages") or MAX_PAGES)
    seen, jobs, n = set(), [], 0
    for geo in geos:
        for industry in industries:
            params = {"count": 100, "geo": geo, **({"industry": industry} if industry else {})}
            cursor = None
            for _ in range(pages):
                url = f"{API}?{urlencode({**params, **({'cursor': cursor} if cursor else {})})}"
                if n:
                    _sleep(GAP)
                data = _page(ctx, url, first=not n)
                n += 1
                if data is None:
                    break
                for raw in data.get("jobs") or []:
                    job = to_job(raw) if isinstance(raw, dict) else None
                    if job and job["native_id"] and job["native_id"] not in seen:
                        seen.add(job["native_id"])
                        jobs.append(job)
                cursor = data.get("nextCursor")
                if not cursor:
                    break
    return jobs

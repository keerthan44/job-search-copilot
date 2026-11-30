"""AI Dev Jobs (aidevboard.com), an AI/ML-only job board, through its free public REST API.

The board copies AI companies' own postings (mostly Ashby, Greenhouse and Lever) and gives, per job, the
company's apply link (apply_url), a location string, workplace (remote/hybrid/onsite) and remote_scope
(global, restricted, unknown, not_remote). url here is apply_url, so the company's ATS board is registered
and read from then on, and posting_key dedups the job against that board.

Access (checked Nov 2026): robots.txt allows everything; the terms say "Public read endpoints are open and
free, with hourly throttles" and ask only that the service isn't scraped "beyond API rate limits" (anonymous:
200 requests an hour per IP, X-RateLimit-* headers). A run here is about a dozen requests, every 6 h.
Docs: https://aidevboard.com/llms-full.txt, https://aidevboard.com/openapi.yaml. No key is used.

Searches: remote jobs only, read by location so that what comes back can hire from India: remote_scope=global
(explicit worldwide hiring), location=India (partial match: "India", "Remote (India)"), bare "Remote" with an
unknown scope, "Anywhere". A plain workplace=remote search is ~1,700 jobs, nearly all "Remote (US)".
A job the board marks region-restricted is kept only when its location is in the allowed regions
(relevance.location_ok with ats.rules.regions), so adding "us" there later keeps US-restricted jobs. A job the
board labels remote_scope=global is trusted as worldwide even when its location is a city ("Atlanta, GA"):
"(worldwide)" is appended to the location so the rules and Qwen see it. Every search asks only for jobs
posted within ats.max_age_days (default 30), so pages aren't spent on postings the pipeline would skip.

Options (ats.feed_options.aidevboard):
    searches: [{location: India}, ...]   query parameters per search (workplace=remote is added)
    max_pages: 5                          pages of 50 read per search
"""

import logging
import re
from urllib.parse import urlencode

from ..boards import _job, plain
from ..relevance import DEFAULT_REGIONS, REGIONS, location_ok, regions_of
from . import NeedsHuman

log = logging.getLogger(__name__)

NAME = "aidevboard"
EVERY_HOURS = 6

API = "https://aidevboard.com/api/v1/jobs"
SEARCHES = [
    {"remote_scope": "global"},
    {"location": "India"},
    {"location": "Remote", "remote_scope": "unknown"},
    {"location": "Anywhere"},
]
PAGE = 50  # the API's maximum
MAX_PAGES = 5
SKIP_TYPES = {"internship", "part-time", "temporary"}


def to_job(j: dict, regions=DEFAULT_REGIONS) -> dict | None:
    """One API job → boards._job's shape, or None when it isn't an open remote job in the allowed regions."""
    if (j.get("status") or "active") != "active" or (j.get("workplace") or "").lower() != "remote":
        return None
    if (j.get("job_type") or "").lower() in SKIP_TYPES:
        return None
    loc = (j.get("location") or "").strip()
    scope = (j.get("remote_scope") or "").lower()
    if scope == "not_remote" or (scope == "restricted" and not location_ok(loc, regions)):
        return None
    if scope == "global" and not re.search(REGIONS["worldwide"], loc, re.I):
        loc = f"{loc or 'Remote'} (worldwide)"  # the board found explicit worldwide-hiring evidence
    tags = j.get("tags") if isinstance(j.get("tags"), list) else []
    return _job(
        native_id=j.get("id"),
        url=j.get("apply_url") or j.get("url"),
        title=(j.get("title") or "").strip(),
        company=(j.get("company_name") or "").strip() or None,
        location=loc or None,
        remote=True,
        workplace="Remote",
        department=", ".join(t for t in tags if isinstance(t, str)) or None,
        description=plain(j.get("description")),
        posted_at=j.get("published_at") or j.get("created_at"),
    )


def fetch(ctx) -> list[dict]:
    opt = ctx.options or {}
    searches = opt.get("searches") or SEARCHES
    pages = int(opt.get("max_pages") or MAX_PAGES)
    s = ctx.settings
    regions = regions_of(getattr(s, "rules", None))
    days = max(1, min(90, int(getattr(s, "max_age_days", 0) or 30)))  # the API clamps to 1-90
    seen, jobs, answered = set(), [], 0
    for search in searches:
        for page in range(1, pages + 1):
            url = f"{API}?{urlencode({**search, 'workplace': 'remote', 'posted_within_days': days, 'limit': PAGE, 'page': page})}"
            status, data = ctx.fetcher.get(url)
            if status == 403:
                raise NeedsHuman("aidevboard.com's jobs API answered 403 (a bot check?)", url)
            # the Fetcher already backed off and retried: over the hourly allowance
            if status == 429:
                log.warning("aidevboard: 429 on %s; stopping this run", url)
                if not answered:
                    raise RuntimeError("aidevboard: rate limited (429)")
                return jobs
            if status != 200 or not isinstance(data, dict):
                log.warning("aidevboard: HTTP %s on %s", status, url)
                break
            answered += 1
            for raw in data.get("jobs") or []:  # "jobs" is null when nothing matches
                job = to_job(raw, regions) if isinstance(raw, dict) else None
                if job and job["native_id"] and job["native_id"] not in seen:
                    seen.add(job["native_id"])
                    jobs.append(job)
            if not data.get("has_next"):
                break
    if not answered:
        raise RuntimeError("no aidevboard search could be read")
    return jobs

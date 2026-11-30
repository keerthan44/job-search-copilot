"""Himalayas (himalayas.app), a remote-only job board, through its free public search API.

Every Himalayas job lists the countries it hires from (locationRestrictions, empty = worldwide) and
the UTC offsets it wants (timezoneRestrictions). That is the "hires from India" signal: the search is
run with country=India, which also returns worldwide jobs; a job is kept only when India is listed (or
nothing is) and its hours reach IST. The countries go into `location` for the rules and Qwen to see.

Docs: https://himalayas.app/docs/remote-jobs-api. No key needed (a shared public allowance); a search
answers 20 jobs. Only the first page is read: robots.txt disallows `/jobs*&page=` and `/jobs/*?page=`
(checked Nov 2026), so no request carries a page parameter; more queries give the reach instead.
Their terms allow the public API "in line with
their published documentation and rate limits" and ask that apply buttons use applicationLink as given,
so url is the Himalayas job page, not the employer's ATS (the API doesn't give that link anyway).

Options (ats.feed_options.himalayas): queries, countries.
"""

import logging
import time
from datetime import UTC, datetime
from urllib.parse import urlencode, urlparse

from .. import boards
from . import NeedsHuman

log = logging.getLogger(__name__)

NAME = "himalayas"
EVERY_HOURS = 6  # search answers are cached up to an hour on their side; 6 h keeps us well inside the free allowance

API = "https://himalayas.app/jobs/api/search"
QUERIES = [
    "software engineer",
    "backend engineer",
    "full stack engineer",
    "AI engineer",
    "voice AI",
    "python developer",
    "software developer",
    "machine learning engineer",
    "platform engineer",
    "node.js",
    "QA engineer",
    "test automation",
    "SDET",
]  # testing roles are wanted too
COUNTRIES = ["India"]  # a country search includes worldwide jobs
SKIP_TYPES = {"Intern", "Volunteer", "Part Time", "Temporary"}
INDIA_UTC = (4.5, 6.5)  # IST is +5.5; an hour either side is a workable overlap


def _tz_ok(offsets) -> bool:
    """No timezone limit, or one that reaches India's."""
    return not offsets or any(INDIA_UTC[0] <= float(o) <= INDIA_UTC[1] for o in offsets)


def _tz_text(offsets) -> str:
    if not offsets or len(offsets) >= 24:  # Himalayas lists every offset for "any timezone"
        return ""
    lo, hi = min(offsets), max(offsets)
    fmt = lambda o: f"UTC{'+' if o >= 0 else '-'}{abs(o):g}"
    return f" ({fmt(lo)})" if lo == hi else f" ({fmt(lo)} to {fmt(hi)})"


def to_job(j: dict) -> dict | None:
    """One API job → boards._job's shape, or None when it can't hire someone living in India."""
    # LocationRestrictions are where the candidate must live, so a US-only job is out.
    where = [c.strip() for c in j.get("locationRestrictions") or [] if c and c.strip()]
    if where and "india" not in {c.lower() for c in where}:
        return None
    tz = j.get("timezoneRestrictions") or []
    # "worldwide" (or India + UK) but only UTC-8..-5 or UTC+0..1 hours: not workable from India
    if not _tz_ok(tz):
        return None
    if j.get("employmentType") in SKIP_TYPES:
        return None
    if (j.get("expiryDate") or 0) and j[
        "expiryDate"
    ] < time.time():  # their terms: expired jobs aren't shown
        return None
    guid = j.get("guid") or ""
    # companies/<company>/jobs/<slug>: unique and stable per posting
    path = urlparse(guid).path.strip("/")
    # Unix seconds of the last update (the pipeline reads bare digits as Lever's ms)
    posted = j.get("pubDate")
    return boards._job(
        native_id=path.removeprefix("companies/") or None,
        url=j.get("applicationLink") or guid or None,
        title=(j.get("title") or "").strip(),
        company=(j.get("companyName") or "").strip() or None,
        # Some jobs list 50-250 countries; only the ones that matter are named, the rest counted
        location=(
            "India"
            + (
                f" (and {len(where) - 1} other {'country' if len(where) == 2 else 'countries'})"
                if len(where) > 1
                else ""
            )
            if where
            else "Worldwide"
        )
        + _tz_text(tz),
        remote=True,
        workplace="Remote",
        department=", ".join(j.get("parentCategories") or []) or None,
        description=boards.plain(j.get("description")),
        posted_at=datetime.fromtimestamp(int(posted), UTC).isoformat() if posted else None,
    )


def fetch(ctx) -> list[dict]:
    opt = ctx.options or {}
    seen, jobs = set(), []
    for country in opt.get("countries") or COUNTRIES:
        for q in opt.get("queries") or QUERIES:
            url = f"{API}?{urlencode({'q': q, 'country': country, 'sort': 'recent'})}"  # no page param: robots.txt
            status, data = ctx.fetcher.get(url)
            if status == 403:
                raise NeedsHuman("Himalayas' jobs API answered 403 (a bot check?)", url)
            # the Fetcher already backed off and retried: over the shared public allowance
            if status == 429:
                log.warning("himalayas: 429 on %s; skipping this query", url)
            for raw in ((data or {}).get("jobs") or []) if status == 200 else []:
                job = to_job(raw)
                if job and job["native_id"] and job["native_id"] not in seen:
                    seen.add(job["native_id"])
                    jobs.append(job)
    return jobs

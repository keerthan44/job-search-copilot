"""Working Nomads (workingnomads.com), a curated remote job board, through its public JSON feed.

https://www.workingnomads.com/api/exposed_jobs/ is linked as "API" in the site's footer and answers one
list of the free (non-premium) jobs: ~40 in testing, about a month's worth, each with url, title,
description (HTML), company_name, category_name ("Development", "Administration", ...), tags, location
and pub_date. No id, no paging, no key. robots.txt allows everything and the terms (checked Nov 2026) say
nothing about the API, scraping or attribution; one request every 6 hours is far below anything a site
would notice.

location is free text written by the employer ("Global", "Europe, LATAM, APAC, the U.S., Canada",
"Time zone: CET (+/- 3 hours)", "USA only") and goes into `location` as is: the region allowlist
(relevance.location_ok) keeps "Global"/"APAC" and drops "CET (+/- 3 hours)" and "USA only".

url is the job's "/job/go/<id>/" link: it answers a 302 to the employer's own apply page (an ATS
posting or careers page), so opening it in Chrome lands on the form. The employer link isn't in the
feed, and resolving it would cost one request per job (and count as an apply click on their side), so
it isn't followed here. <id> is the native id.

Options (ats.feed_options.workingnomads): categories (default ["Development"]; [] keeps every category).
"""

import logging
import re

from .. import boards
from . import NeedsHuman

log = logging.getLogger(__name__)

NAME = "workingnomads"
EVERY_HOURS = 6
API = "https://www.workingnomads.com/api/exposed_jobs/"
CATEGORIES = ["Development"]  # ats.feed_options.workingnomads.categories overrides; [] = all
_ID = re.compile(r"/job/go/(\d+)/?$")


def parse(data, categories=CATEGORIES) -> list[dict]:
    wanted = {c.lower() for c in categories or []}
    jobs = []
    for j in data if isinstance(data, list) else []:
        if not isinstance(j, dict):
            continue
        m = _ID.search(j.get("url") or "")
        title = (j.get("title") or "").strip()
        if not m or not title:
            continue
        category = (j.get("category_name") or "").strip()
        if wanted and category.lower() not in wanted:
            continue
        # ISO 8601 with offset
        jobs.append(
            boards._job(
                native_id=m.group(1),
                url=j["url"],
                title=title,
                company=(j.get("company_name") or "").strip() or None,
                location=(j.get("location") or "").strip() or None,
                remote=True,
                workplace="Remote",  # a remote-only board
                department=category or None,
                description=boards.plain(j.get("description")),
                posted_at=j.get("pub_date"),
            )
        )
    return jobs


def fetch(ctx) -> list[dict]:
    """A 403, or a 200 that isn't the list, is a bot check (Cloudflare) or a block; anything else an outage."""
    status, data = ctx.fetcher.get(API)
    if status == 403 or (status == 200 and not isinstance(data, list)):
        raise NeedsHuman(
            f"Working Nomads' job feed answered HTTP {status} with no job list (a bot check?)", API
        )
    if status != 200:
        raise RuntimeError(f"Working Nomads feed: HTTP {status}")
    return parse(data, (ctx.options or {}).get("categories", CATEGORIES))

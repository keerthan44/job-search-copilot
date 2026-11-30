"""We Work Remotely: one public RSS feed per category, e.g.
https://weworkremotely.com/categories/remote-back-end-programming-jobs.rss (robots.txt allows it).

An item's title is "Company: Job title". Where the job can be done from is in two fields: <region>
("Anywhere in the World", "USA Only", "Asia Only", ...) and, on some jobs, <country> (flag + name
per country, e.g. "🇺🇸 United States of America and 🇨🇦 Canada"). The countries are the narrower of
the two: they are the explicit set of countries that may apply, so a job whose list doesn't name India
is dropped here (the rules would pass it on "United States"). <state> is left out (it is often the
company's home: "Stockholm" on a job open anywhere). The apply link is the WWR listing, or the
company's own ATS job link when the description has exactly one (then that board is registered and
read from then on).

Options (ats.feed_options.weworkremotely):
    categories: [remote-back-end-programming-jobs, ...]   the category slugs to read (DEFAULT_CATEGORIES)
"""

import logging
import re
import xml.etree.ElementTree as ET
from datetime import UTC
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

from ...urls import posting_key
from ..boards import _job, plain, slug_from_url
from . import NeedsHuman

log = logging.getLogger(__name__)

NAME = "weworkremotely"
EVERY_HOURS = (
    6  # the feeds say ttl 60, but they are large (up to ~2 MB) and change a few times a day
)

BASE = "https://weworkremotely.com/categories/{}.rss"
# Back-end, full-stack and the "Programming" parent (which also has some jobs in neither). Others that
# exist: remote-front-end-programming-jobs, remote-devops-sysadmin-jobs, all-other-remote-jobs,
# remote-design-jobs, remote-product-jobs, remote-customer-support-jobs, remote-sales-and-marketing-jobs,
# remote-management-and-finance-jobs.
DEFAULT_CATEGORIES = [
    "remote-back-end-programming-jobs",
    "remote-full-stack-programming-jobs",
    "remote-programming-jobs",
]

FLAG = re.compile(r"[\U0001F1E6-\U0001F1FF]{2}")
# Cloudflare's interstitial and block pages.
CHALLENGE = re.compile(
    r"cf-chl|challenge-platform|just a moment\.\.\.|attention required!|cf-error-details|captcha",
    re.I,
)
ATS_HREF = re.compile(r"""href=["'](https?://[^"'\s<>]+)""", re.I)


def _countries(text: str | None) -> list[str]:
    """ "🇺🇸 United States of America and 🇨🇦 Canada" → ["United States of America", "Canada"]. Split on the
    flags, as names have " and " in them (United Kingdom of Great Britain and Northern Ireland)."""
    out = []
    for part in FLAG.split(text or ""):
        # "Armenia, and " before the next flag
        name = re.sub(r"[\s,]*\band[\s,]*$", "", part).strip(" ,")
        if name:
            out.append(name)
    return out


def _location(region: str | None, country: str | None) -> str | None:
    names = _countries(country)
    return "; ".join(names) if names else ((region or "").strip() or None)


def _india_excluded(country: str | None) -> bool:
    """The job lists the countries that may apply, and India isn't one of them."""
    names = _countries(country)
    return bool(names) and not any(re.search(r"\bindia\b", n, re.I) for n in names)


def _ats_job_link(desc_html: str) -> str | None:
    """The description's link to one job on a known ATS board, when it has exactly one such job (a board's
    front page, an /apply page or a list of several jobs doesn't count)."""
    found = {}
    for url in ATS_HREF.findall(desc_html or ""):
        sl = slug_from_url(url)
        key = posting_key(url) if sl else None
        if key and key.startswith(f"{sl[0]}:"):  # posting_key found the job id for that ATS
            found.setdefault(key, url)
    return next(iter(found.values())) if len(found) == 1 else None


def _posted(text: str | None) -> str | None:
    try:
        return parsedate_to_datetime(text).astimezone(UTC).isoformat()
    except (TypeError, ValueError, IndexError):
        return None


def parse(xml_text: str) -> list[dict]:
    """One category's RSS → jobs in boards._job's shape. Items with no "Company: Title" are skipped."""
    start = xml_text.find("<rss")
    if start < 0:
        raise ValueError("no <rss> element")
    if re.search(r"<!(DOCTYPE|ENTITY)", xml_text[:start], re.I):
        # the real feeds have none; refuse entity tricks outright
        raise ValueError("RSS with a DOCTYPE")
    root = ET.fromstring(xml_text)
    jobs = []
    for it in root.iterfind("./channel/item"):
        full = (it.findtext("title") or "").strip()
        company, sep, title = full.partition(": ")
        link = (it.findtext("link") or it.findtext("guid") or "").strip()
        if (
            not sep
            or not company.strip()
            or not title.strip()
            or not link.startswith("https://weworkremotely.com/")
        ):
            continue
        if _india_excluded(it.findtext("country")):
            continue
        desc_html = it.findtext("description") or ""
        jobs.append(
            _job(
                native_id=urlparse(link).path.rstrip("/").rsplit("/", 1)[-1],
                url=_ats_job_link(desc_html) or link,
                title=title.strip(),
                company=company.strip(),
                location=_location(it.findtext("region"), it.findtext("country")),
                remote=True,
                workplace="Remote",
                department=(it.findtext("category") or "").strip() or None,
                description=plain(desc_html),
                posted_at=_posted(it.findtext("pubDate")),
            )
        )
    return jobs


def fetch(ctx) -> list[dict]:
    cats = (ctx.options or {}).get("categories") or DEFAULT_CATEGORIES
    seen, jobs, failed = set(), [], []
    for cat in cats:
        url = BASE.format(cat)
        status, text = ctx.fetcher.get(url, as_text=True)
        if (
            status == 200
            and CHALLENGE.search((text or "")[:5000])
            and "<rss" not in (text or "")[:500]
        ):
            raise NeedsHuman("weworkremotely.com answered the RSS feed with a bot check", url)
        if status == 403:  # a plain refusal (Fetcher keeps no body for it): logged as a failed run
            raise RuntimeError(f"weworkremotely {cat}: HTTP 403")
        if status != 200 or not text:
            log.warning("weworkremotely %s: HTTP %s", cat, status)
            failed.append(cat)
            continue
        try:
            items = parse(text)
        except (ET.ParseError, ValueError) as e:
            log.warning("weworkremotely %s: not RSS (%s)", cat, e)
            failed.append(cat)
            continue
        for j in items:  # a job is listed in its own category and in "Programming"
            if j["native_id"] not in seen:
                seen.add(j["native_id"])
                jobs.append(j)
    if failed and len(failed) == len(cats):
        raise RuntimeError(f"no weworkremotely feed could be read: {', '.join(failed)}")
    return jobs

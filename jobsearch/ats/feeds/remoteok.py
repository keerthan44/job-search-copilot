"""Remote OK: remoteok.com/api, one public JSON list of its latest ~100 remote jobs.

The list's first element is the API's terms: link back to the job's Remote OK page and name Remote OK
as the source, or access is suspended. So url is the Remote OK listing (the user opens it there and
applies from it); apply_url was the same Remote OK page for every live job.

The main list covers only about four days and is mostly senior, US-only roles; /api?tag=backend gives
another, older list (21 of 22 jobs not in the main one in testing), so the tags in ats.feed_options.remoteok.tags
are read too, one request each. It changes slowly, so every 6 hours. No pre-filter on tags: a few hundred jobs
are nothing for relevance.rules(), and Remote OK's tags are loose (a renewals manager tagged "programming"),
so they are not passed on as the department either (Qwen reads that as the team).
"""

import logging
import re
from urllib.parse import quote, urlsplit

from .. import boards
from . import NeedsHuman

log = logging.getLogger(__name__)

NAME = "remoteok"
EVERY_HOURS = 6
API = "https://remoteok.com/api"
TAGS = ["backend", "python", "ai"]  # ats.feed_options.remoteok.tags overrides


# A UTF-8 lead byte and its continuation bytes, read as Latin-1 characters ("â\x80\x99" for "’").
_GARBLED = re.compile(r"[\xc2-\xf4][\x80-\xbf]{1,3}")


def _undo(m: re.Match) -> str:
    try:
        return m.group(0).encode("latin-1").decode("utf-8")
    except UnicodeDecodeError:
        return m.group(0)


def _fix(text: str | None) -> str:
    """The API sends UTF-8 that was decoded as Latin-1 ("Itâ\x80\x99s", "MÃ¼nchen"). Repaired one run at a
    time, so text that also has real non-Latin-1 characters ("—") is fixed too."""
    return _GARBLED.sub(_undo, text) if text else ""


def _listing(url: str) -> str:
    """remoteOK.com → remoteok.com, so the same listing always gives the same stored URL."""
    p = urlsplit(url)
    return p._replace(netloc=(p.hostname or "").lower()).geturl()


def parse(data) -> list[dict]:
    jobs = []
    for j in data if isinstance(data, list) else []:
        if not isinstance(j, dict) or not j.get("id") or not j.get("position") or not j.get("url"):
            continue  # the terms notice, or a broken row
        jobs.append(
            boards._job(
                native_id=str(j["id"]),
                url=_listing(j["url"]),
                title=_fix(j["position"]).strip(),
                company=_fix(j.get("company")).strip() or None,
                location=_fix(j.get("location")).strip()
                or None,  # "Worldwide", "US Only", "Europe": the allowlist reads it
                remote=True,
                workplace="Remote",
                department=None,
                description=boards.plain(_fix(j.get("description"))),
                posted_at=j.get("date"),
            )
        )
    return jobs


def _read(ctx, url: str) -> list[dict]:
    """A 403 or a page that isn't the list is a bot check or suspended access; anything else (a 503) an outage."""
    status, data = ctx.fetcher.get(url)
    if status == 403 or (status == 200 and not isinstance(data, list)):
        raise NeedsHuman(
            f"Remote OK's API answered HTTP {status} with no job list (a bot check or suspended access?)",
            url,
        )
    if status != 200:
        raise RuntimeError(f"Remote OK API: HTTP {status}")
    return parse(data)


def fetch(ctx) -> list[dict]:
    tags = ctx.options.get("tags", TAGS) or []
    seen, out = set(), []
    for url in [API] + [f"{API}?tag={quote(t)}" for t in tags]:
        try:
            got = _read(ctx, url)
        except (NeedsHuman, RuntimeError) as e:
            if url == API:
                raise
            log.warning("Remote OK %s failed (%s); the other lists are kept", url, e)
            continue
        for job in got:
            if job["native_id"] not in seen:
                seen.add(job["native_id"])
                out.append(job)
    return out

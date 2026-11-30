"""Job feeds: sources that list jobs from many companies at one URL (remote job boards,
HN "Who is hiring?"), as opposed to one company's ATS board (boards.py).

Each module in this package is one feed and defines:

    NAME: str           short and unique: the found_jobs id is "ats:{NAME}:{native_id}", the board
                        column is "{NAME}:feed", and it is switched on by listing NAME in ats.feeds
    EVERY_HOURS: float  how often it is read (it runs inside the ATS run, so at most every ats.every_minutes)
    def fetch(ctx: FeedContext) -> list[dict]
                        the feed's current jobs, each in boards._job's shape ({native_id, url, title,
                        company, location, remote, workplace, department, description, posted_at,
                        desc_url}); company must be set. url is where the user applies (the company's
                        own ATS link when the feed gives one). Optional "links": other URLs from the same
                        post; ATS board links among them are registered too. A dict with no title (e.g.
                        an HN post whose roles are all on its ATS board) only brings its links.

A feed that meets a login, a captcha or a bot check raises NeedsHuman: the run posts that once a day
to the ATS Slack channel and skips the feed (anything manual goes to Slack first).

Jobs then go through the same path as board jobs: dedup (already applied, same posting from another
source via posting_key, same role twice), the rules, Qwen's score, routing. Any ATS board link found
in a feed job is also registered in ats_boards, so the company's whole board is read from then on.
"""

import importlib
import logging
import pkgutil
from dataclasses import dataclass, field

from ... import db
from ...timeutil import now_utc

log = logging.getLogger(__name__)


# A feed job is kept only when its
# location is in an allowed region (ats.rules.regions: worldwide + india by default; add "us" later) or names
# no place at all (bare "Remote", nothing): the description check and Qwen judge those. Dropped before ingest.
def region_ok(job: dict, regions=None) -> bool:
    from ..relevance import DEFAULT_REGIONS, location_ok

    return location_ok(job.get("location"), tuple(regions or DEFAULT_REGIONS))


class NeedsHuman(Exception):
    """A login, captcha or bot check: the user has to act (reason says what, url where)."""

    def __init__(self, reason: str, url: str | None = None):
        super().__init__(reason)
        self.reason, self.url = reason, url


@dataclass
class FeedContext:
    fetcher: object  # ats.fetch.Fetcher: get(url) → (status, JSON); get(url, as_text=True) → (status, str)
    settings: object  # ats.pipeline.Settings
    options: dict = field(default_factory=dict)  # ats.feed_options.{NAME} from config.yaml


def available() -> dict:
    """NAME → module, for every feed module in this package."""
    out = {}
    for info in pkgutil.iter_modules(__path__):
        if info.name.startswith("_"):
            continue
        try:
            mod = importlib.import_module(f"{__name__}.{info.name}")
        except Exception:
            log.exception("feed %s failed to import", info.name)
            continue
        if hasattr(mod, "NAME") and hasattr(mod, "fetch"):
            out[mod.NAME] = mod
    return out


def due(conn, mod, now_dt) -> bool:
    """EVERY_HOURS after the last good read. After a failure (or a NeedsHuman), 2^fails hours, at most
    EVERY_HOURS (a feed that blocks us must not be retried every 2 h)."""
    from datetime import datetime

    every = float(getattr(mod, "EVERY_HOURS", 6))
    fail = db.get_state(conn, f"ats_feed_fail:{mod.NAME}")  # "<count>|<iso time>"
    if fail:
        count, at = fail.split("|", 1)
        wait = min(every, 2 ** int(count))
        return (now_dt - datetime.fromisoformat(at)).total_seconds() >= wait * 3600
    last = db.get_state(conn, f"ats_feed_at:{mod.NAME}")
    if not last:
        return True
    return (now_dt - datetime.fromisoformat(last)).total_seconds() >= every * 3600


def _failed(conn, name: str, now: str) -> None:
    prev = db.get_state(conn, f"ats_feed_fail:{name}")
    db.set_state(
        conn, f"ats_feed_fail:{name}", f"{int(prev.split('|')[0]) + 1 if prev else 1}|{now}"
    )


def poll_feeds(
    conn, s, fetcher, names: list[str], tell=None, force: bool = False, should_stop=lambda: False
) -> dict:
    """Reads each switched-on feed that is due and ingests its jobs. tell(text) posts to Slack."""
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime

    from ..discover import register_urls
    from ..pipeline import ingest

    mods = available()
    out = {}
    now = now_utc()
    now_dt = datetime.fromisoformat(now)
    todo = []
    for name in names:
        mod = mods.get(name)
        if mod is None:
            out[name] = "unknown feed"
        elif force or due(conn, mod, now_dt):
            todo.append((name, mod))

    def read(item):  # network only, so the feeds are read at the same time
        name, mod = item
        if should_stop():
            return name, None, None
        try:
            return (
                name,
                mod.fetch(FeedContext(fetcher, s, ((s.feed_options or {}).get(name) or {}))),
                None,
            )
        # NeedsHuman included: handled below, in order, on this thread's connection
        except Exception as e:
            return name, None, e

    with ThreadPoolExecutor(max_workers=max(1, len(todo))) as pool:
        results = list(pool.map(read, todo))
    for name, jobs, err in results:  # ingest stays on one connection, one feed after another
        if jobs is None and err is None:
            continue  # stopped
        try:
            if err:
                raise err
        except NeedsHuman as e:
            _failed(conn, name, now)
            out[name] = f"needs a human: {e.reason}"
            key = f"ats_feed_human:{name}"
            if tell and db.get_state(conn, key) != now[:10]:  # once a day per feed
                db.set_state(conn, key, now[:10])
                tell(
                    f":raising_hand: The {name} job feed needs you: {e.reason}"
                    + (f" <{e.url}>" if e.url else "")
                    + ". It is skipped until then."
                )
            continue
        except Exception as e:
            log.error("ATS feed %s failed", name, exc_info=e)
            _failed(conn, name, now)
            out[name] = f"failed: {type(e).__name__}"
            continue
        urls = [u for j in jobs for u in (j.get("url"), *(j.get("links") or ())) if u]
        jobs = [
            j
            for j in jobs
            if j.get("native_id") and j.get("url") and j.get("title") and j.get("company")
        ]
        kept = [j for j in jobs if region_ok(j, (s.rules or {}).get("regions"))]
        counts = ingest(conn, name, "feed", kept, s, now)
        counts["other_region"] = len(jobs) - len(kept)
        counts["boards_added"] = register_urls(conn, urls, via=f"feed:{name}")
        counts["jobs"] = len(jobs)
        db.set_state(conn, f"ats_feed_at:{name}", now)
        conn.execute("DELETE FROM sync_state WHERE key = ?", (f"ats_feed_fail:{name}",))
        out[name] = counts
    return out

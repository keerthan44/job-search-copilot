"""Mistake log: one JSON object per line in data/issues.jsonl.

Both the tool (source="auto": its own doubts and failures) and the user (source="user":
`jobs report`) write here. It is the training/feedback data for a later self-correcting
step, so every entry says what happened, what should have happened, and what it was about.

Areas: tracking (email -> sheet), capture (extension), applying (Phase 3 form filling).

Page HTML saved with an issue goes to data/snapshots/ and is deleted after SNAPSHOT_DAYS;
the issue line itself stays.
"""

import json
import logging
import re
import time

from .config import ROOT
from .timeutil import now_utc

log = logging.getLogger(__name__)

PATH = ROOT / "data" / "issues.jsonl"
SNAPSHOTS = ROOT / "data" / "snapshots"
SNAPSHOT_DAYS = 7
AREAS = ("tracking", "capture", "applying")


def save_snapshot(name: str, html: str) -> str:
    """Save page HTML for an issue; returns its path for the issue's context."""
    SNAPSHOTS.mkdir(parents=True, exist_ok=True)
    path = SNAPSHOTS / f"{re.sub(r'[^A-Za-z0-9_-]', '_', name)}-{int(time.time())}.html"
    path.write_text(html)
    return str(path)


def prune_snapshots(days: int = SNAPSHOT_DAYS) -> int:
    if not SNAPSHOTS.exists():
        return 0
    cutoff = time.time() - days * 86400
    old = [f for f in SNAPSHOTS.glob("*.html") if f.stat().st_mtime < cutoff]
    for f in old:
        f.unlink()
    return len(old)


def log_issue(
    area: str,
    kind: str,
    *,
    source: str = "auto",
    actual: str | None = None,
    expected: str | None = None,
    note: str | None = None,
    gmail_id: str | None = None,
    tracker_id: str | None = None,
    url: str | None = None,
    context: dict | None = None,
) -> dict:
    entry = {
        "ts": now_utc(),
        "area": area,
        "kind": kind,
        "source": source,
        "actual": actual,
        "expected": expected,
        "note": note,
        "ref": {
            k: v
            for k, v in {"gmail_id": gmail_id, "tracker_id": tracker_id, "url": url}.items()
            if v
        },
        "context": context or {},
    }
    try:
        PATH.parent.mkdir(parents=True, exist_ok=True)
        with PATH.open("a") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        log.exception("could not write issue log")
    return entry


def read_issues(
    area: str | None = None, limit: int | None = 20, since: str | None = None
) -> list[dict]:
    if not PATH.exists():
        return []
    rows = [json.loads(line) for line in PATH.read_text().splitlines() if line.strip()]
    if area:
        rows = [r for r in rows if r["area"] == area]
    if since:
        rows = [r for r in rows if r["ts"] > since]
    return rows[-limit:] if limit else rows


def parse_ref(ref: str | None) -> dict:
    """A Gmail link/id, a Tracker ID (JS-xxxxxx) or a job URL -> ref fields."""
    if not ref:
        return {}
    ref = ref.strip()
    if re.fullmatch(r"JS-[0-9A-F]{6}", ref, re.I):
        return {"tracker_id": ref.upper()}
    m = re.search(r"mail\.google\.com/.*#[^/]+/([0-9a-f]{16})", ref) or re.fullmatch(
        r"([0-9a-f]{16})", ref
    )
    if m:
        return {"gmail_id": m.group(1)}
    return {"url": ref}

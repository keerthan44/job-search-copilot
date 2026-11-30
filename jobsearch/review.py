"""Nightly review: hand the day's logged issues to Claude Code to suggest fixes.

Claude runs in plan mode in a new terminal, so it can read the code and the saved
page HTML but can't change anything; applying a suggestion is the user's call.
"""

import json
import shlex
import shutil
import subprocess
from datetime import date
from pathlib import Path

from . import issues
from .config import ROOT
from .timeutil import now_utc

CURSOR = ROOT / "data" / "issues_reviewed_until"
REVIEWS = ROOT / "data" / "reviews"

PROMPT = """These are mistakes the job tracker in this repo made since the last review: {path}
One JSON object per line. Fields: area (tracking = Gmail to sheet, capture = Chrome extension,
applying = form filling), kind, source (auto = the tool's own doubt, user = the user flagged it),
actual and expected, ref (gmail_id, tracker_id, url) and context. For capture reports,
context.seen is what the extension extracted, context.submitted is what the user corrected it to,
and context.snapshot is the saved page HTML. Snapshots can be large: grep them, don't read them whole.

For each issue, grouping ones with the same cause:
1. Find the root cause in the code (extension/extract.js for capture, jobsearch/email_classifier.py
   and jobsearch/tracker.py for tracking).
2. Propose a concrete fix as a diff, plus a test that would have caught it.
Don't edit any files. Only suggest; the user decides what to apply."""


def pending() -> list[dict]:
    since = CURSOR.read_text().strip() if CURSOR.exists() else None
    return issues.read_issues(limit=None, since=since)


def prepare() -> tuple[str, int] | None:
    """Write the pending issues to data/reviews/<date>.jsonl; returns (prompt, count)."""
    rows = pending()
    if not rows:
        return None
    REVIEWS.mkdir(parents=True, exist_ok=True)
    path = REVIEWS / f"{date.today().isoformat()}.jsonl"
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    return PROMPT.format(path=path.relative_to(ROOT)), len(rows)


def mark_reviewed() -> None:
    CURSOR.parent.mkdir(parents=True, exist_ok=True)
    CURSOR.write_text(now_utc())


def open_terminal(prompt: str) -> None:
    claude = shutil.which("claude") or str(Path.home() / ".local/bin/claude")
    cmd = f"cd {shlex.quote(str(ROOT))} && {shlex.quote(claude)} --permission-mode plan {shlex.quote(prompt)}; exec bash"
    subprocess.Popen(
        ["gnome-terminal", "--title", "Job tracker: nightly fix review", "--", "bash", "-lc", cmd]
    )

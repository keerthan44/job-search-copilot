"""Nightly: show the user's edits to tool-written answers on Slack, and suggest a prompt change.

Each edit gets an "Add to Q&A" button. The suggestion gets an "Apply prompt change"
button. Nothing changes until the user taps one (handled in slack_actions.py).
"""

import difflib
import logging

from .llm import UNTRUSTED_NOTE, untrusted
from .slack import button, section
from .timeutil import now_utc

log = logging.getLogger(__name__)

SUGGEST_SCHEMA = {
    "type": "object",
    "properties": {
        "change": {"type": "boolean"},
        "prompt": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["change", "prompt", "reason"],
}

SUGGEST_PROMPT = """The prompt below tells Claude how to answer job application questions for Keerthan.
Below it are answers Claude wrote and how Keerthan edited them before submitting.

Find what the edits have in common (tone, length, facts added or removed, phrases cut) and
propose ONE revised prompt that would have produced answers closer to Keerthan's versions.
Change only what the edits support; keep everything else word for word. If the edits are one-off
facts rather than a pattern, set change to false.

Return: change, the full revised prompt, and a one or two sentence reason that names the pattern.

## Current prompt
{prompt}

## Edits
{note}
{edits}"""


def _clip(text: str | None, n: int = 900) -> str:
    text = (text or "").strip() or "(empty)"
    return text if len(text) <= n else text[: n - 1] + "…"


def quote(text: str | None, n: int = 900) -> str:
    return "\n".join(f">{line}" for line in _clip(text, n).splitlines() or [""])


def edit_blocks(edit: dict) -> list[dict]:
    return [
        section(
            f"*{_clip(edit['label'], 300)}*\n_Tracker wrote:_\n{quote(edit['tool_answer'])}\n_You sent:_\n{quote(edit['final_answer'])}"
        ),
        {
            "type": "actions",
            "elements": [button("Add to Q&A", "add_to_qa", str(edit["id"]), "primary")],
        },
    ]


def diff_text(before: str, after: str, n: int = 2600) -> str:
    lines = difflib.unified_diff(
        before.splitlines(), after.splitlines(), "current", "suggested", lineterm="", n=1
    )
    out = "\n".join(list(lines)[2:])  # drop the ---/+++ header
    return out if len(out) <= n else out[: n - 1] + "…"


def suggestion_blocks(sid: int, reason: str, before: str, after: str) -> list[dict]:
    return [
        section(f":bulb: *Suggested prompt change*\n{reason}"),
        section(f"```{diff_text(before, after)}```"),
        {
            "type": "actions",
            "elements": [button("Apply prompt change", "apply_prompt", str(sid), "primary")],
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": "Or rewrite the whole prompt yourself in the sheet's Prompt tab. Every version is kept in Prompt History.",
                }
            ],
        },
    ]


def run(svc) -> dict:
    """Post the edits not yet reviewed, plus one prompt suggestion. Returns counts."""
    conn = svc.conn
    edits = [
        dict(r)
        for r in conn.execute("SELECT * FROM answer_edits WHERE reviewed_at IS NULL ORDER BY id")
    ]
    if not edits:
        return {"edits": 0, "suggested": False}
    header = svc.notifier.post(
        f":pencil2: You changed {len(edits)} answer{'s' if len(edits) > 1 else ''} the tracker wrote. "
        "Tap *Add to Q&A* on any you want reused as is."
    )
    for e in edits:
        svc.notifier.post(f"Edited answer: {e['label']}", thread_ts=header, blocks=edit_blocks(e))

    suggested = False
    current = svc.answerer.instructions()
    edits_text = "\n\n".join(
        f"Question: {e['label']}\nClaude wrote:\n{e['tool_answer']}\nKeerthan sent:\n{e['final_answer']}"
        for e in edits
    )
    try:
        # The questions come from job pages, so the edits are fenced as untrusted. No add_dirs:
        # Claude's read tools reach only its empty working directory (llm.ClaudeCLI).
        prompt = SUGGEST_PROMPT.format(
            prompt=current, note=UNTRUSTED_NOTE, edits=untrusted(edits_text)
        )
        out = svc.answerer.claude.structured(prompt, SUGGEST_SCHEMA)
    except Exception:
        log.exception("prompt suggestion failed")
        out = {"change": False}
    if (
        out.get("change")
        and out.get("prompt", "").strip()
        and out["prompt"].strip() != current.strip()
    ):
        with svc.lock:
            sid = conn.execute(
                "INSERT INTO prompt_suggestions(before, after, reason, created_at) VALUES(?, ?, ?, ?)",
                (current, out["prompt"].strip(), out.get("reason"), now_utc()),
            ).lastrowid
        svc.notifier.post(
            "Suggested prompt change",
            thread_ts=header,
            blocks=suggestion_blocks(sid, out.get("reason") or "", current, out["prompt"].strip()),
        )
        suggested = True

    with svc.lock:
        conn.executemany(
            "UPDATE answer_edits SET reviewed_at = ? WHERE id = ?",
            [(now_utc(), e["id"]) for e in edits],
        )
    return {"edits": len(edits), "suggested": suggested}

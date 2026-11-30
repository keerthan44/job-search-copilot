"""Jobs scored 5-7 wait for the user.
Each gets its own Slack message in ats.slack_channel with Queue / Drop buttons (one message per job,
so a click updates only that job); the /ats page shows the same list and the same two actions."""

import logging

from ..slack import Notifier, button
from .pipeline import counts, decide

log = logging.getLogger(__name__)

MAX_PER_RUN = 20


def notifier(svc) -> Notifier:
    if getattr(svc, "_ats_notifier", None) is None:
        svc._ats_notifier = Notifier(
            svc.cfg.env("SLACK_BOT_TOKEN"),
            svc.cfg.get("ats.slack_channel", "#jobs_ats"),
            svc.conn,
            owns_unlabelled=False,
        )
    return svc._ats_notifier


def blocks(job: dict) -> list[dict]:
    what = f"*{job['role']}* at *{job['company'] or '?'}*"
    reason = (job.get("score_reason") or "").split("\nQuotes:")[0]
    text = f"{what}  ·  score {job['score']}/10  ·  {job.get('location') or 'location not given'}\n{reason}"
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}},
        {
            "type": "actions",
            "elements": [
                button("Queue", "ats_queue", job["id"], "primary"),
                button("Drop", "ats_drop", job["id"], "danger"),
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Open posting"},
                    "url": job["url"],
                    "action_id": "ats_open",
                },
            ],
        },
    ]


def post_new_reviews(svc, conn=None, limit: int = MAX_PER_RUN) -> int:
    """Posts review jobs not posted yet, best score first, then a one-line count."""
    conn = conn or svc.conn
    rows = conn.execute(
        "SELECT id, url, company, role, score, score_reason, location FROM found_jobs "
        "WHERE source = 'ats' AND status = 'review' AND slack_ts IS NULL ORDER BY score DESC, found_at DESC LIMIT ?",
        (limit,),
    ).fetchall()
    n = notifier(svc)
    posted = 0
    for r in rows:
        job = dict(r)
        ts = n.post(
            f"Review: {job['role']} at {job['company']} (score {job['score']})", blocks=blocks(job)
        )
        conn.execute("UPDATE found_jobs SET slack_ts = ? WHERE id = ?", (ts or "failed", job["id"]))
        posted += 1
    if posted:
        c = counts(conn)
        port = svc.cfg.get("server.port", 8765)
        n.post(
            f":clipboard: ATS jobs: {c.get('queued', 0)} queued for the runner, {c.get('review', 0)} waiting for review. "
            f"All of them: http://127.0.0.1:{port}/ats"
        )
    return posted


def on_click(svc, jid: str, action: str) -> str:
    """A Slack button: the same decision as on /ats. The note replaces the buttons."""
    with svc.lock:
        res = decide(svc.conn, jid, action)
    if not res["ok"]:
        return f"Not changed: {res['reason']}."
    return (
        ":white_check_mark: Queued: the runner opens it next."
        if res["status"] == "queued"
        else ":x: Dropped."
    )

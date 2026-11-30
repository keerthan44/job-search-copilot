"""What the user does in Slack: thread replies to questions, and the nightly buttons.

The handlers are plain functions on the service (tested without Slack); `listen()`
connects them to Slack over Socket Mode.
"""

import logging

from .timeutil import now_utc

log = logging.getLogger(__name__)


def answer_ask(svc, thread_ts: str, text: str) -> str | None:
    """A reply in an ask's thread: save it as the answer and as a Q&A row. Returns a confirmation."""
    text = (text or "").strip()
    if not text:
        return None
    with svc.lock:
        rows = svc.conn.execute(
            "SELECT id, label FROM pending_asks WHERE slack_ts = ? AND answer IS NULL", (thread_ts,)
        ).fetchall()
        if not rows:
            return None
        svc.conn.executemany(
            "UPDATE pending_asks SET answer = ?, answered_at = ? WHERE id = ?",
            [(text, now_utc(), r["id"]) for r in rows],
        )
    from .answers import norm_question

    if norm_question(rows[0]["label"]):  # never a Q&A row with no question
        svc.tabs.add_qa(rows[0]["label"], text)
    n = len(rows)
    return (
        f"Saved to Questions and Answer. Filling it in on {'the open form' if n == 1 else f'{n} open forms'} "
        "within a minute."
    )


def add_edit_to_qa(svc, edit_id: int) -> str:
    row = svc.conn.execute("SELECT * FROM answer_edits WHERE id = ?", (edit_id,)).fetchone()
    if not row:
        return "That edit is gone."
    if row["added_to_qa_at"]:
        return "Already in Questions and Answer."
    svc.tabs.add_qa(row["label"], row["final_answer"] or "")
    with svc.lock:
        svc.conn.execute(
            "UPDATE answer_edits SET added_to_qa_at = ? WHERE id = ?", (now_utc(), edit_id)
        )
    return ":white_check_mark: Added to Questions and Answer."


def apply_prompt(svc, suggestion_id: int) -> str:
    row = svc.conn.execute(
        "SELECT * FROM prompt_suggestions WHERE id = ?", (suggestion_id,)
    ).fetchone()
    if not row:
        return "That suggestion is gone."
    if row["applied_at"]:
        return "Already applied."
    if svc.answerer.instructions().strip() != row["before"].strip():
        return (
            "Not applied: the prompt has changed since this was suggested, so it would undo your edit. "
            "Change the Prompt tab by hand if you still want it."
        )
    svc.answerer.record_prompt(row["after"], "nightly suggestion", row["reason"] or "")
    with svc.lock:
        svc.conn.execute(
            "UPDATE prompt_suggestions SET applied_at = ? WHERE id = ?", (now_utc(), suggestion_id)
        )
    return ":white_check_mark: Prompt updated. The old version is in Prompt History."


def _done(original: list[dict], note: str) -> list[dict]:
    """The message's blocks with the buttons replaced by the outcome."""
    kept = [b for b in original if b.get("type") != "actions"]
    return [*kept, {"type": "context", "elements": [{"type": "mrkdwn", "text": note}]}]


def outreach_blocks(original: list[dict], address: str, note: str, active: bool) -> list[dict]:
    """An outreach message after Stop or Resume: the link buttons kept, the toggle flipped, the outcome noted."""
    from .outreach import controls

    links = [
        e
        for b in original
        if b.get("type") == "actions"
        for e in b.get("elements", [])
        if e.get("url")
    ]
    kept = [b for b in original if b.get("type") not in ("actions", "context")]
    return [
        *kept,
        {"type": "context", "elements": [{"type": "mrkdwn", "text": note}]},
        {"type": "actions", "elements": [*links, *controls(address, active)["elements"]]},
    ]


def owner_check(owner: str | None):
    """A function user_id -> bool: whether a Slack reply or click counts. With SLACK_OWNER_ID set
    (your member id, from your Slack profile > Copy member ID) only yours do; unset, everyone's do,
    with one warning."""
    if not owner:
        log.warning(
            "SLACK_OWNER_ID not set: replies and button clicks from anyone in the channel are acted on"
        )
        return lambda user: True

    def ok(user: str | None) -> bool:
        if user == owner:
            return True
        log.info("ignored a Slack reply or click from %s (not SLACK_OWNER_ID)", user)
        return False

    return ok


def listen(svc, bot_token: str, app_token: str) -> None:
    """Start receiving replies and clicks in a background thread."""
    from slack_bolt import App
    from slack_bolt.adapter.socket_mode import SocketModeHandler

    app = App(token=bot_token)
    cfg = getattr(svc, "cfg", None)
    is_owner = owner_check(cfg.env("SLACK_OWNER_ID") or cfg.get("slack.owner_id") if cfg else None)

    def clicker(body) -> str | None:
        return (body.get("user") or {}).get("id")

    @app.event("message")
    def on_message(event, client):
        if event.get("bot_id") or event.get("subtype") or not event.get("thread_ts"):
            return
        if not is_owner(event.get("user")):
            return
        reply = answer_ask(svc, event["thread_ts"], event.get("text", ""))
        if reply:
            client.chat_postMessage(
                channel=event["channel"], thread_ts=event["thread_ts"], text=reply
            )

    def on_button(handler):
        def run(ack, body, client):
            ack()
            if not is_owner(clicker(body)):
                return
            note = handler(svc, int(body["actions"][0]["value"]))
            msg = body["message"]
            client.chat_update(
                channel=body["channel"]["id"],
                ts=msg["ts"],
                text=msg.get("text", ""),
                blocks=_done(msg.get("blocks", []), note),
            )

        return run

    def on_outreach(handler):
        def run(ack, body, client):
            ack()
            if not is_owner(clicker(body)):
                return
            note, active = handler(svc, body["actions"][0]["value"])
            msg = body["message"]
            client.chat_update(
                channel=body["channel"]["id"],
                ts=msg["ts"],
                text=msg.get("text", ""),
                blocks=outreach_blocks(
                    msg.get("blocks", []), body["actions"][0]["value"], note, active
                ),
            )

        return run

    from .outreach import resume, stop

    app.action("outreach_stop")(on_outreach(stop))
    app.action("outreach_resume")(on_outreach(resume))
    # a link button: Slack opens it, there's nothing to do
    app.action("outreach_open")(lambda ack: ack())

    def on_ats(action):  # ATS review jobs: Queue / Drop, the same as on /ats
        def run(ack, body, client):
            from .ats.review import on_click

            ack()
            if not is_owner(clicker(body)):
                return
            note = on_click(svc, body["actions"][0]["value"], action)
            msg = body["message"]
            client.chat_update(
                channel=body["channel"]["id"],
                ts=msg["ts"],
                text=msg.get("text", ""),
                blocks=_done(msg.get("blocks", []), note),
            )

        return run

    app.action("ats_queue")(on_ats("queue"))
    app.action("ats_drop")(on_ats("drop"))
    app.action("ats_open")(lambda ack: ack())  # a link button
    app.action("add_to_qa")(on_button(add_edit_to_qa))
    app.action("apply_prompt")(on_button(apply_prompt))
    SocketModeHandler(app, app_token).connect()  # non-blocking; reconnects by itself
    log.info("listening for Slack replies and buttons")

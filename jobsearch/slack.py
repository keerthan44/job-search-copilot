"""Slack notifications. Without SLACK_BOT_TOKEN set, messages are only logged.

With SLACK_APP_TOKEN as well, `listen()` also receives thread replies and button clicks
over Socket Mode (no public URL needed); see slack_actions.py.

A message that fails to post is kept in the slack_outbox table and retried when the tracker
next starts (`retry_failed`), up to MAX_RETRIES times.
"""

import json
import logging
from datetime import datetime

from .timeutil import now_utc

log = logging.getLogger(__name__)


MAX_RETRIES = 3


class Notifier:
    def __init__(self, token: str | None, channel: str, conn=None, owns_unlabelled: bool = True):
        self.channel = channel
        # Outbox rows from before rows named their channel belong to the main notifier.
        self.owns_unlabelled = owns_unlabelled
        self.conn = conn  # where failed messages wait for a retry; None keeps none
        self.client = None
        if token:
            from slack_sdk import WebClient

            self.client = WebClient(token=token)

    def _send(self, text: str, thread_ts: str | None, blocks: list | None) -> str:
        resp = self.client.chat_postMessage(
            channel=self.channel, text=text, thread_ts=thread_ts, blocks=blocks, unfurl_links=False
        )
        return resp["ts"]

    def post(
        self,
        text: str,
        thread_ts: str | None = None,
        blocks: list | None = None,
        key: str | None = None,
    ) -> str | None:
        """Returns the message's ts, so replies can go in its thread.

        `key` says what to update if the message only gets out on a later retry (see retry_failed)."""
        log.info("slack: %s", text)
        if not self.client:
            return None
        try:
            return self._send(text, thread_ts, blocks)
        except Exception as e:
            log.exception("slack post failed; it will be retried when the tracker next starts")
            if self.conn is not None:
                self.conn.execute(
                    "INSERT INTO slack_outbox(text, thread_ts, blocks, key, error, created_at, channel) VALUES(?, ?, ?, ?, ?, ?, ?)",
                    (
                        text,
                        thread_ts,
                        json.dumps(blocks) if blocks else None,
                        key,
                        _reason(e),
                        now_utc(),
                        self.channel,
                    ),
                )
            return None

    def retry_failed(self) -> dict:
        """Resend messages that failed earlier, oldest first. Each gets MAX_RETRIES tries in all."""
        done = {"sent": 0, "failed": 0, "gave_up": 0}
        if not self.client or self.conn is None:
            return done
        rows = self.conn.execute(
            "SELECT * FROM slack_outbox WHERE sent_at IS NULL AND retries < ? AND (channel = ? OR (channel IS NULL AND ?)) "
            "ORDER BY id",
            (MAX_RETRIES, self.channel, int(self.owns_unlabelled)),
        ).fetchall()
        for row in rows:
            when = datetime.fromisoformat(row["created_at"]).astimezone().strftime("%d-%b %H:%M")
            blocks = json.loads(row["blocks"]) if row["blocks"] else None
            if blocks:
                blocks = blocks + [
                    {
                        "type": "context",
                        "elements": [{"type": "mrkdwn", "text": f"Sent late: first tried {when}"}],
                    }
                ]
            try:
                ts = self._send(
                    f"{row['text']}\n_(sent late: first tried {when})_", row["thread_ts"], blocks
                )
            except Exception as e:
                retries = row["retries"] + 1
                self.conn.execute(
                    "UPDATE slack_outbox SET retries = ?, error = ? WHERE id = ?",
                    (retries, _reason(e), row["id"]),
                )
                if retries >= MAX_RETRIES:
                    done["gave_up"] += 1
                    log.error(
                        "slack: gave up on message %s after %s retries (%s): %s",
                        row["id"],
                        retries,
                        _reason(e),
                        row["text"][:200],
                    )
                else:
                    done["failed"] += 1
                continue
            self.conn.execute(
                "UPDATE slack_outbox SET sent_at = ?, retries = retries + 1 WHERE id = ?",
                (now_utc(), row["id"]),
            )
            if (row["key"] or "").startswith("ask:"):
                # A question asked while Slack was down: link it to its message so a reply answers it.
                self.conn.execute(
                    "UPDATE pending_asks SET slack_ts = ? WHERE label = ? AND slack_ts IS NULL",
                    (ts, row["key"][4:]),
                )
            done["sent"] += 1
        if rows:
            log.info("slack retry: %s", done)
        return done

    def update(self, channel: str, ts: str, text: str, blocks: list | None = None) -> None:
        if not self.client:
            return
        try:
            self.client.chat_update(channel=channel, ts=ts, text=text, blocks=blocks or [])
        except Exception:
            log.exception("slack update failed")


def section(text: str) -> dict:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text[:3000]}}


def button(text: str, action_id: str, value: str, style: str | None = None) -> dict:
    b = {
        "type": "button",
        "text": {"type": "plain_text", "text": text},
        "action_id": action_id,
        "value": value,
    }
    if style:
        b["style"] = style
    return b


def _reason(e: Exception) -> str:
    """Slack's short error code when there is one (e.g. not_allowed_token_type)."""
    resp = getattr(e, "response", None)
    try:
        return resp["error"]
    except Exception:
        return str(e)[:300]

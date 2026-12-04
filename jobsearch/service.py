"""Wires the pieces together: email sync, sheet push, notifications, daily summary."""

import logging
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import db, gmail, status
from .config import ROOT, Config
from .digest import Event, slack_messages, thread_replies
from .email_classifier import STRONG, classify
from .issues import log_issue, save_snapshot
from .slack import Notifier
from .timeutil import local_date, now_utc
from .tracker import all_apps, apply_email, seen_email
from .urls import ats_from_email_domain, normalize_url

log = logging.getLogger(__name__)


def _token_mtime() -> float | None:
    from .google_auth import TOKEN

    try:
        return TOKEN.stat().st_mtime
    except OSError:
        return None


class Service:
    def __init__(
        self,
        cfg: Config,
        conn: sqlite3.Connection | None = None,
        sheet=None,
        gmail_api=None,
        llm=None,
        notifier=None,
        tabs=None,
        answerer=None,
        shortlister=None,
    ):
        self.cfg = cfg
        if cfg.get("benchmark.max_gb") is not None:
            from . import bench

            bench.configure(max_gb=cfg.get("benchmark.max_gb"))
        self.conn = conn or db.connect(cfg.db_path)
        self._sheet, self._gmail, self._llm = sheet, gmail_api, llm
        self._tabs, self._answerer = tabs, answerer
        # token.json's mtime when the Google clients were built; a new `jobs auth` rebuilds them
        # (a revoked sign-in stayed cached in `jobs serve` until a restart). Injected = tests.
        self._token_seen = "injected" if (sheet or gmail_api or tabs) else _token_mtime()
        # An injected LLM (tests) means the fuzzy shortlist unless a shortlister is injected too.
        self._shortlister = shortlister if (shortlister is not None or llm is not None) else "unset"
        # The 1-embedding shortlist tried before the scan; tests inject one or get none.
        self._fast = None if (shortlister is not None or llm is not None) else "unset"
        self._app_vecs: dict = {}  # "company, role" -> embedding, for the life of the process
        self.notifier = notifier or Notifier(
            cfg.env("SLACK_BOT_TOKEN"), cfg.get("slack.channel", "#job-search"), self.conn
        )
        self.lock = threading.Lock()

    @property
    def outreach_notifier(self):
        """The cold outreach channel's messages (outreach.py): drafts made, replies, bounces."""
        if getattr(self, "_outreach_notifier", None) is None:
            self._outreach_notifier = Notifier(
                self.cfg.env("SLACK_BOT_TOKEN"),
                self.cfg.get("outreach.slack_channel", "#job_keerthan_cold_reachouts"),
                self.conn,
                owns_unlabelled=False,
            )
        return self._outreach_notifier

    @property
    def email_notifier(self):
        """Email sync updates and the nightly pipeline numbers, in their own
        channel when gmail.slack_channel is set; otherwise the main one."""
        channel = self.cfg.get("gmail.slack_channel")
        if not channel:
            return self.notifier
        if getattr(self, "_email_notifier", None) is None:
            self._email_notifier = Notifier(
                self.cfg.env("SLACK_BOT_TOKEN"), channel, self.conn, owns_unlabelled=False
            )
        return self._email_notifier

    def _post_sync(self, events: list) -> None:
        """Replies from people cold-emailed go to the outreach channel, the rest to the email updates
        one; with no email updates channel set, all of it stays in the main channel, as before."""
        split = self.email_notifier is not self.notifier
        replies = [e for e in events if e.kind == "outreach"] if split else []
        self._post_events(self.email_notifier, [e for e in events if e not in replies])
        if replies:
            self._post_events(self.outreach_notifier, replies)

    def _post_events(self, notifier, events: list) -> None:
        """One email-sync message for these events, with each email's text in its thread."""
        first = None
        for text in slack_messages(events, self.cfg.get("gmail.account_index", 0)):
            ts = notifier.post(text)
            first = first or ts
        if first:
            for text in thread_replies(events):
                notifier.post(text, thread_ts=first)

    @property
    def workday_notifier(self):
        """Workday's own channel (pinned, higher priority): submitted, stuck, password."""
        if getattr(self, "_workday_notifier", None) is None:
            self._workday_notifier = Notifier(
                self.cfg.env("SLACK_BOT_TOKEN"),
                self.cfg.get("workday.slack_channel", "#jobs_workday"),
                self.conn,
                owns_unlabelled=False,
            )
        return self._workday_notifier

    def _reload_google_after_sign_in(self) -> None:
        if self._token_seen == "injected":
            return
        if (m := _token_mtime()) != self._token_seen:
            self._token_seen = m
            self._sheet = self._gmail = self._tabs = None

    def google_signin_failed(self, exc: BaseException) -> bool:
        """True when `exc` is Google's expired or revoked sign-in. Says so on Slack once a day."""
        from google.auth.exceptions import RefreshError

        e, revoked = exc, False
        while e is not None and not revoked:
            revoked = isinstance(e, RefreshError) or (
                isinstance(e, SystemExit) and "jobs auth" in str(e)
            )
            e = e.__cause__ or e.__context__
        if not revoked:
            return False
        today = datetime.now(UTC).date().isoformat()
        if db.get_state(self.conn, "google_signin_alert") != today:
            db.set_state(self.conn, "google_signin_alert", today)
            waiting = self.conn.execute(
                "SELECT COUNT(*) FROM applications WHERE dirty = 1"
            ).fetchone()[0]
            self.notifier.post(
                ":warning: Google sign-in expired, so the sheet and Gmail can't be reached. Run `uv run jobs auth`."
                f" Nothing is lost: {waiting} application(s) and the email sync are waiting and go through on their own after."
            )
        return True

    # Lazily built so tests and `jobs serve` without Google still start.
    @property
    def sheet(self):
        self._reload_google_after_sign_in()
        if self._sheet is None:
            from .google_auth import sheets_service
            from .sheets import SheetSync

            self._sheet = SheetSync(
                sheets_service(),
                self.cfg.get("sheet.spreadsheet_id"),
                self.cfg.get("sheet.gid"),
                self.cfg.column_map,
                self.cfg.tz,
                self.cfg.get("sheet.header_row", 1),
                self.cfg.get("sheet.date_format", "%Y-%m-%d"),
                self.cfg.get("gmail.account_index", 0),
            )
        return self._sheet

    @property
    def gmail_api(self):
        self._reload_google_after_sign_in()
        if self._gmail is None:
            from .google_auth import gmail_service

            self._gmail = gmail_service()
        return self._gmail

    @property
    def llm(self):
        if self._llm is None:
            from .llm import OllamaLLM

            self._llm = OllamaLLM(
                self.cfg.get("llm.model"),
                self.cfg.get("llm.host"),
                timeout=self.cfg.get("llm.timeout_seconds", 300),
                min_gap=self.cfg.get("llm.min_gap_seconds", 2),
            )
        return self._llm

    @property
    def shortlister(self):
        """Picks the applications an email could be about: the LLM, or `llm.decision_model` if set."""
        if self._shortlister == "unset":
            from .matcher import decide_shortlist, llm_shortlist

            name = self.cfg.get("llm.decision_model")
            if name:
                from .llm import DecisionModel

                dm = DecisionModel(name, self.cfg.get("llm.host") or "http://127.0.0.1:11434")
                self._shortlister = lambda text, apps: decide_shortlist(text, apps, dm)
            else:
                self._shortlister = lambda text, apps: llm_shortlist(text, apps, self.llm)
        return self._shortlister

    @property
    def fast_shortlister(self):
        """Fuzzy + alias (in candidates_for) + the 10 nearest applications by embedding."""
        if self._fast == "unset":
            from .lookup import EMBED_MODEL, Embedder
            from .matcher import embed_shortlist

            embed = Embedder(
                self.cfg.get("llm.host") or "http://127.0.0.1:11434",
                self.cfg.get("answers.embed_model") or EMBED_MODEL,
            )
            self._fast = lambda text, apps: embed_shortlist(text, apps, embed, self._app_vecs)
        return self._fast

    def _classify(self, email, apps):
        """The fast shortlist first. A job email it can't place in any application gets the scan,
        so a miss costs the old 47 calls only for that email. Returns (result, path)."""
        if self.fast_shortlister is None:
            return classify(email, apps, self.llm, self.shortlister), "scan"
        result = classify(email, apps, self.llm, self.fast_shortlister)
        if result.app_id or result.category in ("other", "outreach") or result.by != "llm":
            return result, "fast"
        log.info("%s: no application on the fast shortlist; trying the scan", email.gmail_id)
        retry = classify(email, apps, self.llm, self.shortlister)
        return retry, ("scan" if retry.app_id else "scan-none")

    @property
    def tabs(self):
        self._reload_google_after_sign_in()
        if self._tabs is None:
            from .google_auth import sheets_service
            from .sheet_tabs import SheetTabs

            self._tabs = SheetTabs(
                sheets_service(),
                self.cfg.get("sheet.spreadsheet_id"),
                self.cfg.get("answers.qa_tab", "Questions and Answer"),
                conn=self.conn,
            )
        return self._tabs

    @property
    def pilot_llm(self):
        """Claude for page_pilot: pilot.claude_model, else the answering model."""
        from .llm import ClaudeCLI

        return ClaudeCLI(
            self.cfg.get("pilot.claude_model") or self.cfg.get("answers.claude_model"),
            accounts=self.cfg.get("claude.accounts"),
        )

    @property
    def local_pilot(self):
        """The fine-tuned local model for page_pilot (pilot.backend: local), one per Service."""
        if getattr(self, "_local_pilot", None) is None:
            from .page_pilot import ROOT, LocalPilot

            self._local_pilot = LocalPilot(
                self.cfg.get("pilot.local_python") or "/var/tmp/jobsearch-pilot-venv/bin/python",
                str(ROOT / (self.cfg.get("pilot.local_lora") or "data/benchmark/ft_all/lora")),
                idle_minutes=self.cfg.get("pilot.idle_minutes", 15),
            )
        return self._local_pilot

    def _lookup(self, journeys):
        """The notes and Q&A lookup (lookup.py), unless answers.lookup is false."""
        if not self.cfg.get("answers.lookup", True):
            return None
        from .lookup import EMBED_MODEL, Embedder, Lookup

        embed = Embedder(
            self.cfg.get("llm.host") or "http://127.0.0.1:11434",
            self.cfg.get("answers.embed_model") or EMBED_MODEL,
        )
        return Lookup(self.conn, journeys, embed)

    @property
    def answerer(self):
        if self._answerer is None:
            from .answers import Answerer, Paths
            from .llm import ClaudeCLI

            parent = ROOT.parent
            path = lambda key, default: Path(
                self.cfg.get(f"answers.{key}") or parent / default
            ).expanduser()
            paths = Paths(
                resume=path("resume", "keerthan_gopalakrishnan_resume.txt"),
                cover_letter_txt=path(
                    "cover_letter_txt", "keerthan_gopalakrishnan_cover_letter.txt"
                ),
                cover_letter_pdf=path(
                    "cover_letter_pdf", "keerthan_gopalakrishnan_cover_letter.pdf"
                ),
                journeys=path("journeys", "jobs"),
            )
            self._answerer = Answerer(
                self.conn,
                self.tabs,
                paths,
                ClaudeCLI(
                    self.cfg.get("answers.claude_model"), accounts=self.cfg.get("claude.accounts")
                ),
                tz=self.cfg.tz,
                date_format=self.cfg.get("sheet.date_format", "%Y-%m-%d"),
                qwen=(lambda: self.llm) if self.cfg.get("answers.qwen_fallback", True) else None,
                on_fallback=self._claude_fallback_note,
                retry_minutes=self.cfg.get("answers.claude_retry_minutes", 30),
                lookup=self._lookup(paths.journeys),
                region_facts=self.cfg.get("answers.region_facts"),
            )
        return self._answerer

    def _claude_fallback_note(self, reason: str) -> None:
        minutes = self.cfg.get("answers.claude_retry_minutes", 30)
        self.notifier.post(
            f":warning: {reason}, so Qwen (local) is answering application questions for the next "
            f"{minutes} minutes, then Claude is tried again. Qwen is weaker: check the answers it fills "
            '(marked "Filled by Qwen" on the form) before you submit.'
        )

    def answer_fields(self, job: dict, fields: list[dict]) -> dict:
        """Answers for a form's empty fields. Unknown facts are asked on Slack."""
        job = {**job, "url": normalize_url(job["url"]) if job.get("url") else ""}
        from .eligibility import check
        from .form_record import job_text, save_eligibility, save_job_text

        with self.lock:
            save_job_text(
                self.conn, job["url"], job.get("company"), job.get("role"), job.get("description")
            )
            # A US-only sign, shown on the form; never a reason to skip.
            # An application page often has no job text of its own: the longest one saved is used.
            text = job.get("description") or ""
            if len(text) < 300:
                text = job_text(self.conn, job["url"]) or text
            flag = check(text, [f.get("label") or "" for f in fields])
            save_eligibility(self.conn, job["url"], job.get("company"), job.get("role"), flag)
        if not fields:  # only the flag was asked for (an Easy Apply review step)
            return {"answers": {}, "ask": {}, "sources": {}, "eligibility": flag}
        result = self.answerer.answer(job, fields)
        labels = {f["id"]: f.get("label") or "" for f in fields}
        for fid, question in result.ask.items():
            self._ask(job, labels[fid], question)
        return {
            "answers": result.answers,
            "ask": result.ask,
            "sources": result.sources,
            "eligibility": flag,
        }

    def _ask(self, job: dict, label: str, question: str) -> None:
        with self.lock:
            if self.conn.execute(
                "SELECT 1 FROM pending_asks WHERE job_url = ? AND label = ?", (job["url"], label)
            ).fetchone():
                return
            # The same question open for another job is asked only once; one reply answers all.
            same = self.conn.execute(
                "SELECT slack_ts FROM pending_asks WHERE label = ? AND answer IS NULL AND slack_ts IS NOT NULL",
                (label,),
            ).fetchone()
            ts = (
                same["slack_ts"]
                if same
                else self.notifier.post(
                    f":question: *{job.get('company') or '?'}* – {job.get('role') or '?'} needs an answer:\n"
                    f">{question}\nForm field: _{label}_\n"
                    "Reply in this thread. Your answer fills the form and is saved to Questions and Answer for next time.",
                    key=f"ask:{label}",
                )
            )
            self.conn.execute(
                "INSERT INTO pending_asks(job_url, label, question, slack_ts, created_at) VALUES(?, ?, ?, ?, ?)",
                (job["url"], label, question, ts, now_utc()),
            )

    def answered_asks(self, url: str) -> dict[str, str]:
        """Label -> the user's Slack answer, for a job's questions answered since they were asked."""
        rows = self.conn.execute(
            "SELECT label, answer FROM pending_asks WHERE job_url = ? AND answer IS NOT NULL",
            (normalize_url(url),),
        )
        return {r["label"]: r["answer"] for r in rows}

    def push_sheet(self) -> int:
        with self.lock:
            return self.sheet.push(self.conn)

    def sync_email(self) -> dict:
        last = db.get_state(self.conn, "gmail_after")
        if last:
            after = int(last) - 3600  # overlap; already-seen ids are skipped
        else:
            days = self.cfg.get("gmail.first_run_days", 60)
            after = int((datetime.now(UTC) - timedelta(days=days)).timestamp())
        started = int(time.time())
        stats = {"seen": 0, "updated": 0, "created": 0, "unmatched": 0, "failed": 0}
        events: list[Event] = []
        # The cursor never moves past an email that failed, so it is retried next run.
        cursor = started

        for email in gmail.fetch(self.gmail_api, self.cfg.get("gmail.query"), after):
            if seen_email(self.conn, email.gmail_id):
                continue
            stats["seen"] += 1
            try:
                result, path = self._classify(email, all_apps(self.conn))
            except Exception as e:
                stats["failed"] += 1
                if stats["failed"] == 1:
                    log.exception("classify failed for %s; will retry next run", email.gmail_id)
                else:
                    log.warning(
                        "classify failed for %s (%s); will retry next run", email.gmail_id, e
                    )
                log_issue(
                    "tracking",
                    "classify_failed",
                    actual=f"{type(e).__name__}: {e}"[:300],
                    gmail_id=email.gmail_id,
                    context={"subject": email.subject},
                )
                received = int(datetime.fromisoformat(email.received_at).timestamp())
                cursor = min(cursor, received)
                continue
            with self.lock:
                outcome = apply_email(
                    self.conn,
                    email.gmail_id,
                    result.category,
                    result.company,
                    result.role,
                    email.sender,
                    email.subject,
                    email.received_at,
                    app_id=result.app_id,
                    ats=ats_from_email_domain(email.sender_domain),
                )
                self.conn.execute(
                    "UPDATE email_events SET shortlist = ? WHERE gmail_id = ?",
                    (path, email.gmail_id),
                )
            event = self._event(email, result, outcome, stats)
            if event:
                event.sender, event.subject, event.body = email.sender, email.subject, email.body
                events.append(event)
                log.info("%s: %s %s", event.kind, event.company, event.role or "")

        db.set_state(self.conn, "gmail_after", str(cursor))
        if stats["updated"] or stats["created"]:
            self.push_sheet()
        self._post_sync(events)
        stats["events"] = events
        return stats

    def _event(self, email, result, outcome, stats) -> Event | None:
        """What changed because of this email, as one digest line (None if nothing did)."""
        app = outcome.app
        if result.category == "outreach":
            stats["outreach"] = stats.get("outreach", 0) + 1
            return Event("outreach", result.company, result.role, email.gmail_id)
        if result.category in STRONG and app is None:
            stats["unmatched"] += 1
            log_issue(
                "tracking",
                f"unmatched_{result.category}",
                actual=result.company,
                gmail_id=email.gmail_id,
                note=f"{result.category} for a company not in the sheet",
                context={"subject": email.subject},
            )
            return Event(f"unknown_{result.category}", result.company, result.role, email.gmail_id)
        if outcome.created:
            stats["created"] += 1
            kind = "new" if result.category == "confirmation" else result.category
            return Event(kind, app["company"], app["role"], email.gmail_id)
        if outcome.changed:
            stats["updated"] += 1
            return Event(result.category, app["company"], app["role"], email.gmail_id)
        return None

    def record_from_extension(self, payload: dict) -> tuple[dict, bool]:
        from .tracker import record_application

        with self.lock:
            app, created = record_application(
                self.conn,
                payload["url"],
                payload.get("company"),
                payload.get("role"),
                payload.get("ats"),
                source="extension",
                applied_at=payload.get("submitted_at"),
                correct=bool(payload.get("manual")),
                easy_apply=bool(payload.get("easy_apply")),
                linkedin_url=payload.get("linkedin_url") or None,
            )
        self._record_edits(app, payload.get("answers") or [])
        self._record_form(app, payload)
        if payload.get("easy_apply") or app.get("linkedin_url"):
            self._easy_applied(app)
        ref = {"tracker_id": app["id"], "url": payload["url"]}
        if payload.get("manual"):
            # From the popup: logged for a fix only when the user ticks the box.
            if payload.get("report"):
                seen = payload.get("seen") or {}
                context = {
                    "ats": app["ats"],
                    "seen": {
                        k: seen.get(k) for k in ("company", "role")
                    },  # what the extension extracted
                    "submitted": {
                        k: payload.get(k) for k in ("company", "role")
                    },  # after the user's edits
                }
                if payload.get("html"):
                    context["snapshot"] = save_snapshot(app["id"], payload["html"])
                changed = [
                    k for k in ("company", "role") if context["seen"][k] != context["submitted"][k]
                ]
                log_issue(
                    "capture",
                    "user_report",
                    source="user",
                    note=payload.get("note") or None,
                    **ref,
                    actual=", ".join(f"{k}={context['seen'][k]!r}" for k in changed) or None,
                    expected=", ".join(f"{k}={context['submitted'][k]!r}" for k in changed) or None,
                    context=context,
                )
        elif created:
            if not app["role"] or app["company"] == "Unknown":
                log_issue(
                    "capture",
                    "missing_field",
                    actual=f"company={app['company']!r} role={app['role']!r}",
                    **ref,
                )
            if app["ats"] == "careers":
                log_issue("capture", "unknown_platform", note="host not in ATS_HOSTS", **ref)
        return app, created

    def _easy_applied(self, app: dict) -> None:
        """The runner's found job is applied: an Easy Apply (submitted by it, or a saved one by you), or a
        company-site form it opened from a LinkedIn post."""
        import re

        from .finder import set_status

        if m := re.search(r"/jobs/view/(\d+)", app.get("linkedin_url") or app["job_url"] or ""):
            with self.lock:
                set_status(self.conn, f"linkedin:{m.group(1)}", "applied")

    def _record_form(self, app: dict, payload: dict) -> None:
        """Every field of the submitted form and the job text (form_record.py)."""
        from . import form_record

        try:
            with self.lock:
                form_record.save_job_text(
                    self.conn,
                    app["job_url"] or payload["url"],
                    app["company"],
                    app["role"],
                    payload.get("description"),
                )
                form_record.save_fields(self.conn, app, payload.get("fields") or [])
        except Exception:
            log.exception("couldn't save the form record for %s", app.get("id"))

    def _record_edits(self, app: dict, answers: list[dict]) -> None:
        """Keep each tool-written answer the user changed before submitting."""
        squash = lambda t: " ".join((t or "").split())
        edits = [
            a for a in answers if a.get("label") and squash(a.get("tool")) != squash(a.get("final"))
        ]
        with self.lock:
            self.conn.executemany(
                "INSERT INTO answer_edits(application_id, job_url, label, tool_answer, final_answer, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                [
                    (
                        app["id"],
                        app["job_url"],
                        a["label"],
                        a.get("tool"),
                        a.get("final"),
                        now_utc(),
                    )
                    for a in edits
                ],
            )

    def applied_today(self) -> dict:
        """Applications logged today (in cfg.tz), split into LinkedIn Easy Apply and the rest.
        applied_at is UTC in two spellings (Z and +00:00), so the day is compared after parsing."""
        since = (datetime.now(UTC) - timedelta(days=2)).isoformat(timespec="seconds")[:10]
        today = local_date(now_utc(), self.cfg.tz)
        counts = {"easy": 0, "other": 0}
        for at, easy in self.conn.execute(
            "SELECT applied_at, easy_apply FROM applications WHERE applied_at >= ? AND source != 'sheet'",
            (since,),
        ):
            try:
                if local_date(at.replace("Z", "+00:00"), self.cfg.tz) == today:
                    counts["easy" if easy else "other"] += 1
            except ValueError:
                continue
        return counts

    def daily_summary(self) -> str:
        since = (datetime.now(UTC) - timedelta(days=1)).isoformat(timespec="seconds")
        applied = self.conn.execute(
            "SELECT COUNT(*) FROM applications WHERE applied_at >= ? AND source != 'sheet'",
            (since,),
        ).fetchone()[0]
        moves = self.conn.execute(
            "SELECT category, COUNT(*) n FROM email_events WHERE processed_at >= ? AND application_id IS NOT NULL "
            "AND category != 'other' GROUP BY category",
            (since,),
        ).fetchall()
        open_ = self.conn.execute(
            "SELECT status, COUNT(*) n FROM applications WHERE status NOT IN (?, ?) GROUP BY status",
            (status.REJECTED, status.FOUND),
        ).fetchall()
        pipeline = [f":bar_chart: *Last 24h*: {applied} applications logged"]
        pipeline += [f"• {r['category']}: {r['n']}" for r in moves]
        pipeline.append("*Pipeline*: " + ", ".join(f"{r['status']} {r['n']}" for r in open_))
        lines = []
        from .sent_emails import followup_text, refresh_replies

        try:
            refresh_replies(self)  # Receiver responded? in the Cold Outreach tab
        except Exception:
            log.exception("checking outreach replies failed")
        waiting = self.conn.execute("SELECT COUNT(*), MIN(created_at) FROM sheet_outbox").fetchone()
        if waiting[0]:
            lines.append(
                f":warning: {waiting[0]} sheet write{'s' if waiting[0] > 1 else ''} (Q&A rows / prompt) waiting since "
                f"{waiting[1][:16].replace('T', ' ')} UTC: Google Sheets hasn't accepted them yet. They're retried every email check."
            )
        if followups := followup_text(
            self.conn, self.cfg.get("gmail.account_index", 0), gmail=lambda: self.gmail_api
        ):
            lines.append(followups)
        from .outreach import summary_line

        if outreach := summary_line(self.conn):
            lines.append(outreach)
        if self.email_notifier is self.notifier:  # no email updates channel: one message, as before
            text = "\n".join(pipeline + lines)
            self.notifier.post(text)
            return text
        # Split: the pipeline numbers to the email updates channel, the rest stays here.
        self.email_notifier.post("\n".join(pipeline))
        if lines:
            self.notifier.post("\n".join(lines))
        return "\n".join(pipeline + lines)

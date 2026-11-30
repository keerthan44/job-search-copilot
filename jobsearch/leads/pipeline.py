"""The nightly leads run: fetch -> enrich -> score -> rank -> Sheet -> Slack.

It starts at `leads.run_hour` (0 = midnight, local time). If `jobs serve` wasn't up then, it starts
the first time the server runs that day (`due`). Every stage skips work already done, so a run cut
off by a restart carries on where it stopped. `leads_run_date` is set only when a run finishes."""

import logging
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .. import db
from ..config import ROOT
from ..gpu import pilot_claims_gpu
from ..timeutil import now_utc
from . import enrich as enrich_mod
from .github import GitHub, RateLimited
from .profile import profile
from .rank import rank
from .score import score_lead
from .sources.funding import FundingSource
from .sources.yc import YCSource
from .store import mark_from_sent, upsert_company
from .web import Web

log = logging.getLogger(__name__)

LOCK = "leads_running"
LOCK_STALE = timedelta(minutes=20)  # a heartbeat older than this is a dead run


def due(conn, tz: str, run_hour: int = 0, now: datetime | None = None) -> bool:
    local = (now or datetime.now(UTC)).astimezone(ZoneInfo(tz))
    return (
        local.hour >= run_hour and db.get_state(conn, "leads_run_date") != local.date().isoformat()
    )


def _locked(conn, now: datetime | None = None) -> bool:
    beat = db.get_state(conn, LOCK)
    if not beat:
        return False
    now = now or datetime.now(UTC)
    return datetime.fromisoformat(beat) > now - LOCK_STALE


def _beat(conn) -> None:
    db.set_state(conn, LOCK, now_utc())


def _claim(conn, now: datetime | None = None) -> bool:
    """Takes the lock in one statement, so `jobs serve` and the 02:00 systemd timer can't both start a
    run. False when a live run holds it."""
    now = now or datetime.now(UTC)
    stale = (now - LOCK_STALE).isoformat(timespec="seconds")
    cur = conn.execute(
        "INSERT INTO sync_state(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value WHERE sync_state.value <= ?",
        (LOCK, now.isoformat(timespec="seconds"), stale),
    )
    return cur.rowcount == 1


def _release(conn) -> None:
    conn.execute("DELETE FROM sync_state WHERE key = ?", (LOCK,))


class Runner:
    """One run over every stage. `limit` caps companies per stage (for a dry run)."""

    def __init__(
        self, svc, limit: int | None = None, use_agent: bool = True, wait_for_gpu: bool = True
    ):
        self.svc, self.conn, self.cfg = svc, svc.conn, svc.cfg
        self.limit, self.use_agent, self.wait_for_gpu = limit, use_agent, wait_for_gpu
        self.web = Web(self.conn, self.cfg.get("leads.searxng_url", "http://127.0.0.1:8888"))
        self.source = YCSource(
            self.web,
            self.cfg.get("leads.yc.batches_back_years", 3),
            self.cfg.get("leads.yc.hiring_only", True),
        )
        self.sources = {"yc": self.source, "funding": FundingSource(self.web)}  # by leads.source
        self.gh = GitHub(self.web.client, self.cfg.env("GITHUB_TOKEN"))
        self.gh.on_rejected = lambda: svc.notifier.post(
            ":warning: GitHub rejected GITHUB_TOKEN (expired or revoked). Leads go on at 60 GitHub requests an hour. "
            "Make a new classic token with no scopes at https://github.com/settings/tokens and put it in .env."
        )
        self.today = datetime.now(ZoneInfo(self.cfg.tz)).date().isoformat()
        self.stats = {
            "new": 0,
            "enriched": 0,
            "contacts": 0,
            "scored": 0,
            "ranked": 0,
            "oss": 0,
            "funding": {},
        }
        self.holding = False  # only run() holds the lock; single-stage CLI commands leave it alone

    def _beat(self) -> None:
        if self.holding:
            _beat(self.conn)

    @property
    def claude(self):
        from ..llm import ClaudeCLI

        return ClaudeCLI(
            self.cfg.get("leads.claude_model", "sonnet"), accounts=self.cfg.get("claude.accounts")
        )

    def _gpu_free(self) -> None:
        """Qwen waits while the local pilot model holds the GPU (else it crawls on the CPU)."""
        while self.wait_for_gpu and pilot_claims_gpu():
            self._beat()
            time.sleep(60)

    def _ids(self, where: str, args=()) -> list[int]:
        q = f"SELECT id FROM leads WHERE {where} AND contacted_at IS NULL AND hidden_at IS NULL ORDER BY batch_date DESC, id"
        ids = [r["id"] for r in self.conn.execute(q, args)]
        return ids[: self.limit] if self.limit else ids

    def fetch(self) -> int:
        recs = self.source.companies()
        if self.limit:
            recs = recs[: self.limit]
        for rec in recs:
            _, new = upsert_company(self.conn, rec)
            self.stats["new"] += new
        mark_from_sent(self.conn)  # companies emailed before they showed up here
        return len(recs)

    def enrich(self, profile_text: str | None = None) -> None:
        """Each company's research; with `profile_text`, Qwen scores it straight after (a
        pipeline, so the Sonnet thread can rank as companies become ready)."""
        rows = [
            dict(r)
            for r in self.conn.execute(
                "SELECT id, source, enriched_at FROM leads WHERE contacted_at IS NULL "
                "AND hidden_at IS NULL ORDER BY batch_date DESC, id"
            )
        ]
        source_of = {r["id"]: r["source"] for r in rows}
        ids = [r["id"] for r in rows if enrich_mod.due(r)]
        for i in ids[: self.limit] if self.limit else ids:
            self._beat()
            if self.use_agent:
                self._gpu_free()
            try:
                s = enrich_mod.enrich(
                    self.conn,
                    self.web,
                    i,
                    self.sources.get(source_of[i]),
                    self.svc.llm if self.use_agent else None,
                    self.gh,
                    self.use_agent,
                )
                self.stats["enriched"] += 1
                self.stats["contacts"] += s["contacts"] + s["agent_contacts"]
            except Exception:
                log.exception("enrich failed for lead %s", i)
                continue
            # redone next run: score it then
            if profile_text is not None and not s.get("timed_out"):
                try:
                    if score_lead(self.conn, self.svc.llm, i, profile_text, self.today):
                        self.stats["scored"] += 1
                except Exception:
                    log.exception("scoring failed for lead %s", i)

    def funding(self) -> dict:
        """Funding news into leads: the feeds, then the Qwen panel per new company, Sonnet for
        ties. Off with leads.funding.enabled: false."""
        from . import funding as funding_mod

        if not self.cfg.get("leads.funding.enabled", True):
            return {}
        self._gpu_free()
        try:
            got = funding_mod.collect(
                self.conn, self.web, self.svc.llm, self.today, self.cfg, beat=self._beat
            )
            stats = funding_mod.process(
                self.conn, self.web, self.svc.llm, self.claude, self.cfg, beat=self._beat
            )
        except Exception:
            log.exception("funding news step failed; the rest of the run goes on")
            return {}
        stats["deals"] = got
        self.stats["funding"] = stats
        self.stats["new"] += stats.get("added", 0)
        log.info("leads: funding news %s", stats)
        return stats

    def score(self, profile_text: str) -> None:
        for i in self._ids("status IN ('enriched', 'scored', 'ranked')"):
            self._beat()
            self._gpu_free()
            try:
                score_lead(self.conn, self.svc.llm, i, profile_text, self.today)
                self.stats["scored"] += 1
            except Exception:
                log.exception("scoring failed for lead %s", i)

    def open_source(self, profile_text: str) -> None:
        """Each company's public GitHub repos, and Qwen's open-source score (its own sort,
        not part of the rank). Past GitHub's rate limit, lookups stop and wait for a later run."""
        from . import oss

        rows = [
            dict(r)
            for r in self.conn.execute(
                "SELECT id, oss_at FROM leads WHERE contacted_at IS NULL "
                "AND hidden_at IS NULL ORDER BY final_score IS NULL, final_score DESC, id"
            )
        ]
        limited = False
        todo = [r["id"] for r in rows if oss.due(r)]
        for i in todo[: self.limit] if self.limit else todo:
            self._beat()
            try:
                oss.lookup(self.conn, self.gh, self.web, i)
            except RateLimited as e:
                log.info("leads: open-source lookups paused: %s", e)
                limited = True
                break
            except Exception:
                log.exception("open-source lookup failed for lead %s", i)
                continue
        if limited:
            log.info(
                "leads: %d companies wait for GitHub's limit (a GITHUB_TOKEN in .env raises it)",
                len(todo),
            )
        for i in self._ids("oss IS NOT NULL"):  # scores skip a lead whose repo facts didn't change
            self._beat()
            self._gpu_free()
            try:
                if oss.score(self.conn, self.svc.llm, i, profile_text, self.today) is not None:
                    self.stats["oss"] += 1
            except Exception:
                log.exception("open-source scoring failed for lead %s", i)

    def run(self) -> dict:
        self.holding = True
        _beat(self.conn)
        ranker = None
        try:
            log.info("leads: fetched %s companies", self.fetch())
            self.funding()  # Funded US/UK startups, after the YC list (inside the midnight run)
            prof = profile(self.conn, self.claude, *_profile_paths(self.cfg))
            # Qwen researches and scores one company after another while Sonnet ranks every few
            # ready ones on its own thread, paced (a pipeline, not stage after stage).
            ranker = RankWorker(
                self.cfg,
                self.claude,
                prof,
                on_done=self._push_sheet,
                superseded=lambda: not self.holding and _locked(self.conn),
            )
            ranker.start()
            self.score(prof)  # researched earlier but not scored yet: Sonnet can start on these now
            self.enrich(prof)
            # the rest: companies whose dossier changed (LinkedIn) or not scored yet
            self.score(prof)
            self.open_source(prof)  # Qwen only; Sonnet's rank doesn't use it
            # A pipeline where no stage waits on the next. Qwen's part ends here; Sonnet
            # keeps ranking on its own thread (retrying every `claude_retry_minutes` through usage
            # limits) until every company is ranked, then pushes the sheet again.
            ranker.qwen_done()
            self.stats["ranked"] = ranker.ranked
            self.web.prune()
            self._push_sheet()
            if self.limit is None:  # A full run by hand counts as today's; the 02:00 one then skips
                db.set_state(self.conn, "leads_run_date", self.today)
            ranker = None
            return self.stats
        finally:
            if ranker:  # the run failed before Qwen finished
                ranker.stop()
            self.holding = False
            _release(self.conn)

    def _push_sheet(self) -> None:
        try:
            from .dashboard import push_sheet

            push_sheet(self.svc)
        except Exception as e:
            if not self.svc.google_signin_failed(e):
                log.exception("Leads sheet push failed")


class RankWorker(threading.Thread):
    """Sonnet's rank, alongside the Qwen work: a batch as soon as `sonnet_batch` companies are ready,
    at least `claude_min_gap_seconds` between calls, and `claude_retry_minutes` after a failure (a
    usage limit, say). Its own DB connection.

    `qwen_done()` doesn't wait: from then on what's left goes, a short batch included, and failures
    are retried every `claude_retry_minutes` with no cap: every lead must be
    ranked in the end. It stops when everything is ranked (then calls `on_done`, the sheet
    push), when the next run takes the lock (its own worker carries on), or on `stop()`. Not a daemon,
    so `jobs leads run` / `nightly` stay up until it's done. `finish()` = `qwen_done()` + wait."""

    POLL = 30

    def __init__(self, cfg, claude, profile_text: str, on_done=None, superseded=None):
        super().__init__(name="leads-rank", daemon=False)
        self.cfg, self.claude, self.profile_text, self.on_done = cfg, claude, profile_text, on_done
        self.superseded = superseded or (lambda: False)  # a newer run holds the lock
        self.batch = cfg.get("leads.sonnet_batch", 5)
        self.gap = cfg.get("leads.claude_min_gap_seconds", 120)
        self.retry = cfg.get("leads.claude_retry_minutes", 30) * 60
        self.ranked, self.calls = 0, 0
        self._done, self._stop = threading.Event(), threading.Event()

    def qwen_done(self) -> None:
        self._done.set()

    def finish(self) -> None:
        self._done.set()
        self.join()

    def stop(self) -> None:
        self._stop.set()
        self._done.set()

    def _wait(self, seconds: float) -> bool:
        """Sleeps; True when stopped meanwhile, or (once Qwen is done) when a newer run holds the lock."""
        end = time.monotonic() + seconds
        while True:
            left = end - time.monotonic()
            if self._stop.wait(max(0.0, min(left, self.POLL))):
                return True
            if self._done.is_set() and self.superseded():
                log.info("leads: a new run started; its rank worker takes over")
                return True
            if left <= self.POLL:
                return False

    def run(self) -> None:
        from .rank import to_rank

        conn = db.connect(self.cfg.db_path)
        try:
            while not self._stop.is_set():
                waiting = len(to_rank(conn))
                done = self._done.is_set()
                if not waiting and done:
                    if self.ranked and self.on_done:
                        self.on_done()
                    log.info("leads: Sonnet done, %d ranked in %d calls", self.ranked, self.calls)
                    return
                if waiting < self.batch and not done:
                    if self._wait(self.POLL):
                        return
                    continue
                got = rank(conn, self.claude, self.profile_text, self.batch, limit=self.batch)
                self.calls += 1
                self.ranked += got
                if got:
                    log.info(
                        "leads: Sonnet ranked %d (%d so far, %d waiting)",
                        got,
                        self.ranked,
                        waiting - got,
                    )
                    if self._wait(self.gap):
                        return
                else:
                    log.warning(
                        "leads: Sonnet rank failed; %d waiting, trying again in %d min",
                        waiting,
                        self.retry // 60,
                    )
                    if self._wait(self.retry):
                        return
        except Exception:
            log.exception("leads: the rank thread stopped")
        finally:
            conn.close()


def _profile_paths(cfg) -> tuple[Path, Path]:
    parent = ROOT.parent
    resume = Path(
        cfg.get("answers.resume") or parent / "keerthan_gopalakrishnan_resume.txt"
    ).expanduser()
    journeys = Path(cfg.get("answers.journeys") or parent / "jobs").expanduser()
    return resume, journeys


def slack_line(svc, stats: dict) -> str:
    from .dashboard import visible

    top = visible(svc.conn)[:5]
    tops = ", ".join(
        f"{c['name']} ({c['final_score']})" for c in top if c.get("final_score") is not None
    )
    port = svc.cfg.get("server.port", 8765)
    f = stats.get("funding") or {}
    fund = (
        f" Funding news: {f.get('deals', 0)} deals, {f.get('added', 0)} added, {f.get('rejected', 0)} rejected, "
        f"{f.get('attached', 0)} already leads."
        if f
        else ""
    )
    return (
        f":rocket: Leads run done: {stats['new']} new companies, {stats['enriched']} enriched, "
        f"{stats['contacts']} new contacts, {stats['ranked']} ranked. Top: {tops or 'none yet'}.{fund} "
        f"Dashboard: http://127.0.0.1:{port}/leads"
    )


def nightly(svc) -> dict | None:
    """Runs the pipeline if it's due and no other run holds the lock. Sets the day's date when done."""
    conn, cfg = svc.conn, svc.cfg
    if (
        not cfg.get("leads.enabled", False)
        or not due(conn, cfg.tz, cfg.get("leads.run_hour", 0))
        or not _claim(conn)
    ):
        return None
    # the other trigger finished today's run just now
    if not due(conn, cfg.tz, cfg.get("leads.run_hour", 0)):
        _release(conn)
        return None
    started = datetime.now(ZoneInfo(cfg.tz)).date().isoformat()
    try:
        stats = Runner(svc).run()
    except Exception as e:
        _release(conn)
        log.exception("leads run failed")
        try:
            svc.notifier.post(
                f":warning: Leads run failed: {type(e).__name__}: {e}. It carries on at the next start."
            )
        except Exception:
            log.exception("Slack note failed")
        return None
    db.set_state(conn, "leads_run_date", started)
    try:
        svc.notifier.post(slack_line(svc, stats))
    except Exception:
        log.exception("Slack note failed")
    return stats


def start_if_due(svc) -> threading.Thread | None:
    """Called from the server's background loop: starts the run in its own thread when due."""
    if not svc.cfg.get("leads.enabled", False) or not due(
        svc.conn, svc.cfg.tz, svc.cfg.get("leads.run_hour", 0)
    ):
        return None
    if _locked(svc.conn) or getattr(svc, "_leads_thread", None) and svc._leads_thread.is_alive():
        return None
    t = threading.Thread(target=nightly, args=(svc,), name="leads", daemon=True)
    svc._leads_thread = t
    t.start()
    return t

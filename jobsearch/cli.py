"""`jobs` command line."""

import logging
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import typer

from . import db
from .config import ROOT, load_config

app = typer.Typer(no_args_is_help=True, help="Job search automation")
log = logging.getLogger("jobsearch")


def _service():
    from .service import Service

    return Service(load_config())


@app.callback()
def main(verbose: bool = typer.Option(False, "-v", "--verbose")):
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if not verbose:
        for noisy in ("httpx", "googleapiclient", "urllib3", "slack_sdk"):
            logging.getLogger(noisy).setLevel(logging.WARNING)


@app.command()
def auth():
    """Sign in with Google (opens a browser) and cache token.json."""
    from .google_auth import get_credentials

    get_credentials(interactive=True)
    typer.echo("Google authorised.")


@app.command()
def backfill():
    """Import existing sheet rows and add the tool's columns."""
    svc = _service()
    with svc.lock:
        n, warnings = svc.sheet.backfill(svc.conn)
    typer.echo(f"Imported {n} existing rows.")
    for w in warnings:
        typer.echo(f"  ! {w}")


@app.command("sync-email")
def sync_email():
    """Read new job emails from Gmail and update statuses."""
    from .digest import text_lines

    logging.getLogger("jobsearch").setLevel(logging.WARNING)  # the summary below says it all
    svc = _service()
    stats = svc.sync_email()
    events = stats.pop("events")
    for line in text_lines(events, svc.cfg.get("gmail.account_index", 0)):
        typer.echo(line)
    typer.echo(
        f"{stats['seen']} emails read · {stats['updated']} updated · {stats['created']} new"
        f" · {stats.get('outreach', 0)} outreach · {stats['failed']} failed"
    )


@app.command("push")
def push():
    """Write pending changes to the sheet."""
    typer.echo(f"Pushed {_service().push_sheet()} rows.")


@app.command()
def report(
    note: str = typer.Argument(..., help="What went wrong, in your words"),
    ref: str = typer.Option(None, "--ref", "-r", help="Gmail link, Tracker ID (JS-…) or job URL"),
    area: str = typer.Option("tracking", "--area", "-a", help="tracking | capture | applying"),
    expected: str = typer.Option(
        None, "--expected", "-e", help="What it should have been, e.g. confirmation"
    ),
):
    """Log a mistake the tool made (feeds the future self-correcting step)."""
    from .issues import AREAS, log_issue, parse_ref

    if area not in AREAS:
        raise typer.BadParameter(f"area must be one of {', '.join(AREAS)}")
    entry = log_issue(
        area, "user_report", source="user", expected=expected, note=note, **parse_ref(ref)
    )
    typer.echo(f"Logged {area} issue {entry['ref'] or ''}")


@app.command()
def issues(
    area: str = typer.Option(None, "--area", "-a"),
    limit: int = typer.Option(20, "--limit", "-n"),
):
    """Show the most recent logged mistakes."""
    from .issues import read_issues

    for i in read_issues(area, limit):
        ref = " ".join(f"{k}={v}" for k, v in i["ref"].items())
        what = " -> ".join(x for x in (i["actual"], i["expected"]) if x)
        typer.echo(
            f"{i['ts'][:16]} {i['source']:4} {i['area']:9} {i['kind']:26} {what} {i['note'] or ''} {ref}".rstrip()
        )


@app.command("review-issues")
def review_issues(
    no_terminal: bool = typer.Option(False, "--no-terminal", help="Print the prompt instead"),
):
    """Open Claude Code (plan mode, no edits) on the issues logged since the last review."""
    from . import issues, review

    pruned = issues.prune_snapshots()
    if pruned:
        typer.echo(f"Deleted {pruned} page snapshots older than {issues.SNAPSHOT_DAYS} days")
    prepared = review.prepare()
    if not prepared:
        typer.echo("No new issues to review")
        return
    prompt, n = prepared
    if no_terminal:
        typer.echo(prompt)
        return
    review.open_terminal(prompt)
    review.mark_reviewed()
    typer.echo(f"Opened Claude Code on {n} issues")


@app.command()
def dataset(out: Path = typer.Option(Path("dataset.jsonl"), "--out", help="Where to write it")):
    """Every submitted form (job text + each field: who filled it, what you sent), for testing models."""
    from . import form_record

    svc = _service()
    n = form_record.export(svc.conn, out)
    s = form_record.summary(svc.conn)
    typer.echo(f"Wrote {n} applications to {out}. Full records: {s.pop('forms')} forms.")
    for by in form_record.FILLERS:
        if by in s:
            typer.echo(f"  {by:<10} {s[by][0]:>5} fields, {s[by][1] or 0} changed by you")


@app.command("bench")
def bench_summary(days: int = typer.Option(7, "--days", help="How many recent days to sum up")):
    """The model-call benchmark (data/benchmark): calls, tokens and time per task and model."""
    import collections
    import json as _json

    from . import bench as b
    from .config import load_config

    b.configure(max_gb=load_config().get("benchmark.max_gb"))
    files = sorted((b.ROOT / "calls").glob("*.jsonl"))[-days:]
    stats = collections.defaultdict(
        lambda: {"calls": 0, "errors": 0, "tokens_in": 0, "tokens_out": 0, "seconds": 0.0}
    )
    for f in files:
        for line in f.read_text().splitlines():
            r = _json.loads(line)
            u = r.get("usage") or {}
            s = stats[(r["backend"], r.get("model") or "?", r.get("task") or "?")]
            s["calls"] += 1
            s["errors"] += bool(r.get("error"))
            s["tokens_in"] += sum(
                u.get(k) or 0
                for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
            )
            s["tokens_out"] += u.get("output_tokens") or 0
            s["seconds"] += r.get("seconds") or 0
    typer.echo(
        f"{b.ROOT}: {b.size_bytes() / 1024**3:.2f} GB of {b.MAX_GB:g} GB; days: {', '.join(f.stem for f in files) or 'none'}"
    )
    for (backend, model, task), s in sorted(stats.items(), key=lambda x: -x[1]["tokens_in"]):
        typer.echo(
            f"  {backend:<8} {model[:28]:<28} {task[:40]:<40} {s['calls']:>5} calls  {s['errors']:>3} err  "
            f"{s['tokens_in']:>10,} in  {s['tokens_out']:>8,} out  {s['seconds'] / max(s['calls'], 1):6.1f} s/call"
        )


@app.command()
def eligibility(show: int = typer.Option(10, "--show", "-n", help="Flagged jobs to list")):
    """US-only signs in jobs applied to, against how those applications went (flagged, never skipped)."""
    import json as _json

    from .eligibility import check
    from .form_record import save_eligibility

    conn = db.connect(ROOT / "jobsearch.db")
    labels: dict[str, list[str]] = {}
    for r in conn.execute("SELECT job_url, label FROM form_fields"):
        labels.setdefault(r["job_url"], []).append(r["label"])
    # Re-checked every time, so older jobs and newer patterns count too.
    for r in conn.execute("SELECT job_url, company, role, description FROM job_texts").fetchall():
        save_eligibility(
            conn,
            r["job_url"],
            r["company"],
            r["role"],
            check(r["description"], labels.get(r["job_url"])),
            recheck=True,
        )
    rows = conn.execute(
        "SELECT a.company, a.role, a.status, t.eligibility FROM applications a JOIN job_texts t ON t.job_url = a.job_url"
    ).fetchall()
    moved = {"Assessment", "Interview", "Offer"}
    groups: dict[str, list] = {}
    for r in rows:
        flag = _json.loads(r["eligibility"]) if r["eligibility"] else None
        groups.setdefault(flag["level"] if flag else "none", []).append((r, flag))
    typer.echo(f"{len(rows)} applications with a saved job text\n")
    typer.echo(f"{'flag':8} {'apps':>5} {'rejected':>9} {'moved on':>9}")
    for level in ("strong", "form", "weak", "none"):
        g = groups.get(level, [])
        if not g:
            continue
        rej = sum(r["status"] == "Rejected" for r, _ in g)
        mov = sum(r["status"] in moved for r, _ in g)
        typer.echo(f"{level:8} {len(g):5} {rej:5} {rej / len(g):4.0%} {mov:4} {mov / len(g):4.0%}")
    flagged = [x for lvl in ("strong", "form", "weak") for x in groups.get(lvl, [])]
    if flagged and show:
        typer.echo("")
    for r, flag in flagged[:show]:
        typer.echo(
            f'[{flag["level"]}] {r["company"]} - {r["role"]} ({r["status"]}): "{flag["quote"][:140]}"'
        )


@app.command("review-answers")
def review_answers():
    """Post your edits to tool-written answers on Slack, with a suggested prompt change."""
    from . import answer_review

    out = answer_review.run(_service())
    if not out["edits"]:
        typer.echo("No new edits to review")
    else:
        typer.echo(
            f"Posted {out['edits']} edits"
            + (" and a prompt suggestion" if out["suggested"] else "")
        )


@app.command()
def backdoor():
    """Log the emails Backdoor AI sent from your Gmail since the last run (also runs with the email poll)."""
    from .sent_emails import import_backdoor

    typer.echo(f"Logged {import_backdoor(_service())} Backdoor AI email(s) to Cold Outreach")


leads_app = typer.Typer(no_args_is_help=True, help="Startup leads for cold outreach (YC for now)")
app.add_typer(leads_app, name="leads")


ats_app = typer.Typer(
    no_args_is_help=True, help="Jobs on ATS boards (Ashby, Greenhouse, Lever, Workable, ...)"
)
app.add_typer(ats_app, name="ats")


def _ats():
    from .ats.pipeline import Settings

    svc = _service()
    return svc, Settings(svc.cfg)


@ats_app.command("discover")
def ats_discover(
    commoncrawl: bool = typer.Option(
        False, help="also read the Common Crawl index (slow, minutes)"
    ),
    search: bool = typer.Option(True, help="run the due site: searches through SearXNG"),
):
    """Find boards: ones in URLs already held, then Common Crawl and searches."""
    from .ats.discover import search_queries, seed_commoncrawl, seed_known, seed_search
    from .leads.web import Web

    svc, s = _ats()
    typer.echo(f"known: {seed_known(svc.conn)} new boards")
    if s.seed_sheets:
        from .ats.discover import seed_sheets

        typer.echo(f"sheets: {seed_sheets(svc.conn, s.seed_sheets)} new boards")
    if commoncrawl:
        typer.echo(f"common crawl: {seed_commoncrawl(svc.conn)} new boards")
    if search:
        added, pages = seed_search(
            svc.conn,
            Web(svc.conn, s.searxng_url),
            search_queries(s.sites, s.queries, s.open_queries),
            s.search_every_days,
            s.search_daily_cap,
        )
        typer.echo(f"search: {added} new boards, {len(pages)} pages with no API")
    for r in svc.conn.execute("SELECT kind, COUNT(*) FROM ats_boards GROUP BY kind"):
        typer.echo(f"  {r[0]:>15}: {r[1]}")


@ats_app.command("poll")
def ats_poll(
    kind: str = typer.Option(None), slug: str = typer.Option(None), limit: int = typer.Option(None)
):
    """Read the due boards (or one board) through their APIs, many at once."""
    from .ats.pipeline import due_boards, poll

    svc, s = _ats()
    if limit:
        s.boards_per_run = limit
    boards = [{"kind": kind, "slug": slug, "company": None}] if kind and slug else None
    if boards:
        from .ats.discover import register

        register(svc.conn, kind, slug, "manual")
    typer.echo(poll(svc.conn, s, boards=boards if boards else due_boards(svc.conn, s)))


@ats_app.command("refilter")
def ats_refilter(dry_run: bool = typer.Option(False, help="only count what would come back")):
    """Judge filtered jobs again with today's rules (after a rules change); ones that pass get scored next run."""
    from .ats.pipeline import refilter

    svc, s = _ats()
    with svc.lock:
        typer.echo(refilter(svc.conn, s, dry_run=dry_run))


@ats_app.command("score")
def ats_score(limit: int = typer.Option(50)):
    """Score jobs that passed the rules with the local model, and route them."""
    from .ats.pipeline import score_pending
    from .leads.pipeline import _profile_paths
    from .leads.profile import profile

    svc, s = _ats()
    resume, journeys = _profile_paths(svc.cfg)
    typer.echo(
        score_pending(
            svc.conn,
            svc.llm,
            profile(svc.conn, None, resume, journeys, refresh=False),
            s,
            limit=limit,
        )
    )


@ats_app.command("run")
def ats_run(search: bool = typer.Option(True), commoncrawl: bool = typer.Option(None)):
    """One full pass now: discover, poll, score, pages with no API, Slack."""
    from .ats.pipeline import run
    from .ats.review import post_new_reviews

    svc, _ = _ats()
    typer.echo(run(svc, search=search, commoncrawl=commoncrawl))
    typer.echo(f"posted to Slack: {post_new_reviews(svc)}")


@ats_app.command("stats")
def ats_stats():
    """Boards by portal, and ATS jobs by state."""
    from .ats.pipeline import counts

    svc, _ = _ats()
    for r in svc.conn.execute(
        "SELECT kind, status, COUNT(*), SUM(COALESCE(open_jobs,0)), SUM(last_polled IS NOT NULL) "
        "FROM ats_boards GROUP BY kind, status"
    ):
        typer.echo(f"{r[0]:>15} {r[1]:>6}: {r[2]} boards, {r[4]} polled, {r[3]} open jobs")
    typer.echo(counts(svc.conn))


@app.command("outreach-queue")
def outreach_queue():
    """First emails waiting on /outreach: drafts, and when the scheduled ones go out."""
    from .outreach_send import paused, plan_text, settings

    svc = _service()
    rows = [
        dict(r)
        for r in svc.conn.execute(
            "SELECT * FROM outreach_drafts WHERE status != 'sent' ORDER BY send_at, id"
        )
    ]
    for st in ("draft", "scheduled", "failed", "gone"):
        n = sum(r["status"] == st for r in rows)
        if n:
            typer.echo(f"{st:>9}: {n}")
    times = [r["send_at"] for r in rows if r["status"] == "scheduled"]
    if times:
        typer.echo("plan: " + plan_text(times, settings(svc), svc.cfg.tz))
    if p := paused(svc.conn):
        typer.echo(f"paused since {p} (press Send all on /outreach to start again)")
    if not rows:
        typer.echo("nothing waiting")


def _leads_runner(limit, no_agent=False):
    from .leads.pipeline import Runner

    return Runner(_service(), limit=limit, use_agent=not no_agent)


@leads_app.command("fetch")
def leads_fetch(limit: int = typer.Option(None, help="At most this many companies (a dry run)")):
    """Read the source's company list into the DB."""
    r = _leads_runner(limit)
    typer.echo(f"{r.fetch()} companies in scope, {r.stats['new']} new")


@leads_app.command("funding")
def leads_funding(
    collect_only: bool = typer.Option(False, help="Only read the feeds; no panel"),
    no_sonnet: bool = typer.Option(
        False, help="Leave unsure companies parked (no Sonnet tie-break)"
    ),
):
    """Funding news (StrictlyVC, AlleyWatch, Tech Funding News, SEC Form D) into leads, through the Qwen panel."""
    from .leads import funding

    r = _leads_runner(None)
    got = funding.collect(r.conn, r.web, r.svc.llm, r.today, r.cfg)
    typer.echo(f"{got} new deals stored")
    if collect_only:
        return
    r._gpu_free()
    stats = funding.process(r.conn, r.web, r.svc.llm, None if no_sonnet else r.claude, r.cfg)
    typer.echo(", ".join(f"{k} {v}" for k, v in stats.items()))
    typer.echo(
        "New leads are enriched, scored and ranked by the next `jobs leads run` (or `jobs leads enrich`)."
    )


@leads_app.command("enrich")
def leads_enrich(
    limit: int = typer.Option(None),
    no_agent: bool = typer.Option(False, help="Skip Qwen's web research"),
):
    """YC page, remote indicator, company site, GitHub and Qwen's web research for each lead."""
    r = _leads_runner(limit, no_agent)
    r.enrich()
    typer.echo(f"{r.stats['enriched']} enriched, {r.stats['contacts']} new contacts")


@leads_app.command("score")
def leads_score(limit: int = typer.Option(None)):
    """Qwen's scores (fit, stage, momentum) for leads whose dossier changed."""
    from .leads.pipeline import _profile_paths
    from .leads.profile import profile

    r = _leads_runner(limit)
    r.score(profile(r.conn, r.claude, *_profile_paths(r.cfg)))
    typer.echo(f"{r.stats['scored']} scored")


@leads_app.command("oss")
def leads_oss(limit: int = typer.Option(None)):
    """Each company's public GitHub repos and Qwen's open-source score (its own sort, not in the rank)."""
    from .leads.pipeline import _profile_paths
    from .leads.profile import profile

    r = _leads_runner(limit)
    r.open_source(profile(r.conn, r.claude, *_profile_paths(r.cfg)))
    found = r.conn.execute(
        "SELECT COUNT(*) FROM leads WHERE json_extract(oss, '$.login') IS NOT NULL"
    ).fetchone()[0]
    typer.echo(f"{r.stats['oss']} scored; {found} companies have a GitHub org found")


@leads_app.command("rank")
def leads_rank(limit: int = typer.Option(None)):
    """Sonnet's final rank for leads whose dossier changed since their last rank."""
    from .leads.pipeline import _profile_paths
    from .leads.profile import profile
    from .leads.rank import rank

    r = _leads_runner(limit)
    n = rank(
        r.conn,
        r.claude,
        profile(r.conn, r.claude, *_profile_paths(r.cfg)),
        r.cfg.get("leads.sonnet_batch", 5),
        limit,
    )
    typer.echo(f"{n} ranked")


@leads_app.command("run")
def leads_run(limit: int = typer.Option(None), no_agent: bool = typer.Option(False)):
    """Every stage now (the daily run does the same at leads.run_hour)."""
    from .leads.pipeline import _locked

    r = _leads_runner(limit, no_agent)
    if _locked(r.conn):
        raise typer.Exit("A leads run is going (the nightly one?). See `jobs leads status`.")
    import signal
    import sys

    # `kill` (SIGTERM) ends the run through its finally, so the "running" lock is released.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    typer.echo(r.run())


@leads_app.command("nightly")
def leads_nightly():
    """The daily run, if it's due and not already going (systemd timer at 02:00; `jobs serve` does the same)."""
    import signal
    import sys

    from .leads.pipeline import nightly

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    stats = nightly(_service())
    typer.echo(stats if stats is not None else "not due, already running, or leads.enabled is off")


@leads_app.command("push")
def leads_push():
    """Rewrite the Leads Sheet tab."""
    from .leads.dashboard import push_sheet

    typer.echo(f"{push_sheet(_service())} leads written")


@leads_app.command("status")
def leads_status():
    """Counts by stage, contacts found, LinkedIn queue, last run."""
    svc = _service()
    c = svc.conn
    for r in c.execute(
        "SELECT status, COUNT(*) n FROM leads WHERE contacted_at IS NULL AND hidden_at IS NULL GROUP BY status"
    ):
        typer.echo(f"{r['status']:>9}: {r['n']}")
    one = lambda q: c.execute(q).fetchone()[0]
    typer.echo(
        f"contacted: {one('SELECT COUNT(*) FROM leads WHERE contacted_at IS NOT NULL')}, "
        f"hidden: {one('SELECT COUNT(*) FROM leads WHERE hidden_at IS NOT NULL')}"
    )
    founder_q = (
        "SELECT COUNT(DISTINCT lead_id) FROM lead_contacts WHERE kind='email' AND label='founder'"
    )
    any_q = "SELECT COUNT(DISTINCT lead_id) FROM lead_contacts WHERE kind='email'"
    queue_q = "SELECT COUNT(*) FROM lead_people WHERE linkedin_status IN ('todo', 'sent')"
    typer.echo(f"with a founder email: {one(founder_q)}, with any email: {one(any_q)}")
    typer.echo(f"LinkedIn profiles to read: {one(queue_q)}")
    typer.echo(
        f"YC: {one('SELECT COUNT(*) FROM leads WHERE yc = 1')}, "  # Non-YC comes from funding news + Form D
        f"non-YC: {one('SELECT COUNT(*) FROM leads WHERE COALESCE(yc, 0) = 0')}"
    )
    rounds = ", ".join(
        f"{r[0] or 'waiting'} {r[1]}"
        for r in c.execute(
            "SELECT decision, COUNT(*) FROM funding_rounds GROUP BY decision ORDER BY 2 DESC"
        )
    )
    typer.echo(f"funding news rounds: {rounds or 'none yet'}")
    typer.echo(
        f"last run: {db.get_state(c, 'leads_run_date') or 'never'}; running: {bool(db.get_state(c, 'leads_running'))}"
    )


@app.command()
def summary():
    """Post the daily summary to Slack now."""
    typer.echo(_service().daily_summary())


def _send_loop(svc, every: float = 30) -> None:
    """First emails from /outreach whose send time has come (only after Send all), on their own
    thread: behind the email sync they waited 40+ minutes while Qwen was busy (2-Dec). `svc` is
    this thread's own Service (its own Gmail client and DB connection: Google's client isn't
    thread-safe)."""
    from .outreach_send import tick as send_tick

    while True:
        try:
            if any((sent := send_tick(svc)).values()):
                log.info("outreach send: %s", sent)
        except BaseException:
            log.exception("outreach sending failed")
        try:  # drafts saved, scheduled, failed or deleted show in the Cold Outreach tab
            from .sent_emails import push_outreach, unsent_changed

            if unsent_changed(svc):
                push_outreach(svc)
        except BaseException:
            log.exception("Cold Outreach draft rows failed")
        time.sleep(every)


def _background(svc, poll_minutes: int, summary_hour: int, tz: str) -> None:
    next_email = 0.0
    while True:
        now = time.time()
        if now >= next_email:
            next_email = now + poll_minutes * 60
            try:
                log.info("email sync: %s", svc.sync_email())
                svc.push_sheet()  # also retries rows whose push failed earlier
            except BaseException as e:
                if svc.google_signin_failed(e):
                    log.warning(
                        "email sync waiting: Google sign-in expired; run `uv run jobs auth`"
                    )
                else:
                    log.exception("email sync failed")
            try:
                svc.tabs.flush()  # sheet writes that failed earlier (Sheets timed out or was down)
            except BaseException:
                log.exception("pushing queued sheet writes failed")
            try:
                from .sent_emails import import_backdoor

                if n := import_backdoor(svc):
                    log.info("Backdoor AI emails logged: %s", n)
            except BaseException:
                log.exception("Backdoor AI import failed")
            try:
                from .outreach import tick

                if any((done := tick(svc)).values()):
                    log.info("outreach: %s", done)
            except BaseException:
                log.exception("outreach follow-ups failed")
        try:  # the daily leads run (leads.run_hour, or the first start after it): its own thread
            from .leads.pipeline import start_if_due

            start_if_due(svc)
        except BaseException:
            log.exception("starting the leads run failed")
        try:  # ATS boards: every ats.every_minutes, in its own thread
            from .ats.pipeline import start_if_due as ats_start_if_due

            ats_start_if_due(svc)
        except BaseException:
            log.exception("starting the ATS run failed")
        local = datetime.now(ZoneInfo(tz))
        today = local.date().isoformat()
        if local.hour >= summary_hour and db.get_state(svc.conn, "summary_date") != today:
            db.set_state(svc.conn, "summary_date", today)
            try:
                svc.daily_summary()
            except Exception:
                log.exception("summary failed")
        nudge_hour = svc.cfg.get("saved.nudge_hour", 10)  # saved-for-later jobs still waiting
        if local.hour >= nudge_hour and db.get_state(svc.conn, "saved_nudge_date") != today:
            db.set_state(svc.conn, "saved_nudge_date", today)
            try:
                from . import saved

                port = svc.cfg.get("server.port", 8765)
                if text := saved.nudge_text(svc.conn, f"http://127.0.0.1:{port}/saved"):
                    svc.notifier.post(text)
            except Exception:
                log.exception("saved jobs nudge failed")
        time.sleep(30)


def _code_mtimes() -> dict:
    files = [*(ROOT / "jobsearch").rglob("*.py"), ROOT / "config.yaml", ROOT / ".env"]
    return {f: f.stat().st_mtime for f in files if f.exists()}


def _restart_on_change() -> None:
    """Restart `jobs serve` in place when its code or config changes."""
    seen = _code_mtimes()
    while True:
        time.sleep(2)
        if _code_mtimes() != seen:
            log.info("code or config changed; restarting")
            os.execv(sys.executable, [sys.executable, "-m", "jobsearch.cli", *sys.argv[1:]])


@app.command()
def serve(
    no_email: bool = typer.Option(False, help="Only run the extension endpoint"),
    no_reload: bool = typer.Option(
        False, "--no-reload", help="Don't restart when the code changes"
    ),
):
    """Run the extension endpoint, plus email polling and the daily summary."""
    import uvicorn

    from .issues import prune_snapshots
    from .server import create_app

    prune_snapshots()
    if not no_reload:
        threading.Thread(target=_restart_on_change, daemon=True).start()
    svc = _service()
    cfg = svc.cfg
    try:
        svc.notifier.retry_failed()  # messages that failed before this start
        svc.outreach_notifier.retry_failed()
    except Exception:
        log.exception("retrying failed Slack messages failed")
    if not no_email:
        threading.Thread(
            target=_background,
            args=(
                svc,
                cfg.get("gmail.poll_minutes", 10),
                cfg.get("slack.daily_summary_hour_ist", 21),
                cfg.tz,
            ),
            daemon=True,
        ).start()
        threading.Thread(target=_send_loop, args=(_service(),), daemon=True).start()
    bot, app_token = cfg.env("SLACK_BOT_TOKEN"), cfg.env("SLACK_APP_TOKEN")
    # The two tokens are easy to swap; Slack only says "not_allowed_token_type".
    if bot and not bot.startswith("xoxb-"):
        log.error(
            "SLACK_BOT_TOKEN must be the Bot User OAuth Token (xoxb-...), from OAuth & Permissions"
        )
    if app_token and not app_token.startswith("xapp-"):
        log.error("SLACK_APP_TOKEN must be the App-Level Token (xapp-...), from Basic Information")
    if bot and app_token:
        from .slack_actions import listen

        try:
            listen(svc, bot, app_token)
        except Exception:
            log.exception("Slack replies and buttons are off: Socket Mode didn't connect")
    else:
        log.warning(
            "SLACK_APP_TOKEN not set: Slack replies and buttons won't be received (see README)"
        )
    uvicorn.run(
        create_app(svc), host=cfg.get("server.host", "127.0.0.1"), port=cfg.get("server.port", 8765)
    )


if __name__ == "__main__":
    app()

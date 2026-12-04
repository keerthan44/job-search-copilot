"""Local HTTP service the Chrome extension posts to."""

import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import time

from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel

from .config import ROOT
from .service import Service

log = logging.getLogger(__name__)

EXTENSION_DIR = ROOT / "extension"
EMAIL_EXTENSION_DIR = ROOT / "email-extension"
STATIC_DIR = ROOT / "jobsearch" / "static"
# Pages check for a newer file each time (Chrome ran a cached leads.js after the page changed).
NO_CACHE = {"Cache-Control": "no-cache"}
# The dashboards hold buttons like Send all: never inside another site's frame (clickjacking).
PAGE_HEADERS = {
    **NO_CACHE,
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
}

# -- The per-install API token ------------------------------------------------
# Any web page can POST to 127.0.0.1 without a CORS preflight, so every call needs X-Jobs-Token: a
# secret only the extensions (local_token.js) and the dashboards (a <meta> on the served page) have.
TOKEN_ENV = "JOBS_API_TOKEN"
TOKEN_HEADER = "x-jobs-token"
ENV_FILE = ROOT / ".env"


def _token_files():
    """Where the extensions read the token from (git-ignored; rewritten on every start)."""
    return [EXTENSION_DIR / "local_token.js", EMAIL_EXTENSION_DIR / "local_token.js"]


def _write_private(path, text: str) -> None:
    """Write `text` to `path` readable only by the user (0600), whatever the umask."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(path, 0o600)  # an existing file keeps its old mode with O_CREAT


def ensure_api_token() -> str:
    """The token from the environment or .env; made and appended to .env on the first start.
    Also writes it to both extensions' local_token.js, so they stay in sync."""
    from dotenv import dotenv_values

    token = os.environ.get(TOKEN_ENV) or (
        dotenv_values(ENV_FILE).get(TOKEN_ENV) if ENV_FILE.exists() else None
    )
    if not token:
        token = secrets.token_urlsafe(32)
        existing = ENV_FILE.read_text() if ENV_FILE.exists() else ""
        sep = "" if not existing or existing.endswith("\n") else "\n"
        fd = os.open(ENV_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write(
                f"{sep}# Local API token for the extensions and dashboards (made by `jobs serve`)\n{TOKEN_ENV}={token}\n"
            )
        log.info(
            "made a new local API token in %s; reload both extensions in chrome://extensions",
            ENV_FILE.name,
        )
    os.environ[TOKEN_ENV] = token
    js = f'// Written by `jobs serve` on every start. Secret: do not commit or share.\nself.JOBS_API_TOKEN = "{token}";\n'
    for path in _token_files():
        try:
            if not (
                path.exists() and path.read_text() == js and (path.stat().st_mode & 0o077) == 0
            ):
                _write_private(path, js)
        except OSError:
            log.exception("couldn't write %s; the extension there can't reach the tracker", path)
    return token


# GETs that need no token: the dashboards' HTML (the token is put in it) and their CSS/JS, which a
# <script>/<link> tag can't send a header for, and nothing secret: health and extension version hashes.
_PUBLIC_GET = {
    "/leads",
    "/ats",
    "/outreach",
    "/saved",
    "/health",
    "/extension/version",
    "/email-extension/version",
}
_PUBLIC_STATIC = ("/leads/static/", "/ats/static/", "/outreach/static/", "/saved/static/")


class LocalGuard:
    """ASGI middleware: Host must be 127.0.0.1/localhost at our port (stops DNS rebinding), every other
    request needs X-Jobs-Token, and a request body must be JSON (no form or text/plain posts)."""

    def __init__(self, app, token: str, port: int):
        self.app, self.token, self.port = app, token.encode(), port

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []
        }
        method, path = scope["method"], scope["path"]
        problem = self.check(scope, headers, method, path)
        if problem:
            status, detail = problem
            log.info("refused %s %s: %s", method, path, detail)
            response = Response(
                json.dumps({"detail": detail}), status_code=status, media_type="application/json"
            )
            return await response(scope, receive, send)
        return await self.app(scope, receive, send)

    def check(self, scope, headers, method, path):
        ports = {self.port}
        server = scope.get("server")
        if server and server[1]:
            ports.add(server[1])
        allowed = {f"{h}:{p}" for h in ("127.0.0.1", "localhost", "[::1]") for p in ports}
        if headers.get("host", "").lower() not in allowed:
            return 400, "Invalid host header"
        if method == "OPTIONS":
            return None
        if method in ("GET", "HEAD") and (path in _PUBLIC_GET or path.startswith(_PUBLIC_STATIC)):
            return None
        if not hmac.compare_digest(headers.get(TOKEN_HEADER, "").encode(), self.token):
            return 401, "missing or wrong X-Jobs-Token"
        if method in ("POST", "PUT", "PATCH", "DELETE"):
            has_body = (
                headers.get("content-length", "0") not in ("", "0")
                or "transfer-encoding" in headers
            )
            ctype = headers.get("content-type", "").split(";")[0].strip().lower()
            if has_body and ctype != "application/json":
                return 415, "Content-Type must be application/json"
        return None


def _page(name: str, token: str) -> HTMLResponse:
    """A dashboard page with the API token in a <meta>; theme.js sends it on the page's fetches."""
    text = (STATIC_DIR / name).read_text()
    meta = f'<meta name="jobs-token" content="{html.escape(token, quote=True)}">\n'
    text = text.replace("</head>", meta + "</head>", 1)
    return HTMLResponse(text, headers=PAGE_HEADERS)


class HideIn(BaseModel):
    hidden: bool = True


class LinkedInProfileIn(BaseModel):
    person_id: int
    site: str = "linkedin"  # or "x"
    mode: str = "read"  # or "follow": a LinkedIn profile read before, visited only to follow
    followed: str | None = None  # done | already | failed, when the job asked to follow
    ok: bool = True
    about: str | None = None
    emails: list[str] = []
    phones: list[str] = []
    websites: list[str] = []
    twitter: str | None = None
    github: str | None = None
    error: str | None = None


def extension_version(folder=None) -> str:
    """Hash of an extension's files; the extension reloads itself when it changes."""
    folder = folder or EXTENSION_DIR
    h = hashlib.sha256()
    for f in sorted(p for p in folder.rglob("*") if p.is_file()):
        h.update(str(f.relative_to(folder)).encode())
        h.update(f.read_bytes())
    return h.hexdigest()[:16]


class DraftIn(BaseModel):
    id: int | None = None
    lead_id: int | None = None
    person_id: int | None = None
    address: str = ""
    name: str | None = None
    company: str | None = None
    subject: str = ""
    body: str = ""
    variant: str | None = None
    subject_pick: str | None = None
    channel: str = "email"


class SwitchIn(BaseModel):
    on: bool


class LinkedInSentIn(BaseModel):
    draft_id: int
    ok: bool = False
    via: str | None = None
    error: str | None = None


class InsertedIn(BaseModel):
    subject: str = ""
    body: str = ""
    address: str | None = None
    name: str | None = None
    variant: str | None = None
    subject_pick: str | None = None


class ApplicationIn(BaseModel):
    url: str
    company: str | None = None
    role: str | None = None
    ats: str | None = None
    submitted_at: str | None = None
    manual: bool = False  # logged from the popup, not detected automatically
    report: bool = False  # the user ticked "Log this for a fix" in the popup
    note: str | None = None
    seen: dict | None = None  # {company, role} the extension extracted, before the user's edits
    html: str | None = None  # page HTML, sent only with report
    answers: list[dict] | None = None  # [{label, tool, final}] for fields the tool filled
    fields: list[dict] | None = (
        None  # every field: [{label, type, options, page, simplify, tool, by, final}]
    )
    description: str | None = None  # the job text on the page
    easy_apply: bool = False  # a LinkedIn Easy Apply application
    auto: bool = False  # logged without asking (an Easy Apply submit), not from the popup
    linkedin_url: str | None = None  # the LinkedIn post the runner opened this form from


class FieldIn(BaseModel):
    id: str
    label: str = ""
    type: str = "text"
    required: bool = False
    options: list[str] = []
    max_len: int | None = None


class FoundJobsIn(BaseModel):
    source: str = "linkedin"
    jobs: list[dict]  # [{id, url, company, role, easy_apply}]


class JobIdIn(BaseModel):
    id: str
    kind: str = "easy_apply"  # or "no_link": no company link to open; "saved": an Easy Apply draft
    reason: str | None = None  # for "saved": why it wasn't submitted


class JobStatusIn(BaseModel):
    id: str
    status: str
    reason: str | None = None


class JobDeferIn(BaseModel):
    id: str
    apply_url: str


class JobClaimIn(BaseModel):
    id: str
    apply_url: str | None = None  # a LinkedIn job's company link


class AtsDecideIn(BaseModel):
    ids: list[str]
    action: str  # queue | drop | reopen


class SavedIn(BaseModel):
    url: str
    company: str | None = None
    role: str | None = None
    note: str | None = None


class SavedMarkIn(BaseModel):
    status: str  # saved | applied | removed


class IssueIn(BaseModel):
    area: str = "applying"
    kind: str
    url: str | None = None
    note: str | None = None
    html: str | None = None


class WorkdayAccountIn(BaseModel):
    host: str
    kind: str = "create"  # or "signin"


class WorkdayStepIn(BaseModel):
    host: str
    step: str = ""
    fields: list[dict] = []


class WorkdayNotifyIn(BaseModel):
    host: str | None = None
    kind: str  # submitted | review | stuck | password
    url: str
    company: str | None = None
    role: str | None = None
    detail: str | None = None


class ExhaustedIn(BaseModel):
    searches: list[str] = []
    where: str = ""


class TabsFullIn(BaseModel):
    open: int
    cap: int


class AnswersIn(BaseModel):
    url: str
    company: str | None = None
    role: str | None = None
    description: str | None = None
    search_location: str | None = (
        None  # the runner's LinkedIn search location (India / United States), a region hint
    )
    fields: list[FieldIn]


class PilotIn(BaseModel):
    url: str
    title: str = ""
    html: str = ""
    candidates: list[dict] = []  # {i, tag, text, href?, type?}
    screenshot: str | None = None  # a JPEG data: URL of what's on screen
    history: list[dict] = []  # {text, reason} for the clicks already made


class PilotOutcomeIn(BaseModel):
    job_id: str | None = None
    url: str = ""  # the last page the pilot looked at
    reached_form: bool = False
    reason: str = ""  # why it stopped, when it didn't reach the form
    steps: list[dict] = []  # {at, url, title, action, index?, text, local}


class EmailLogIn(BaseModel):
    message_id: str  # Gmail API id (the page's data-legacy-message-id)
    company: str | None = None  # as shown in the extension; otherwise from the recipient's address
    name: str | None = None
    template: str | None = None


def create_app(service: Service, token: str | None = None) -> FastAPI:
    app = FastAPI(title="jobsearch")
    cfg = getattr(service, "cfg", None)
    get = getattr(cfg, "get", None)
    port = int(get("server.port", 8765)) if get else 8765
    ext_ids = (get("server.allowed_extension_ids") if get else None) or []
    token = token or ensure_api_token()
    # Added first so CORS (added after, so outermost) answers preflights and labels refusals too.
    app.add_middleware(LocalGuard, token=token, port=port)
    local = [f"http://{h}:{port}" for h in ("127.0.0.1", "localhost")]
    cors = dict(
        allow_methods=["GET", "POST", "DELETE"], allow_headers=["content-type", "x-jobs-token"]
    )
    if ext_ids:  # only these extensions (their ids from chrome://extensions)
        app.add_middleware(
            CORSMiddleware,
            allow_origins=[*local, *(f"chrome-extension://{i}" for i in ext_ids)],
            **cors,
        )
    else:  # any extension may ask, but without the token it gets 401
        app.add_middleware(
            CORSMiddleware,
            allow_origins=local,
            allow_origin_regex=r"chrome-extension://[a-p]{32}",
            **cors,
        )

    def push() -> None:
        try:
            service.push_sheet()
        except BaseException as e:  # SystemExit when Google isn't set up yet
            if service.google_signin_failed(e):
                log.warning(
                    "sheet push waiting: Google sign-in expired; run `uv run jobs auth`. The row stays queued"
                )
            else:
                log.exception("sheet push failed; row stays queued")

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.get("/extension/version")
    def ext_version():
        return {"version": extension_version()}

    @app.get("/email-extension/version")
    def email_ext_version():
        return {"version": extension_version(EMAIL_EXTENSION_DIR)}

    @app.get("/applications/today")
    def applications_today():
        return service.applied_today()

    @app.post("/applications")
    def post_application(body: ApplicationIn, background: BackgroundTasks):
        record, created = service.record_from_extension(body.model_dump())
        background.add_task(push)
        return {
            "id": record["id"],
            "company": record["company"],
            "role": record["role"],
            "created": created,
            "corrected": bool(record.get("corrected")),
        }

    @app.get("/runner/config")
    def runner_config():
        from .finder import runner_config

        return runner_config(service.cfg)

    @app.post("/runner/exhausted")
    def runner_exhausted(body: ExhaustedIn):
        # The runner went through every search, without Under 10 applicants and without Past 24
        # hours too, and found nothing new: it has stopped.
        names = ", ".join(f'"{w}"' for w in body.searches[:10]) or "your searches"
        where = f" ({body.where})" if body.where else ""
        service.notifier.post(
            f":checkered_flag: Jobs exhausted on LinkedIn: no new jobs for {names}{where}, even without "
            "Under 10 applicants and Past 24 hours. The job runner has stopped; press Start in the popup to search again."
        )
        return {"ok": True}

    @app.post("/runner/tabs_full")
    def runner_tabs_full(body: TabsFullIn):
        # At max_open_jobs open job tabs nothing more opens; say so once on Slack.
        service.notifier.post(
            f":no_entry: {body.open} job tabs are open (limit {body.cap}). The runner won't open more "
            "until you submit or close some; then it goes on by itself."
        )
        return {"ok": True}

    @app.post("/jobs/candidates")
    def job_candidates(body: FoundJobsIn):
        from .finder import candidates, runner_config, share

        with service.lock:
            new = candidates(service.conn, body.source, body.jobs)
            if runner_config(service.cfg)["easy_apply"] != "slack":
                return {"jobs": new, "shared": 0}
            shared = [j for j in new if j.get("easy_apply")]
            for job in shared:
                share(service.conn, service.notifier, job["id"])
        return {"jobs": [j for j in new if not j.get("easy_apply")], "shared": len(shared)}

    @app.get("/jobs/backlog")
    def job_backlog(limit: int = 1):
        """Earlier Easy Apply jobs still to fill (only when runner.easy_apply is fill)."""
        from .finder import backlog, runner_config

        if runner_config(service.cfg)["easy_apply"] != "fill":
            return {"jobs": []}
        with service.lock:
            return {"jobs": backlog(service.conn, limit)}

    @app.post("/jobs/defer")
    def job_defer(body: JobDeferIn):
        """Easy Apply only mode: a company-site job's link, kept to open once the mode is off."""
        from .finder import defer

        with service.lock:
            defer(service.conn, body.id, body.apply_url)
        return {"ok": True}

    @app.get("/jobs/deferred")
    def job_deferred(limit: int = 10):
        """The deferred jobs to open first (too-old ones are discarded on the way)."""
        from .finder import deferred, runner_config

        with service.lock:
            return {
                "jobs": deferred(
                    service.conn, runner_config(service.cfg)["deferred_max_days"], limit
                )
            }

    @app.post("/jobs/share")
    def job_share(body: JobIdIn):
        """A job that turned out to be Easy Apply, or has no company link to open: send it to Slack instead."""
        from .finder import saved, share

        with service.lock:
            if body.kind == "saved":
                return {"ok": saved(service.conn, service.notifier, body.id, body.reason)}
            return {"ok": share(service.conn, service.notifier, body.id, body.kind)}

    @app.post("/jobs/status")
    def job_status(body: JobStatusIn):
        from .finder import set_status

        with service.lock:
            set_status(service.conn, body.id, body.status, body.reason)
        return {"ok": True}

    last_issue: dict[str, float] = {}  # kind -> when it was last logged

    @app.post("/issues")
    def post_issue(body: IssueIn):
        """The extension's own doubts, e.g. LinkedIn markup it no longer understands.

        The same kind is logged at most once an hour: a broken selector fails on every page."""
        import time

        from .issues import log_issue, save_snapshot

        if time.time() - last_issue.get(body.kind, 0) < 3600:
            return {"ok": True, "logged": False}
        last_issue[body.kind] = time.time()
        context = {"snapshot": save_snapshot(body.kind, body.html)} if body.html else None
        log_issue(body.area, body.kind, url=body.url, note=body.note, context=context)
        return {"ok": True, "logged": True}

    @app.post("/answers")
    def post_answers(body: AnswersIn):
        job = body.model_dump(exclude={"fields"})
        return service.answer_fields(job, [f.model_dump() for f in body.fields])

    @app.get("/answers/slack")
    def slack_answers(url: str):
        """Answers the user has since given on Slack for this job's questions, by field label."""
        return {"answers": service.answered_asks(url)}

    @app.post("/pilot/step")
    def pilot_step(body: PilotIn):
        """The next step from a job page to its form: click, wait or none (page_pilot). pilot.backend
        "local" asks the fine-tuned local model; "claude" (the default) asks Claude."""
        from .page_pilot import LOCAL_STEPS_DIR, local_step, record, step

        page = body.model_dump()
        from . import db
        from .pilot_rules import himalayas_rule, wwr_rule
        from .timeutil import now_utc

        if (ruled := himalayas_rule(page)) is not None:  # Himalayas' Apply dialog, by rule
            return ruled

        # WWR listings are decided by rule, before any model
        if (ruled := wwr_rule(page)) is not None:
            ruled.pop("paywall", None)
            if (
                ruled.pop("signed_out", False)
                and db.get_state(service.conn, "wwr_signed_out_told") != now_utc()[:10]
            ):
                db.set_state(service.conn, "wwr_signed_out_told", now_utc()[:10])  # once a day
                service.notifier.post(
                    ":key: We Work Remotely signed you out, so its jobs can't be opened to apply. "
                    "Sign in again in Chrome at <https://weworkremotely.com/job-seekers/sign_in>; "
                    "the job tabs already open can be reloaded after."
                )
            return ruled
        local = service.cfg.get("pilot.backend", "claude") == "local"
        try:
            t0 = time.time()
            if local:
                out = local_step(service.local_pilot, page)
                record(page, out, None, time.time() - t0, root=LOCAL_STEPS_DIR)
                return {k: out[k] for k in ("action", "index", "reason") if k in out}
            out = step(service.pilot_llm, page)
            record(page, out, getattr(service.pilot_llm, "last_usage", None), time.time() - t0)
            return out
        except Exception as e:
            log.exception("pilot step failed for %s", body.url)
            raise HTTPException(
                502, f"{'The local model' if local else 'Claude'} couldn't look at the page: {e}"
            ) from e

    @app.post("/pilot/outcome")
    def pilot_outcome(body: PilotOutcomeIn):
        """A runner job the pilot worked on ended (the extension's pilot_budget.js): reached the form
        or not, with its steps. The ones that didn't go to data/pilot_failures.jsonl."""
        from .page_pilot import record_outcome

        record_outcome({**body.model_dump(), "backend": service.cfg.get("pilot.backend", "claude")})
        return {"ok": True}

    @app.get("/email/templates")
    def email_templates():
        from .outreach import popup_data
        from .sent_emails import templates

        try:
            return {**templates(service), **popup_data(service)}
        except BaseException as e:  # SystemExit when Google isn't set up yet
            log.exception("reading Email Templates failed")
            raise HTTPException(
                502, f"couldn't read the Email Templates tab: {type(e).__name__}"
            ) from e

    @app.post("/outreach/inserted")
    def outreach_inserted(body: InsertedIn):
        """The popup put a first email in a Gmail compose; it's found in Sent once you send it (outreach.match_inserts)."""
        from .outreach import record_insert

        if not body.subject.strip() and not body.body.strip():
            raise HTTPException(400, "nothing was inserted")
        return {"ok": True, "id": record_insert(service, body.model_dump())}

    @app.post("/email/log")
    def email_log(body: EmailLogIn):
        """Log an email the user sent, on their click in Gmail. Nothing is ever sent from here."""
        from .sent_emails import log_sent

        if not body.message_id.strip():
            raise HTTPException(400, "message_id is empty")
        try:
            out = log_sent(service, body.message_id.strip(), body.company, body.name, body.template)
            try:
                from .outreach import start_from_log

                start_from_log(service, out)  # a first email logged by hand gets follow-ups too
            except Exception:
                log.exception("couldn't start follow-ups for %s", out.get("address"))
            return out
        except LookupError as e:
            raise HTTPException(404, str(e)) from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except BaseException as e:  # Gmail unreachable, or Google not set up yet (SystemExit)
            status = getattr(getattr(e, "resp", None), "status", None)
            if status == 404:
                raise HTTPException(404, "Gmail has no message with that id") from e
            log.exception("logging sent email %s failed", body.message_id)
            raise HTTPException(
                502, f"couldn't read the message from Gmail: {type(e).__name__}"
            ) from e

    # -- Workday (jobsearch/workday.py) -------------------------------------------------------
    @app.get("/workday/password")
    def workday_password(host: str):
        from .workday import is_workday_host

        if not is_workday_host(host):
            raise HTTPException(403, "only for Workday sites")
        password = service.cfg.env("WORKDAY_PASSWORD")
        if not password:
            raise HTTPException(404, "WORKDAY_PASSWORD isn't set")
        return {"password": password}

    @app.post("/workday/account")
    def workday_account(body: WorkdayAccountIn):
        from .workday import is_workday_host, record_account

        if not is_workday_host(body.host):
            raise HTTPException(403, "only for Workday sites")
        with service.lock:
            record_account(service.conn, body.host, body.kind)
        return {"ok": True}

    @app.get("/workday/verify-link")
    def workday_verify_link(host: str):
        from .workday import is_workday_host, verify_link

        if not is_workday_host(host):
            raise HTTPException(403, "only for Workday sites")
        try:
            return {"link": verify_link(service.gmail_api, host)}
        except BaseException:  # Gmail not set up, or down: no link yet
            log.exception("couldn't look for the Workday verification email")
            return {"link": None}

    @app.post("/workday/step")
    def workday_step(body: WorkdayStepIn):
        import json
        import re

        from .issues import save_snapshot
        from .workday import is_workday_host

        if not is_workday_host(body.host):
            raise HTTPException(403, "only for Workday sites")
        name = re.sub(r"[^a-z0-9]+", "-", f"workday {body.host} {body.step}".lower()).strip("-")[
            :120
        ]
        save_snapshot(
            name,
            json.dumps({"host": body.host, "step": body.step, "fields": body.fields}, indent=1),
        )
        return {"ok": True}

    @app.post("/workday/notify")
    def workday_notify(body: WorkdayNotifyIn):
        from .workday import notify_text

        service.workday_notifier.post(
            notify_text(body.kind, body.company, body.role, body.url, body.detail)
        )
        return {"ok": True}

    @app.get("/files/cover_letter")
    def cover_letter():
        path = service.answerer.paths.cover_letter_pdf
        if not path.exists():
            raise HTTPException(404, f"{path.name} not found")
        return FileResponse(path, media_type="application/pdf", filename=path.name)

    # -- Startup leads: the dashboard and the extension's LinkedIn profile queue ----------

    @app.get("/leads")
    def leads_page():
        return _page("leads.html", token)

    @app.get("/leads/static/{name}")
    def leads_static(name: str):
        if name not in {"leads.css", "leads.js", "theme.js"}:
            raise HTTPException(404)
        return FileResponse(
            STATIC_DIR / name,
            media_type="text/css" if name.endswith(".css") else "text/javascript",
            headers=NO_CACHE,
        )

    @app.get("/leads/data")
    def leads_data():
        from .leads.dashboard import data

        with service.lock:
            d = data(service.conn)
        # ~4 MB; FastAPI's own encoder walked it field by field (slow). Plain json.dumps is enough.
        return Response(json.dumps(d, ensure_ascii=False), media_type="application/json")

    @app.post("/leads/{lead_id}/hide")
    def leads_hide(lead_id: int, body: HideIn):
        from .leads.dashboard import hide

        with service.lock:
            if not hide(service.conn, lead_id, body.hidden):
                raise HTTPException(404, "no such lead")
        return {"ok": True}

    # -- ATS jobs: boards read through their APIs; queued ones opened without bursts --------

    @app.post("/jobs/claim")
    def job_claim(body: JobClaimIn):
        """Just before the runner opens any job: refused when it was applied to, or the same job is
        open under another id (LinkedIn and an ATS board, or twice in one queue)."""
        from .finder import claim

        with service.lock:
            return claim(service.conn, body.id, body.apply_url)

    @app.get("/jobs/ats/next")
    def ats_next(limit: int = 1):
        """Queued ATS jobs for the runner, and how many it opened today (its own cap, not LinkedIn's)."""
        from .ats.pipeline import next_jobs, opened_today
        from .ats.relevance import prefer_of

        with service.lock:
            prefer = prefer_of(service.cfg.get("ats.rules", {}))
            return {
                "jobs": next_jobs(service.conn, limit, prefer),
                "opened_today": opened_today(service.conn, service.cfg.tz),
            }

    @app.get("/ats")
    def ats_page():
        return _page("ats.html", token)

    @app.get("/ats/static/{name}")
    def ats_static(name: str):
        if name not in {"ats.css", "ats.js", "theme.js"}:
            raise HTTPException(404)
        return FileResponse(
            STATIC_DIR / name,
            media_type="text/css" if name.endswith(".css") else "text/javascript",
            headers=NO_CACHE,
        )

    @app.get("/ats/data")
    def ats_data():
        from .ats.page import data

        with service.lock:
            d = data(service.conn)
        return Response(json.dumps(d, ensure_ascii=False), media_type="application/json")

    @app.post("/ats/decide")
    def ats_decide(body: AtsDecideIn):
        """Queue / Drop / Reopen from /ats; the job's Slack message, if any, shows the outcome."""
        from .ats.pipeline import decide

        if body.action not in ("queue", "drop", "reopen"):
            raise HTTPException(400, "action must be queue, drop or reopen")
        out = []
        with service.lock:
            for jid in body.ids[:200]:
                out.append({"id": jid, **decide(service.conn, jid, body.action)})
        return {"results": out}

    # -- Saved for later: the popup's "Save for later" and the /saved page -----------------

    @app.get("/saved")
    def saved_page():
        return _page("saved.html", token)

    @app.get("/saved/static/{name}")
    def saved_static(name: str):
        if name not in {"saved.css", "saved.js"}:
            raise HTTPException(404)
        return FileResponse(
            STATIC_DIR / name,
            media_type="text/css" if name.endswith(".css") else "text/javascript",
            headers=NO_CACHE,
        )

    @app.get("/saved/data")
    def saved_data():
        from . import saved

        with service.lock:
            return saved.data(service.conn)

    @app.post("/saved")
    def saved_add(body: SavedIn):
        from . import saved

        try:
            with service.lock:
                row, outcome = saved.save(
                    service.conn, body.url, body.company, body.role, body.note
                )
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"ok": True, "outcome": outcome, "job": row}

    @app.post("/saved/{sid}")
    def saved_mark(sid: int, body: SavedMarkIn):
        from . import saved

        try:
            with service.lock:
                row = saved.mark(service.conn, sid, body.status)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        if row is None:
            raise HTTPException(404, "no such saved job")
        return {"ok": True, "job": row}

    # -- Outreach drafts: written on /outreach, sent spread over US mornings on Send all ----

    @app.get("/outreach")
    def outreach_page():
        return _page("outreach.html", token)

    @app.get("/outreach/static/{name}")
    def outreach_static(name: str):
        if name not in {"outreach.css", "outreach.js"}:
            raise HTTPException(404)
        return FileResponse(
            STATIC_DIR / name,
            media_type="text/css" if name.endswith(".css") else "text/javascript",
            headers=NO_CACHE,
        )

    @app.get("/outreach/data")
    def outreach_data():
        from .outreach_send import page_data

        return page_data(service)

    def _gmail_error(e: BaseException) -> HTTPException:
        log.exception("outreach drafts: Gmail failed")
        if service.google_signin_failed(e):
            return HTTPException(502, "Google sign-in expired; run `uv run jobs auth`.")
        return HTTPException(502, f"Gmail failed ({type(e).__name__}).")

    @app.post("/outreach/drafts")
    def outreach_save(body: DraftIn):
        from .outreach_send import DraftError, save_draft

        try:
            return save_draft(service, body.model_dump())
        except DraftError as e:
            raise HTTPException(400, {"message": str(e), "field": e.field}) from e
        except LookupError as e:
            raise HTTPException(404, str(e)) from e
        except BaseException as e:
            raise _gmail_error(e) from e

    @app.delete("/outreach/drafts/{draft_id}")
    def outreach_delete(draft_id: int):
        from .outreach_send import DraftError, delete_draft

        try:
            delete_draft(service, draft_id)
        except DraftError as e:
            raise HTTPException(400, str(e)) from e
        except LookupError as e:
            raise HTTPException(404, str(e)) from e
        except BaseException as e:
            raise _gmail_error(e) from e
        return {"ok": True}

    @app.post("/outreach/send-all")
    def outreach_send_all():
        from .outreach_send import schedule_all

        return schedule_all(service)

    @app.post("/outreach/stop")
    def outreach_stop():
        from .outreach_send import unschedule_all

        return {"count": unschedule_all(service)}

    @app.post("/outreach/switch/{channel}")
    def outreach_switch(channel: str, body: SwitchIn):
        """A channel's send switch (email | linkedin). Off: its drafts wait, scheduled or not."""
        from .outreach_send import DraftError, set_channel

        try:
            return set_channel(service, channel, body.on)
        except DraftError as e:
            raise HTTPException(404, str(e)) from e

    @app.post("/outreach/drafts/{draft_id}/enabled")
    def outreach_enabled(draft_id: int, body: SwitchIn):
        """One draft's own send switch."""
        from .outreach_send import set_enabled

        try:
            return set_enabled(service, draft_id, body.on)
        except LookupError as e:
            raise HTTPException(404, str(e)) from e

    @app.post("/outreach/linkedin/result")
    def outreach_linkedin_result(body: LinkedInSentIn):
        from .outreach_send import linkedin_result

        return linkedin_result(service, body.draft_id, body.model_dump())

    @app.get("/leads/linkedin/next")
    def leads_linkedin_next():
        from .leads.linkedin import next_profile
        from .outreach_send import next_linkedin

        send, wait_s = next_linkedin(service)  # a due LinkedIn message goes before profile reads
        if send:
            return send
        with service.lock:
            cfg = service.cfg
            nxt = next_profile(
                service.conn,
                cfg.tz,
                cfg.get("leads.linkedin.daily_cap", 80),
                x_cap=cfg.get("leads.x.daily_cap", 20),
                follow_cap=cfg.get("leads.linkedin.follow_daily_cap", 20),
                x_follow_cap=cfg.get("leads.x.follow_daily_cap", 5),
                x_pause_until=cfg.get("leads.x.pause_until"),
            )
        return nxt or {"person_id": None, "wait_s": wait_s}

    @app.post("/leads/linkedin/result")
    def leads_linkedin_result(body: LinkedInProfileIn):
        from .leads.linkedin import save_result

        with service.lock:
            return save_result(service.conn, body.person_id, body.model_dump())

    return app

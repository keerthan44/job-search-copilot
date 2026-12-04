"""SQLite storage. The database is the source of truth; the sheet is a view of it."""

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS applications (
    id           TEXT PRIMARY KEY,          -- Tracker ID, also written to the sheet
    company      TEXT NOT NULL,
    role         TEXT,
    job_url      TEXT UNIQUE,
    ats          TEXT,
    source       TEXT NOT NULL,             -- extension | email | sheet
    status       TEXT NOT NULL,
    applied_at   TEXT,                      -- ISO 8601 UTC
    last_updated TEXT,                      -- ISO 8601 UTC, set on every tool change
    dirty        INTEGER NOT NULL DEFAULT 1, -- needs pushing to the sheet
    easy_apply   INTEGER NOT NULL DEFAULT 0, -- 1: a LinkedIn Easy Apply application
    linkedin_url TEXT,                       -- the LinkedIn post the runner found it on
    posting_key  TEXT                        -- urls.posting_key(job_url): the same job across hosts
);
CREATE INDEX IF NOT EXISTS idx_applications_dirty ON applications(dirty);

CREATE TABLE IF NOT EXISTS email_events (
    gmail_id       TEXT PRIMARY KEY,
    application_id TEXT REFERENCES applications(id),
    category       TEXT NOT NULL,
    company        TEXT,
    role           TEXT,
    sender         TEXT,
    subject        TEXT,
    received_at    TEXT,
    processed_at   TEXT NOT NULL
);

-- Answers given to a job's form fields, so a page reload doesn't ask again.
CREATE TABLE IF NOT EXISTS answer_log (
    job_url    TEXT NOT NULL,
    label_key  TEXT NOT NULL,               -- hash of the normalized question
    label      TEXT,
    answer     TEXT,
    source     TEXT,                        -- earlier | claude | qwen (Claude unavailable) | cover_letter | slack
    created_at TEXT NOT NULL,
    PRIMARY KEY (job_url, label_key)
);

-- Questions no source could answer, asked on Slack. The reply becomes a Q&A row.
CREATE TABLE IF NOT EXISTS pending_asks (
    id          INTEGER PRIMARY KEY,
    job_url     TEXT NOT NULL,
    label       TEXT NOT NULL,
    question    TEXT NOT NULL,
    slack_ts    TEXT,
    answer      TEXT,
    created_at  TEXT NOT NULL,
    answered_at TEXT
);

-- What the user changed in a tool-written answer before submitting.
CREATE TABLE IF NOT EXISTS answer_edits (
    id             INTEGER PRIMARY KEY,
    application_id TEXT REFERENCES applications(id),
    job_url        TEXT,
    label          TEXT NOT NULL,
    tool_answer    TEXT,
    final_answer   TEXT,
    created_at     TEXT NOT NULL,
    reviewed_at    TEXT,                    -- shown in a nightly Slack review
    added_to_qa_at TEXT
);

-- Nightly prompt changes proposed from the user's edits; applied only by their tap.
CREATE TABLE IF NOT EXISTS prompt_suggestions (
    id         INTEGER PRIMARY KEY,
    before     TEXT NOT NULL,
    after      TEXT NOT NULL,
    reason     TEXT,
    created_at TEXT NOT NULL,
    applied_at TEXT
);

-- Jobs the runner found on LinkedIn (and later other boards), and what became of each.
CREATE TABLE IF NOT EXISTS found_jobs (
    id         TEXT PRIMARY KEY,            -- source:native id, e.g. linkedin:4012345678
    source     TEXT NOT NULL,
    url        TEXT NOT NULL,
    company    TEXT,
    role       TEXT,
    easy_apply INTEGER,
    status     TEXT NOT NULL,               -- found | opened | ready | skipped | applied | duplicate | shared | saved | deferred | discarded
    reason     TEXT,
    apply_url  TEXT,                        -- the company link, kept for a deferred job (Easy Apply only mode)
    found_at   TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    -- ATS source and dedup across queues:
    posting_key    TEXT,                    -- urls.posting_key of url (ATS) or apply_url (LinkedIn)
    job_key        TEXT,                    -- norm_company | role_tokens: the same job under two ids
    board          TEXT,                    -- ATS jobs: kind:slug of the board it was listed on
    score          INTEGER,                 -- ATS jobs: fit 0-10 (Qwen, or Claude for pages with no API)
    score_reason   TEXT,
    desc_hash      TEXT,                    -- the description scored; a new one is scored again
    location       TEXT,
    opens          INTEGER NOT NULL DEFAULT 0,
    last_opened_at TEXT,
    slack_ts       TEXT                     -- ATS review jobs: the Slack message with its Queue / Drop buttons
);
CREATE INDEX IF NOT EXISTS idx_found_jobs_status ON found_jobs(status);

-- Company job boards on ATS portals, read through their public APIs.
CREATE TABLE IF NOT EXISTS ats_boards (
    kind          TEXT NOT NULL,            -- ashby | greenhouse | lever | workable | smartrecruiters | recruitee
    slug          TEXT NOT NULL,
    company       TEXT,
    found_via     TEXT NOT NULL,            -- leads | applications | commoncrawl | search
    status        TEXT NOT NULL DEFAULT 'active', -- active | dead
    misses        INTEGER NOT NULL DEFAULT 0,     -- 404s in a row; dead at 2
    first_seen    TEXT NOT NULL,
    last_polled   TEXT,
    last_ok       TEXT,
    last_relevant TEXT,                     -- last poll that found a job passing the rules
    open_jobs     INTEGER,
    PRIMARY KEY (kind, slug)
);

-- Search queries run for the ATS source, to cap them per day and not repeat them too soon.
CREATE TABLE IF NOT EXISTS ats_searches (
    query   TEXT PRIMARY KEY,
    ran_at  TEXT NOT NULL,
    results INTEGER
);

-- Pages with no API, judged by Claude (at most N calls each); never judged twice.
CREATE TABLE IF NOT EXISTS ats_pages (
    url        TEXT PRIMARY KEY,
    verdict    TEXT NOT NULL,              -- job | list | unrelated | failed
    calls      INTEGER NOT NULL,
    note       TEXT,
    checked_at TEXT NOT NULL
);

-- Slack messages that failed to post; retried each time the tracker starts, up to 3 times.
CREATE TABLE IF NOT EXISTS slack_outbox (
    id         INTEGER PRIMARY KEY,
    text       TEXT NOT NULL,
    thread_ts  TEXT,
    blocks     TEXT,                        -- JSON
    key        TEXT,                        -- what to update once sent, e.g. ask:<label>
    error      TEXT,
    retries    INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    sent_at    TEXT
);

-- Emails the user sent and chose to log from Gmail ("Log to tracker"). The tool never sends email.
CREATE TABLE IF NOT EXISTS sent_emails (
    id             INTEGER PRIMARY KEY,
    message_id     TEXT NOT NULL UNIQUE,    -- Gmail API id
    thread_id      TEXT,                    -- Gmail thread, to see replies
    application_id TEXT REFERENCES applications(id), -- only when the recipient's company was applied to
    company        TEXT,
    name           TEXT,                    -- the person written to
    recipient      TEXT,                    -- the To header
    subject        TEXT,
    template       TEXT,                    -- Email Templates row name: the local LLM's match, else the popup's pick
    template_source TEXT,                   -- 'llm' (matched on the sent text) or 'popup'
    template_score INTEGER,                 -- the LLM's confidence, 0-100
    sent_at        TEXT NOT NULL,           -- ISO 8601 UTC
    followup_due   TEXT NOT NULL,           -- ISO 8601 UTC, sent_at + email.followup_days
    logged_at      TEXT NOT NULL,
    address        TEXT,                    -- the first recipient's address, lower case: one Cold Outreach row each
    replied        INTEGER NOT NULL DEFAULT 0, -- someone else wrote in the thread
    in_sheet       INTEGER NOT NULL DEFAULT 0, -- the address's Cold Outreach row includes this email
    sender         TEXT NOT NULL DEFAULT 'me'  -- 'me' (logged with a click) or 'backdoor' (Backdoor AI, picked up from Sent)
);
CREATE INDEX IF NOT EXISTS idx_sent_emails_app ON sent_emails(application_id);

-- A/B numbers per template, over every logged email: responded = someone wrote back in its thread;
-- ghosted = no reply by its follow-up date; waiting = no reply yet, not due.
CREATE VIEW IF NOT EXISTS template_stats AS
SELECT COALESCE(template, '(no template)') AS template,
       COUNT(*) AS sent,
       SUM(replied) AS responded,
       SUM(CASE WHEN replied = 0 AND followup_due <= strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now') THEN 1 ELSE 0 END) AS ghosted,
       SUM(CASE WHEN replied = 0 AND followup_due > strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now') THEN 1 ELSE 0 END) AS waiting
FROM sent_emails GROUP BY 1;

-- Writes to the sheet's own tabs (Q&A rows, the prompt, Prompt History) that failed (Sheets timed
-- out or was down), kept in order and pushed by SheetTabs.flush() once Sheets answers again.
CREATE TABLE IF NOT EXISTS sheet_outbox (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    op         TEXT NOT NULL,                -- add_qa | add_history | set_prompt
    args       TEXT NOT NULL,                -- JSON list
    created_at TEXT NOT NULL,
    tries      INTEGER NOT NULL DEFAULT 0,
    last_error TEXT
);

-- Companies' Workday sites you have an account on (the extension makes them with WORKDAY_PASSWORD).
CREATE TABLE IF NOT EXISTS workday_accounts (
    host         TEXT PRIMARY KEY,           -- e.g. acme.wd5.myworkdayjobs.com
    created_at   TEXT NOT NULL,
    signed_in_at TEXT
);

-- Cold outreach follow-ups (outreach.py): one row per person written to with an inserted first email.
-- The tool only ever makes Gmail drafts; the user sends every email.
CREATE TABLE IF NOT EXISTS outreach_sequences (
    address          TEXT PRIMARY KEY,         -- lower case
    company          TEXT,
    name             TEXT,
    thread_id        TEXT,                     -- the current thread (the fresh one after step 4)
    threads          TEXT NOT NULL DEFAULT '[]', -- JSON: every thread of theirs, watched for replies
    first_message_id TEXT,
    first_sent_at    TEXT,                     -- ISO UTC
    last_sent_at     TEXT,                     -- ISO UTC, the latest email of theirs the user sent
    variant          TEXT,                     -- the first email's A/B version (Email Templates name)
    subjects_used    TEXT NOT NULL DEFAULT '[]', -- JSON: Subjects-tab subjects already used with them
    step             INTEGER NOT NULL DEFAULT 1, -- the next one: 1-3 follow-ups, 4 the fresh thread, 5 nothing left
    next_due         TEXT,                     -- local date (YYYY-MM-DD) the next draft is made on
    status           TEXT NOT NULL DEFAULT 'active', -- active | replied | bounced | stopped | done
    draft_id         TEXT,                     -- the open Gmail draft, if any
    draft_message_id TEXT,
    draft_step       INTEGER,
    draft_made_at    TEXT,
    seen_ms          INTEGER NOT NULL DEFAULT 0, -- newest thread message already looked at (internalDate)
    slack_ts         TEXT,                     -- the latest Slack message about them, for the buttons
    updated_at       TEXT NOT NULL
);

-- First emails inserted by the Outreach popup, waiting to show up in Sent (outreach.match_inserts).
CREATE TABLE IF NOT EXISTS outreach_inserts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    address      TEXT,                         -- the compose's first recipient, when it had one
    name         TEXT,
    subject      TEXT NOT NULL,                -- as inserted, {company} left in
    body         TEXT NOT NULL,
    variant      TEXT,
    subject_pick TEXT,                         -- the Subjects-tab row it came from
    inserted_at  TEXT NOT NULL,
    message_id   TEXT                          -- the sent email it became
);

-- Every field of a submitted form: who filled it and what was finally sent. With
-- job_texts, the record new answering models are tested against.
CREATE TABLE IF NOT EXISTS form_fields (
    id             INTEGER PRIMARY KEY,
    application_id TEXT REFERENCES applications(id),
    job_url        TEXT,
    label          TEXT NOT NULL,
    type           TEXT,
    required       INTEGER,
    options        TEXT,                    -- JSON list, for choice fields
    max_len        INTEGER,
    prefilled      TEXT,                    -- the value when the form first showed
    simplify_value TEXT,                    -- the value once Simplify finished
    tool_value     TEXT,                    -- what the tracker wrote
    tool_source    TEXT,                    -- claude | qwen | slack | earlier | cover_letter
    final_value    TEXT,                    -- what was submitted
    filled_by      TEXT NOT NULL,           -- prefilled | simplify | tracker | you | empty
    changed        INTEGER NOT NULL,        -- 1: you changed what the filler put there
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_form_fields_app ON form_fields(application_id);

-- The job text the answers were written from, per job URL (the longest seen).
CREATE TABLE IF NOT EXISTS job_texts (
    job_url     TEXT PRIMARY KEY,
    company     TEXT,
    role        TEXT,
    description TEXT,
    updated_at  TEXT NOT NULL,
    eligibility TEXT  -- JSON: a US-only sign (eligibility.check), or NULL
);

CREATE TABLE IF NOT EXISTS sync_state (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- Startup leads for cold outreach (jobsearch/leads). One row per company from a source
-- (YC for now). A row stays after the user emails the company (contacted_at); the dashboard hides it.
CREATE TABLE IF NOT EXISTS leads (
    id            INTEGER PRIMARY KEY,
    source        TEXT NOT NULL,             -- 'yc'
    source_key    TEXT NOT NULL,             -- the source's id (YC slug)
    name          TEXT NOT NULL,
    domain        TEXT,                      -- website's host without www.
    website       TEXT,
    source_url    TEXT,                      -- the source's page for the company
    batch         TEXT,                      -- 'Winter 2026'
    batch_date    TEXT,                      -- ISO date the batch began
    one_liner     TEXT,
    description   TEXT,
    team_size     INTEGER,
    location      TEXT,
    tags          TEXT,                      -- JSON list
    links         TEXT,                      -- JSON {linkedin, twitter, github}
    news          TEXT,                      -- JSON [{title, url, date}] from the source + the momentum search
    site_text     TEXT,                      -- the company site's home/about text (cut), for scoring
    momentum      TEXT,                      -- JSON from the Qwen web research (agent.py): funding, signals, summary
    oss           TEXT,                      -- JSON: the company's public GitHub org and top repos (oss.py)
    oss_at        TEXT,                      -- when oss was last looked up
    is_hiring     INTEGER NOT NULL DEFAULT 0,
    remote_badge  TEXT,                      -- remote.py: worldwide | us_only | unstated | not_remote | no_roles
    remote_quote  TEXT,
    status        TEXT NOT NULL DEFAULT 'new',  -- new -> detailed -> enriched -> scored -> ranked
    detail_at     TEXT,                      -- source page read
    enriched_at   TEXT,
    dossier_hash  TEXT,                      -- of the text the scores were made from
    final_score   INTEGER,                   -- Sonnet, 0-100
    final_why     TEXT,
    ranked_hash   TEXT,                      -- dossier_hash when ranked
    ranked_at     TEXT,
    contacted_at  TEXT,                      -- an outreach email to one of its addresses/domain was logged
    hidden_at     TEXT,                      -- the user pressed Hide
    error         TEXT,
    first_seen    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    UNIQUE (source, source_key)
);
CREATE INDEX IF NOT EXISTS leads_domain ON leads(domain);

CREATE TABLE IF NOT EXISTS lead_people (
    id        INTEGER PRIMARY KEY,
    lead_id   INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
    name      TEXT NOT NULL,
    title     TEXT,
    bio       TEXT,
    linkedin  TEXT,
    twitter   TEXT,
    github    TEXT,
    site      TEXT,
    linkedin_status TEXT NOT NULL DEFAULT 'todo',  -- todo | sent (to the extension) | done | failed | none (no URL)
    linkedin_at     TEXT,
    x_status        TEXT,                      -- X profile read: NULL = to read when `twitter` is set | sent | done | failed
    x_at            TEXT,
    x_follow        TEXT,                      -- followed on X: done | already | failed
    x_follow_at     TEXT,
    li_follow       TEXT,                      -- followed on LinkedIn (~20 a day): done | already | failed
    li_follow_at    TEXT,
    UNIQUE (lead_id, name)
);

CREATE TABLE IF NOT EXISTS lead_contacts (
    id         INTEGER PRIMARY KEY,
    lead_id    INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
    person_id  INTEGER REFERENCES lead_people(id) ON DELETE SET NULL,
    kind       TEXT NOT NULL,                -- email | phone
    value      TEXT NOT NULL,
    label      TEXT,                         -- founder | person | generic
    source     TEXT NOT NULL,                -- yc | site | github | agent | linkedin
    source_url TEXT,
    confidence REAL,
    found_at   TEXT NOT NULL,
    UNIQUE (lead_id, kind, value)
);

CREATE TABLE IF NOT EXISTS lead_jobs (
    id        INTEGER PRIMARY KEY,
    lead_id   INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
    title     TEXT NOT NULL,
    location  TEXT,
    visa      TEXT,
    salary    TEXT,
    kind      TEXT,                          -- 'Full stack', 'Backend', ...
    url       TEXT,
    UNIQUE (lead_id, url)
);

CREATE TABLE IF NOT EXISTS lead_scores (
    lead_id      INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
    param        TEXT NOT NULL,              -- fit | stage | momentum | oss (its own sort, not in the rank)
    score        INTEGER NOT NULL,           -- 0-10
    reason       TEXT,
    model        TEXT,
    dossier_hash TEXT,
    scored_at    TEXT NOT NULL,
    PRIMARY KEY (lead_id, param)
);

-- Pages fetched for the leads (site pages, the Qwen agent's fetches), kept 14 days.
-- First emails written on the /outreach page. Each is a Gmail draft too; "Send all"
-- gives each a send time in the US-morning window and outreach_send.tick sends it then. The
-- only email the tracker ever sends itself; follow-ups stay drafts the user sends.
CREATE TABLE IF NOT EXISTS outreach_drafts (
    id              INTEGER PRIMARY KEY,
    lead_id         INTEGER REFERENCES leads(id) ON DELETE SET NULL,
    person_id       INTEGER REFERENCES lead_people(id) ON DELETE SET NULL,
    address         TEXT NOT NULL,
    name            TEXT,
    company         TEXT,
    subject         TEXT NOT NULL,
    body            TEXT NOT NULL,
    variant         TEXT,                     -- the Email Templates version it started from
    subject_pick    TEXT,                     -- the Subjects-tab row it came from
    gmail_draft_id  TEXT,
    status          TEXT NOT NULL DEFAULT 'draft',  -- draft | scheduled | sending (LinkedIn) | sent | gone | failed
    channel         TEXT NOT NULL DEFAULT 'email',  -- email | linkedin (address = the profile URL, no subject)
    enabled         INTEGER NOT NULL DEFAULT 1,     -- the draft's own send switch (the channel has one too)
    via             TEXT,                     -- linkedin: message | note | inmail
    in_sheet        INTEGER NOT NULL DEFAULT 0, -- linkedin: written to the person's Cold Outreach row
    send_at         TEXT,                     -- UTC, once scheduled
    sent_message_id TEXT,
    error           TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS web_cache (
    url        TEXT PRIMARY KEY,
    status     INTEGER,
    text       TEXT,
    links      TEXT,                         -- JSON [[text, href]]
    fetched_at TEXT NOT NULL
);

-- Funding news: one row per deal per feed item. Rows of the same
-- company (name_key) are decided together: attached to an existing lead, or put to the panel.
CREATE TABLE IF NOT EXISTS funding_rounds (
    id          INTEGER PRIMARY KEY,
    source      TEXT NOT NULL,                -- strictlyvc | alleywatch | tfn
    url         TEXT NOT NULL,                -- the article / report
    name        TEXT,
    name_key    TEXT,                         -- normalised name (dedupe)
    published   TEXT,                         -- ISO date
    amount      TEXT,
    amount_usd  REAL,
    round       TEXT,
    country     TEXT,                         -- US | UK | other | NULL (unknown)
    deal        TEXT NOT NULL,                -- JSON: the parsed deal (text, investors, links, founders)
    website     TEXT,
    found_by    TEXT,                         -- how the website was found
    yc          INTEGER NOT NULL DEFAULT 0,
    major       INTEGER NOT NULL DEFAULT 0,
    tag_why     TEXT,
    decision    TEXT,                         -- NULL (to do) | attached | add | reject | unsure | no_site | skipped
    reason      TEXT,
    panel       TEXT,                         -- JSON: facts, rounds of verdicts, Sonnet's ruling
    lead_id     INTEGER REFERENCES leads(id) ON DELETE SET NULL,
    tries       INTEGER NOT NULL DEFAULT 0,
    grp         TEXT,                         -- the company's group (id of its first row): Sonnet rules per group
    first_seen  TEXT NOT NULL,
    decided_at  TEXT,
    UNIQUE (source, url, name_key)
);
CREATE INDEX IF NOT EXISTS funding_rounds_key ON funding_rounds(name_key);

-- Every SEC Form D filing looked at (stage 2), so each is fetched once.
CREATE TABLE IF NOT EXISTS form_d_seen (
    adsh     TEXT PRIMARY KEY,
    kept     INTEGER NOT NULL,                -- passed the filters (became a funding_rounds row)
    why      TEXT,                            -- why not
    file_date TEXT,                           -- the filing day (the daily cap counts per filing day)
    seen_at  TEXT NOT NULL
);
"""


def connect(path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    _migrate(conn)
    from .saved import SCHEMA as SAVED_SCHEMA  # saved for later

    conn.executescript(SAVED_SCHEMA)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(applications)")}
    if "status_email_id" in cols:  # briefly held only the latest email; email_events has them all
        conn.execute("ALTER TABLE applications DROP COLUMN status_email_id")
        conn.execute(
            "UPDATE applications SET dirty = 1 WHERE id IN (SELECT application_id FROM email_events)"
        )
    if "easy_apply" not in cols:  # LinkedIn Easy Apply applications, flagged
        conn.execute("ALTER TABLE applications ADD COLUMN easy_apply INTEGER NOT NULL DEFAULT 0")
    if "linkedin_url" not in cols:  # the LinkedIn post a company-site application came from
        conn.execute("ALTER TABLE applications ADD COLUMN linkedin_url TEXT")
    sent = {r["name"] for r in conn.execute("PRAGMA table_info(sent_emails)")}
    for col in ("thread_id", "company", "name"):  # outreach: not tied to an application
        if col not in sent:
            conn.execute(f"ALTER TABLE sent_emails ADD COLUMN {col} TEXT")
    if "address" not in sent:  # one Cold Outreach row per person
        conn.execute("ALTER TABLE sent_emails ADD COLUMN address TEXT")
        conn.execute("ALTER TABLE sent_emails ADD COLUMN replied INTEGER NOT NULL DEFAULT 0")
        conn.execute("UPDATE sent_emails SET in_sheet = 0")
    if "template_source" not in sent:  # templates matched by the local LLM, for A/B counts
        conn.execute("ALTER TABLE sent_emails ADD COLUMN template_source TEXT")
        conn.execute("ALTER TABLE sent_emails ADD COLUMN template_score INTEGER")
    if "sender" not in sent:  # Backdoor AI's emails, picked up from Sent
        conn.execute("ALTER TABLE sent_emails ADD COLUMN sender TEXT NOT NULL DEFAULT 'me'")
        conn.execute("UPDATE sent_emails SET in_sheet = 0")  # Cold Outreach gains a Sent by column
    if "shortlist" not in {r["name"] for r in conn.execute("PRAGMA table_info(email_events)")}:
        # fast (fuzzy + alias + embedding) | scan (fast found no row, the 47-call scan did) | scan-none
        conn.execute("ALTER TABLE email_events ADD COLUMN shortlist TEXT")
    if "apply_url" not in {r["name"] for r in conn.execute("PRAGMA table_info(found_jobs)")}:
        # deferred jobs' company links
        conn.execute("ALTER TABLE found_jobs ADD COLUMN apply_url TEXT")
    if "channel" not in {r["name"] for r in conn.execute("PRAGMA table_info(slack_outbox)")}:
        conn.execute("ALTER TABLE slack_outbox ADD COLUMN channel TEXT")  # two channels
    if "step" not in sent:  # follow-up sequences: 0 first email, 1-3 follow-ups, 4 fresh thread
        conn.execute("ALTER TABLE sent_emails ADD COLUMN step INTEGER")
        conn.execute("ALTER TABLE sent_emails ADD COLUMN subject_pick TEXT")
    if "eligibility" not in {r["name"] for r in conn.execute("PRAGMA table_info(job_texts)")}:
        conn.execute("ALTER TABLE job_texts ADD COLUMN eligibility TEXT")  # US-only signs, flagged
    leads = {r["name"] for r in conn.execute("PRAGMA table_info(leads)")}
    people = {r["name"] for r in conn.execute("PRAGMA table_info(lead_people)")}
    # X reads, follows
    for col in (
        "x_status",
        "x_at",
        "x_follow",
        "x_follow_at",
        "li_follow",
        "li_follow_at",
    ):
        if people and col not in people:
            conn.execute(f"ALTER TABLE lead_people ADD COLUMN {col} TEXT")
    # leads: site text, momentum and open-source score
    for col in (
        "site_text",
        "momentum",
        "oss",
        "oss_at",
    ):
        if col not in leads:
            conn.execute(f"ALTER TABLE leads ADD COLUMN {col} TEXT")
    if leads and "yc" not in leads:  # funding news: YC / major flags and the latest round
        conn.execute("ALTER TABLE leads ADD COLUMN yc INTEGER NOT NULL DEFAULT 0")
        conn.execute("ALTER TABLE leads ADD COLUMN major INTEGER NOT NULL DEFAULT 0")
        # JSON {amount, amount_usd, round, date, url, source}
        conn.execute("ALTER TABLE leads ADD COLUMN last_round TEXT")
        conn.execute("UPDATE leads SET yc = 1 WHERE source = 'yc'")
    _add_missing_columns(conn)  # last: the steps above backfill some columns as they add them
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_applications_posting_key ON applications(posting_key)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_found_jobs_posting_key ON found_jobs(posting_key)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_found_jobs_job_key ON found_jobs(job_key)")


def _add_missing_columns(conn: sqlite3.Connection) -> None:
    """Any column SCHEMA has and an existing table lacks (form_d_seen.file_date and
    funding_rounds.grp were added after their tables were made, and the leads run crashed on them)."""
    fresh = sqlite3.connect(":memory:")
    fresh.executescript(SCHEMA)
    for (table,) in fresh.execute("SELECT name FROM sqlite_master WHERE type = 'table'"):
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for _, name, typ, notnull, default, pk in fresh.execute(f"PRAGMA table_info({table})"):
            if not have or name in have:
                continue
            if pk or (notnull and default is None):  # SQLite can't add these to a table with rows
                raise RuntimeError(
                    f"{table}.{name} is missing and can't be added; write a migration for it"
                )
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN {name} {typ}"
                + (
                    f" NOT NULL DEFAULT {default}"
                    if notnull
                    else f" DEFAULT {default}"
                    if default is not None
                    else ""
                )
            )
    fresh.close()


def get_state(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM sync_state WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO sync_state(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )

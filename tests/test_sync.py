"""Sheet sync and the HTTP endpoint against an in-memory fake of the Sheets API."""

import re
from datetime import UTC, date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jobsearch import db
from jobsearch.config import Config
from jobsearch.server import create_app
from jobsearch.service import Service
from jobsearch.sheets import SheetSync

EMAIL_HEADERS = [
    f"{k} {w}"
    for k in ("Confirmation", "Assessment", "Interview", "Offer", "Rejection")
    for w in ("Date", "Email")
]


class FakeSheets:
    """Just enough of spreadsheets() for SheetSync."""

    def __init__(self, rows, cols=26, nrows=1000):
        self.rows = [list(r) for r in rows]
        self.grid = {"columnCount": cols, "rowCount": nrows}
        self.links = {}  # (row index, col index) -> [uri, ...] from rich-text cells
        self.dates = {}  # (row index, col index) -> serial day, for real date cells

    def spreadsheets(self):
        return self

    def values(self):
        return self

    def _exec(self, result):
        return type("Req", (), {"execute": lambda _self: result})()

    def get(self, spreadsheetId, fields=None, range=None):
        if fields:
            return self._exec(
                {
                    "sheets": [
                        {"properties": {"sheetId": 7, "title": "Apps", "gridProperties": self.grid}}
                    ]
                }
            )
        return self._exec({"values": [list(r) for r in self.rows]})

    def batchUpdate(self, spreadsheetId, body):
        if "requests" in body:
            for req in body["requests"]:
                if "updateCells" in req:
                    self._update_cells(req["updateCells"])
                    continue
                # rows: inserted above the last row, so filter ranges grow
                if "insertDimension" in req:
                    rng = req["insertDimension"]["range"]
                    assert (
                        rng["dimension"] == "ROWS"
                        and rng["startIndex"] == self.grid["rowCount"] - 1
                    )
                    self.grid["rowCount"] += rng["endIndex"] - rng["startIndex"]
                    continue
                dim = req["appendDimension"]
                key = "columnCount" if dim["dimension"] == "COLUMNS" else "rowCount"
                self.grid[key] += dim["length"]
            return self._exec({})
        for item in body["data"]:
            col, row = re.match(r"'Apps'!([A-Z]+)(\d+)", item["range"]).groups()
            c = sum((ord(ch) - 64) * 26**i for i, ch in enumerate(reversed(col))) - 1
            r = int(row) - 1
            assert c < self.grid["columnCount"], "write outside grid"
            while len(self.rows) <= r:
                self.rows.append([])
            while len(self.rows[r]) <= c:
                self.rows[r].append("")
            self.rows[r][c] = item["values"][0][0]
        return self._exec({})

    def _set(self, r, c, value):
        assert c < self.grid["columnCount"], "write outside grid"
        while len(self.rows) <= r:
            self.rows.append([])
        while len(self.rows[r]) <= c:
            self.rows[r].append("")
        self.rows[r][c] = value

    def _update_cells(self, req):
        r, c = req["range"]["startRowIndex"], req["range"]["startColumnIndex"]
        cell = req["rows"][0]["values"][0]
        value = cell["userEnteredValue"]
        if "numberValue" in value:  # a real date: shown in its pattern, like Sheets does
            pattern = cell["userEnteredFormat"]["numberFormat"]["pattern"]
            fmt = (
                pattern.replace("yyyy", "%Y")
                .replace("mmm", "%b")
                .replace("dd", "%d")
                .replace("mm", "%m")
            )
            self.dates[(r, c)] = value["numberValue"]
            self._set(
                r, c, (date(1899, 12, 30) + timedelta(days=value["numberValue"])).strftime(fmt)
            )
            return
        self._set(r, c, value["stringValue"])
        self.links[(r, c)] = [
            run["format"]["link"]["uri"] for run in cell.get("textFormatRuns", []) if run["format"]
        ]


@pytest.fixture
def setup(tmp_path):
    fake = FakeSheets(
        [
            ["Date", "Company", "Role", "Platform", "Status", "Link", "My notes"],
            ["12 Oct", "Soundwave", "Backend", "Wellfound", "Applied", "", "referral"],
            [
                "13 Oct",
                "Old Co",
                "SWE",
                "LinkedIn",
                "ghosted",
                "https://www.linkedin.com/jobs/view/123/",
                "",
            ],
            [
                "13 Oct",
                "Copy Co",
                "SWE",
                "LinkedIn",
                "FILLED",
                "https://linkedin.com/jobs/view/123?x=1",
                "",
            ],
        ],
        cols=7,
    )
    cfg = Config(
        {
            "timezone": "Asia/Kolkata",
            "sheet": {"column_map": {"applied_at": "Date", "job_url": "Link"}},
        }
    )
    conn = db.connect(tmp_path / "t.db")
    sheet = SheetSync(fake, "sid", 7, cfg.column_map, cfg.tz)
    svc = Service(cfg, conn=conn, sheet=sheet, notifier=type("N", (), {"post": lambda *_: None})())
    return fake, svc


def test_backfill_then_extension_post_then_email(setup):
    fake, svc = setup
    imported, warnings = svc.sheet.backfill(svc.conn)
    assert imported == 3  # the duplicate-link row is still imported
    assert len(warnings) == 1 and "row 4 (Copy Co" in warnings[0] and "Old Co" in warnings[0]
    assert fake.rows[3][8].startswith("JS-")
    header = fake.rows[0]
    assert header == [
        "Date",
        "Company",
        "Role",
        "Platform",
        "Status",
        "Link",
        "My notes",
        "Last Updated",
        "Tracker ID",
        "Easy Apply",
        "LinkedIn Post",
        *EMAIL_HEADERS,
    ]
    assert fake.rows[1][8].startswith("JS-") and fake.rows[1][6] == "referral"
    assert fake.rows[1][7] == ""  # backfill alone is not an update
    assert svc.sheet.backfill(svc.conn) == (0, [])  # idempotent

    client = TestClient(create_app(svc))
    r = client.post(
        "/applications",
        json={"url": "https://jobs.lever.co/vapi/abc/apply", "role": "Voice AI Engineer"},
    )
    assert r.status_code == 200 and r.json()["created"] and r.json()["company"] == "Vapi"
    date, company, role, platform, st, link, notes, updated, tid, easy, *emails = fake.rows[4]
    # a real date, not text
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) and (4, 0) in fake.dates
    assert (company, role, platform, st, link) == (
        "Vapi",
        "Voice AI Engineer",
        "Lever",
        "Applied",
        "https://jobs.lever.co/vapi/abc",
    )
    assert (
        notes == ""
        and updated.endswith("IST")
        and tid.startswith("JS-")
        and easy == "No"
        and not any(emails)
    )

    from jobsearch.tracker import apply_email

    soundwave = svc.conn.execute(
        "SELECT id FROM applications WHERE company = 'Soundwave'"
    ).fetchone()["id"]
    apply_email(
        svc.conn,
        "m1",
        "rejection",
        "Soundwave",
        None,
        "x",
        "no",
        "2026-10-20T00:00:00+00:00",
        app_id=soundwave,
    )
    svc.push_sheet()
    row = fake.rows[1]
    assert row[4] == "Rejected" and row[7].endswith("IST")
    date_col, link_col = header.index("Rejection Date"), header.index("Rejection Email")
    assert row[date_col] == "2026-10-20" and row[link_col] == "Open email"
    assert fake.links[(1, link_col)] == ["https://mail.google.com/mail/u/0/#all/m1"]
    # not Easy Apply; nothing in the other kinds' columns
    assert row[9] == "No" and not any(row[10:date_col])
    # user's values kept
    assert row[0] == "12 Oct" and row[3] == "Wellfound" and row[6] == "referral"
    assert len(fake.rows) == 5  # updated in place, no duplicate row


def test_text_dates_become_real_dates_and_backfilled_dates_are_stored_as_iso(tmp_path):
    fake = FakeSheets(
        [
            ["Date", "Company", "Tracker ID"],
            ["24-Oct-2026", "Nash", ""],
            ["25 Oct", "Climb", ""],
            ["", "Blend", ""],
        ],
        cols=3,
    )
    cfg = Config({"timezone": "Asia/Kolkata"})
    sheet = SheetSync(
        fake,
        "sid",
        7,
        {"applied_at": "Date", "company": "Company", "tracker_id": "Tracker ID"},
        cfg.tz,
        date_format="%d-%b-%Y",
    )
    conn = db.connect(tmp_path / "t.db")
    sheet.backfill(conn)
    stored = dict(conn.execute("SELECT company, applied_at FROM applications").fetchall())
    assert stored == {
        "Nash": "2026-10-24T00:00:00+05:30",
        "Climb": "25 Oct",
        "Blend": None,
    }  # free text kept as it was
    assert sheet.fix_dates() == 1
    assert fake.dates == {(1, 0): (date(2026, 10, 24) - date(1899, 12, 30)).days}
    assert [r[0] for r in fake.rows[1:]] == [
        "24-Oct-2026",
        "25 Oct",
        "",
    ]  # each still says the same


def test_failed_classification_is_retried_next_run(tmp_path, monkeypatch):
    from jobsearch import gmail
    from jobsearch.email_classifier import Email

    emails = [
        Email(
            "ok1",
            "LinkedIn <jobs-noreply@linkedin.com>",
            "Test , your application was sent to Retell",
            "",
            "2026-10-25T10:00:00+00:00",
            "mx.google.com; dmarc=pass (p=REJECT) header.from=linkedin.com",
        ),
        Email(
            "bad",
            "LinkedIn <jobs-noreply@linkedin.com>",
            "Update",
            "hmm",
            "2026-10-24T10:00:00+00:00",
        ),
    ]
    monkeypatch.setattr(gmail, "fetch", lambda api, q, after: iter(emails))

    class BrokenLLM:
        def json(self, *a):
            raise RuntimeError("model down")

    cfg = Config({"timezone": "Asia/Kolkata"})
    sheet = type("S", (), {"push": lambda self, conn: 0})()
    svc = Service(
        cfg,
        conn=db.connect(tmp_path / "t.db"),
        sheet=sheet,
        gmail_api=object(),
        llm=BrokenLLM(),
        notifier=type("N", (), {"post": lambda *_: None})(),
    )
    stats = svc.sync_email()
    assert stats["failed"] == 1
    # the failed email (2026-10-24T10:00Z), not "now"
    assert int(db.get_state(svc.conn, "gmail_after")) == 1792836000


def test_popup_logs_for_fix_only_when_ticked(setup, _issue_log):
    from jobsearch.issues import read_issues

    _, svc = setup
    client = TestClient(create_app(svc))
    client.post(
        "/applications",
        json={"url": "https://careers.acme.com/jobs/42", "company": "Acme", "manual": True},
    )
    assert read_issues("capture") == []
    client.post(
        "/applications",
        json={
            "url": "https://careers.acme.com/jobs/42",
            "company": "Acme",
            "role": "Backend Engineer",
            "manual": True,
            "report": True,
            "seen": {"company": "Acme", "role": None},
            "html": "<html><h2>Backend Engineer</h2></html>",
        },
    )
    [issue] = read_issues("capture")
    assert (issue["kind"], issue["source"]) == ("user_report", "user")
    assert (issue["actual"], issue["expected"]) == ("role=None", "role='Backend Engineer'")
    assert "Backend Engineer" in Path(issue["context"]["snapshot"]).read_text()


def test_auto_capture_issues_are_logged(setup, _issue_log):
    from jobsearch.issues import read_issues

    _, svc = setup
    client = TestClient(create_app(svc))
    client.post(
        "/applications", json={"url": "https://careers.acme.com/jobs/42", "company": "Acme"}
    )
    kinds = sorted(i["kind"] for i in read_issues("capture"))
    assert kinds == ["missing_field", "unknown_platform"]


def test_a_full_sheet_grows_by_rows_inserted_above_its_last_row(tmp_path):
    # Rows go in above the last row (insertDimension; the fake asserts where), so a filter view
    # whose range ends at the last row grows to take in the new applications.
    fake = FakeSheets([["Date", "Company", "Role", "Platform", "Status", "Link"]], cols=26, nrows=2)
    cfg = Config(
        {
            "timezone": "Asia/Kolkata",
            "sheet": {"column_map": {"applied_at": "Date", "job_url": "Link"}},
        }
    )
    svc = Service(
        cfg,
        conn=db.connect(tmp_path / "t.db"),
        sheet=SheetSync(fake, "sid", 7, cfg.column_map, cfg.tz),
        notifier=type("N", (), {"post": lambda *_: None})(),
    )
    client = TestClient(create_app(svc))
    for i in range(3):
        assert (
            client.post(
                "/applications",
                json={"url": f"https://jobs.lever.co/acme{i}/x/apply", "role": "SWE"},
            ).status_code
            == 200
        )
    assert fake.grid["rowCount"] > 4 and [r[1] for r in fake.rows[1:4]] == [
        "Acme0",
        "Acme1",
        "Acme2",
    ]


def test_email_updates_and_pipeline_numbers_go_to_their_own_channel(tmp_path):
    """With gmail.slack_channel set, email sync updates and the nightly pipeline numbers go
    there; replies from cold-emailed people go to the outreach channel; the rest stays in the main one."""
    from jobsearch.digest import Event

    def chan():
        return type(
            "N",
            (),
            {
                "posts": [],
                "post": lambda self, text, thread_ts=None, **k: (
                    self.posts.append((text, thread_ts)) or "ts1"
                ),
            },
        )()

    main, email, outreach = chan(), chan(), chan()
    cfg = Config(
        {
            "timezone": "Asia/Kolkata",
            "gmail": {"slack_channel": "#updates"},
            "outreach": {"slack_channel": "#cold"},
        }
    )
    svc = Service(
        cfg,
        conn=db.connect(tmp_path / "t.db"),
        sheet=type("S", (), {"push": lambda self, conn: 0})(),
        notifier=main,
    )
    svc._email_notifier, svc._outreach_notifier = email, outreach
    rejected = Event("rejection", "Acme", "Backend", "g1")
    rejected.sender, rejected.subject, rejected.body = "hr@acme.com", "Update", "Sorry"
    reply = Event("outreach", "Gabeo", None, "g2")
    reply.sender, reply.subject, reply.body = "mike@gabeo.example", "Re: hi", "Let's talk"
    svc._post_sync([rejected, reply])
    assert "Acme" in email.posts[0][0] and not any("Gabeo" in t for t, _ in email.posts)
    assert "Gabeo" in outreach.posts[0][0] and main.posts == []
    text = svc.daily_summary()
    assert (
        email.posts[-1][0].startswith(":bar_chart: *Last 24h*")
        and "*Pipeline*" in email.posts[-1][0]
    )
    assert not any("Last 24h" in t for t, _ in main.posts) and "*Pipeline*" in text

    # No email updates channel: everything in the main one, as before.
    main2 = chan()
    svc2 = Service(
        Config({"timezone": "Asia/Kolkata"}),
        conn=db.connect(tmp_path / "t2.db"),
        sheet=type("S", (), {"push": lambda self, conn: 0})(),
        notifier=main2,
    )
    svc2._post_sync([rejected, reply])
    svc2.daily_summary()
    assert any("Acme" in t for t, _ in main2.posts) and any("Gabeo" in t for t, _ in main2.posts)
    assert any(t.startswith(":bar_chart:") for t, _ in main2.posts)


def test_applied_today_splits_easy_apply_from_company_sites(tmp_path):
    # The popup's "Applied today" line: today in the configured timezone, sheet rows left out.
    from datetime import datetime
    from zoneinfo import ZoneInfo

    svc = Service(
        Config({"timezone": "Asia/Kolkata"}),
        conn=db.connect(tmp_path / "t.db"),
        sheet=type("S", (), {"push": lambda self, conn: 0})(),
    )
    midnight = datetime.now(ZoneInfo("Asia/Kolkata")).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    just_after = (
        (midnight + timedelta(minutes=5)).astimezone(UTC).isoformat().replace("+00:00", "Z")
    )
    just_before = (midnight - timedelta(minutes=5)).astimezone(UTC).isoformat()
    rows = [
        ("a", 1, just_after, "extension"),
        ("b", 0, just_after, "extension"),
        ("c", 0, just_after, "email"),
        ("d", 1, just_before, "extension"),
        ("e", 0, just_after, "sheet"),
    ]
    for i, easy, at, src in rows:
        svc.conn.execute(
            "INSERT INTO applications(id, company, job_url, source, status, applied_at, easy_apply) "
            "VALUES(?, 'X', ?, ?, 'Applied', ?, ?)",
            (i, f"https://x/{i}", src, at, easy),
        )
    assert svc.applied_today() == {"easy": 1, "other": 2}
    r = TestClient(create_app(svc)).get("/applications/today")
    assert r.status_code == 200 and r.json() == {"easy": 1, "other": 2}


def test_embed_shortlist_ranks_by_similarity_and_embeds_each_application_once():
    from jobsearch.matcher import domain_alias, embed_shortlist

    vecs = {"Acme, Backend": [1, 0], "Bolt, Frontend": [0, 1], "mail": [0.9, 0.1]}
    seen = []

    def embed(texts):
        seen.extend(texts)
        return [vecs["mail" if t.startswith("From") else t] for t in texts]

    apps = [
        {"id": "a", "company": "Acme", "role": "Backend"},
        {"id": "b", "company": "Bolt", "role": "Frontend"},
    ]
    cache = {}
    assert [a["id"] for a in embed_shortlist("From: x", apps, embed, cache, k=1)] == ["a"]
    embed_shortlist("From: y", apps, embed, cache, k=1)
    assert seen.count("Acme, Backend") == 1  # cached after the first email
    assert [a["id"] for a in domain_alias("careers.acmehq.com", apps)] == ["a"]
    assert domain_alias("mail.jobot.com", [{"id": "m", "company": "M"}]) == []  # too short to trust
    assert [
        a["id"] for a in domain_alias("mail.bolthq.io", [{"id": "c", "company": "Bolthq"}])
    ] == ["c"]


def test_the_scan_runs_only_for_a_job_email_the_fast_shortlist_cannot_place(tmp_path, monkeypatch):
    from jobsearch import gmail, service
    from jobsearch.email_classifier import Classification, Email

    emails = [
        Email(g, "x@acme.com", g, "", f"2026-10-2{i}T10:00:00+00:00")
        for i, g in enumerate(["junk", "placed", "rescued", "lost"], 1)
    ]
    monkeypatch.setattr(gmail, "fetch", lambda api, q, after: iter(emails))
    fast, scan = object(), object()
    answers = {
        ("junk", fast): Classification("other", None, None),
        ("placed", fast): Classification("rejection", "Acme", None, "JS-1"),
        ("rescued", fast): Classification("rejection", "Acme", None),
        ("rescued", scan): Classification("rejection", "Acme", None, "JS-1"),
        ("lost", fast): Classification("interview", "Zeta", None),
        ("lost", scan): Classification("interview", "Zeta", None),
    }
    calls = []

    def fake_classify(email, apps, llm, sl):
        calls.append((email.gmail_id, "fast" if sl is fast else "scan"))
        return answers[(email.gmail_id, sl)]

    monkeypatch.setattr(service, "classify", fake_classify)
    conn = db.connect(tmp_path / "t.db")
    conn.execute(
        "INSERT INTO applications (id, company, job_url, source, status)"
        " VALUES ('JS-1', 'Acme', 'https://acme.com/j', 'extension', 'Applied')"
    )
    svc = Service(
        Config({"timezone": "Asia/Kolkata"}),
        conn=conn,
        sheet=type("S", (), {"push": lambda self, conn: 0})(),
        gmail_api=object(),
        llm=object(),
        shortlister=scan,
        notifier=type("N", (), {"post": lambda *_: None})(),
    )
    svc._fast = fast
    svc.sync_email()
    assert calls == [
        ("junk", "fast"),
        ("placed", "fast"),
        ("rescued", "fast"),
        ("rescued", "scan"),
        ("lost", "fast"),
        ("lost", "scan"),
    ]
    paths = dict(conn.execute("SELECT gmail_id, shortlist FROM email_events"))
    assert paths == {"junk": "fast", "placed": "fast", "rescued": "scan", "lost": "scan-none"}

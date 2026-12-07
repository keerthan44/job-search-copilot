"""Logging cold outreach emails, Email Templates, and follow-up reminders, against fakes of Gmail and Sheets."""

from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from jobsearch import db
from jobsearch.config import Config
from jobsearch.digest import followup_lines
from jobsearch.sent_emails import due_followups, followup_text
from jobsearch.server import create_app
from jobsearch.service import Service
from jobsearch.sheet_tabs import OUTREACH_HEADER, TEMPLATES_HEADER, SheetTabs
from jobsearch.tracker import apply_email, record_application


class _Req:
    def __init__(self, result):
        self.result = result

    def execute(self, num_retries=0):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class FakeTabSheets:
    """Just enough of spreadsheets() for SheetTabs: tabs by title, values, appendCells and updateCells.

    Rows written as cells go to `cells` (data rows, sheet row 2 first) and are read back as text."""

    def __init__(self, tabs=None):
        self.tabs = {title: [list(r) for r in rows] for title, rows in (tabs or {}).items()}
        self.ids = {title: i for i, title in enumerate(self.tabs)}
        self.cells = {}  # title -> rows of CellData below the header
        self.reads = 0

    def spreadsheets(self):
        return self

    def values(self):
        return self

    @staticmethod
    def _title(rng):
        return rng.split("!")[0].strip("'").replace("''", "'")

    def get(self, spreadsheetId, fields=None, range=None):
        if fields:
            return _Req(
                {
                    "sheets": [
                        {"properties": {"title": t, "sheetId": i}} for t, i in self.ids.items()
                    ]
                }
            )
        self.reads += 1
        title = self._title(range)
        text = lambda c: str(next(iter(c.get("userEnteredValue", {}).values()), ""))
        rows = [list(r) for r in self.tabs[title]] + [
            [text(c) for c in r] for r in self.cells.get(title, [])
        ]
        if range.endswith("!B:B"):
            rows = [r[1:2] for r in rows]
        elif range.endswith("!B:C"):
            rows = [r[1:3] for r in rows]
        elif range.endswith("!B:D"):
            rows = [r[1:4] for r in rows]
        elif range.endswith("!1:1"):
            rows = rows[:1]
        return _Req({"values": rows})

    def update(self, spreadsheetId, range, valueInputOption, body):
        title, cell = self._title(range), range.split("!")[1]
        col = ord(cell[0]) - ord("A")  # single-letter columns are enough here
        if col == 0:
            self.tabs[title] = [list(r) for r in body["values"]]
        else:  # beside what's there (the template stats in E onwards)
            rows = self.tabs.setdefault(title, [])
            for i, values in enumerate(body["values"]):
                while len(rows) <= i:
                    rows.append([])
                rows[i] = (rows[i] + [""] * col)[:col] + list(values)
        return _Req({})

    def clear(self, spreadsheetId, range, body):
        title = self._title(range)
        self.tabs[title], self.cells[title] = [], []
        return _Req({})

    def append(self, spreadsheetId, range, valueInputOption, insertDataOption, body):
        self.tabs[self._title(range)] += body["values"]
        return _Req({})

    def batchUpdate(self, spreadsheetId, body):
        for req in body["requests"]:
            if "addSheet" in req:
                title = req["addSheet"]["properties"]["title"]
                self.tabs[title], self.ids[title] = [], 100 + len(self.ids)
            elif "appendCells" in req:
                title = {i: t for t, i in self.ids.items()}[req["appendCells"]["sheetId"]]
                self.cells.setdefault(title, []).extend(
                    r["values"] for r in req["appendCells"]["rows"]
                )
            elif "updateCells" in req:
                start = req["updateCells"]["start"]
                title = {i: t for t, i in self.ids.items()}[start["sheetId"]]
                self.cells[title][start["rowIndex"] - 1] = req["updateCells"]["rows"][0]["values"]
            elif "deleteDimension" in req:
                rng = req["deleteDimension"]["range"]
                title = {i: t for t, i in self.ids.items()}[rng["sheetId"]]
                del self.cells[title][rng["startIndex"] - 1]
        return _Req({})


BACKDOOR_RECEIVED = "from 511566560828 named unknown by gmailapi.google.com with HTTPREST; Tue, 3 Nov 2026 11:34:56 -0800"


def sent_msg(
    msg_id,
    to,
    subject,
    when="2026-10-20T10:00:00+00:00",
    labels=("SENT",),
    thread=None,
    body="Hi there",
    received=(),
):
    import base64

    ms = int(datetime.fromisoformat(when).timestamp() * 1000)
    return {
        "id": msg_id,
        "threadId": thread or f"t-{msg_id}",
        "internalDate": str(ms),
        "labelIds": list(labels),
        "payload": {
            "mimeType": "text/plain",
            "body": {"data": base64.urlsafe_b64encode(body.encode()).decode()},
            "headers": [
                *({"name": "Received", "value": r} for r in received),
                {"name": "To", "value": to},
                {"name": "Subject", "value": subject},
            ],
        },
    }


class FakeMatcher:
    """The local LLM matching a sent email to a template: answers what the test sets, by message body."""

    def __init__(self):
        self.answers, self.prompts = {}, []

    def json(self, system, prompt, schema):
        self.prompts.append(prompt)
        body = prompt.split("SENT EMAIL", 1)[1]
        for text, answer in self.answers.items():
            if text in body:
                return answer
        return {"template": "none", "score": 90}


class FakeGmail:
    """messages().get(...) by id, threads().get(...) from the messages' threadId; counts calls so a
    duplicate log can be shown not to fetch."""

    def __init__(self, data):
        self.data, self.calls, self.kind = data, 0, "messages"

    def users(self):
        return self

    def messages(self):
        self.kind = "messages"
        return self

    def threads(self):
        self.kind = "threads"
        return self

    def get(self, userId, id, format=None, metadataHeaders=None):
        self.calls += 1
        if self.kind == "threads":
            return _Req(
                {"id": id, "messages": [m for m in self.data.values() if m["threadId"] == id]}
            )
        return _Req(self.data[id])

    def list(self, userId, q, pageToken=None, maxResults=None):
        """Sent messages after q's after:<epoch>, newest first, two per page."""
        self.lists = getattr(self, "lists", []) + [q]
        after = int(q.rsplit("after:", 1)[1])
        sent = sorted(
            (
                m
                for m in self.data.values()
                if "SENT" in m["labelIds"] and int(m["internalDate"]) // 1000 >= after
            ),
            key=lambda m: -int(m["internalDate"]),
        )
        start = int(pageToken or 0)
        page = {"messages": [{"id": m["id"]} for m in sent[start : start + 2]]}
        if start + 2 < len(sent):
            page["nextPageToken"] = str(start + 2)
        return _Req(page)


@pytest.fixture
def svc(tmp_path):
    cfg = Config(
        {
            "timezone": "Asia/Kolkata",
            "sheet": {"date_format": "%d-%b-%Y"},
            "email": {"followup_days": 7},
        }
    )
    conn = db.connect(tmp_path / "t.db")
    sheets = FakeTabSheets({"Questions and Answer": [["Question", "Answer"]]})
    gmail = FakeGmail(
        {
            "m1": sent_msg("m1", "Jane Doe <jane@soundwave.example>", "Hello from Test"),
            "m2": sent_msg("m2", "Sam <sam.recruits@gmail.com>", "Backend Engineer role at Vapi"),
            "m3": sent_msg("m3", "pat@gmail.com", "Quick question"),
            "in": sent_msg("in", "me@example.com", "A reply to me", labels=("INBOX",)),
        }
    )
    matcher = FakeMatcher()
    s = Service(
        cfg,
        conn=conn,
        gmail_api=gmail,
        tabs=SheetTabs(sheets, "sid"),
        llm=matcher,
        notifier=type("N", (), {"post": lambda *_: None})(),
    )
    s.fake_sheets, s.fake_gmail, s.fake_llm = sheets, gmail, matcher
    for url, company, role in [
        ("https://jobs.lever.co/soundwave/1", "Soundwave", "Voice AI Engineer"),
        ("https://jobs.ashbyhq.com/vapi/2", "Vapi", "Backend Engineer"),
        ("https://jobs.lever.co/retell/3", "Retell AI", "Full Stack Engineer"),
    ]:
        record_application(conn, url, company, role)
    return s


def app_id(svc, company):
    return svc.conn.execute("SELECT id FROM applications WHERE company = ?", (company,)).fetchone()[
        "id"
    ]


def test_log_takes_the_company_from_the_recipient_and_appends_a_sheet_row(svc):
    client = TestClient(create_app(svc))
    r = client.post("/email/log", json={"message_id": "m1", "template": "Cold intro"})
    assert r.status_code == 200
    out = r.json()
    assert (
        out["logged"]
        and not out["duplicate"]
        and out["company"] == "Soundwave"
        and out["name"] == "Jane Doe"
    )
    assert (
        out["sent_at"] == "2026-10-20T10:00:00+00:00"
        and out["followup_due"] == "2026-10-27T10:00:00+00:00"
    )
    assert out["in_sheet"]
    # The recipient works at a company already applied to: linked, but nothing more.
    linked = svc.conn.execute(
        "SELECT application_id, thread_id FROM sent_emails WHERE message_id = 'm1'"
    ).fetchone()
    assert tuple(linked) == (app_id(svc, "Soundwave"), "t-m1")

    assert out["interaction"] == 1 and out["address"] == "jane@soundwave.example"

    tab = svc.fake_sheets
    assert tab.tabs["Cold Outreach"] == [OUTREACH_HEADER]  # created with its header on first use
    assert OUTREACH_HEADER[:10] == [
        "Company",
        "Email",
        "LinkedIn",
        "Status",
        "Sent by",
        "Link",
        "Receiver responded?",
        "Sequence",
        "First interacted",
        "Last interacted",
    ]
    assert OUTREACH_HEADER[10:] == [f"Follow-up {i}" for i in range(1, 10)]
    (row,) = tab.cells["Cold Outreach"]
    company, email, linkedin, status, sent_by, thread, responded, sequence, first, last, fu1 = row[
        :11
    ]
    assert linkedin == {}  # emailed only: the LinkedIn column stays empty
    assert [
        c["userEnteredValue"]["stringValue"] for c in (company, email, status, sent_by, responded)
    ] == [
        "Soundwave",
        "jane@soundwave.example",
        "SENT",
        "You",
        "No",
    ]
    # 10:00 UTC is 15:30 IST
    serial = (datetime(2026, 10, 20, 15, 30) - datetime(1899, 12, 30)).total_seconds() / 86400
    assert first["userEnteredValue"] == last["userEnteredValue"] == {"numberValue": serial}
    assert first["userEnteredFormat"]["numberFormat"] == {
        "type": "DATE_TIME",
        "pattern": "dd-mmm-yyyy hh:mm",
    }
    assert thread["userEnteredValue"]["stringValue"] == "Open thread"
    assert (
        thread["textFormatRuns"][0]["format"]["link"]["uri"]
        == "https://mail.google.com/mail/u/0/#all/m1"
    )
    assert fu1 == {} and len(row) == len(OUTREACH_HEADER) == 19
    # logged by hand long ago: no follow-ups
    assert sequence["userEnteredValue"]["stringValue"] == ""


def test_each_email_to_the_same_person_is_the_next_interaction_on_their_row(svc):
    from jobsearch.sent_emails import log_sent, refresh_replies

    log_sent(svc, "m1")
    log_sent(svc, "m3", "Sesame", "Pat")
    svc.fake_gmail.data["m4"] = sent_msg(
        "m4", "Jane <JANE@soundwave.example>", "Following up", when="2026-10-27T09:00:00+00:00"
    )
    out = log_sent(svc, "m4", template="Nudge")
    assert out["interaction"] == 2

    rows = svc.fake_sheets.cells["Cold Outreach"]
    assert [r[1]["userEnteredValue"]["stringValue"] for r in rows] == [
        "jane@soundwave.example",
        "pat@gmail.com",
    ]
    jane = rows[0]
    serial = lambda d: (d - datetime(1899, 12, 30)).total_seconds() / 86400
    # first
    assert jane[8]["userEnteredValue"]["numberValue"] == serial(datetime(2026, 10, 20, 15, 30))
    # last
    assert jane[9]["userEnteredValue"]["numberValue"] == serial(datetime(2026, 10, 27, 14, 30))
    # follow-up 1
    assert jane[10]["userEnteredValue"]["numberValue"] == serial(datetime(2026, 10, 27, 14, 30))
    # the latest email in the thread
    assert jane[5]["textFormatRuns"][0]["format"]["link"]["uri"].endswith("#all/m4")
    assert jane[11] == {}

    # Jane answers the follow-up: the nightly check marks her row.
    svc.fake_gmail.data["r1"] = sent_msg(
        "r1", "me@example.com", "Re: Following up", labels=("INBOX",), thread="t-m4"
    )
    assert refresh_replies(svc) == 1
    rows = svc.fake_sheets.cells["Cold Outreach"]
    assert [r[6]["userEnteredValue"]["stringValue"] for r in rows] == ["Yes", "No"]
    assert refresh_replies(svc) == 0  # nothing new


def test_outreach_to_a_company_not_applied_to_or_a_personal_address_is_logged_as_given(svc):
    client = TestClient(create_app(svc))
    out = client.post(
        "/email/log", json={"message_id": "m3", "company": "Sesame", "name": "Pat"}
    ).json()
    assert out["logged"] and (out["company"], out["name"]) == ("Sesame", "Pat")
    # gmail.com: no company to tell
    out = client.post("/email/log", json={"message_id": "m2"}).json()
    assert (out["company"], out["name"]) == ("", "Sam")
    ids = [r[0] for r in svc.conn.execute("SELECT application_id FROM sent_emails")]
    assert ids == [None, None]
    # not a sent message
    assert client.post("/email/log", json={"message_id": "in"}).status_code == 400
    assert client.post("/email/log", json={"message_id": " "}).status_code == 400


def test_duplicate_log_is_ignored(svc):
    client = TestClient(create_app(svc))
    first = client.post("/email/log", json={"message_id": "m1"}).json()
    calls = svc.fake_gmail.calls
    again = client.post(
        "/email/log", json={"message_id": "m1", "template": "Other", "company": "X"}
    ).json()
    assert again["duplicate"] and again["company"] == "Soundwave" and again["template"] is None
    assert again["sent_at"] == first["sent_at"]
    assert svc.fake_gmail.calls == calls  # not fetched again
    assert svc.conn.execute("SELECT COUNT(*) FROM sent_emails").fetchone()[0] == 1
    assert len(svc.fake_sheets.cells["Cold Outreach"]) == 1


def test_a_failed_sheet_append_is_retried_on_the_next_log(svc):
    from jobsearch.sent_emails import log_sent

    real = svc.tabs.put_outreach
    svc.tabs.put_outreach = lambda address, cells: (_ for _ in ()).throw(
        RuntimeError("sheets down")
    )
    assert not log_sent(svc, "m1")["in_sheet"]
    svc.tabs.put_outreach = real
    assert log_sent(svc, "m2")["in_sheet"]
    assert [
        r[1]["userEnteredValue"]["stringValue"] for r in svc.fake_sheets.cells["Cold Outreach"]
    ] == ["jane@soundwave.example", "sam.recruits@gmail.com"]


def test_templates_tab_is_created_with_an_example_and_cached(svc):
    client = TestClient(create_app(svc))
    out = client.get("/email/templates").json()
    assert svc.fake_sheets.tabs["Email Templates"][0] == TEMPLATES_HEADER
    assert [t["name"] for t in out["templates"]] == ["Cold intro"] and out["my_name"]
    assert "{company}" in out["templates"][0]["body"] and out["templates"][0]["kind"] == "first"

    svc.fake_sheets.tabs["Email Templates"] += [
        [
            "Nudge",
            "Follow-up",
            "Following up: {role}",
            "Hi {first_name},\nJust checking in.\n{my_name}",
        ],
        ["", "first", "no name", "skipped"],
        ["Empty", "first", "", ""],
    ]
    reads = svc.fake_sheets.reads
    assert len(client.get("/email/templates").json()["templates"]) == 1  # cached for 5 minutes
    assert svc.fake_sheets.reads == reads
    svc.tabs._cache.clear()
    names = {t["name"]: t for t in client.get("/email/templates").json()["templates"]}
    assert set(names) == {"Cold intro", "Nudge"}
    assert names["Nudge"]["kind"] == "follow-up" and names["Nudge"]["body"].count("\n") == 2


def test_followups_due_without_a_reply(svc):
    from jobsearch.sent_emails import log_sent

    log_sent(svc, "m1")  # Soundwave, sent 20-Oct, due 27-Oct
    log_sent(svc, "m2")  # Sam, personal address
    log_sent(svc, "m3", "Sesame", "Pat")
    assert due_followups(svc.conn, now="2026-10-26T00:00:00+00:00") == []
    assert {r["message_id"] for r in due_followups(svc.conn, now="2026-10-28T00:00:00+00:00")} == {
        "m1",
        "m2",
        "m3",
    }

    # Soundwave (an application) got an email after it: no follow-up.
    apply_email(
        svc.conn,
        "r1",
        "interview",
        "Soundwave",
        None,
        "jane@soundwave.example",
        "Re: hello",
        "2026-10-22T00:00:00+00:00",
        app_id=app_id(svc, "Soundwave"),
    )
    # Pat: the user sent the follow-up, which is now the one waiting (due 3-Nov).
    svc.fake_gmail.data["m4"] = sent_msg(
        "m4", "pat@gmail.com", "Following up", when="2026-10-27T09:00:00+00:00", thread="t-m3"
    )
    log_sent(svc, "m4", "Sesame", "Pat", "Nudge")
    due = due_followups(svc.conn, now="2026-10-28T00:00:00+00:00")
    assert [r["message_id"] for r in due] == ["m2"]

    lines = followup_lines(due, now="2026-10-28T00:00:00+00:00")
    assert lines[0].startswith(":hourglass: *Follow up* · 1 email ")
    assert "Sam · sent 7 days ago" in lines[1] and "#all/m2|email>" in lines[1]
    assert followup_text(svc.conn, now="2026-10-26T00:00:00+00:00") is None

    # Sam answered in the thread: Gmail says so, and the reminder goes.
    assert "m2" in followup_text(
        svc.conn, now="2026-10-28T00:00:00+00:00", gmail=lambda: svc.fake_gmail
    )
    svc.fake_gmail.data["r2"] = sent_msg(
        "r2", "me@example.com", "Re: Backend", labels=("INBOX",), thread="t-m2"
    )
    assert (
        followup_text(svc.conn, now="2026-10-28T00:00:00+00:00", gmail=lambda: svc.fake_gmail)
        is None
    )


def test_the_local_llm_matches_each_sent_email_to_a_template_and_the_counts_go_beside_it(svc):
    from jobsearch.sent_emails import log_sent, refresh_replies, template_stats
    from jobsearch.sheet_tabs import STATS_HEADER

    svc.fake_sheets.tabs["Email Templates"] = [
        TEMPLATES_HEADER,
        [
            "Not another job application",
            "first",
            "Not another job application",
            "Hey {companyName} team,\nthree points",
        ],
        ["Nudge", "follow-up", "Following up", "Hi {first_name}, just checking in."],
        ["Unused", "first", "Hello", "Hello {company}"],
    ]
    svc.fake_sheets.ids["Email Templates"] = 50
    g, llm = svc.fake_gmail.data, svc.fake_llm
    g["m1"]["payload"] = sent_msg(
        "m1", "jane@soundwave.example", "x", body="Hey Soundwave team, three points"
    )["payload"]
    g["m2"]["payload"] = sent_msg("m2", "sam@vapi.example", "x", body="Hi Sam, just checking in.")[
        "payload"
    ]
    g["m5"] = sent_msg(
        "m5",
        "lee@retell.example",
        "Not another job application",
        when="2099-01-01T00:00:00+00:00",
        body="Hey Retell team, three points",
    )
    llm.answers = {
        "Hey Soundwave": {"template": "Not another job application", "score": 92},
        "Hi Sam": {"template": "Nudge", "score": 88},
        "Hey Retell": {"template": "Not another job application", "score": 40},
    }  # unsure

    # what was sent wins
    assert log_sent(svc, "m1", template="Nudge")["template"] == "Not another job application"
    assert "Hey {companyName} team" in llm.prompts[0] and "Hey Soundwave team" in llm.prompts[0]
    log_sent(svc, "m2")
    # unsure: the pick stays
    assert log_sent(svc, "m5", template="Not another job application")["template_source"] == "popup"
    log_sent(svc, "m3", "Sesame", "Pat")  # matches none
    rows = {
        r["message_id"]: (r["template"], r["template_source"], r["template_score"])
        for r in svc.conn.execute("SELECT * FROM sent_emails")
    }
    assert rows == {
        "m1": ("Not another job application", "llm", 92),
        "m2": ("Nudge", "llm", 88),
        "m5": ("Not another job application", "popup", 40),
        "m3": (None, "llm", 90),
    }

    # Soundwave answers; Sam doesn't (past the follow-up date: ghosted); Retell's isn't due yet.
    g["r1"] = sent_msg("r1", "me@example.com", "Re: hi", labels=("INBOX",), thread="t-m1")
    refresh_replies(svc)
    stats = template_stats(svc.conn)
    assert stats["Not another job application"] == {
        "template": "Not another job application",
        "sent": 2,
        "responded": 1,
        "ghosted": 0,
        "waiting": 1,
        "companies": 2,
    }
    assert (stats["Nudge"]["sent"], stats["Nudge"]["ghosted"]) == (1, 1)
    assert stats["(no template)"]["sent"] == 1

    tab = svc.fake_sheets.tabs["Email Templates"]
    assert tab[0][:4] == TEMPLATES_HEADER and tab[0][4:] == STATS_HEADER  # A-D untouched
    assert (
        tab[1][4:] == [2, 2, 1, 0, "50%"]  # sent, companies, responded, ghosted, rate
        and tab[2][4:] == [1, 1, 0, 1, "0%"]
        and tab[3][4:] == [0, 0, 0, 0, ""]
    )
    assert tab[1][3] == "Hey {companyName} team,\nthree points"


def test_logging_still_works_when_the_local_llm_is_down(svc):
    from jobsearch.sent_emails import log_sent

    svc.fake_llm.json = lambda *a: (_ for _ in ()).throw(ConnectionError("ollama not running"))
    out = log_sent(svc, "m1", template="Cold intro")
    assert out["logged"] and (out["template"], out["template_source"]) == ("Cold intro", "popup")


def test_a_cold_outreach_tab_with_the_old_layout_is_rewritten(svc):
    from jobsearch.sent_emails import log_sent

    old = [
        "Company",
        "Email",
        "Link",
        "First interacted",
        "Last interacted",
        "Receiver responded?",
        "Interaction 1 link",
    ]
    svc.fake_sheets.tabs["Cold Outreach"], svc.fake_sheets.ids["Cold Outreach"] = [old], 60
    svc.fake_sheets.cells["Cold Outreach"] = [[{"userEnteredValue": {"stringValue": "Stale"}}]]
    log_sent(svc, "m1")
    assert svc.fake_sheets.tabs["Cold Outreach"] == [OUTREACH_HEADER]
    assert [
        r[1]["userEnteredValue"]["stringValue"] for r in svc.fake_sheets.cells["Cold Outreach"]
    ] == ["jane@soundwave.example"]


# -- Backdoor AI ------------------------------------------------------------------


def test_backdoor_is_told_apart_by_the_gmail_api_project_that_sent_it():
    from jobsearch.sent_emails import api_project, is_backdoor

    gmail_app = "by 2002:a05:6a20:1234 with SMTP id abc; Mon, 2 Nov 2026 16:27:06 +0530"
    assert api_project([BACKDOOR_RECEIVED, BACKDOOR_RECEIVED]) == "511566560828"
    assert is_backdoor([BACKDOOR_RECEIVED], ["511566560828"])
    # sent from Gmail itself: no Received header at all
    assert not is_backdoor([], ["511566560828"])
    assert not is_backdoor([gmail_app], ["511566560828"])
    other = BACKDOOR_RECEIVED.replace("511566560828", "999")  # some other app sending as you
    assert api_project([other]) == "999" and not is_backdoor([other], ["511566560828"])


def test_backdoor_emails_are_picked_up_from_sent_once_without_matching_a_template(svc):
    from jobsearch.sent_emails import import_backdoor, log_sent

    svc.fake_gmail.data.update(
        {
            "b1": sent_msg(
                "b1",
                "alex@noveum.example",
                "engineering at Noveum",
                when="2026-11-03T19:34:56+00:00",
                received=[BACKDOOR_RECEIVED, BACKDOOR_RECEIVED],
                body="NovaSynth caught my eye.",
            ),
            "b2": sent_msg(
                "b2",
                "jane@soundwave.example",
                "voice agents at Soundwave",
                when="2026-11-03T20:00:00+00:00",
                received=[BACKDOOR_RECEIVED],
            ),
        }
    )
    db.set_state(
        svc.conn,
        "backdoor_after",
        str(int(datetime.fromisoformat("2026-10-01T00:00:00+00:00").timestamp())),
    )
    log_sent(svc, "m1")  # you wrote to Jane first, and logged it with the click

    assert import_backdoor(svc) == 2  # m2, m3 are yours and not logged: left alone
    assert svc.fake_llm.prompts == [
        p for p in svc.fake_llm.prompts if "NovaSynth" not in p
    ]  # Qwen never saw Backdoor's
    rows = {r["message_id"]: dict(r) for r in svc.conn.execute("SELECT * FROM sent_emails")}
    assert set(rows) == {"m1", "b1", "b2"}
    assert (rows["b1"]["sender"], rows["b1"]["template"], rows["b1"]["template_source"]) == (
        "backdoor",
        "Backdoor AI",
        "backdoor",
    )
    assert rows["m1"]["sender"] == "me"
    assert rows["b1"]["company"] == "Noveum"

    sent_by = {
        r[1]["userEnteredValue"]["stringValue"]: r[4]["userEnteredValue"]["stringValue"]
        for r in svc.fake_sheets.cells["Cold Outreach"]
    }
    assert sent_by == {"jane@soundwave.example": "Both", "alex@noveum.example": "Backdoor"}

    # The next poll starts after the newest one and logs nothing again.
    assert db.get_state(svc.conn, "backdoor_after") == str(
        int(datetime.fromisoformat("2026-11-03T20:00:00+00:00").timestamp())
    )
    assert import_backdoor(svc) == 0
    assert svc.conn.execute("SELECT COUNT(*) FROM sent_emails").fetchone()[0] == 3


def test_backdoor_gets_its_own_row_in_email_templates_for_the_ab_counts(svc):
    from jobsearch.sent_emails import import_backdoor

    svc.tabs.templates()  # the tab exists, with the example template
    svc.fake_gmail.data["b1"] = sent_msg(
        "b1",
        "alex@noveum.example",
        "engineering at Noveum",
        when="2026-10-01T19:34:56+00:00",
        received=[BACKDOOR_RECEIVED],
    )
    db.set_state(svc.conn, "backdoor_after", "0")
    import_backdoor(svc)
    import_backdoor(svc)
    tab = svc.fake_sheets.tabs["Email Templates"]
    backdoor_rows = [r for r in tab if r and r[0] == "Backdoor AI"]
    assert len(backdoor_rows) == 1  # added once
    assert backdoor_rows[0][:2] == ["Backdoor AI", "backdoor (no fixed text)"]
    assert backdoor_rows[0][4:] == [
        1,
        1,
        0,
        1,
        "0%",
    ]  # sent, companies, responded, ghosted (no reply by 8-Oct), rate
    svc.tabs._cache.clear()
    assert [t["name"] for t in svc.tabs.templates()] == [
        "Cold intro"
    ]  # never offered in Gmail or matched


def test_backdoor_import_can_be_turned_off(svc):
    from jobsearch.sent_emails import import_backdoor

    svc.cfg.raw["backdoor"] = {"enabled": False}
    svc.fake_gmail.data["b1"] = sent_msg(
        "b1", "x@noveum.example", "hi", received=[BACKDOOR_RECEIVED]
    )
    assert import_backdoor(svc) == 0
    assert not getattr(svc.fake_gmail, "lists", [])  # Gmail isn't even asked


def test_the_companies_count_counts_a_company_once_however_many_people_were_emailed():
    from jobsearch.sent_emails import company_key

    same = {
        company_key("Sesame", "ana@gmail.com"),
        company_key(" sesame ", "raj@gmail.com"),
        company_key(None, "pat@sesame.com"),
        company_key("", "kim@sesame.com"),
    }
    assert same == {"sesame"}
    # a personal address with no company is its own
    assert company_key(None, "x@gmail.com") == "x@gmail.com"

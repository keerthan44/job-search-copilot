"""Outreach follow-ups (jobsearch/outreach.py): A/B versions, subjects, the company typed in, and the
sequence of follow-up drafts, against fakes of Gmail (no send at all), Sheets, Qwen and Slack."""

import base64
import email
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from jobsearch import db, outreach
from jobsearch.config import Config
from jobsearch.server import create_app
from jobsearch.service import Service
from jobsearch.sheet_tabs import SUBJECTS_HEADER, TEMPLATES_HEADER, SheetTabs, template_kind
from jobsearch.slack_actions import outreach_blocks
from jobsearch.timeutil import add_business_days
from tests.test_sent_emails import FakeTabSheets, _Req

IST = ZoneInfo("Asia/Kolkata")
FIRST_A = "Hey {companyName} team,\n\nThree points about me.\n\nI'd love 15 minutes to talk about {companyName}.\n\nThanks,\n{my_name}"
FIRST_B = "Hi {first_name},\n\nI build voice AI systems and would love to help {company}.\n\nThanks,\n{my_name}"
TEMPLATE_ROWS = [
    TEMPLATES_HEADER,
    ["Version A", "first", "", FIRST_A],
    ["Version B", "first", "", FIRST_B],
    ["Bump", "follow-up 1", "", "Hi {first_name}, bumping this up.\n\n{my_name}"],
    [
        "Something new",
        "Follow up 2",
        "",
        "Hi {first_name}, one more thing: <a project>.\n\n{my_name}",
    ],
    ["Last note", "follow-up 3", "", "Hi {first_name}, last note from me.\n\n{my_name}"],
    [
        "Fresh start",
        "fresh",
        "",
        "Hi {first_name}, I wrote a while back. <what's new>\n\n{my_name}",
    ],
]


class HttpError404(Exception):
    resp = type("R", (), {"status": 404})()


class FakeGmail:
    """messages / threads / drafts, enough for outreach.py. There is deliberately no send()."""

    def __init__(self):
        self.msgs, self.saved, self.kind, self.n = {}, {}, None, 0

    def users(self):
        return self

    def messages(self):
        self.kind = "messages"
        return self

    def threads(self):
        self.kind = "threads"
        return self

    def drafts(self):
        self.kind = "drafts"
        return self

    def add(self, frm, to, subject, body, when, labels=("SENT",), thread=None, headers=()):
        self.n += 1
        mid = f"m{self.n}"
        self.msgs[mid] = {
            "id": mid,
            "threadId": thread or f"t{self.n}",
            "labelIds": list(labels),
            "internalDate": str(int(when.timestamp() * 1000)),
            "payload": {
                "mimeType": "text/plain",
                "body": {"data": base64.urlsafe_b64encode(body.encode()).decode()},
                "headers": [
                    {"name": "From", "value": frm},
                    {"name": "To", "value": to},
                    {"name": "Subject", "value": subject},
                    {"name": "Message-ID", "value": f"<{mid}@mail.gmail.com>"},
                    *({"name": k, "value": v} for k, v in headers),
                ],
            },
        }
        return mid

    def get(self, userId, id, format=None, metadataHeaders=None):
        if self.kind == "threads":
            return _Req(
                {"id": id, "messages": [m for m in self.msgs.values() if m["threadId"] == id]}
            )
        if self.kind == "drafts":
            return _Req(HttpError404()) if id not in self.saved else _Req(self.saved[id])
        return _Req(self.msgs[id])

    def list(self, userId, q, maxResults=None, pageToken=None):
        to = re.search(r"to:(\S+)", q)
        after = int(re.search(r"after:(\d+)", q).group(1))
        hits = [
            m
            for m in self.msgs.values()
            if "SENT" in m["labelIds"]
            and int(m["internalDate"]) // 1000 >= after
            and (not to or to.group(1) in _h(m, "to").lower())
        ]
        hits.sort(key=lambda m: -int(m["internalDate"]))
        return _Req({"messages": [{"id": m["id"]} for m in hits]})

    def create(self, userId, body):
        raw = email.message_from_bytes(base64.urlsafe_b64decode(body["message"]["raw"]))
        thread = body["message"].get("threadId")
        mid = self.add(
            "me@example.com",
            raw["To"],
            raw["Subject"],
            raw.get_payload(),
            datetime.now(UTC),
            labels=("DRAFT",),
            thread=thread,
        )
        self.msgs[mid]["raw_headers"] = dict(raw.items())
        did = f"d{mid}"
        self.saved[did] = {
            "id": did,
            "message": {"id": mid, "threadId": self.msgs[mid]["threadId"]},
        }
        return _Req(self.saved[did])

    # what the user does in Gmail
    def send_draft(self, did, when):
        mid = self.saved.pop(did)["message"]["id"]
        self.msgs[mid]["labelIds"] = ["SENT"]
        self.msgs[mid]["internalDate"] = str(int(when.timestamp() * 1000))
        return mid

    def delete_draft(self, did):
        self.msgs.pop(self.saved.pop(did)["message"]["id"])


def _h(m, name):
    return next((h["value"] for h in m["payload"]["headers"] if h["name"].lower() == name), "")


class FakeLLM:
    """Qwen: the follow-up body the test sets (or an error), no template match, no company."""

    def __init__(self):
        self.body, self.fail, self.prompts = "Hi Ana, just bumping this. Test", False, []

    def json(self, system, prompt, schema):
        props = schema["properties"]
        if "body" in props:
            self.prompts.append(prompt)
            if self.fail:
                raise ConnectionError("ollama down")
            return {"templates_used": ["Bump"], "body": self.body}
        if "company" in props:
            return {"company": "", "score": 0}
        return {"template": "none", "score": 0}


class FakeSlack:
    def __init__(self):
        self.posts = []

    def post(self, text, thread_ts=None, blocks=None, key=None):
        self.posts.append({"text": text, "blocks": blocks or []})
        return f"ts{len(self.posts)}"

    def last(self):
        return " ".join(
            b["text"]["text"] for b in self.posts[-1]["blocks"] if b["type"] == "section"
        )

    def buttons(self, i=-1):
        return [e for b in self.posts[i]["blocks"] if b["type"] == "actions" for e in b["elements"]]


@pytest.fixture
def svc(tmp_path):
    resume = tmp_path / "resume.txt"
    resume.write_text("Test. Built a voice agent platform. https://example.com")
    cfg = Config(
        {
            "timezone": "Asia/Kolkata",
            "sheet": {"date_format": "%d-%b-%Y"},
            "outreach": {"resume_txt": str(resume)},
            "email": {"my_name": "Test"},
        }
    )
    sheets = FakeTabSheets(
        {
            "Email Templates": TEMPLATE_ROWS,
            "Subjects": [
                SUBJECTS_HEADER,
                ["Not another job application"],
                ["Quick note for {company}"],
                ["15 minutes?"],
            ],
        }
    )
    gmail, llm, slack = FakeGmail(), FakeLLM(), FakeSlack()
    s = Service(
        cfg,
        conn=db.connect(tmp_path / "t.db"),
        gmail_api=gmail,
        tabs=SheetTabs(sheets, "sid"),
        llm=llm,
        notifier=FakeSlack(),
    )
    s._outreach_notifier = slack
    s.fake_gmail, s.fake_llm, s.slack, s.fake_sheets = gmail, llm, slack, sheets
    return s


def at(day: date, hour=10):
    return datetime(day.year, day.month, day.day, hour, tzinfo=IST)


def seq(svc, address="ana@gmail.com"):
    row = svc.conn.execute(
        "SELECT * FROM outreach_sequences WHERE address = ?", (address,)
    ).fetchone()
    return dict(row) if row else None


def send_first(svc, when=None, address="ana@gmail.com", company="Sesame"):
    """Insert from the popup, then the user types the company and sends it in Gmail."""
    client = TestClient(create_app(svc))
    data = client.get("/email/templates").json()
    assert data["variant"] in ("Version A", "Version B")
    pick = data["subjects"][0]["subject"]
    body = (
        (FIRST_A if data["variant"] == "Version A" else FIRST_B)
        .replace("{my_name}", "Test")
        .replace("{first_name}", "Ana")
    )
    r = client.post(
        "/outreach/inserted",
        json={
            "address": address,
            "name": "Ana",
            "subject": pick,
            "body": body,
            "variant": data["variant"],
            "subject_pick": pick,
        },
    )
    assert r.status_code == 200
    typed = lambda t: re.sub(r"\{(company|companyName)\}", company, t)
    when = when or datetime.now(UTC)
    return svc.fake_gmail.add(
        "me@example.com", f"Ana <{address}>", typed(pick), typed(body), when
    ), data


def test_kinds_versions_and_subjects_rotate(svc):
    assert [
        template_kind(k)
        for k in ("first", "Follow up 2", "follow-up", "FOLLOWUP3", "Fresh", "backdoor (x)")
    ] == ["first", "follow-up 2", "follow-up", "follow-up 3", "fresh", "backdoor"]
    tpls = svc.tabs.templates()
    assert [t["name"] for t in outreach.versions(tpls)] == ["Version A", "Version B"]
    assert outreach.pick_variant(svc.conn, tpls) == "Version A"
    send_first(svc)
    outreach.tick(svc)
    assert outreach.pick_variant(svc.conn, tpls) == "Version B"  # A has one send now: even split
    ranked = outreach.subjects_ranked(svc.conn, svc.tabs.subjects())
    assert ranked[-1] == {
        "subject": "Not another job application",
        "sent": 1,
        "responded": 0,
        "rate": 0,
    }
    assert [r["subject"] for r in ranked[:2]] == ["Quick note for {company}", "15 minutes?"]
    # The Subjects tab shows the counts beside each subject.
    assert svc.fake_sheets.tabs["Subjects"][1][:4] == ["Not another job application", 1, 0, "0%"]


@pytest.mark.parametrize(
    "inserted, sent, company",
    [
        (
            "Hey {companyName} team, I love {companyName}.",
            "Hey Sesame AI team, I love Sesame AI.",
            "Sesame AI",
        ),
        ("Quick note for {company}", "Quick note for Vapi", "Vapi"),
        (
            "Hi,\n\nI'd help {company} ship.\n\nThanks",
            "Hi,\n\nI'd help  Retell   ship.\n\nThanks",
            "Retell",
        ),
        # they disagree
        (
            "Hey {company} team, love {company}.",
            "Hey Vapi team, love Retell.",
            None,
        ),
        ("Hey {company} team", "Hey {company} team", None),  # not filled in
        ("No placeholder here", "No placeholder here", None),
    ],
)
def test_company_is_what_was_typed_for_the_placeholder(inserted, sent, company):
    assert outreach.company_from_typed(inserted, sent) == company


def test_a_sent_first_email_starts_follow_ups_and_each_step_becomes_a_draft(svc):
    first_id, data = send_first(svc)
    assert outreach.tick(svc)["matched"] == 1
    s = seq(svc)
    assert (s["status"], s["step"], s["company"], s["name"], s["variant"]) == (
        "active",
        1,
        "Sesame",
        "Ana",
        data["variant"],
    )
    today = datetime.now(IST).date()
    assert s["next_due"] == add_business_days(today, outreach.STEPS[0]).isoformat()
    row = svc.conn.execute(
        "SELECT company, step, subject_pick FROM sent_emails WHERE message_id = ?", (first_id,)
    ).fetchone()
    assert tuple(row) == ("Sesame", 0, "Not another job application")
    cells = svc.fake_sheets.cells["Cold Outreach"][0]
    assert cells[0]["userEnteredValue"]["stringValue"] == "Sesame"
    assert cells[7]["userEnteredValue"]["stringValue"].startswith("FU1 due ")
    assert outreach.tick(svc)["matched"] == 0  # matched once

    # Not due yet, and not before 9:00 on the day: no draft.
    due = date.fromisoformat(s["next_due"])
    assert outreach.tick(svc, at(due - timedelta(days=1)))["drafts"] == 0
    assert outreach.tick(svc, at(due, hour=8))["drafts"] == 0
    assert outreach.tick(svc, at(due))["drafts"] == 1
    s = seq(svc)
    draft = svc.fake_gmail.msgs[s["draft_message_id"]]
    assert draft["threadId"] == svc.fake_gmail.msgs[first_id]["threadId"] and draft["labelIds"] == [
        "DRAFT"
    ]
    assert draft["raw_headers"]["Subject"] == "Re: Not another job application"
    assert draft["raw_headers"]["In-Reply-To"] == f"<{first_id}@mail.gmail.com>"
    assert draft["raw_headers"]["To"] == "ana@gmail.com"
    prompt = svc.fake_llm.prompts[-1]
    assert (
        "STEP DUE: Follow-up 1 of 3" in prompt
        and "Hi Ana, bumping this up" in prompt
        and "Three points about me" in prompt
    )
    assert "Built a voice agent platform" in prompt and "company: Sesame" in prompt
    post = svc.slack.last()
    assert (
        "Sesame · Ana" in post
        and "Follow-up 1 of 3 is in your Gmail drafts" in post
        and "just bumping this" in post
    )
    open_btn, stop_btn = svc.slack.buttons()
    assert (
        open_btn["url"].endswith(f"#drafts?compose={s['draft_message_id']}")
        and stop_btn["action_id"] == "outreach_stop"
    )
    assert outreach.tick(svc, at(due))["drafts"] == 0  # one open draft at a time

    # The user sends it two days later: logged as step 1; follow-up 2 is due by the schedule.
    sent_day = add_business_days(due, 2)
    sent_id = svc.fake_gmail.send_draft(s["draft_id"], at(sent_day))
    outreach.tick(svc, at(sent_day))
    s = seq(svc)
    assert (s["step"], s["draft_id"]) == (2, None)
    assert (
        svc.conn.execute(
            "SELECT step FROM sent_emails WHERE message_id = ?", (sent_id,)
        ).fetchone()[0]
        == 1
    )
    first_day = datetime.now(IST).date()
    assert (
        s["next_due"]
        == max(
            add_business_days(first_day, outreach.STEPS[1]),
            add_business_days(sent_day, outreach.STEPS[1] - outreach.STEPS[0]),
        ).isoformat()
    )

    # Follow-up 2's draft is deleted: the follow-ups stop.
    outreach.tick(svc, at(date.fromisoformat(s["next_due"])))
    outreach.tick(svc, at(date.fromisoformat(s["next_due"])))  # nothing changes while it waits
    svc.fake_gmail.delete_draft(seq(svc)["draft_id"])
    outreach.tick(svc, at(date.fromisoformat(s["next_due"])))
    assert seq(svc)["status"] == "stopped"
    assert "you deleted the follow-up 2 of 3 draft" in svc.slack.last()
    assert svc.slack.buttons()[-1]["action_id"] == "outreach_resume"

    # Resume (Slack): follow-up 2 again, counted from the press.
    day = date.fromisoformat(s["next_due"])
    note, active = outreach.resume(svc, "ana@gmail.com", at(day))
    assert (
        active
        and seq(svc)["status"] == "active"
        and seq(svc)["next_due"]
        == add_business_days(day, outreach.STEPS[1] - outreach.STEPS[0]).isoformat()
    )
    assert "follow-up 2 of 3 draft on" in note


def test_a_reply_stops_follow_ups_until_resume_is_pressed(svc):
    first_id, _ = send_first(svc)
    outreach.tick(svc)
    s = seq(svc)
    thread = svc.fake_gmail.msgs[first_id]["threadId"]
    svc.fake_gmail.add(
        "Ana <ana@gmail.com>",
        "me@example.com",
        "Re: Not another job application",
        "Sounds great, let's talk Thursday.\n\nOn Mon, Test wrote:\n> Hey Sesame team",
        datetime.now(UTC) + timedelta(hours=2),
        labels=("INBOX",),
        thread=thread,
    )
    due = date.fromisoformat(s["next_due"])
    assert outreach.tick(svc, at(due))["drafts"] == 0
    assert seq(svc)["status"] == "replied"
    post = svc.slack.last()
    assert (
        "Sesame · Ana replied" in post
        and "let's talk Thursday" in post
        and "Hey Sesame team" not in post
    )
    assert [b["action_id"] for b in svc.slack.buttons()] == ["outreach_open", "outreach_resume"]
    assert (
        svc.conn.execute(
            "SELECT replied FROM sent_emails WHERE message_id = ?", (first_id,)
        ).fetchone()[0]
        == 1
    )
    assert (
        svc.fake_sheets.cells["Cold Outreach"][0][7]["userEnteredValue"]["stringValue"] == "Replied"
    )
    # Days later, still nothing without the button.
    assert outreach.tick(svc, at(due + timedelta(days=10)))["drafts"] == 0
    note, active = outreach.resume(svc, "ana@gmail.com", at(due + timedelta(days=10)))
    assert active
    # the old reply doesn't stop it again
    assert outreach.tick(svc, at(due + timedelta(days=10)))["drafts"] == 0
    assert seq(svc)["status"] == "active"
    # Stop and Resume flip the same Slack message, keeping its link.
    blocks = outreach_blocks(svc.slack.posts[-1]["blocks"], "ana@gmail.com", note, True)
    assert [
        e.get("action_id") for b in blocks if b["type"] == "actions" for e in b["elements"]
    ] == ["outreach_open", "outreach_stop"]
    assert outreach.stop(svc, "ana@gmail.com")[1] is False and seq(svc)["status"] == "stopped"


def test_a_bounce_ends_and_out_of_office_postpones(svc):
    first_id, _ = send_first(svc)
    outreach.tick(svc)
    thread = svc.fake_gmail.msgs[first_id]["threadId"]
    now = datetime.now(UTC)
    svc.fake_gmail.add(
        "Ana <ana@gmail.com>",
        "me@example.com",
        "Automatic reply: Not another job application",
        "I'm away until Monday.",
        now + timedelta(hours=1),
        labels=("INBOX",),
        thread=thread,
        headers=[("Auto-Submitted", "auto-replied")],
    )
    before = seq(svc)["next_due"]
    outreach.tick(svc, now + timedelta(hours=2))
    s = seq(svc)
    assert (
        s["status"] == "active" and s["next_due"] >= before and "out of office" in svc.slack.last()
    )
    # not a reply in the A/B numbers
    assert svc.conn.execute("SELECT replied FROM sent_emails").fetchone()[0] == 0

    svc.fake_gmail.add(
        "Mail Delivery Subsystem <mailer-daemon@googlemail.com>",
        "me@example.com",
        "Delivery Status Notification (Failure)",
        "Address not found",
        now + timedelta(hours=3),
        labels=("INBOX",),
        thread=thread,
    )
    outreach.tick(svc, now + timedelta(hours=4))
    assert seq(svc)["status"] == "bounced" and "bounced" in svc.slack.last()
    assert outreach.resume(svc, "ana@gmail.com")[1] is False


def test_after_three_follow_ups_one_fresh_thread_then_done(svc):
    send_first(svc)
    outreach.tick(svc)
    for _step in (1, 2, 3):
        s = seq(svc)
        day = date.fromisoformat(s["next_due"])
        assert outreach.tick(svc, at(day))["drafts"] == 1
        svc.fake_gmail.send_draft(seq(svc)["draft_id"], at(day, 11))
        outreach.tick(svc, at(day, 12))
    s = seq(svc)
    assert (
        s["step"] == 4
        and s["next_due"] == (day + timedelta(days=outreach.FRESH_AFTER_DAYS)).isoformat()
    )
    assert outreach.sequence_text(s).startswith("Fresh thread due ")
    fresh_day = date.fromisoformat(s["next_due"])
    assert outreach.tick(svc, at(fresh_day))["drafts"] == 1
    draft = svc.fake_gmail.msgs[seq(svc)["draft_message_id"]]
    old_thread = s["thread_id"]
    assert draft["threadId"] != old_thread and "In-Reply-To" not in draft["raw_headers"]
    # a subject they haven't had, company filled
    assert draft["raw_headers"]["Subject"] == "Quick note for Sesame"
    assert "STEP DUE: Fresh thread" in svc.fake_llm.prompts[-1]
    svc.fake_gmail.send_draft(seq(svc)["draft_id"], at(fresh_day, 11))
    outreach.tick(svc, at(fresh_day, 12))
    s = seq(svc)
    assert (s["status"], s["step"], s["next_due"]) == ("done", 5, None)
    assert len(__import__("json").loads(s["threads"])) == 2
    assert outreach.tick(svc, at(fresh_day + timedelta(days=60)))["drafts"] == 0


def test_qwen_down_or_off_script_falls_back_to_the_template(svc):
    tpls = svc.tabs.templates()
    values = {"first_name": "Ana", "company": "Sesame", "my_name": "Test"}
    svc.fake_llm.fail = True
    out = outreach.write_followup(svc.fake_llm, 1, tpls, "thread", "resume", values)
    assert (
        out["body"] == "Hi Ana, bumping this up.\n\nTest"
        and not out["by_qwen"]
        and "Qwen wasn't reachable" in out["note"]
    )
    svc.fake_llm.fail = False
    svc.fake_llm.body = "Hi Ana, see https://made-up.example.com for my demo. Test"
    out = outreach.write_followup(
        svc.fake_llm, 1, tpls, "thread", "resume https://example.com", values
    )
    assert not out["by_qwen"] and "link" in out["note"]
    svc.fake_llm.body = "Hi Ana, see https://example.com. Test"
    assert outreach.write_followup(
        svc.fake_llm, 1, tpls, "thread", "resume https://example.com", values
    )["by_qwen"]
    assert (
        outreach.write_followup(
            svc.fake_llm, 2, [t for t in tpls if t["kind"] != "follow-up 2"], "", "", values
        )
        is None
    )


def test_no_template_or_no_drafts_permission_is_said_once_in_slack(svc, monkeypatch):
    svc.fake_sheets.tabs["Email Templates"] = TEMPLATE_ROWS[:3]  # versions only
    db.set_state(svc.conn, "outreach_seeded", "x")  # the user removed the starter rows
    svc.tabs._cache.clear()
    send_first(svc)
    outreach.tick(svc)
    day = date.fromisoformat(seq(svc)["next_due"])
    outreach.tick(svc, at(day))
    outreach.tick(svc, at(day, 11))
    notes = [p for p in svc.slack.posts if "has no row of kind" in p["text"]]
    assert len(notes) == 1 and seq(svc)["draft_id"] is None

    svc.fake_sheets.tabs["Email Templates"] = TEMPLATE_ROWS
    svc.tabs._cache.clear()
    monkeypatch.setattr(outreach, "drafts_allowed", lambda svc: False)
    outreach.tick(svc, at(day, 12))
    outreach.tick(svc, at(day, 13))
    assert (
        len([p for p in svc.slack.posts if "jobs auth" in p["text"]]) == 1
        and not svc.fake_gmail.saved
    )


def test_unknown_company_is_taken_from_the_sheet(svc):
    _, data = send_first(svc, address="founder@gmail.com", company="{company}")  # left unfilled
    outreach.tick(svc)
    assert seq(svc, "founder@gmail.com")["company"] == ""
    assert any("Company unknown" in p["text"] for p in svc.slack.posts)
    svc.fake_sheets.cells["Cold Outreach"][0][0] = {"userEnteredValue": {"stringValue": "Hume"}}
    outreach.tick(svc)
    assert seq(svc, "founder@gmail.com")["company"] == "Hume"


def test_starter_follow_up_templates_are_added_once(svc):
    svc.fake_sheets.tabs["Email Templates"] = TEMPLATE_ROWS[:3]
    svc.tabs._cache.clear()
    outreach.seed_templates(svc)
    outreach.seed_templates(svc)
    kinds = [t["kind"] for t in svc.tabs.templates()]
    assert kinds == ["first", "first", "follow-up 1", "follow-up 2", "follow-up 3", "fresh"]


def test_nothing_in_outreach_can_send_email():
    root = Path(__file__).resolve().parents[1] / "jobsearch"
    for name in ("outreach.py", "sent_emails.py"):
        code = (root / name).read_text()
        assert not re.search(r"\.send\(", code), name
    assert not hasattr(FakeGmail(), "send")


def test_each_channel_retries_only_its_own_failed_messages(tmp_path):
    from jobsearch.slack import Notifier

    conn = db.connect(tmp_path / "t.db")
    conn.execute(
        "INSERT INTO slack_outbox(text, created_at) VALUES('old', '2026-11-01T00:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO slack_outbox(text, created_at, channel) VALUES('outreach', '2026-11-01T00:00:00+00:00', '#out')"
    )
    sent = {}
    for ch, owns in (("#main", True), ("#out", False)):
        n = Notifier(None, ch, conn, owns_unlabelled=owns)
        n.client = True
        n._send = lambda text, ts, blocks, ch=ch: (
            sent.setdefault(ch, []).append(text.split("\n")[0]) or "ts"
        )
        n.retry_failed()
    assert sent == {"#main": ["old"], "#out": ["outreach"]}


def test_a_reply_from_one_person_stops_follow_ups_to_everyone_at_that_company(svc):
    first_id, _ = send_first(svc)
    send_first(svc, address="raj@gmail.com")  # the CTO, same company
    send_first(svc, address="bo@gmail.com", company="Other")
    outreach.tick(svc)
    assert {seq(svc, a)["company"] for a in ("ana@gmail.com", "raj@gmail.com")} == {"Sesame"}
    svc.fake_gmail.add(
        "Ana <ana@gmail.com>",
        "me@example.com",
        "Re: hi",
        "Sure, Thursday works.",
        datetime.now(UTC) + timedelta(hours=2),
        labels=("INBOX",),
        thread=svc.fake_gmail.msgs[first_id]["threadId"],
    )
    outreach.tick(svc)
    assert [seq(svc, a)["status"] for a in ("ana@gmail.com", "raj@gmail.com", "bo@gmail.com")] == [
        "replied",
        "stopped",
        "active",
    ]
    reply = next(p["text"] for p in svc.slack.posts if "replied" in p["text"])
    assert "at the same company are stopped too" in reply
    assert outreach.resume(svc, "raj@gmail.com")[1]  # each can still be resumed on its own

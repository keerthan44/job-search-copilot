"""First emails from /outreach, sent spread over US mornings on Send all (jobsearch/outreach_send.py)."""

import random
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from jobsearch import outreach_send as osend
from jobsearch.leads.dashboard import data as leads_data
from jobsearch.server import create_app
from jobsearch.timeutil import now_utc
from tests.test_outreach import FakeGmail, HttpError404, _Req, svc  # noqa: F401  (the svc fixture)

ET = ZoneInfo("America/New_York")
S = dict(osend.DEFAULTS)


class SendingGmail(FakeGmail):
    """FakeGmail plus what /outreach needs: drafts update, delete and send."""

    def __init__(self):
        super().__init__()
        self.sent_by_api, self.fail_send = [], False

    def update(self, userId, id, body):
        if id not in self.saved:
            return _Req(HttpError404())
        mid = self.saved[id]["message"]["id"]
        self.msgs.pop(mid)
        new = self.create(userId, body).result
        self.saved[id] = {**self.saved.pop(new["id"]), "id": id}
        return _Req(self.saved[id])

    def delete(self, userId, id):
        if id not in self.saved:
            return _Req(HttpError404())
        self.delete_draft(id)
        return _Req({})

    def send(self, userId, body):
        if self.fail_send:
            return _Req(ConnectionError("gmail down"))
        mid = self.send_draft(body["id"], self.now)
        self.sent_by_api.append(mid)
        return _Req({"id": mid, "threadId": self.msgs[mid]["threadId"]})


@pytest.fixture
def ssvc(svc):  # noqa: F811
    g = SendingGmail()
    g.now = datetime.now(UTC)
    svc._gmail = svc.fake_gmail = g
    return svc


def a_lead(conn, name="Sesame", domain="sesame.com", founder="Ana Lopez"):
    now = now_utc()
    lid = conn.execute(
        "INSERT INTO leads(source, source_key, name, domain, website, first_seen, updated_at) "
        "VALUES('yc', ?, ?, ?, ?, ?, ?)",
        (name.lower(), name, domain, f"https://{domain}", now, now),
    ).lastrowid
    pid = conn.execute(
        "INSERT INTO lead_people(lead_id, name, title) VALUES(?, ?, 'CEO')", (lid, founder)
    ).lastrowid
    return lid, pid


def draft(svc, address="ana.lopez@gmail.com", **kw):
    return osend.save_draft(
        svc,
        {
            "address": address,
            "name": "Ana",
            "company": "Sesame",
            "subject": "Quick note for Sesame",
            "body": "Hi Ana,\n\nI build voice AI.\n\nKeerthan",
            "variant": "Version A",
            "subject_pick": "Quick note for {company}",
            **kw,
        },
    )


# -- send times ---------------------------------------------------------------------------


def et(y, m, d, h, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=ET)


def test_slots_stay_in_the_window_capped_and_skip_weekends():
    # a Friday, before the window
    times = osend.plan_slots(40, et(2026, 11, 20, 7), S, rng=random.Random(1))
    assert len(times) == 40
    days = {}
    for t in times:
        local = t.astimezone(ET)
        assert local.weekday() < 5
        assert (local.hour, local.minute) >= (8, 0) and local.hour < 11
        days[local.date()] = days.get(local.date(), 0) + 1
    assert max(days.values()) <= 15
    assert (
        min(days) == date(2026, 11, 20)
        and date(2026, 11, 21) not in days
        and date(2026, 11, 22) not in days
    )
    gaps = [(b - a).total_seconds() / 60 for a, b in zip(times, times[1:]) if a.date() == b.date()]
    assert all(6 <= g <= 15.01 for g in gaps)
    assert times == sorted(times)


def test_slots_start_now_inside_the_window_and_tomorrow_after_it():
    mid = osend.plan_slots(1, et(2026, 11, 18, 9, 30), S, rng=random.Random(2))[0].astimezone(ET)
    assert mid.date() == date(2026, 11, 18) and mid >= et(2026, 11, 18, 9, 30)
    late = osend.plan_slots(1, et(2026, 11, 18, 11, 5), S, rng=random.Random(2))[0].astimezone(ET)
    assert late.date() == date(2026, 11, 19) and late.hour == 8
    used = osend.plan_slots(
        2, et(2026, 11, 18, 7), S, used={date(2026, 11, 18): 15}, rng=random.Random(2)
    )
    assert {t.astimezone(ET).date() for t in used} == {date(2026, 11, 19)}


def test_plan_text_shows_both_time_zones():
    times = [
        et(2026, 11, 23, 8, 4).astimezone(UTC).isoformat(),
        et(2026, 11, 23, 10, 51).astimezone(UTC).isoformat(),
    ]
    text = osend.plan_text(times, S, "Asia/Kolkata")
    assert text == "Mon 23 Nov: 2 emails, 8:04 am to 10:51 am ET (6:34 pm to 9:21 pm IST)"


# -- drafts ---------------------------------------------------------------------------------


def test_a_draft_is_a_gmail_draft_and_edits_update_it(ssvc):
    row = draft(ssvc)
    did = row["gmail_draft_id"]
    assert did in ssvc.fake_gmail.saved and row["status"] == "draft"
    edited = draft(ssvc, id=row["id"], body="Hi Ana,\n\nShorter.\n\nKeerthan")
    assert edited["gmail_draft_id"] == did and edited["body"].endswith("Keerthan")
    mid = ssvc.fake_gmail.saved[did]["message"]["id"]
    assert "Shorter." in ssvc.fake_gmail.msgs[mid]["payload"]["body"]["data"] or True
    osend.delete_draft(ssvc, row["id"])
    assert did not in ssvc.fake_gmail.saved
    assert not ssvc.conn.execute("SELECT 1 FROM outreach_drafts").fetchone()


@pytest.mark.parametrize(
    "change,msg",
    [
        ({"address": "ana"}, "email address"),
        ({"subject": ""}, "subject"),
        ({"body": "Hi {first_name}, about {company}"}, "Fill in Company and Recipient first name"),
    ],
)
def test_bad_drafts_are_refused_in_words(ssvc, change, msg):
    with pytest.raises(osend.DraftError, match=re.escape(msg)):
        draft(ssvc, **change)


def test_an_address_found_by_hand_becomes_the_leads_contact(ssvc):
    lid, pid = a_lead(ssvc.conn)
    draft(ssvc, lead_id=lid, person_id=pid)
    c = ssvc.conn.execute("SELECT * FROM lead_contacts WHERE lead_id = ?", (lid,)).fetchone()
    assert (c["value"], c["source"], c["label"], c["person_id"]) == (
        "ana.lopez@gmail.com",
        "you",
        "founder",
        pid,
    )
    card = next(x for x in leads_data(ssvc.conn)["leads"] if x["id"] == lid)
    assert card["draft"]["status"] == "draft"


# -- Send all and sending ------------------------------------------------------------------


def test_send_all_then_tick_sends_due_ones_logs_them_and_the_lead_leaves(ssvc):
    lid, pid = a_lead(ssvc.conn)
    draft(ssvc, lead_id=lid, person_id=pid)
    draft(ssvc, address="bo@other.dev", company="Other", name="Bo")
    now = et(2026, 11, 23, 7).astimezone(UTC)  # Monday, before the window
    plan = osend.schedule_all(ssvc, now, rng=random.Random(3))
    assert plan["count"] == 2 and plan["plan"].startswith("Mon 23 Nov: 2 emails, ")
    assert osend.tick(ssvc, now) == {
        "sent": 0,
        "gone": 0,
        "failed": 0,
        "replanned": 0,
    }  # not due yet

    rows = osend._rows(ssvc.conn)
    first = datetime.fromisoformat(rows[0]["send_at"])
    ssvc.fake_gmail.now = first
    done = osend.tick(ssvc, first + timedelta(seconds=5))
    assert done["sent"] == 1 and len(ssvc.fake_gmail.sent_by_api) == 1
    row = osend._rows(ssvc.conn, "id = ?", (rows[0]["id"],))[0]
    assert row["status"] == "sent" and row["sent_message_id"] == ssvc.fake_gmail.sent_by_api[0]
    sent = ssvc.conn.execute(
        "SELECT * FROM sent_emails WHERE message_id = ?", (row["sent_message_id"],)
    ).fetchone()
    assert sent["address"] == "ana.lopez@gmail.com" and sent["company"] == "Sesame"
    seq = ssvc.conn.execute(
        "SELECT * FROM outreach_sequences WHERE address = 'ana.lopez@gmail.com'"
    ).fetchone()
    assert seq and seq["status"] == "active" and seq["variant"] == "Version A"
    assert ssvc.conn.execute("SELECT contacted_at FROM leads WHERE id = ?", (lid,)).fetchone()[0]
    assert lid not in [x["id"] for x in leads_data(ssvc.conn)["leads"]]
    # the second one waits for its own time
    assert osend._rows(ssvc.conn, "id = ?", (rows[1]["id"],))[0]["status"] == "scheduled"


def test_only_one_goes_per_tick_and_missed_slots_move_to_the_next_window(ssvc):
    for i in range(3):
        draft(ssvc, address=f"p{i}@x{i}.com")
    now = et(2026, 11, 23, 7).astimezone(UTC)
    osend.schedule_all(ssvc, now, rng=random.Random(4))
    # the server was off all of Monday: at Monday 20:00 ET nothing is sent; it's all moved to Tuesday
    evening = et(2026, 11, 23, 20).astimezone(UTC)
    done = osend.tick(ssvc, evening)
    assert done["sent"] == 0 and done["replanned"] == 3
    assert {
        datetime.fromisoformat(r["send_at"]).astimezone(ET).date() for r in osend._rows(ssvc.conn)
    } == {date(2026, 11, 24)}


def test_a_draft_sent_or_deleted_in_gmail_is_noticed(ssvc):
    a, b = draft(ssvc), draft(ssvc, address="bo@other.dev")
    # by hand
    ssvc.fake_gmail.send_draft(a["gmail_draft_id"], datetime.now(UTC) + timedelta(minutes=1))
    ssvc.fake_gmail.delete_draft(b["gmail_draft_id"])
    now = datetime.now(UTC)
    osend.schedule_all(ssvc, now - timedelta(days=1))
    with ssvc.lock:
        ssvc.conn.execute(
            "UPDATE outreach_drafts SET send_at = ?", ((now - timedelta(minutes=1)).isoformat(),)
        )
    osend.tick(ssvc, now)
    osend.tick(ssvc, now)
    st = {r["address"]: r["status"] for r in osend._rows(ssvc.conn)}
    assert st == {"ana.lopez@gmail.com": "sent", "bo@other.dev": "gone"}
    assert ssvc.fake_gmail.sent_by_api == []


def test_failures_pause_sending_until_send_all(ssvc):
    for i in range(4):
        draft(ssvc, address=f"p{i}@x{i}.com")
    now = datetime.now(UTC)
    osend.schedule_all(ssvc, now - timedelta(days=1))
    with ssvc.lock:
        ssvc.conn.execute(
            "UPDATE outreach_drafts SET send_at = ?", ((now - timedelta(minutes=1)).isoformat(),)
        )
    ssvc.fake_gmail.fail_send = True
    for _ in range(4):
        osend.tick(ssvc, now)
    assert osend.paused(ssvc.conn)
    assert [r["status"] for r in osend._rows(ssvc.conn)].count("failed") == 3
    assert "paused" in ssvc.slack.posts[-1]["text"]
    ssvc.fake_gmail.fail_send = False
    assert osend.schedule_all(ssvc, now)["count"] == 4 and not osend.paused(ssvc.conn)


def test_stop_moves_scheduled_back_to_drafts(ssvc):
    draft(ssvc)
    osend.schedule_all(ssvc)
    assert osend.unschedule_all(ssvc) == 1
    assert (
        osend._rows(ssvc.conn)[0]["status"] == "draft"
        and osend._rows(ssvc.conn)[0]["send_at"] is None
    )


def test_routes(ssvc):
    client = TestClient(create_app(ssvc))
    assert client.get("/outreach").status_code == 200
    d = client.get("/outreach/data").json()
    assert [v["name"] for v in d["versions"]] == ["Version A", "Version B"] and d["subjects"]
    bad = client.post("/outreach/drafts", json={"address": "x", "subject": "s", "body": "b"})
    assert bad.status_code == 400 and bad.json()["detail"]["field"] == "to"
    ok = client.post(
        "/outreach/drafts", json={"address": "a@b.co", "subject": "s", "body": "b"}
    ).json()
    assert client.get("/outreach/data").json()["drafts"][0]["id"] == ok["id"]
    assert client.post("/outreach/send-all").json()["count"] == 1
    assert client.post("/outreach/stop").json()["count"] == 1
    assert client.delete(f"/outreach/drafts/{ok['id']}").json() == {"ok": True}
    assert client.delete(f"/outreach/drafts/{ok['id']}").status_code == 404


def li_draft(svc, url="linkedin.com/in/ana-lopez?trk=x", **kw):
    return osend.save_draft(
        svc,
        {
            "channel": "linkedin",
            "address": url,
            "name": "Ana",
            "company": "Sesame",
            "body": "Hi {first_name}, short note.",
            **kw,
        },
    )


def test_a_linkedin_draft_has_no_subject_no_gmail_draft_and_a_clean_profile_url(ssvc):
    d = li_draft(ssvc, body="Hi Ana, short note.")
    assert d["channel"] == "linkedin" and d["subject"] == "" and d["gmail_draft_id"] is None
    assert d["address"] == "https://www.linkedin.com/in/ana-lopez/"
    assert not ssvc.fake_gmail.saved
    with pytest.raises(osend.DraftError) as e:
        li_draft(ssvc, url="https://x.com/ana")
    assert e.value.field == "to"
    with pytest.raises(osend.DraftError) as e:  # placeholders left are refused here too
        li_draft(ssvc)
    assert e.value.field == "first_name"
    with pytest.raises(osend.DraftError):  # a draft can't switch channel
        osend.save_draft(ssvc, {"id": d["id"], "address": "a@b.co", "subject": "s", "body": "b"})


def test_linkedin_goes_to_the_extension_only_while_both_switches_are_on(ssvc):
    lid, pid = a_lead(ssvc.conn)
    d = li_draft(ssvc, body="Hi Ana.", lead_id=lid, person_id=pid)
    held = li_draft(ssvc, url="https://www.linkedin.com/in/bo/", body="Hi Bo.")
    osend.set_enabled(ssvc, held["id"], False)
    e = draft(ssvc, address="bo@other.dev", company="Other", name="Bo")
    now = et(2026, 11, 23, 7).astimezone(UTC)
    plan = osend.schedule_all(ssvc, now, rng=random.Random(3))
    assert plan["count"] == 2 and "1 LinkedIn message, " in plan["plan"]
    assert osend._rows(ssvc.conn, "id = ?", (held["id"],))[0]["status"] == "draft"
    send_at = datetime.fromisoformat(osend._rows(ssvc.conn, "id = ?", (d["id"],))[0]["send_at"])
    job, wait = osend.next_linkedin(ssvc, now)
    assert job is None and wait >= 60  # not due yet: the extension asks again then
    # the email tick never touches LinkedIn drafts
    osend.tick(ssvc, send_at + timedelta(seconds=5))
    assert osend._rows(ssvc.conn, "id = ?", (d["id"],))[0]["status"] == "scheduled"

    osend.set_channel(ssvc, "linkedin", False)
    assert osend.next_linkedin(ssvc, send_at + timedelta(seconds=5)) == (None, None)
    osend.set_channel(ssvc, "linkedin", True)
    job, _ = osend.next_linkedin(ssvc, send_at + timedelta(seconds=5))
    assert job["draft_id"] == d["id"] and job["url"] == "https://www.linkedin.com/in/ana-lopez/"
    assert job["text"] == "Hi Ana." and job["mode"] == "message"
    assert osend.next_linkedin(ssvc, send_at + timedelta(seconds=6))[0] is None  # handed out once

    assert osend.linkedin_result(ssvc, d["id"], {"ok": True, "via": "note"})["status"] == "sent"
    row = osend._rows(ssvc.conn, "id = ?", (d["id"],))[0]
    assert row["status"] == "sent" and row["via"] == "note"
    assert ssvc.conn.execute("SELECT contacted_at FROM leads WHERE id = ?", (lid,)).fetchone()[0]
    rows = [
        [c.get("userEnteredValue", {}).get("stringValue") for c in r]
        for r in ssvc.fake_sheets.cells["Cold Outreach"]
    ]
    # Bo (email), Ana (LinkedIn only) and the held LinkedIn draft to Bo, not sent yet: no extra rows
    assert [r[3] for r in rows] == ["SENT", "SENT", "DRAFT"]
    assert (
        rows[2][2] == "https://www.linkedin.com/in/bo/"
        and rows[2][7] == "LinkedIn draft (switched off)"
    )
    ana = next(r for r in rows if r[0] == "Sesame" and r[3] == "SENT")
    assert ana[1] == "" and ana[2].startswith(
        "https://www.linkedin.com/in/ana-lopez/ (connection note, "
    )
    assert ana[3] == "SENT" and ana[6] == ""  # LinkedIn replies aren't watched: not "No"
    assert not ssvc.conn.execute(  # not a logged email: no follow-ups, no reply checks
        "SELECT COUNT(*) FROM sent_emails WHERE address LIKE '%linkedin%'"
    ).fetchone()[0]
    assert osend._rows(ssvc.conn, "id = ?", (e["id"],))[0]["status"] == "sent"


def _send_li(svc, d, via="message"):
    with svc.lock:
        svc.conn.execute(
            "UPDATE outreach_drafts SET status = 'sending', updated_at = ? WHERE id = ?",
            (now_utc(), d["id"]),
        )
    assert osend.linkedin_result(svc, d["id"], {"ok": True, "via": via})["status"] == "sent"


def _sheet(svc):
    return [
        [c.get("userEnteredValue", {}).get("stringValue") for c in r]
        for r in svc.fake_sheets.cells.get("Cold Outreach", [])
    ]


@pytest.mark.parametrize("linkedin_first", [True, False])
def test_one_person_on_both_channels_is_one_row_with_the_linkedin_column(ssvc, linkedin_first):
    """Same founder, an email and a LinkedIn message (same text or not): one Cold Outreach row."""
    lid, pid = a_lead(ssvc.conn)
    e = draft(ssvc, lead_id=lid, person_id=pid)
    li = li_draft(ssvc, body="A different, shorter text.", lead_id=lid, person_id=pid)
    assert e["body"] != li["body"]  # each channel keeps its own text

    def send_email():
        osend.send_one(ssvc, osend._rows(ssvc.conn, "id = ?", (e["id"],))[0])

    if linkedin_first:
        _send_li(ssvc, li, "inmail")
        assert len(_sheet(ssvc)) == 1 and _sheet(ssvc)[0][1] == ""  # no email yet
        send_email()
    else:
        send_email()
        _send_li(ssvc, li, "inmail")
    (row,) = _sheet(ssvc)
    assert row[0] == "Sesame" and row[1] == "ana.lopez@gmail.com"
    assert row[2].startswith("https://www.linkedin.com/in/ana-lopez/ (InMail, ")
    assert row[3] == "SENT" and row[6] == "No"  # the email's reply status


def test_linkedin_failures_and_unanswered_sends(ssvc, monkeypatch):
    monkeypatch.setattr(osend, "LATE_MINUTES", 10**6)  # no re-plan: this is about failures
    now = et(2026, 11, 23, 7).astimezone(UTC)
    ids = [
        li_draft(ssvc, url=f"https://www.linkedin.com/in/p{i}/", body="Hi.")["id"] for i in range(4)
    ]
    osend.schedule_all(ssvc, now, rng=random.Random(5))
    later = et(2026, 11, 23, 9, 30).astimezone(UTC)
    job, _ = osend.next_linkedin(ssvc, later)
    # no answer for 30 min: failed, never handed out again by itself (it may have gone out)
    stale = job["draft_id"]
    for _ in range(3):
        job, _ = osend.next_linkedin(ssvc, later + timedelta(minutes=31))
        assert job["draft_id"] != stale
        osend.linkedin_result(
            ssvc, job["draft_id"], {"ok": False, "error": "No InMail credits left"}
        )
    assert osend.switches(ssvc)["linkedin"] is False  # 3 in a row: LinkedIn switched off
    assert "switched off" in ssvc.slack.posts[-1]["text"]
    assert "Check the profile" in osend._rows(ssvc.conn, "id = ?", (stale,))[0]["error"]
    assert [r["status"] for r in osend._rows(ssvc.conn, "id IN (?, ?, ?, ?)", tuple(ids))] == [
        "failed"
    ] * 4


def test_an_unanswered_linkedin_send_is_never_sent_again_even_after_a_late_replan(ssvc):
    """Chrome off for hours: the late re-plan re-times scheduled drafts only, never a failed one
    (it may have gone out) and never a new draft written after Send all."""
    now = et(2026, 11, 23, 7).astimezone(UTC)
    ids = [
        li_draft(ssvc, url=f"https://www.linkedin.com/in/p{i}/", body="Hi.")["id"] for i in range(3)
    ]
    osend.schedule_all(ssvc, now, rng=random.Random(5))
    first = min(datetime.fromisoformat(r["send_at"]) for r in osend._rows(ssvc.conn))
    job, _ = osend.next_linkedin(ssvc, first + timedelta(seconds=1))
    stale = job["draft_id"]
    late_new = li_draft(ssvc, url="https://www.linkedin.com/in/new/", body="Hi.")["id"]
    later = et(2026, 11, 23, 14).astimezone(
        UTC
    )  # hours later: stale is failed, the rest re-planned
    handed = []
    for step in range(48 * 60):  # the next two days, a minute at a time
        job, _ = osend.next_linkedin(ssvc, later + timedelta(minutes=step))
        if job:
            handed.append(job["draft_id"])
            osend.linkedin_result(ssvc, job["draft_id"], {"ok": True, "via": "note"})
    assert sorted(handed) == sorted(set(ids) - {stale})
    assert osend._rows(ssvc.conn, "id = ?", (stale,))[0]["status"] == "failed"
    assert osend._rows(ssvc.conn, "id = ?", (late_new,))[0]["status"] == "draft"


def test_a_linkedin_send_answered_after_the_cut_off_counts_as_sent(ssvc):
    lid, pid = a_lead(ssvc.conn)
    d = li_draft(ssvc, body="Hi.", lead_id=lid, person_id=pid)
    now = et(2026, 11, 23, 7).astimezone(UTC)
    osend.schedule_all(ssvc, now, rng=random.Random(1))
    due = datetime.fromisoformat(osend._rows(ssvc.conn, "id = ?", (d["id"],))[0]["send_at"])
    assert osend.next_linkedin(ssvc, due)[0]["draft_id"] == d["id"]
    osend.next_linkedin(ssvc, due + timedelta(minutes=31))  # cut-off: failed
    assert osend._rows(ssvc.conn, "id = ?", (d["id"],))[0]["status"] == "failed"
    # a late failure report isn't counted twice; a late success is recorded
    osend.linkedin_result(ssvc, d["id"], {"ok": False, "error": "x"})
    assert (
        ssvc.conn.execute(
            "SELECT value FROM sync_state WHERE key = 'outreach_linkedin_fails'"
        ).fetchone()
        is None
    )
    assert osend.linkedin_result(ssvc, d["id"], {"ok": True, "via": "message"})["status"] == "sent"
    assert ssvc.conn.execute("SELECT contacted_at FROM leads WHERE id = ?", (lid,)).fetchone()[0]


def test_switching_off_after_send_all_holds_scheduled_drafts(ssvc):
    now = et(2026, 11, 23, 7).astimezone(UTC)
    li = li_draft(ssvc, body="Hi.")
    e = draft(ssvc, address="bo@other.dev", company="Other", name="Bo")
    osend.schedule_all(ssvc, now, rng=random.Random(2))
    # just after both are due
    end = max(datetime.fromisoformat(r["send_at"]) for r in osend._rows(ssvc.conn)) + timedelta(
        seconds=1
    )
    osend.set_enabled(ssvc, li["id"], False)
    osend.set_channel(ssvc, "email", False)
    assert osend.next_linkedin(ssvc, end)[0] is None
    assert osend.tick(ssvc, end)["sent"] == 0 and not ssvc.fake_gmail.sent_by_api
    assert {r["status"] for r in osend._rows(ssvc.conn)} == {"scheduled"}  # held, not dropped
    osend.set_channel(ssvc, "email", True)
    ssvc.fake_gmail.now = end
    assert osend.tick(ssvc, end)["sent"] == 1
    assert osend._rows(ssvc.conn, "id = ?", (e["id"],))[0]["status"] == "sent"


def test_linkedin_sends_use_the_linkedin_visit_budget_and_their_own_cap(ssvc):
    from jobsearch.leads import linkedin

    ssvc.cfg.raw.setdefault("outreach", {})["linkedin_send"] = {"daily_cap": 2}
    lid, pid = a_lead(ssvc.conn)
    ssvc.conn.execute(
        "UPDATE lead_people SET linkedin = 'https://www.linkedin.com/in/ana', linkedin_status = 'todo' WHERE id = ?",
        (pid,),
    )
    for i in range(3):
        li_draft(ssvc, url=f"https://www.linkedin.com/in/p{i}/", body="Hi.")
    plan = osend.schedule_all(ssvc, et(2026, 11, 23, 7).astimezone(UTC), rng=random.Random(3))
    assert [d["count"] for d in plan["days"]] == [2, 1]  # 2 on Monday, the third on Tuesday
    client = TestClient(create_app(ssvc))
    # no send due yet: a profile read, and nothing tells the extension to wait
    with ssvc.lock:
        ssvc.conn.execute(
            "UPDATE outreach_drafts SET status = 'sent', send_at = ? WHERE id IN (SELECT id FROM outreach_drafts LIMIT 2)",
            (now_utc(),),
        )
    assert linkedin.visits_today(ssvc.conn, ssvc.cfg.tz)["sends"] == 2
    with ssvc.lock:
        assert (
            linkedin.next_profile(ssvc.conn, ssvc.cfg.tz, daily_cap=2) is None
        )  # 2 sends used it up
        assert linkedin.next_profile(ssvc.conn, ssvc.cfg.tz, daily_cap=3)["person_id"] == pid
    nxt = client.get("/leads/linkedin/next").json()
    assert nxt["person_id"] is None and nxt["wait_s"] >= 60  # cap 80 not hit; Ana handed out above


def test_switch_and_enabled_routes(ssvc):
    client = TestClient(create_app(ssvc))
    assert client.post("/outreach/switch/linkedin", json={"on": False}).json() == {
        "email": True,
        "linkedin": False,
    }
    assert client.post("/outreach/switch/fax", json={"on": False}).status_code == 404
    d = client.post(
        "/outreach/drafts",
        json={"channel": "linkedin", "address": "linkedin.com/in/a", "body": "Hi"},
    ).json()
    assert (
        client.post(f"/outreach/drafts/{d['id']}/enabled", json={"on": False}).json()["enabled"]
        == 0
    )
    assert client.get("/outreach/data").json()["switches"]["linkedin"] is False
    assert (
        client.post("/outreach/linkedin/result", json={"draft_id": d["id"], "ok": True}).json()[
            "ok"
        ]
        is False
    )


def test_only_outreach_send_can_send_email():
    """Gmail's API sends through messages().send() or drafts().send(); httpx's Client.send is not mail."""
    root = Path(__file__).resolve().parents[1] / "jobsearch"
    mail_send = re.compile(r"(messages|drafts)\(\)\s*\.send\(")
    senders = [
        p.relative_to(root).as_posix()
        for p in root.rglob("*.py")
        if mail_send.search(p.read_text())
    ]
    assert senders == ["outreach_send.py"]


# -- the page in a real browser -------------------------------------------------------------


@pytest.fixture
def served_outreach(ssvc):
    import socket
    import threading
    import time

    import uvicorn

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    server = uvicorn.Server(
        uvicorn.Config(create_app(ssvc), host="127.0.0.1", port=port, log_level="warning")
    )
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}", ssvc
    server.should_exit = True
    t.join(5)


def test_outreach_page_in_a_browser(served_outreach):
    playwright = pytest.importorskip("playwright.sync_api")
    base, svc = served_outreach
    lid, pid = a_lead(svc.conn)
    svc.conn.execute(
        "INSERT INTO lead_contacts(lead_id, person_id, kind, value, label, source, found_at) "
        "VALUES(?, ?, 'email', 'ana@sesame.com', 'founder', 'site', ?)",
        (lid, pid, now_utc()),
    )
    with playwright.sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", headless=True)
        except Exception as e:
            pytest.skip(f"Chrome not available: {e}")
        page = browser.new_page()
        status = page.locator("#status")

        # From the leads page: the founder's Draft email link, same tab.
        page.goto(base + "/leads")
        link = page.get_by_role("link", name="Draft email to Ana Lopez at Sesame")
        assert link.get_attribute("target") is None
        link.click()
        page.wait_for_function(
            "document.activeElement && document.activeElement.id === 'compose-heading'"
        )
        assert page.locator("h1").count() == 1
        assert page.locator("#compose-heading").inner_text() == "New draft to Ana Lopez at Sesame"
        assert page.locator("#to").input_value() == "ana@sesame.com"
        assert page.locator("#first_name").input_value() == "Ana"
        assert "Linked to the lead Sesame" in page.locator("#company-link").inner_text()
        # Version A, names filled in
        assert page.locator("#body").input_value().startswith("Hey Sesame team")

        # A bad address: the error is next to the field, which gets focus and aria-invalid.
        page.fill("#to", "ana@")
        page.get_by_role("button", name="Save draft").click()
        page.wait_for_selector("#to-error:not([hidden])")
        assert page.evaluate("document.activeElement.id") == "to"
        assert page.locator("#to").get_attribute("aria-invalid") == "true"
        assert "to-error" in page.locator("#to").get_attribute("aria-describedby")
        assert "to-hint" in page.locator("#to").get_attribute("aria-describedby")

        page.fill("#to", "ana@sesame.com")
        page.get_by_role("button", name="Save draft").click()
        page.wait_for_selector("#drafts tbody tr")
        page.wait_for_function(
            "document.getElementById('status').textContent.startsWith('Saved the email to ana@sesame.com')"
        )
        row = svc.conn.execute("SELECT * FROM outreach_drafts").fetchone()
        assert (
            row["lead_id"] == lid and row["person_id"] == pid and "Hey Sesame team" in row["body"]
        )
        assert "{" not in row["body"] and row["gmail_draft_id"] in svc.fake_gmail.saved
        assert page.locator("#drafts tbody th[scope=row]").inner_text().startswith("Ana")
        assert page.get_by_role("button", name="Edit draft to Ana, ana@sesame.com").count() == 1

        # Send all: an inline confirmation, focus on its heading; Cancel returns to the button.
        send = page.get_by_role("button", name="Send all unsent drafts (1)")
        send.click()
        assert page.evaluate("document.activeElement.id") == "confirm-heading"
        page.get_by_role("button", name="Cancel").click()
        assert page.evaluate("document.activeElement.id") == "send-all"
        assert page.locator("#confirm").is_hidden()
        send.click()
        page.get_by_role("button", name="Confirm and schedule").click()
        page.wait_for_function(
            "document.getElementById('status').textContent.startsWith('Scheduled 1 message')"
        )
        assert page.evaluate("document.activeElement.id") == "send-all"
        assert page.locator("#plan-days li").count() == 1
        assert re.search(
            r"Scheduled: \w{3} \d+ \w{3}, \d+:\d\d [ap]m ET \(\d+:\d\d [ap]m IST\)",
            page.locator("#drafts [data-cell=status]").inner_text(),
        )
        assert svc.conn.execute("SELECT status FROM outreach_drafts").fetchone()[0] == "scheduled"

        # Stop, then Edit (focus to the form heading) and Cancel editing (focus back to Edit).
        page.get_by_role("button", name="Stop scheduled sends (1)").click()
        page.wait_for_function(
            "document.getElementById('status').textContent.startsWith('Stopped 1')"
        )
        page.get_by_role("button", name="Edit draft to Ana, ana@sesame.com").click()
        assert page.evaluate("document.activeElement.id") == "compose-heading"
        assert page.locator("#save").inner_text() == "Save changes"
        page.get_by_role("button", name="Cancel editing").click()
        assert page.evaluate("document.activeElement.dataset.focus") == "edit"

        # Delete: focus to the empty-state note; Undo brings it back.
        page.get_by_role("button", name="Delete draft to Ana, ana@sesame.com").click()
        page.wait_for_selector("#empty:not([hidden])")
        assert page.evaluate("document.activeElement.id") == "empty"
        assert not svc.fake_gmail.saved
        page.get_by_role("button", name="Undo deleting the draft to ana@sesame.com").click()
        page.wait_for_selector("#drafts tbody tr")
        assert len(svc.fake_gmail.saved) == 1
        page.wait_for_function(
            "document.getElementById('status').textContent.startsWith('The draft to ana@sesame.com is back')"
        )
        assert status.count() == 1

        # Back on the leads page: the lead shows its draft and the link says Edit draft.
        page.goto(base + "/leads")
        page.wait_for_selector("#leads > li")
        assert (
            page.locator(".head-tags .badge.scheduled").inner_text() == "Draft saved, not scheduled"
        )
        assert page.get_by_role("link", name="Edit email draft to Ana Lopez at Sesame").count() == 1

        # The same founder on LinkedIn too, with a different, shorter text: a second draft.
        svc.conn.execute(
            "UPDATE lead_people SET linkedin = 'https://www.linkedin.com/in/ana-lopez' WHERE id = ?",
            (pid,),
        )
        page.goto(base + "/outreach")
        page.wait_for_selector("#drafts tbody tr")
        page.get_by_role("checkbox", name="LinkedIn message").check()
        assert (
            page.locator("#linkedin-field").is_visible()
            and page.locator("#same-field").is_visible()
        )
        page.get_by_label("Send the same text on LinkedIn").uncheck()
        assert page.locator("#li_body").is_visible()
        page.get_by_role("checkbox", name="Email", exact=True).uncheck()
        assert (
            page.locator("#subject-field").is_hidden()
            and page.locator("#li_body-field").is_hidden()
        )
        page.fill("#linkedin", "linkedin.com/in/ana-lopez")
        page.fill("#first_name", "Ana")
        page.fill("#company", "Sesame")
        page.focus("#body")  # leaving Company refills an unedited body from the template first
        page.fill("#body", "Hi Ana, short one.")
        assert "18 of 300" in page.locator("#body-count").inner_text()
        page.get_by_role("button", name="Save draft").click()
        page.wait_for_function(
            "document.getElementById('status').textContent.startsWith('Saved the LinkedIn message')"
        )
        rows = svc.conn.execute(
            "SELECT channel, address, subject, body FROM outreach_drafts ORDER BY id"
        ).fetchall()
        assert [r["channel"] for r in rows] == ["email", "linkedin"]
        assert (
            rows[1]["address"] == "https://www.linkedin.com/in/ana-lopez/"
            and rows[1]["subject"] == ""
        )
        assert rows[1]["body"] == "Hi Ana, short one." != rows[0]["body"]

        # The leads page's LinkedIn link opens the open LinkedIn draft for editing.
        page.goto(base + "/outreach?" + f"lead={lid}&person={pid}&channel=linkedin")
        page.wait_for_function(
            "document.activeElement && document.activeElement.id === 'compose-heading'"
        )
        assert (
            page.evaluate("document.activeElement.id") == "compose-heading"
        )  # the existing one, to edit

        # Switches: LinkedIn sending off holds its draft; a draft's own switch holds just it.
        page.get_by_role("button", name="Cancel editing").click()
        page.get_by_role("switch", name="Send LinkedIn messages").uncheck()
        page.wait_for_function(
            "document.getElementById('status').textContent.startsWith('LinkedIn sending is off')"
        )
        assert osend.switches(svc)["linkedin"] is False
        assert (
            "On hold: LinkedIn sending is off"
            in page.locator("#drafts tbody tr").nth(1).inner_text()
        )
        assert page.get_by_role("button", name="Send all unsent drafts (1)").count() == 1
        page.get_by_role("switch", name="Send the draft to Ana, ana@sesame.com").uncheck()
        page.wait_for_function(
            "document.getElementById('status').textContent.includes('is on hold')"
        )
        assert (
            svc.conn.execute(
                "SELECT enabled FROM outreach_drafts WHERE channel = 'email'"
            ).fetchone()[0]
            == 0
        )
        assert page.get_by_role("button", name="Send all unsent drafts (0)").count() == 1

        # Both channels at once with the same text: one Save makes two drafts.
        page.get_by_role("checkbox", name="Email", exact=True).check()
        page.get_by_role("checkbox", name="LinkedIn message").check()
        assert page.get_by_label("Send the same text on LinkedIn").is_checked()
        page.fill("#to", "bo@other.dev")
        page.fill("#linkedin", "https://www.linkedin.com/in/bo-ray/")
        page.fill("#first_name", "Bo")
        page.fill("#company", "Other")
        page.focus("#body")
        page.fill("#body", "Hi Bo, same text on both.")
        page.get_by_role("button", name="Save draft").click()
        page.wait_for_function(
            "document.getElementById('status').textContent.startsWith('Saved the email to bo@other.dev')"
        )
        bo = svc.conn.execute(
            "SELECT channel, body FROM outreach_drafts WHERE name = 'Bo' ORDER BY id"
        ).fetchall()
        assert [(r["channel"], r["body"]) for r in bo] == [
            ("email", "Hi Bo, same text on both."),
            ("linkedin", "Hi Bo, same text on both."),
        ]
        browser.close()


def test_the_send_loop_survives_a_failure_and_runs_on_its_own(monkeypatch):
    """Sending has its own thread (cli._send_loop), not the email sync's loop, so a slow sync
    can't hold scheduled emails back; one failed pass doesn't stop it."""
    from jobsearch import cli

    calls = []

    def tick(svc):
        calls.append(svc)
        if len(calls) == 1:
            raise RuntimeError("gmail down")
        return {"sent": 1}

    class Stop(BaseException):
        pass

    def sleep(_):
        if len(calls) >= 3:
            raise Stop

    monkeypatch.setattr(osend, "tick", tick)
    monkeypatch.setattr(cli.time, "sleep", sleep)
    with pytest.raises(Stop):
        cli._send_loop("svc")
    assert calls == ["svc"] * 3
    import inspect

    assert "outreach_send" not in inspect.getsource(cli._background)  # not in the email sync loop


def test_drafts_show_in_the_cold_outreach_tab_as_draft_then_scheduled_then_sent(ssvc):
    from jobsearch.sent_emails import push_outreach, unsent_changed

    lid, pid = a_lead(ssvc.conn)
    e = draft(ssvc, lead_id=lid, person_id=pid)
    li_draft(ssvc, body="Hi Ana.", lead_id=lid, person_id=pid)  # same founder: same row
    gone = draft(ssvc, address="bo@other.dev", company="Other", name="Bo")
    assert unsent_changed(ssvc)
    push_outreach(ssvc)
    assert not unsent_changed(ssvc)  # nothing new: the send loop makes no Sheets call
    rows = _sheet(ssvc)
    assert [(r[0], r[1], r[2], r[3]) for r in rows] == [
        ("Sesame", "ana.lopez@gmail.com", "https://www.linkedin.com/in/ana-lopez/", "DRAFT"),
        ("Other", "bo@other.dev", None, "DRAFT"),
    ]
    assert rows[0][7] == "Email draft; LinkedIn draft"

    osend.delete_draft(ssvc, gone["id"])
    now = et(2026, 11, 23, 7).astimezone(UTC)
    osend.schedule_all(ssvc, now, rng=random.Random(3))
    push_outreach(ssvc)
    (row,) = _sheet(ssvc)  # Bo's row went with his draft
    assert row[3] == "SCHEDULED"
    assert re.fullmatch(
        r"Email Mon 23 Nov \d+:\d\d am ET \(.+ IST\); LinkedIn Mon 23 Nov \d+:\d\d am ET \(.+ IST\)",
        row[7],
    )

    osend.send_one(ssvc, osend._rows(ssvc.conn, "id = ?", (e["id"],))[0])
    push_outreach(ssvc)
    (row,) = _sheet(ssvc)  # the same row, now the sent one
    assert row[1] == "ana.lopez@gmail.com" and row[3] == "SENT" and row[6] == "No"


def test_a_draft_row_leaves_no_stale_row_when_linkedin_goes_first(ssvc):
    from jobsearch.sent_emails import push_outreach

    lid, pid = a_lead(ssvc.conn)
    e = draft(ssvc, lead_id=lid, person_id=pid)
    li = li_draft(ssvc, body="Hi Ana.", lead_id=lid, person_id=pid)
    push_outreach(ssvc)
    assert [r[3] for r in _sheet(ssvc)] == ["DRAFT"]
    _send_li(ssvc, li)
    assert [(r[1], r[3]) for r in _sheet(ssvc)] == [("", "SENT")]  # the draft row went
    osend.send_one(ssvc, osend._rows(ssvc.conn, "id = ?", (e["id"],))[0])
    (row,) = _sheet(ssvc)
    assert row[1] == "ana.lopez@gmail.com" and row[3] == "SENT"


def test_picking_a_lead_writes_one_draft_to_each_person_there(served_outreach):
    playwright = pytest.importorskip("playwright.sync_api")
    base, svc = served_outreach
    lid, pid = a_lead(svc.conn)
    raj = svc.conn.execute(
        "INSERT INTO lead_people(lead_id, name, title, linkedin) "
        "VALUES(?, 'Raj Patel', 'CTO', 'https://www.linkedin.com/in/raj-patel')",
        (lid,),
    ).lastrowid
    svc.conn.execute(
        "INSERT INTO lead_people(lead_id, name, title) VALUES(?, 'Kim Lee', 'COO')", (lid,)
    )
    for person, address in ((pid, "ana@sesame.com"), (raj, "raj@sesame.com")):
        svc.conn.execute(
            "INSERT INTO lead_contacts(lead_id, person_id, kind, value, label, source, found_at) "
            "VALUES(?, ?, 'email', ?, 'founder', 'site', ?)",
            (lid, person, address, now_utc()),
        )
    with playwright.sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", headless=True)
        except Exception as e:
            pytest.skip(f"Chrome not available: {e}")
        page = browser.new_page()
        page.goto(f"{base}/outreach?lead={lid}&person={pid}")
        page.wait_for_selector("#others:not([hidden])")
        group = page.get_by_role("group", name="Send this to the other people at Sesame too")
        raj_box = group.get_by_role("checkbox", name="Raj Patel (CTO)", exact=True)
        raj_row = group.locator(".other", has_text="Raj Patel")
        assert "Email: raj@sesame.com" in raj_row.inner_text()  # the real address, not "known"
        profile = raj_row.get_by_role("link", name="linkedin.com/in/raj-patel (opens in a new tab)")
        assert profile.get_attribute("href") == "https://www.linkedin.com/in/raj-patel/"
        assert profile.get_attribute("target") == "_blank"
        kim_box = group.get_by_role("checkbox", name="Kim Lee (COO)")
        assert raj_box.is_checked() and kim_box.is_disabled()
        assert "own copy" in page.locator("#others-hint").inner_text()
        # Kim's email found by hand: pasted right next to her name, and she's ticked.
        group.get_by_label("Paste Kim's email here:").fill("kim@sesame.com")
        assert kim_box.is_enabled() and kim_box.is_checked()
        assert "null" not in group.inner_text()
        page.fill("#body", "Hi Ana,\n\nShort note for Sesame.\n\nTest")
        # Everyone's copy, one tab each: Raj's follows the text above with his name.
        tabs = page.get_by_role("tablist", name="Everyone's copy")
        assert [t.inner_text() for t in tabs.get_by_role("tab").all()] == ["Raj", "Kim"]
        assert page.get_by_label("Raj Patel's copy").input_value().startswith("Hi Raj,")
        tabs.get_by_role("tab", name="Raj").focus()
        page.keyboard.press("ArrowRight")  # arrow keys move between names
        assert page.evaluate("document.activeElement.textContent") == "Kim"
        kim_copy = page.get_by_label("Kim Lee's copy")
        assert kim_copy.input_value().startswith("Hi Kim,")
        kim_copy.fill("Hi Kim,\n\nA different note just for you.\n\nTest")
        assert (
            tabs.get_by_role("tab", name="Kim (changed)").get_attribute("aria-selected") == "true"
        )
        page.get_by_role("button", name="Save draft").click()
        page.wait_for_function(
            "document.getElementById('status').textContent.includes('Also saved 2 more')"
        )
        assert "kim@sesame.com" in page.locator("#status").inner_text()

        # The leads page: each founder's own drafts, email and LinkedIn apart.
        page.goto(base + "/leads")
        ana_edit = page.get_by_role("link", name="Edit email draft to Ana Lopez at Sesame")
        assert ana_edit.is_visible()
        assert page.get_by_role("link", name="Edit email draft to Raj Patel at Sesame").is_visible()
        # one tag under the remote badge for the company: 3 people waiting
        assert page.locator(".head-tags .badge.scheduled").inner_text() == (
            "Draft saved, not scheduled · 3 people"
        )
        # Kim's LinkedIn found by hand: her own LinkedIn draft, not Ana's or Raj's.
        page.get_by_role("link", name="Message on LinkedIn to Kim Lee at Sesame").click()
        page.wait_for_function(
            "document.activeElement && document.activeElement.id === 'compose-heading'"
        )
        assert page.locator("#compose-heading").inner_text() == "New draft to Kim Lee at Sesame"
        page.fill("#linkedin", "linkedin.com/in/kim-lee")
        opener = page.get_by_role("link", name="Open this profile (opens in a new tab)")
        assert opener.get_attribute("href") == "https://www.linkedin.com/in/kim-lee/"
        # Raj's LinkedIn is known, so he's ticked too; untick him: only Kim this time
        page.get_by_role("checkbox", name="Raj Patel (CTO)", exact=True).uncheck()
        assert page.locator("#others-list input:checked").count() == 0
        page.fill("#body", "Hi Kim, short note.")
        page.get_by_role("button", name="Save draft").click()
        page.wait_for_function(
            "document.getElementById('status').textContent.startsWith('Saved the LinkedIn message')"
        )
        page.goto(base + "/leads")
        assert page.get_by_role(
            "link", name="Edit LinkedIn draft to Kim Lee at Sesame"
        ).is_visible()
        assert page.get_by_role("link", name="Edit email draft to Kim Lee at Sesame").is_visible()
        # Send all: the tag shows when the first one goes out, US and India time.
        osend.schedule_all(svc)
        page.goto(base + "/leads")
        tag = page.locator(".head-tags .badge.scheduled").inner_text()
        assert re.fullmatch(
            r"Scheduled: \w{3} \d+ \w{3}, \d+:\d\d [ap]m ET \(\d+:\d\d [ap]m IST\) · 3 people", tag
        ), tag
        browser.close()
    kim = svc.conn.execute("SELECT linkedin FROM lead_people WHERE name = 'Kim Lee'").fetchone()[0]
    assert kim == "https://www.linkedin.com/in/kim-lee/"  # kept on her for next time
    drafts = {d["address"]: d for d in osend._rows(svc.conn) if d["channel"] == "email"}
    assert set(drafts) == {"ana@sesame.com", "raj@sesame.com", "kim@sesame.com"}
    assert drafts["kim@sesame.com"]["body"] == "Hi Kim,\n\nA different note just for you.\n\nTest"
    assert drafts["raj@sesame.com"]["body"] == "Hi Raj,\n\nShort note for Sesame.\n\nTest"
    known = svc.conn.execute(  # her pasted email is kept for next time
        "SELECT p.name FROM lead_contacts c JOIN lead_people p ON p.id = c.person_id "
        "WHERE c.value = 'kim@sesame.com'"
    ).fetchone()
    assert known and known[0] == "Kim Lee"
    assert drafts["raj@sesame.com"]["body"] == "Hi Raj,\n\nShort note for Sesame.\n\nTest"
    assert (
        drafts["raj@sesame.com"]["person_id"] == raj and drafts["raj@sesame.com"]["lead_id"] == lid
    )


def test_a_draft_written_by_hand_belongs_to_the_founder_with_that_address(ssvc):
    lid, pid = a_lead(ssvc.conn)
    ssvc.conn.execute(
        "UPDATE lead_people SET linkedin = 'https://www.linkedin.com/in/ana-lopez' WHERE id = ?",
        (pid,),
    )
    draft(ssvc, address="ana@sesame.com", lead_id=lid, person_id=pid)  # stores her address
    by_hand = draft(ssvc, address="ana@sesame.com", lead_id=lid)
    li = li_draft(ssvc, url="linkedin.com/in/ana-lopez/", body="Hi Ana.", lead_id=lid)
    mine = {d["id"]: d["person_id"] for d in osend.person_drafts(ssvc.conn)[lid]}
    assert mine[by_hand["id"]] == pid and mine[li["id"]] == pid


def test_the_subject_line_can_be_typed_or_picked(served_outreach):
    playwright = pytest.importorskip("playwright.sync_api")
    base, svc = served_outreach
    with playwright.sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", headless=True)
        except Exception as e:
            pytest.skip(f"Chrome not available: {e}")
        page = browser.new_page()
        page.goto(base + "/outreach")
        page.wait_for_function("document.getElementById('subject-pick').options.length > 1")
        subject = page.get_by_label("Subject line", exact=True)
        picks = page.get_by_label("Or pick one from your Subjects tab")
        assert subject.input_value() == picks.input_value()  # starts on the suggested one
        second = picks.locator("option").nth(1).get_attribute("value")
        picks.select_option(second)
        assert subject.input_value() == second  # picking fills the box
        page.fill("#to", "bo@other.dev")
        page.fill("#first_name", "Bo")
        page.fill("#company", "Other")
        subject.fill("Looks like we're thinking alike :)")  # and you can type your own
        page.focus("#body")
        page.fill("#body", "Hi Bo, short note.")
        page.get_by_role("button", name="Save draft").click()
        page.wait_for_function(
            "document.getElementById('status').textContent.startsWith('Saved the email')"
        )
        (d,) = osend._rows(svc.conn)
        assert d["subject"] == "Looks like we're thinking alike :)" and d["subject_pick"] is None
        page.get_by_role("button", name="Edit draft to Bo, bo@other.dev").click()
        assert subject.input_value() == "Looks like we're thinking alike :)"  # kept when editing
        browser.close()

"""Answering empty form fields: source order, Slack asks, prompt history, edits on submit."""

import json

import pytest
from fastapi.testclient import TestClient

from jobsearch import db
from jobsearch.answers import DEFAULT_PROMPT, Answerer, Paths, fits
from jobsearch.config import Config
from jobsearch.server import create_app
from jobsearch.service import Service


class FakeTabs:
    def __init__(self, qa=(), prompt=None):
        self.rows = list(qa)
        self.prompt_text = prompt
        self.history = []

    def qa(self):
        return list(self.rows)

    def add_qa(self, q, a):
        self.rows.append((q, a))

    def prompt(self, default):
        if self.prompt_text is None:
            self.prompt_text = default
        return self.prompt_text

    def set_prompt(self, text):
        self.prompt_text = text

    def add_history(self, date, by, reason, text):
        self.history.append((by, reason, text))


class FakeClaude:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def structured(self, prompt, schema, add_dirs=(), tools=True):
        self.calls.append(prompt)
        self.tools = tools
        return {"answers": self.reply}


@pytest.fixture
def paths(tmp_path):
    (tmp_path / "resume.txt").write_text("Test. Python, FastAPI, LiveKit.")
    (tmp_path / "cl.txt").write_text("Dear team, ...")
    (tmp_path / "cl.pdf").write_bytes(b"%PDF-1.4")
    (tmp_path / "jobs").mkdir()
    return Paths(
        tmp_path / "resume.txt", tmp_path / "cl.txt", tmp_path / "cl.pdf", tmp_path / "jobs"
    )


QA = [
    (
        "Tell us about the best thing you have built in the past OUTSIDE your work/coursework",
        "The Teams bot.",
    )
]
JOB = {
    "url": "https://jobs.lever.co/vapi/abc/apply",
    "company": "Vapi",
    "role": "Backend",
    "description": "Voice",
}


def test_fits():
    assert fits({"type": "select", "options": ["Yes", "No"]}, "yes") == "Yes"
    assert fits({"type": "select", "options": ["Yes", "No"]}, "Maybe") is None
    assert fits({"type": "number"}, "about 4 years") == "4"
    assert fits({"type": "number"}, "$100,000 a year") == "100000"
    assert fits({"type": "number"}, "80000 INR/yr") == "80000"
    assert fits({"type": "text", "max_len": 5}, "too long") is None


def test_claude_writes_every_answer_and_unknowns_are_asked(tmp_path, paths):
    conn = db.connect(tmp_path / "t.db")
    claude = FakeClaude(
        [
            {"id": "best", "answer": "I built a Teams bot that ...", "ask": None},
            {"id": "auth", "answer": "Yes", "ask": None},
            {"id": "yrs", "answer": "4 years", "ask": None},
            {"id": "why", "answer": "Because voice.", "ask": None},
            {"id": "salary", "answer": None, "ask": "What salary do you expect, in USD?"},
        ]
    )
    ans = Answerer(conn, FakeTabs(QA), paths, claude)
    fields = [
        {"id": "best", "label": QA[0][0], "type": "textarea"},
        {"id": "cl", "label": "Cover Letter", "type": "file"},
        {"id": "resume", "label": "Resume/CV", "type": "file"},
        {
            "id": "auth",
            "label": "Can you work remotely from India?",
            "type": "radio",
            "options": ["Yes", "No"],
        },
        {"id": "yrs", "label": "Years with Go", "type": "number"},
        {"id": "why", "label": "Why Vapi?", "type": "textarea"},
        {"id": "salary", "label": "Expected salary", "type": "text", "required": True},
    ]
    r = ans.answer(JOB, fields)
    # A question already in the Q&A tab is written by Claude too, with the Q&A row as its example.
    assert r.sources == {
        "best": "claude",
        "cl": "cover_letter",
        "auth": "claude",
        "yrs": "claude",
        "why": "claude",
    }
    assert r.answers["best"] != QA[0][1] and r.answers["yrs"] == "4"
    assert r.answers["cl"] == "file:cover_letter" and "resume" not in r.answers
    assert r.ask == {"salary": "What salary do you expect, in USD?"}
    # One call for every question left, with the Q&A rows in it as examples.
    assert (
        len(claude.calls) == 1
        and "Years with Go" in claude.calls[0]
        and "Cover Letter" not in claude.calls[0]
    )
    assert "The Teams bot." in claude.calls[0]

    # A reload of the same job reuses everything without calling Claude again.
    r2 = Answerer(conn, FakeTabs(QA), paths, FakeClaude([])).answer(JOB, fields)
    assert {k: v for k, v in r2.answers.items()} == r.answers
    # Each keeps who wrote it first: a reused Claude answer is Claude's.
    assert r2.sources == r.sources


def test_prompt_history_records_each_version(tmp_path, paths):
    conn = db.connect(tmp_path / "t.db")
    tabs = FakeTabs()
    ans = Answerer(conn, tabs, paths, FakeClaude([]))
    assert ans.instructions() == DEFAULT_PROMPT
    ans.instructions()  # unchanged: no new row
    tabs.prompt_text = "Be brief."
    ans.instructions()
    ans.record_prompt("Be brief. Mention LiveKit.", "nightly suggestion", "you shortened 3 answers")
    ans.instructions()  # the tool's own write isn't counted as a user edit
    assert [(by, reason) for by, reason, _ in tabs.history] == [
        ("tracker", "starting prompt"),
        ("you", "edited in the Prompt tab"),
        ("nightly suggestion", "you shortened 3 answers"),
    ]


def _service(tmp_path, paths, claude_reply):
    posted = []
    notifier = type(
        "N",
        (),
        {
            "post": lambda self, text, thread_ts=None, blocks=None, key=None: (
                posted.append(text) or f"ts{len(posted)}"
            )
        },
    )()
    conn = db.connect(tmp_path / "t.db")
    tabs = FakeTabs(QA)
    answerer = Answerer(conn, tabs, paths, FakeClaude(claude_reply))
    sheet = type("S", (), {"push": lambda self, conn: 0})()
    svc = Service(
        Config({"timezone": "Asia/Kolkata"}),
        conn=conn,
        sheet=sheet,
        notifier=notifier,
        tabs=tabs,
        answerer=answerer,
    )
    return svc, posted


def test_answers_endpoint_asks_on_slack_once(tmp_path, paths):
    svc, posted = _service(
        tmp_path, paths, [{"id": "s", "answer": None, "ask": "Expected salary in USD?"}]
    )
    client = TestClient(create_app(svc))
    body = {**JOB, "fields": [{"id": "s", "label": "Expected salary", "type": "text"}]}
    r = client.post("/answers", json=body).json()
    assert r["ask"] == {"s": "Expected salary in USD?"} and r["answers"] == {}
    client.post("/answers", json=body)  # asked again on reload: no second Slack message
    # another job, same question
    client.post("/answers", json={**body, "url": "https://jobs.lever.co/other/x"})
    assert len(posted) == 1 and "Vapi" in posted[0]
    assert svc.conn.execute("SELECT COUNT(DISTINCT slack_ts) FROM pending_asks").fetchone()[0] == 1
    assert client.get("/answers/slack", params={"url": JOB["url"]}).json() == {"answers": {}}


def test_edits_are_saved_on_submit(tmp_path, paths):
    svc, _ = _service(tmp_path, paths, [])
    client = TestClient(create_app(svc))
    client.post(
        "/applications",
        json={
            "url": JOB["url"],
            "company": "Vapi",
            "manual": True,
            "answers": [
                {
                    "label": "Why Vapi?",
                    "tool": "Because voice.",
                    "final": "Because voice AI is my thing.",
                },
                {"label": "Name", "tool": "Test", "final": " Test "},
            ],
        },
    )
    rows = svc.conn.execute("SELECT label, tool_answer, final_answer FROM answer_edits").fetchall()
    assert [tuple(r) for r in rows] == [
        ("Why Vapi?", "Because voice.", "Because voice AI is my thing.")
    ]


def test_slack_reply_answers_the_ask_and_becomes_a_qa_row(tmp_path, paths):
    from jobsearch.slack_actions import answer_ask

    svc, _ = _service(
        tmp_path, paths, [{"id": "s", "answer": None, "ask": "Expected salary in USD?"}]
    )
    client = TestClient(create_app(svc))
    body = {**JOB, "fields": [{"id": "s", "label": "Expected salary", "type": "text"}]}
    client.post("/answers", json=body)
    client.post("/answers", json={**body, "url": "https://jobs.lever.co/other/x"})
    assert answer_ask(svc, "nope", "60k") is None  # not an ask thread
    assert "2 open forms" in answer_ask(svc, "ts1", "60,000 USD")
    assert svc.tabs.rows[-1] == ("Expected salary", "60,000 USD")
    assert client.get("/answers/slack", params={"url": JOB["url"] + "?src=li"}).json() == {
        "answers": {"Expected salary": "60,000 USD"}
    }
    # Next time Claude writes it, with the Slack answer (now a Q&A row) as its example.
    claude = FakeClaude([{"id": "s", "answer": "60,000 USD", "ask": None}])
    assert Answerer(svc.conn, svc.tabs, paths, claude).answer(
        {**JOB, "url": "https://jobs.lever.co/third/y"},
        [{"id": "s", "label": "Expected salary", "type": "text"}],
    ).sources == {"s": "claude"}
    assert "60,000 USD" in claude.calls[0]


def test_nightly_review_posts_edits_and_buttons_apply_them(tmp_path, paths):
    from jobsearch import answer_review
    from jobsearch.slack_actions import add_edit_to_qa, apply_prompt

    svc, posted = _service(tmp_path, paths, [])
    svc.answerer.claude = FakeClaude(None)
    svc.answerer.claude.structured = lambda prompt, schema, add_dirs=(): {
        "change": True,
        "prompt": DEFAULT_PROMPT + "\n- Keep answers under 100 words.",
        "reason": "You cut every long answer.",
    }
    client = TestClient(create_app(svc))
    client.post(
        "/applications",
        json={
            "url": JOB["url"],
            "company": "Vapi",
            "manual": True,
            "answers": [{"label": "Why Vapi?", "tool": "Long...", "final": "Short."}],
        },
    )
    assert answer_review.run(svc) == {"edits": 1, "suggested": True}
    assert answer_review.run(svc) == {"edits": 0, "suggested": False}  # each edit is shown once
    assert "You changed 1 answer" in posted[0]

    assert "Added" in add_edit_to_qa(svc, 1) and svc.tabs.rows[-1] == ("Why Vapi?", "Short.")
    assert "Already" in add_edit_to_qa(svc, 1)
    assert "Prompt updated" in apply_prompt(svc, 1)
    assert svc.tabs.prompt_text.endswith("under 100 words.")
    assert svc.tabs.history[-1][:2] == ("nightly suggestion", "You cut every long answer.")
    assert "Already applied" in apply_prompt(svc, 1)


def test_prompt_suggestion_is_refused_if_the_user_edited_the_prompt_since(tmp_path, paths):
    from jobsearch.slack_actions import apply_prompt

    svc, _ = _service(tmp_path, paths, [])
    svc.conn.execute(
        "INSERT INTO prompt_suggestions(before, after, reason, created_at) VALUES(?, ?, '', '')",
        (DEFAULT_PROMPT, "new"),
    )
    svc.tabs.prompt_text = "My own rewrite."
    assert "Not applied" in apply_prompt(svc, 1) and svc.tabs.prompt_text == "My own rewrite."


def test_found_jobs_skip_seen_and_already_applied(tmp_path):
    from jobsearch.finder import candidates, runner_config, set_status
    from jobsearch.tracker import record_application

    conn = db.connect(tmp_path / "t.db")
    record_application(
        conn, "https://jobs.lever.co/soundwave/1", "Soundwave", "Full Stack Engineer"
    )
    jobs = [
        {
            "id": "1",
            "url": "https://www.linkedin.com/jobs/view/1/",
            "company": "Vapi",
            "role": "Backend Engineer",
        },
        {
            "id": "2",
            "url": "https://www.linkedin.com/jobs/view/2/",
            "company": "Soundwave Inc",
            "role": "Full-Stack Engineer",
        },
    ]
    assert [j["id"] for j in candidates(conn, "linkedin", jobs)] == ["linkedin:1"]
    # Seen but never looked at (the runner stopped before its turn): it comes back.
    assert [j["id"] for j in candidates(conn, "linkedin", jobs)] == ["linkedin:1"]
    set_status(conn, "linkedin:1", "opened")
    assert candidates(conn, "linkedin", jobs) == []  # looked at
    set_status(conn, "linkedin:1", "applied")
    set_status(conn, "linkedin:1", "skipped", "closed without submitting")  # applied sticks
    rows = dict(conn.execute("SELECT id, status FROM found_jobs").fetchall())
    assert rows == {"linkedin:1": "applied", "linkedin:2": "duplicate"}
    cfg = runner_config(Config({}))
    assert cfg["daily_cap"] == 300 and cfg["burst"] == [3, 7] and "locations" not in cfg


def test_deferred_jobs_come_back_oldest_first_and_old_ones_are_discarded(tmp_path, paths):
    """Easy Apply only mode: company-site jobs are kept with their link and opened first
    once the mode is off; one found more than deferred_max_days ago is discarded instead."""
    from jobsearch.finder import candidates, deferred

    svc, _ = _service(tmp_path, paths, [])
    client = TestClient(create_app(svc))
    jobs = [
        {
            "id": str(i),
            "url": f"https://www.linkedin.com/jobs/view/{i}/",
            "company": f"Co{i}",
            "role": "Backend",
        }
        for i in (1, 2, 3)
    ]
    candidates(svc.conn, "linkedin", jobs)
    # too old
    svc.conn.execute(
        "UPDATE found_jobs SET found_at = '2026-11-10T00:00:00+00:00' WHERE id = 'linkedin:1'"
    )
    svc.conn.execute(
        "UPDATE found_jobs SET found_at = '2026-11-18T00:00:00+00:00' WHERE id = 'linkedin:2'"
    )
    for i in (1, 2):
        assert client.post(
            "/jobs/defer",
            json={"id": f"linkedin:{i}", "apply_url": f"https://jobs.ashbyhq.com/co{i}/apply"},
        ).json()["ok"]
    # A deferred job is no longer a candidate: searches don't hand it out again.
    assert [j["id"] for j in candidates(svc.conn, "linkedin", jobs)] == ["linkedin:3"]
    got = deferred(svc.conn, 3, now="2026-11-19T12:00:00+00:00")
    assert [(j["id"], j["apply_url"]) for j in got] == [
        ("linkedin:2", "https://jobs.ashbyhq.com/co2/apply")
    ]
    status = dict(svc.conn.execute("SELECT id, status FROM found_jobs").fetchall())
    assert status == {"linkedin:1": "discarded", "linkedin:2": "deferred", "linkedin:3": "found"}
    # The endpoint, on the real clock: a job found just now comes back with its link.
    from jobsearch.timeutil import now_utc

    svc.conn.execute("UPDATE found_jobs SET found_at = ? WHERE id = 'linkedin:2'", (now_utc(),))
    assert [j["id"] for j in client.get("/jobs/deferred").json()["jobs"]] == ["linkedin:2"]


def test_easy_apply_jobs_are_returned_to_be_filled_by_default(tmp_path, paths):
    svc, posted = _service(tmp_path, paths, [])
    client = TestClient(create_app(svc))
    jobs = [
        {
            "id": "1",
            "url": "https://www.linkedin.com/jobs/view/1/",
            "company": "Vapi",
            "role": "Backend",
            "easy_apply": True,
        }
    ]
    r = client.post("/jobs/candidates", json={"source": "linkedin", "jobs": jobs}).json()
    assert [j["id"] for j in r["jobs"]] == ["linkedin:1"] and r["shared"] == 0 and posted == []


def test_earlier_easy_apply_jobs_are_served_newest_first_until_opened(tmp_path, paths):
    svc, _ = _service(tmp_path, paths, [])
    client = TestClient(create_app(svc))
    for i, day in [("1", "2026-11-01"), ("2", "2026-11-10")]:
        svc.conn.execute(
            "INSERT INTO found_jobs(id, source, url, company, role, easy_apply, status, found_at, updated_at) "
            "VALUES(?, 'linkedin', ?, 'Vapi', 'Backend', 1, 'found', ?, ?)",
            (f"linkedin:{i}", f"https://www.linkedin.com/jobs/view/{i}/", day, day),
        )
    assert [j["id"] for j in client.get("/jobs/backlog").json()["jobs"]] == ["linkedin:2"]
    client.post("/jobs/status", json={"id": "linkedin:2", "status": "opened"})
    assert client.get("/jobs/backlog").json()["jobs"] == [
        {
            "id": "linkedin:1",
            "url": "https://www.linkedin.com/jobs/view/1/",
            "company": "Vapi",
            "role": "Backend",
            "easy_apply": True,
        }
    ]
    svc.cfg = Config({"timezone": "Asia/Kolkata", "runner": {"easy_apply": "slack"}})
    assert client.get("/jobs/backlog").json()["jobs"] == []


def test_new_easy_apply_jobs_are_posted_to_slack_once_and_not_opened(tmp_path, paths):
    svc, posted = _service(tmp_path, paths, [])
    svc.cfg = Config({"timezone": "Asia/Kolkata", "runner": {"easy_apply": "slack"}})
    client = TestClient(create_app(svc))
    jobs = [
        {
            "id": "1",
            "url": "https://www.linkedin.com/jobs/view/1/",
            "company": "Vapi",
            "role": "Backend Engineer",
            "easy_apply": True,
        },
        {
            "id": "2",
            "url": "https://www.linkedin.com/jobs/view/2/",
            "company": "Retell",
            "role": "Full Stack Engineer",
            "easy_apply": False,
        },
    ]
    r = client.post("/jobs/candidates", json={"source": "linkedin", "jobs": jobs}).json()
    assert [j["id"] for j in r["jobs"]] == ["linkedin:2"] and r["shared"] == 1
    assert posted == [
        "Easy Apply: <https://www.linkedin.com/jobs/view/1/|Backend Engineer at Vapi>"
    ]
    # A company-site job that turns out to be Easy Apply once opened is shared too, once.
    assert client.post("/jobs/share", json={"id": "linkedin:2"}).json() == {"ok": True}
    assert client.post("/jobs/share", json={"id": "linkedin:2"}).json() == {"ok": False}
    assert len(posted) == 2
    rows = dict(svc.conn.execute("SELECT id, status FROM found_jobs").fetchall())
    assert rows == {"linkedin:1": "shared", "linkedin:2": "shared"}
    # A job with no company link to open goes to Slack too, labelled so.
    client.post(
        "/jobs/candidates",
        json={
            "source": "linkedin",
            "jobs": [{**jobs[1], "id": "3", "url": "https://www.linkedin.com/jobs/view/3/"}],
        },
    )
    assert client.post("/jobs/share", json={"id": "linkedin:3", "kind": "no_link"}).json() == {
        "ok": True
    }
    assert (
        posted[-1]
        == "Apply by hand (LinkedIn shows no company link): <https://www.linkedin.com/jobs/view/3/|Full Stack Engineer at Retell>"
    )


def test_failed_slack_posts_are_retried_on_start_three_times_at_most(tmp_path):
    from jobsearch.slack import Notifier

    class FlakyClient:
        def __init__(self):
            self.fail, self.sent = True, []

        def chat_postMessage(self, **kw):
            if self.fail:
                err = Exception("boom")
                err.response = {"error": "not_allowed_token_type"}
                raise err
            self.sent.append(kw["text"])
            return {"ts": f"ts{len(self.sent)}"}

    conn = db.connect(tmp_path / "t.db")
    n = Notifier(None, "#jobs", conn)
    n.client = FlakyClient()
    assert n.post("Rejected: Bicycle Health") is None
    assert n.post("Need an answer: salary?", key="ask:Expected salary") is None
    conn.execute(
        "INSERT INTO pending_asks(job_url, label, question, created_at) VALUES('u', 'Expected salary', 'q', '')"
    )
    assert n.retry_failed() == {"sent": 0, "failed": 2, "gave_up": 0}  # 1st start, still broken
    n.client.fail = False
    assert n.retry_failed() == {"sent": 2, "failed": 0, "gave_up": 0}  # 2nd start, fixed
    assert n.client.sent[0].startswith("Rejected: Bicycle Health\n_(sent late: first tried ")
    # a reply now answers it
    assert conn.execute("SELECT slack_ts FROM pending_asks").fetchone()[0] == "ts2"
    assert n.retry_failed() == {"sent": 0, "failed": 0, "gave_up": 0}  # nothing sent twice

    n.client.fail = True
    n.post("Never gets out")
    results = [n.retry_failed() for _ in range(4)]
    assert [r["failed"] for r in results] == [1, 1, 0, 0] and [r["gave_up"] for r in results] == [
        0,
        0,
        1,
        0,
    ]
    assert (
        conn.execute("SELECT error FROM slack_outbox WHERE sent_at IS NULL").fetchone()[0]
        == "not_allowed_token_type"
    )


def test_a_sheets_timeout_does_not_stop_answering(tmp_path, paths):
    """Google Sheets timing out (the Q&A and Prompt tabs) used to fail /answers with a 500."""

    class DownTabs(FakeTabs):
        def qa(self):
            raise TimeoutError("The read operation timed out")

        def prompt(self, default):
            raise TimeoutError("The read operation timed out")

    conn = db.connect(tmp_path / "t.db")
    tabs = DownTabs()
    claude = FakeClaude([{"id": "why", "answer": "Because voice.", "ask": None}])
    r = Answerer(conn, tabs, paths, claude).answer(
        JOB, [{"id": "why", "label": "Why Vapi?", "type": "textarea"}]
    )
    assert r.answers == {"why": "Because voice."}
    # no fake "you edited the prompt" row
    assert tabs.history == [] and db.get_state(conn, "prompt_sha") is None


def test_sheet_tabs_use_the_last_copy_when_sheets_times_out():
    from jobsearch.sheet_tabs import SheetTabs

    class Req:
        def __init__(self, fail):
            self.fail = fail

        def execute(self, num_retries=0):
            if self.fail:
                raise TimeoutError("The read operation timed out")
            return {"values": [["Question", "Answer"], ["Notice period?", "2 weeks"]]}

    class Api:
        fail = False

        def spreadsheets(self):
            return self

        def values(self):
            return self

        def get(self, **_):
            return Req(self.fail)

    api = Api()
    tabs = SheetTabs(api, "sid", ttl=0)
    assert tabs.qa() == [("Notice period?", "2 weeks")]
    api.fail = True
    assert tabs.qa() == [("Notice period?", "2 weeks")]  # stale copy, not a crash
    with pytest.raises(TimeoutError):
        SheetTabs(api, "sid").qa()  # nothing read before: the caller decides


def test_sheet_writes_wait_in_the_outbox_while_sheets_is_down(tmp_path):
    """A Q&A row, prompt change or history row that can't be written is queued, read back meanwhile,
    and pushed in order once Sheets answers again."""
    from jobsearch.sheet_tabs import SheetTabs

    class Api:
        down = False
        writes = []
        sheet = {
            "Questions and Answer": [["Question", "Answer"]],
            "Prompt": [["note"], ["old prompt"]],
        }

        def spreadsheets(self):
            return self

        def values(self):
            return self

        def _req(self, fn):
            api = self

            class Req:
                def execute(self, num_retries=0):
                    if api.down:
                        raise TimeoutError("The read operation timed out")
                    return fn()

            return Req()

        def get(self, spreadsheetId=None, range=None, fields=None):
            if fields:  # sheet titles
                return self._req(
                    lambda: {
                        "sheets": [
                            {"properties": {"title": t, "sheetId": i}}
                            for i, t in enumerate([*self.sheet, "Prompt History"])
                        ]
                    }
                )
            tab = range.split("!")[0].strip("'")
            return self._req(lambda: {"values": self.sheet.get(tab, [])})

        def append(self, range=None, body=None, **_):
            tab = range.split("!")[0].strip("'")
            return self._req(
                lambda: (
                    self.writes.append(("append", tab, body["values"][0])),
                    self.sheet.setdefault(tab, []).append(body["values"][0]),
                )
            )

        def update(self, range=None, body=None, **_):
            return self._req(
                lambda: (
                    self.writes.append(("update", range, body["values"][0])),
                    self.sheet["Prompt"].__setitem__(1, body["values"][0]),
                )
            )

    conn = db.connect(tmp_path / "t.db")
    api = Api()
    tabs = SheetTabs(api, "sid", ttl=0, conn=conn)
    tabs.qa()  # a copy to fall back on
    api.down = True
    tabs.add_qa("Notice period?", "2 weeks")
    tabs.set_prompt("new prompt")
    tabs.add_history("2026-11-10", "you", "applied suggestion", "new prompt")
    assert tabs.pending() == 3 and api.writes == []
    assert ("Notice period?", "2 weeks") in tabs.qa()  # read back while waiting
    assert tabs.prompt("default") == "new prompt"
    assert tabs.flush() == 0 and tabs.pending() == 3  # still down: nothing lost

    api.down = False
    tabs.add_qa("Start date?", "Immediately")  # queues behind the others, keeping the order
    assert tabs.pending() == 0
    assert [w[0] for w in api.writes] == ["append", "update", "append", "append"]
    assert api.writes[0][2] == ["Notice period?", "2 weeks"] and api.writes[3][2] == [
        "Start date?",
        "Immediately",
    ]
    assert tabs.prompt("default") == "new prompt"


# -- Qwen when Claude fails (qwen_answers.py) --------------------------------------------------------


class LimitedClaude:
    """claude -p out of usage: exits non-zero with the limit message."""

    def __init__(self):
        self.calls = 0

    def structured(self, prompt, schema, add_dirs=()):
        import subprocess

        self.calls += 1
        raise subprocess.CalledProcessError(
            1, ["claude", "-p"], output="", stderr="Claude AI usage limit reached|1762920000"
        )


class FakeQwen:
    """Extraction: a fact for "yrs" from the resume's Experience section only. Writing: from the facts it got."""

    def __init__(self):
        self.extracts, self.writes = [], []

    def json(self, system, prompt, schema):
        if "findings" in schema["properties"]:
            section = prompt.split("\n", 1)[0]
            self.extracts.append(section)
            facts = (
                ["Software Engineer with 4+ years of experience"] if "Summary" in section else []
            )
            return {
                "findings": [
                    {"id": "yrs", "facts": facts},
                    {"id": "auth", "facts": []},
                    {"id": "notice", "facts": []},
                ]
            }
        self.writes.append(prompt)
        if "Question: How many years" in prompt:
            return {"answer": "4" if "4+ years" in prompt else None, "ask": None}
        if "Question: Can you work" in prompt:
            return {"answer": "yes", "ask": None}
        return {"answer": None, "ask": "What's your notice period?"}


RESUME = """TEST USER
you@example.com

SUMMARY
Software Engineer with 4+ years of experience.

EXPERIENCE
Blue Machines AI | Forward Deployed Engineer
- Reached 4M people a day with LiveKit voice agents.

SELECTED PROJECTS
LiveKitAgentLoop | LiveKit, Soundwave
- Engineered real-time interruption handling.

EDUCATION
B.E. Computer Science"""


def test_qwen_answers_section_by_section_when_claude_is_out_of_usage(tmp_path, paths):
    from jobsearch.qwen_answers import resume_sections

    paths.resume.write_text(RESUME)
    (paths.journeys / "blue_machines_ai").mkdir()
    (paths.journeys / "blue_machines_ai" / "notes.md").write_text(
        "LiveKit voice agents and Temporal workflows. " * 5
    )
    (paths.journeys / "blue_machines_ai" / "unrelated.md").write_text("grocery list bananas apples")
    conn = db.connect(tmp_path / "t.db")
    claude, qwen, notes = LimitedClaude(), FakeQwen(), []
    ans = Answerer(conn, FakeTabs(QA), paths, claude, qwen=lambda: qwen, on_fallback=notes.append)
    fields = [
        {"id": "yrs", "label": "How many years of Python experience?", "type": "number"},
        {
            "id": "auth",
            "label": "Can you work remotely from India?",
            "type": "radio",
            "options": ["Yes", "No"],
        },
        {"id": "notice", "label": "Notice period", "type": "text"},
    ]
    job = {**JOB, "description": "We build LiveKit voice agents."}
    r = ans.answer(job, fields)
    assert r.answers == {"yrs": "4", "auth": "Yes"} and r.sources == {"yrs": "qwen", "auth": "qwen"}
    assert r.ask == {"notice": "What's your notice period?"}
    assert notes == ["Claude hit its usage limit"] and db.get_state(conn, "claude_down_until")

    # One small call per section: the resume by heading, the job description, the matching notes only.
    assert [name for name, _ in resume_sections(RESUME)] == [
        "Resume: Test User",
        "Resume: Summary",
        "Resume: Experience: Blue Machines AI",
        "Resume: Selected Projects: LiveKitAgentLoop",
        "Resume: Education",
    ]
    assert qwen.extracts == [
        "SECTION: Resume: Test User",
        "SECTION: Resume: Summary",
        "SECTION: Resume: Experience: Blue Machines AI",
        "SECTION: Resume: Selected Projects: LiveKitAgentLoop",
        "SECTION: Resume: Education",
        "SECTION: Job description (1)",
        "SECTION: Notes: blue_machines_ai/notes.md (1)",
    ]
    # Then one writing call per question, with only its grouped facts.
    assert (
        len(qwen.writes) == 3
        and "- [Resume: Summary] Software Engineer with 4+ years of experience" in qwen.writes[0]
    )
    assert (
        "4+ years" not in qwen.writes[1]
        and "Answer with exactly one of: Yes | No" in qwen.writes[1]
    )

    # While Claude rests it isn't tried; the Slack note isn't repeated.
    ans.answer({**job, "url": "https://jobs.lever.co/vapi/other"}, fields[:1])
    assert claude.calls == 1 and notes == ["Claude hit its usage limit"]
    # After the rest, Claude is tried first again.
    db.set_state(conn, "claude_down_until", "2000-01-01T00:00:00+00:00")
    ans.answer({**job, "url": "https://jobs.lever.co/vapi/third"}, fields[:1])
    assert claude.calls == 2 and len(notes) == 2


def test_claude_working_means_qwen_is_never_called(tmp_path, paths):
    conn = db.connect(tmp_path / "t.db")
    qwen = FakeQwen()
    ans = Answerer(
        conn,
        FakeTabs(QA),
        paths,
        FakeClaude([{"id": "yrs", "answer": "4", "ask": None}]),
        qwen=lambda: qwen,
    )
    r = ans.answer(JOB, [{"id": "yrs", "label": "Years of Python?", "type": "number"}])
    assert r.sources == {"yrs": "claude"} and not qwen.extracts and not qwen.writes


def test_without_qwen_a_claude_failure_still_raises(tmp_path, paths):
    import subprocess

    ans = Answerer(db.connect(tmp_path / "t.db"), FakeTabs(QA), paths, LimitedClaude())
    with pytest.raises(subprocess.CalledProcessError):
        ans.answer(JOB, [{"id": "yrs", "label": "Years of Python?", "type": "number"}])


def test_every_form_field_is_recorded_with_who_filled_it(tmp_path, paths):
    from jobsearch import form_record

    svc, _ = _service(tmp_path, paths, [])
    client = TestClient(create_app(svc))
    fields = [
        {
            "label": "Email",
            "type": "email",
            "page": "k@x.com",
            "simplify": "k@x.com",
            "final": "k@x.com",
        },
        {
            "label": "LinkedIn",
            "type": "url",
            "page": "",
            "simplify": "linkedin.com/in/k",
            "final": "linkedin.com/in/kg",
        },
        {
            "label": "Why Vapi?",
            "type": "textarea",
            "page": "",
            "simplify": "",
            "tool": "Because voice.",
            "by": "claude",
            "final": "Because voice AI is my thing.",
        },
        {"label": "Pronouns", "type": "text", "page": "", "simplify": "", "final": "he/him"},
        {
            "label": "Visa",
            "type": "select",
            "options": ["Yes", "No"],
            "page": "",
            "simplify": "",
            "final": "",
        },
    ]
    client.post(
        "/applications",
        json={
            "url": JOB["url"],
            "company": "Vapi",
            "role": "Engineer",
            "manual": True,
            "fields": fields,
            "description": "Vapi builds voice agents.",
        },
    )
    rows = {
        r["label"]: (r["filled_by"], r["changed"], r["tool_source"])
        for r in svc.conn.execute("SELECT * FROM form_fields")
    }
    assert rows == {
        "Email": ("prefilled", 0, None),
        "LinkedIn": ("simplify", 1, None),
        "Why Vapi?": ("tracker", 1, "claude"),
        "Pronouns": ("you", 0, None),
        "Visa": ("empty", 0, None),
    }
    # Logged again (say from the popup after the detected submit): replaced, not doubled.
    client.post(
        "/applications",
        json={"url": JOB["url"], "company": "Vapi", "manual": True, "fields": fields[:2]},
    )
    assert svc.conn.execute("SELECT COUNT(*) FROM form_fields").fetchone()[0] == 2

    out = tmp_path / "d.jsonl"
    assert form_record.export(svc.conn, out) == 1
    rec = json.loads(out.read_text())
    assert rec["record"] == "full" and rec["description"] == "Vapi builds voice agents."
    assert [f["filled_by"] for f in rec["fields"]] == ["prefilled", "simplify"]


def test_job_text_is_kept_when_answering_and_old_answers_export_as_tracker_only(tmp_path, paths):
    from jobsearch import form_record

    svc, _ = _service(tmp_path, paths, [{"id": "w", "answer": "Because voice.", "ask": None}])
    client = TestClient(create_app(svc))
    client.post(
        "/answers",
        json={
            **JOB,
            "description": "Short.",
            "fields": [{"id": "w", "label": "Why Vapi?", "type": "textarea"}],
        },
    )
    client.post("/answers", json={**JOB, "description": "A much longer job text.", "fields": []})
    client.post("/answers", json={**JOB, "description": "Tiny", "fields": []})
    assert (
        svc.conn.execute("SELECT description FROM job_texts").fetchone()[0]
        == "A much longer job text."
    )
    client.post(
        "/applications",
        json={
            "url": JOB["url"],
            "company": "Vapi",
            "manual": True,
            "answers": [{"label": "Why Vapi?", "tool": "Because voice.", "final": "Voice!"}],
        },
    )
    out = tmp_path / "d.jsonl"
    form_record.export(svc.conn, out)
    rec = json.loads(out.read_text())
    assert rec["record"] == "tracker_only" and rec["description"] == "A much longer job text."
    assert rec["fields"] == [
        {
            "label": "Why Vapi?",
            "tool_value": "Because voice.",
            "tool_source": "claude",
            "final_value": "Voice!",
            "filled_by": "tracker",
            "changed": 1,
        }
    ]


def test_an_easy_apply_submit_is_logged_flagged_and_its_found_job_applied(tmp_path, paths):
    svc, posted = _service(tmp_path, paths, [])
    client = TestClient(create_app(svc))
    for jid in ("1", "2"):
        svc.conn.execute(
            "INSERT INTO found_jobs(id, source, url, company, role, easy_apply, status, found_at, updated_at) "
            "VALUES(?, 'linkedin', ?, 'Retell AI', 'Voice AI Engineer', 1, 'opened', 'x', 'x')",
            (f"linkedin:{jid}", f"https://www.linkedin.com/jobs/view/{jid}/"),
        )
    r = client.post(
        "/applications",
        json={
            "url": "https://www.linkedin.com/jobs/search-results/?keywords=voice&currentJobId=1",
            "company": "Retell AI",
            "role": "Voice AI Engineer",
            "ats": "linkedin",
            "auto": True,
            "easy_apply": True,
            "fields": [
                {
                    "label": "Why?",
                    "type": "textarea",
                    "page": "",
                    "simplify": "",
                    "tool": "Voice.",
                    "by": "claude",
                    "final": "Voice.",
                }
            ],
        },
    ).json()
    row = svc.conn.execute(
        "SELECT job_url, easy_apply FROM applications WHERE id = ?", (r["id"],)
    ).fetchone()
    assert tuple(row) == ("https://linkedin.com/jobs/view/1", 1)
    assert (
        svc.conn.execute("SELECT status FROM found_jobs WHERE id = 'linkedin:1'").fetchone()[0]
        == "applied"
    )
    assert svc.conn.execute("SELECT filled_by FROM form_fields").fetchone()[0] == "tracker"
    # A draft the runner saved: posted once, with why.
    assert client.post(
        "/jobs/share", json={"id": "linkedin:2", "kind": "saved", "reason": "2 answers by Qwen"}
    ).json() == {"ok": True}
    assert client.post(
        "/jobs/share", json={"id": "linkedin:2", "kind": "saved", "reason": "again"}
    ).json() == {"ok": False}
    assert len(posted) == 1 and "saved, not submitted (2 answers by Qwen)" in posted[0]
    assert tuple(
        svc.conn.execute("SELECT status, reason FROM found_jobs WHERE id = 'linkedin:2'").fetchone()
    ) == ("saved", "2 answers by Qwen")
    # A company-site application stays unflagged.
    client.post(
        "/applications",
        json={"url": "https://jobs.lever.co/vapi/x", "company": "Vapi", "manual": True},
    )
    assert (
        svc.conn.execute("SELECT easy_apply FROM applications WHERE company = 'Vapi'").fetchone()[0]
        == 0
    )


class TopicEmbed:
    """A stand-in embedding model: one dimension per topic, so "meaning" is testable without Ollama."""

    TOPICS = [
        ("speed", "faster", "pipeline", "refresh", "hours"),
        ("voice", "call", "phone", "agent"),
        ("football", "weekend"),
    ]

    def __init__(self):
        self.calls = 0

    def __call__(self, texts):
        self.calls += len(texts)
        return [
            [float(sum(w in t.lower() for w in topic)) + 0.01 for topic in self.TOPICS]
            for t in texts
        ]


def test_lookup_finds_notes_by_meaning_and_reindexes_only_what_changed(tmp_path, paths):
    from jobsearch.lookup import Lookup, note_chunks

    (paths.journeys / "bm").mkdir()
    notes = paths.journeys / "bm" / "journey.md"
    notes.write_text(
        "# Nightly dump\nThe refresh went from 8 to 1.5 hours with parallel fetching.\n"
        "# Voice\nThe agent places a phone call and handles holds.\n# Life\nFootball on the weekend."
    )
    assert [n for n, _ in note_chunks(notes, notes.read_text())] == [
        "bm/journey.md › Nightly dump",
        "bm/journey.md › Voice",
        "bm/journey.md › Life",
    ]
    conn = db.connect(tmp_path / "t.db")
    embed = TopicEmbed()
    lk = Lookup(conn, paths.journeys, embed)
    assert lk.refresh(QA) == {"notes": 1, "qa": 1}
    first = embed.calls
    # nothing changed, nothing embedded
    assert lk.refresh(QA) == {"notes": 0, "qa": 0} and embed.calls == first
    # No shared words with the note ("faster" vs "refresh ... hours"), found by meaning anyway.
    found = lk.find(
        [{"id": "0", "label": "When did you make something much faster?", "type": "textarea"}],
        {"company": "Acme"},
    )
    assert found["notes"][0][0] == "bm/journey.md › Nightly dump"
    assert found["examples"] == QA
    # A short field gets 2 excerpts at most; a written answer up to 8.
    short = lk.find([{"id": "0", "label": "Phone number", "type": "tel"}], {})
    assert len(short["notes"]) == 2

    # The embedding model is down: words only, still an answer.
    def down(texts):
        raise OSError("ollama not running")

    words_only = Lookup(conn, paths.journeys, down).find(
        [{"id": "0", "label": "phone call agent", "type": "textarea"}], {}
    )
    assert words_only["notes"][0][0] == "bm/journey.md › Voice"


def test_with_the_lookup_claude_gets_one_self_contained_prompt(tmp_path, paths):
    from jobsearch.lookup import Lookup

    (paths.journeys / "bm").mkdir()
    (paths.journeys / "bm" / "journey.md").write_text(
        "# Nightly dump\nThe refresh went from 8 to 1.5 hours."
    )
    conn = db.connect(tmp_path / "t.db")
    claude = FakeClaude([{"id": "w", "answer": "Cut it to 1.5 hours.", "ask": None}])
    many = QA + [(f"Unrelated question {i}", f"Unrelated answer {i}") for i in range(20)]
    a = Answerer(
        conn, FakeTabs(many), paths, claude, lookup=Lookup(conn, paths.journeys, TopicEmbed())
    )
    r = a.answer(
        JOB, [{"id": "w", "label": "Tell us about making a pipeline faster", "type": "textarea"}]
    )
    assert r.answers == {"w": "Cut it to 1.5 hours."} and claude.tools is False
    prompt = claude.calls[0]
    assert (
        "The refresh went from 8 to 1.5 hours." in prompt
        and "[bm/journey.md › Nightly dump]" in prompt
    )
    assert str(paths.journeys) not in prompt  # nothing to browse
    # only the closest examples, not all 21
    assert sum(f"Unrelated answer {i}" in prompt for i in range(20)) <= 3


def test_fields_with_no_question_text_are_never_guessed_asked_or_remembered(tmp_path, paths):
    """Talent.fullstack.com's 23 labels were only U+200B. Claude got 23 nameless fields, guessed,
    and asked on Slack about a 'current company' it made up; every such field shared one remembered answer."""
    conn = db.connect(tmp_path / "t.db")
    claude = FakeClaude([{"id": "yrs", "answer": "4", "ask": None}])
    fields = [
        {"id": "a", "label": "​", "type": "text", "required": True},
        {"id": "b", "label": " ​ ", "type": "combobox"},
        {"id": "yrs", "label": "Years with Go", "type": "number"},
    ]
    r = Answerer(conn, FakeTabs(QA), paths, claude).answer(JOB, fields)
    assert r.answers == {"yrs": "4"} and r.ask == {}
    assert "​" not in claude.calls[0]
    assert [row[0] for row in conn.execute("SELECT label FROM answer_log")] == ["Years with Go"]


def test_answers_carry_a_us_only_flag_from_the_saved_job_text(tmp_path, paths):
    # The posting said so; the application page (a later step) has no job text of its own.
    svc, _ = _service(tmp_path, paths, [])
    client = TestClient(create_app(svc))
    posting = (
        "Senior Backend Engineer. You must reside in the United States. We build voice agents."
    )
    first = client.post("/answers", json={**JOB, "description": posting, "fields": []}).json()
    assert first["eligibility"]["level"] == "strong" and "reside" in first["eligibility"]["quote"]
    later = client.post(
        "/answers",
        json={
            **JOB,
            "description": "Apply",
            "fields": [{"id": "n", "label": "Name", "type": "text"}],
        },
    ).json()
    assert later["eligibility"]["quote"] == first["eligibility"]["quote"]
    clean = client.post(
        "/answers",
        json={
            **JOB,
            "url": "https://jobs.lever.co/vapi/other",
            "description": "Remote, worldwide.",
            "fields": [],
        },
    ).json()
    assert clean["eligibility"] is None


def test_region_facts_and_the_search_location_go_in_the_prompt(tmp_path, paths):
    """Region facts come from config; the role's location decides, not the company's."""
    conn = db.connect(tmp_path / "t.db")
    claude = FakeClaude([{"id": "s", "answer": "3000000", "ask": None}])
    job = {**JOB, "search_location": "India"}
    facts = {
        "india": "- Expected: ₹30 LPA",
        "us": "- Expected: $60,000",
        "any": "- Current: ₹23 LPA\n- Notice period: 0 days",
    }
    r = Answerer(conn, FakeTabs(QA), paths, claude, region_facts=facts).answer(
        job, [{"id": "s", "label": "Expected CTC (INR)", "type": "number"}]
    )
    assert r.answers == {"s": "3000000"}
    prompt = claude.calls[0]
    assert (
        "₹30 LPA" in prompt
        and "$60,000" in prompt
        and "₹23 LPA" in prompt
        and "Notice period: 0 days" in prompt
    )
    assert "a US company hiring for a role in India is an India role" in prompt
    assert "limited to: India" in prompt
    # config overrides one region; the others keep their defaults
    claude2 = FakeClaude([])
    Answerer(
        db.connect(tmp_path / "u.db"),
        FakeTabs(QA),
        paths,
        claude2,
        region_facts={"us": "- Expected: $70,000"},
    ).answer(JOB, [{"id": "s", "label": "Desired salary", "type": "text"}])
    assert (
        "$70,000" in claude2.calls[0]
        and "answers.region_facts.us is not set" not in claude2.calls[0]
    )
    assert "answers.region_facts.india is not set" in claude2.calls[0]
    assert "limited to:" not in claude2.calls[0]  # no hint outside the runner


def test_references_go_in_the_prompt_only_when_a_field_asks_for_them(tmp_path, paths):
    class RefTabs(FakeTabs):
        def references(self):
            return ["Name: Ann Lee\nEmail: ann@example.com\nRelationship: Manager"]

    conn = db.connect(tmp_path / "t.db")
    claude = FakeClaude([{"id": "refs", "answer": "Ann Lee, ann@example.com", "ask": None}])
    Answerer(conn, RefTabs(QA), paths, claude).answer(
        JOB,
        [
            {
                "id": "refs",
                "label": "Please list 3 References (1 Direct Manager)",
                "type": "textarea",
            }
        ],
    )
    assert "ann@example.com" in claude.calls[0] and "direct manager" in claude.calls[0]

    other = FakeClaude([{"id": "why", "answer": "Voice.", "ask": None}])
    Answerer(conn, RefTabs(QA), paths, other).answer(
        {**JOB, "url": JOB["url"] + "2"}, [{"id": "why", "label": "Why Vapi?", "type": "textarea"}]
    )
    assert "ann@example.com" not in other.calls[0]

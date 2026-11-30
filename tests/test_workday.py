"""The tracker's side of Workday: the password only for Workday hosts, accounts, verification links."""

import base64

from fastapi.testclient import TestClient

from jobsearch import db
from jobsearch.config import Config
from jobsearch.server import create_app
from jobsearch.service import Service
from jobsearch.workday import is_workday_host, notify_text, verify_link


class _Req:
    def __init__(self, result):
        self.result = result

    def execute(self, num_retries=0):
        return self.result


class FakeGmail:
    def __init__(self, msgs):
        self.msgs, self.queries = msgs, []

    def users(self):
        return self

    def messages(self):
        return self

    def list(self, userId, q, maxResults=None):
        self.queries.append(q)
        return _Req({"messages": [{"id": i} for i in self.msgs]})

    def get(self, userId, id, format=None):
        return _Req(self.msgs[id])


def html_msg(body):
    data = base64.urlsafe_b64encode(body.encode()).decode()
    return {"payload": {"mimeType": "text/html", "body": {"data": data}}}


def make_client(tmp_path, monkeypatch, password="Pw!12345abc", gmail=None):
    if password:
        monkeypatch.setenv("WORKDAY_PASSWORD", password)
    else:
        monkeypatch.delenv("WORKDAY_PASSWORD", raising=False)
    posted, main = [], []
    fake = lambda out: type("N", (), {"post": lambda self, text, **_: out.append(text)})()  # noqa: E731
    svc = Service(
        Config({}), conn=db.connect(tmp_path / "t.db"), gmail_api=gmail, notifier=fake(main)
    )
    svc._workday_notifier = fake(posted)  # Workday's own channel
    svc._main_posts = main
    return TestClient(create_app(svc)), svc, posted


def test_the_password_is_only_given_for_workday_sites(tmp_path, monkeypatch):
    client, _, _ = make_client(tmp_path, monkeypatch)
    assert client.get(
        "/workday/password", params={"host": "acme.wd5.myworkdayjobs.com"}
    ).json() == {"password": "Pw!12345abc"}
    assert client.get("/workday/password", params={"host": "evil.example.com"}).status_code == 403
    assert (
        client.get("/workday/password", params={"host": "myworkdayjobs.com.evil.com"}).status_code
        == 403
    )
    assert is_workday_host("acme.wd1.myworkdaysite.com") and not is_workday_host("jobs.lever.co")


def test_no_password_set_is_a_404(tmp_path, monkeypatch):
    client, _, _ = make_client(tmp_path, monkeypatch, password=None)
    assert (
        client.get("/workday/password", params={"host": "acme.wd5.myworkdayjobs.com"}).status_code
        == 404
    )


def test_accounts_are_remembered_and_pings_go_to_slack(tmp_path, monkeypatch):
    client, svc, posted = make_client(tmp_path, monkeypatch)
    assert (
        client.post(
            "/workday/account", json={"host": "Acme.wd5.myworkdayjobs.com", "kind": "create"}
        ).status_code
        == 200
    )
    client.post("/workday/account", json={"host": "acme.wd5.myworkdayjobs.com", "kind": "signin"})
    assert [r["host"] for r in svc.conn.execute("SELECT host FROM workday_accounts")] == [
        "acme.wd5.myworkdayjobs.com"
    ]
    client.post(
        "/workday/notify",
        json={
            "kind": "submitted",
            "url": "https://acme.wd5.myworkdayjobs.com/x",
            "company": "Acme",
            "role": "Backend Engineer",
        },
    )
    assert posted == [
        notify_text(
            "submitted", "Acme", "Backend Engineer", "https://acme.wd5.myworkdayjobs.com/x", None
        )
    ]
    assert "submitted on Workday" in posted[0]
    assert svc._main_posts == []  # Workday notes go to #jobs_workday only


def test_the_verification_link_must_be_to_the_same_workday_site():
    gmail = FakeGmail(
        {
            "phish": html_msg('<a href="https://evil.com/acme/verify?t=1">Verify</a>'),
            "other": html_msg(
                '<a href="https://other.wd5.myworkdayjobs.com/activate?t=2">Activate</a>'
            ),
            "good": html_msg(
                '<a href="https://acme.wd5.myworkdayjobs.com/en-US/careers/activate/abc?t=3&amp;x=1">Verify your account</a>'
            ),
        }
    )
    assert (
        verify_link(gmail, "acme.wd5.myworkdayjobs.com")
        == "https://acme.wd5.myworkdayjobs.com/en-US/careers/activate/abc?t=3&x=1"
    )
    assert gmail.queries == ["newer_than:1h acme"]
    assert (
        verify_link(
            FakeGmail({"phish": html_msg('<a href="https://evil.com/verify">x</a>')}),
            "acme.wd5.myworkdayjobs.com",
        )
        is None
    )


def test_jobs_exhausted_goes_to_the_main_slack_channel(tmp_path, monkeypatch):
    client, svc, posted = make_client(tmp_path, monkeypatch)
    r = client.post(
        "/runner/exhausted",
        json={"searches": ["backend engineer", "voice ai"], "where": "India, Remote"},
    )
    assert r.json() == {"ok": True}
    assert len(svc._main_posts) == 1 and posted == []
    msg = svc._main_posts[0]
    assert (
        "Jobs exhausted" in msg
        and '"backend engineer", "voice ai"' in msg
        and "(India, Remote)" in msg
    )

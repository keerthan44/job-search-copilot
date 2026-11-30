"""The local server refuses other sites: Host check, X-Jobs-Token, JSON-only bodies."""

import os
import stat

import pytest
from fastapi.testclient import TestClient

from jobsearch import db, outreach_send, server
from jobsearch.config import Config
from jobsearch.server import create_app
from jobsearch.service import Service

from .conftest import TEST_TOKEN

BASE = "http://127.0.0.1:8765"
GOOD = {"X-Jobs-Token": TEST_TOKEN}


class Notes:
    def post(self, *a, **k):
        return None

    def retry_failed(self):
        return None


@pytest.fixture
def app(tmp_path):
    svc = Service(
        Config({"timezone": "Asia/Kolkata", "server": {"port": 8765}}),
        conn=db.connect(tmp_path / "t.db"),
        notifier=Notes(),
    )
    return create_app(svc)


def client(app, headers=None, base_url=BASE):
    return TestClient(app, base_url=base_url, headers=headers or {})


def test_no_token_is_401(app):
    c = client(app)
    assert c.get("/leads/data").status_code == 401
    assert (
        c.get("/workday/password", params={"host": "acme.wd1.myworkdayjobs.com"}).status_code == 401
    )
    assert c.get("/files/cover_letter").status_code == 401


def test_wrong_token_is_401(app):
    assert client(app, {"X-Jobs-Token": "nope"}).get("/leads/data").status_code == 401


def test_good_token_and_host(app):
    r = client(app, GOOD).get("/leads/data")
    assert r.status_code == 200 and "leads" in r.json()


@pytest.mark.parametrize("base", ["http://evil.example:8765", "http://testserver"])
def test_wrong_host_is_refused(app, base):
    # DNS rebinding: a page on evil.example resolved to 127.0.0.1 still sends Host: evil.example.
    c = client(app, GOOD, base_url=base)
    assert c.get("/leads/data").status_code == 400
    assert c.get("/leads").status_code == 400  # the dashboards too


def test_other_port_in_host_is_refused(app):
    # Served on 8765, a Host naming another port isn't ours.
    assert (
        client(app, GOOD).get("/leads/data", headers={"Host": "127.0.0.1:9999"}).status_code == 400
    )


def test_localhost_is_a_good_host(app):
    assert client(app, GOOD, base_url="http://localhost:8765").get("/leads/data").status_code == 200


def test_post_without_json_content_type_is_refused(app):
    c = client(app, GOOD)
    # A no-cors fetch with a Blob/string body: text/plain or no type at all.
    r = c.post(
        "/jobs/status",
        content=b'{"id":"x","status":"applied"}',
        headers={"content-type": "text/plain"},
    )
    assert r.status_code == 415
    r = c.post(
        "/jobs/status", content=b'{"id":"x","status":"applied"}', headers={"content-type": ""}
    )
    assert r.status_code == 415
    assert c.post("/jobs/status", json={"id": "x", "status": "applied"}).status_code == 200


def test_send_all_needs_the_token(app, monkeypatch):
    called = []
    monkeypatch.setattr(outreach_send, "schedule_all", lambda svc: called.append(1) or {"count": 0})
    # What any web page can do: a simple POST, no preflight, no token.
    r = client(app).post("/outreach/send-all", content=b"", headers={"content-type": "text/plain"})
    assert r.status_code == 401 and called == []
    assert client(app, GOOD).post("/outreach/send-all").status_code == 200 and called == [1]


def test_dashboard_pages_carry_the_token_and_cannot_be_framed(app):
    c = client(app)  # no token needed for the page itself
    for path in ("/leads", "/ats", "/outreach"):
        r = c.get(path)
        assert r.status_code == 200
        assert f'<meta name="jobs-token" content="{TEST_TOKEN}">' in r.text
        assert r.headers["x-frame-options"] == "DENY"
    assert c.get("/leads/static/theme.js").status_code == 200
    assert c.get("/health").status_code == 200


def test_cors_preflight_from_an_extension(app):
    origin = "chrome-extension://" + "a" * 32
    r = client(app).options(
        "/applications",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-jobs-token",
        },
    )
    assert r.status_code == 200 and r.headers["access-control-allow-origin"] == origin
    r = client(app).options(
        "/applications",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert r.headers.get("access-control-allow-origin") is None


def test_allowed_extension_ids_limit_cors(tmp_path):
    svc = Service(
        Config({"timezone": "Asia/Kolkata", "server": {"allowed_extension_ids": ["b" * 32]}}),
        conn=db.connect(tmp_path / "t.db"),
        notifier=Notes(),
    )
    c = client(create_app(svc))
    pre = {"Access-Control-Request-Method": "POST"}
    assert (
        c.options(
            "/applications", headers={"Origin": "chrome-extension://" + "b" * 32, **pre}
        ).status_code
        == 200
    )
    assert (
        c.options(
            "/applications", headers={"Origin": "chrome-extension://" + "a" * 32, **pre}
        ).status_code
        == 400
    )


def test_token_is_made_once_and_written_private(tmp_path, monkeypatch):
    monkeypatch.delenv("JOBS_API_TOKEN")
    env = tmp_path / ".env"
    env.write_text("SLACK_BOT_TOKEN=xoxb-1")  # no trailing newline
    files = [tmp_path / "ext" / "local_token.js", tmp_path / "email" / "local_token.js"]
    for f in files:
        f.parent.mkdir()
    monkeypatch.setattr(server, "ENV_FILE", env)
    monkeypatch.setattr(server, "_token_files", lambda: files)
    token = server.ensure_api_token()
    assert len(token) >= 40
    assert env.read_text().splitlines()[0] == "SLACK_BOT_TOKEN=xoxb-1"
    assert f"JOBS_API_TOKEN={token}" in env.read_text()
    for f in files:
        assert f'self.JOBS_API_TOKEN = "{token}";' in f.read_text()
        assert stat.S_IMODE(f.stat().st_mode) == 0o600
    monkeypatch.delenv("JOBS_API_TOKEN")
    assert server.ensure_api_token() == token  # read back from .env, not made again
    assert env.read_text().count("JOBS_API_TOKEN=") == 1


def test_new_env_file_is_private(tmp_path, monkeypatch):
    monkeypatch.delenv("JOBS_API_TOKEN")
    monkeypatch.setattr(server, "ENV_FILE", tmp_path / ".env")
    server.ensure_api_token()
    assert stat.S_IMODE(os.stat(tmp_path / ".env").st_mode) == 0o600


def test_slack_owner_check(caplog):
    from jobsearch.slack_actions import owner_check

    assert owner_check(None)("U999")  # unset: anyone, with a warning
    ok = owner_check("U123")
    assert ok("U123") and not ok("U999") and not ok(None)


def test_google_token_is_private(tmp_path, monkeypatch):
    from jobsearch import google_auth

    monkeypatch.setattr(google_auth, "TOKEN", tmp_path / "token.json")
    google_auth._save_token("{}")
    assert stat.S_IMODE((tmp_path / "token.json").stat().st_mode) == 0o600

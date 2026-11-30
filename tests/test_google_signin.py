"""A revoked Google sign-in: said once on Slack, and a new `jobs auth` is picked up without a restart."""

from google.auth.exceptions import RefreshError

from jobsearch import db
from jobsearch import service as service_mod
from jobsearch.config import Config
from jobsearch.service import Service


class Notes:
    def __init__(self):
        self.posts = []

    def post(self, text, **kw):
        self.posts.append(text)


def test_an_expired_sign_in_is_said_once_and_the_queue_kept(tmp_path):
    notes = Notes()
    svc = Service(Config({}), conn=db.connect(tmp_path / "t.db"), notifier=notes)
    try:
        raise SystemExit("Google sign-in expired or was revoked. Run: uv run jobs auth")
    except SystemExit as e:
        assert svc.google_signin_failed(e)
    assert svc.google_signin_failed(
        RefreshError("invalid_grant: Token has been expired or revoked.")
    )
    assert not svc.google_signin_failed(ValueError("boom"))
    assert len(notes.posts) == 1 and "uv run jobs auth" in notes.posts[0]


def test_a_new_sign_in_rebuilds_the_google_clients(tmp_path, monkeypatch):
    mtime = [1.0]
    monkeypatch.setattr(service_mod, "_token_mtime", lambda: mtime[0])
    svc = Service(Config({}), conn=db.connect(tmp_path / "t.db"), notifier=Notes())
    svc._gmail = "old client"
    assert svc.gmail_api == "old client"
    mtime[0] = 2.0  # `jobs auth` wrote token.json
    monkeypatch.setattr("jobsearch.google_auth.gmail_service", lambda: "new client")
    assert svc.gmail_api == "new client"

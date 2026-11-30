"""OAuth desktop flow. credentials.json (from Google Cloud) -> token.json (cached)."""

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from .config import ROOT

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/spreadsheets",
    # Saving outreach drafts (outreach.py, outreach_send.py), and sending the first emails written on
    # /outreach after the user presses Send all (outreach_send.py, drafts.send: the only send call).
    "https://www.googleapis.com/auth/gmail.compose",
]
COMPOSE = SCOPES[2]
CREDENTIALS = ROOT / "credentials.json"
TOKEN = ROOT / "token.json"


def get_credentials(interactive: bool = False) -> Credentials:
    # The scopes the token was granted, not SCOPES: a token from before a scope was added keeps working
    # (without it) until the next `jobs auth`.
    creds = Credentials.from_authorized_user_file(TOKEN) if TOKEN.exists() else None
    if interactive and creds and not set(SCOPES) <= set(creds.scopes or []):
        creds = None  # `jobs auth` after a scope was added: sign in again to grant it
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError:
            # A Google app left in "Testing" revokes its tokens after 7 days; sign in again.
            if not interactive:
                raise SystemExit(
                    "Google sign-in expired or was revoked. Run: uv run jobs auth"
                ) from None
            creds = None
    if creds and creds.valid:
        pass
    elif interactive:
        if not CREDENTIALS.exists():
            raise SystemExit(f"Missing {CREDENTIALS}. See README: Google setup.")
        creds = InstalledAppFlow.from_client_secrets_file(CREDENTIALS, SCOPES).run_local_server(
            port=0
        )
    else:
        raise SystemExit("Not authorised with Google. Run: uv run jobs auth")
    _save_token(creds.to_json())
    return creds


def _save_token(text: str) -> None:
    """token.json holds the Gmail/Sheets refresh token: readable only by the user (0600)."""
    import os

    fd = os.open(TOKEN, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(TOKEN, 0o600)  # a token.json from before keeps its old mode otherwise


def granted(scope: str) -> bool:
    """Whether the saved sign-in includes `scope` (False before `jobs auth` has added it)."""
    import json

    try:
        return scope in (json.loads(TOKEN.read_text()).get("scopes") or [])
    except (OSError, ValueError):
        return False


def gmail_service():
    return build("gmail", "v1", credentials=get_credentials(), cache_discovery=False)


def sheets_service():
    return build("sheets", "v4", credentials=get_credentials(), cache_discovery=False)

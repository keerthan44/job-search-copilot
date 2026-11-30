"""Load config.yaml and .env from the project root."""

import os
from dataclasses import dataclass
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_COLUMNS = {
    "company": "Company",
    "role": "Role",
    "job_url": "Job URL",
    "platform": "Platform",
    "status": "Status",
    "applied_at": "Applied At",
    "last_updated": "Last Updated",
    "tracker_id": "Tracker ID",
    "easy_apply": "Easy Apply",  # Yes for a LinkedIn Easy Apply application
    "linkedin_url": "LinkedIn Post",  # the LinkedIn job the runner found it on
    # Per kind of email, a date column and a links column. A cell holds one line per
    # email of that kind (oldest first), so the two columns' lines line up.
    **{
        field: f"{kind} {what}"
        for c, kind in [
            ("confirmation", "Confirmation"),
            ("assessment", "Assessment"),
            ("interview", "Interview"),
            ("offer", "Offer"),
            ("rejection", "Rejection"),
        ]
        for field, what in [(f"dates_{c}", "Date"), (f"emails_{c}", "Email")]
    },
}


@dataclass
class Config:
    raw: dict

    def get(self, dotted: str, default=None):
        node = self.raw
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    @property
    def column_map(self) -> dict[str, str]:
        """Field -> header name. A field mapped to null is not written to the sheet."""
        return {**DEFAULT_COLUMNS, **(self.get("sheet.column_map") or {})}

    @property
    def db_path(self) -> Path:
        return ROOT / self.get("db_path", "jobsearch.db")

    @property
    def tz(self) -> str:
        return self.get("timezone", "Asia/Kolkata")

    @staticmethod
    def env(name: str) -> str | None:
        return os.environ.get(name) or None


def load_config(path: Path | None = None) -> Config:
    load_dotenv(ROOT / ".env")
    path = path or ROOT / "config.yaml"
    if not path.exists():
        path = ROOT / "config.example.yaml"
    return Config(yaml.safe_load(path.read_text()) or {})

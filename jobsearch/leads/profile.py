"""The user's profile for ranking leads: the resume plus a one-page summary of the job
journeys in ../jobs (880 KB of notes, too much for every call). Claude writes the summary once,
reading the folder with read-only tools, and again only when those files change."""

import hashlib
import logging
from pathlib import Path

from .. import db
from ..config import ROOT

log = logging.getLogger(__name__)

SUMMARY = ROOT / "data" / "leads" / "profile.md"

SCHEMA = {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]}

PROMPT = """Below is a software engineer's resume. Their detailed notes on each job are in {journeys}
(one folder per company). Read the notes that show what they built.

Write a summary of at most 400 words that a ranking model will use to judge how well a startup fits them:
- the problems and products they've worked on (voice AI, LLM systems, backend, full stack, data...)
- the tech they've used in depth, with concrete systems they built
- the kind of company and role where they'd add the most
Plain sentences, facts only, no praise. Call them "the candidate"; no he/she.

Resume:
{resume}"""


def _fingerprint(paths: list[Path]) -> str:
    h = hashlib.sha1()
    for p in paths:
        files = sorted(p.rglob("*")) if p.is_dir() else [p]
        for f in files:
            if f.is_file():
                st = f.stat()
                h.update(f"{f}:{st.st_size}:{int(st.st_mtime)}".encode())
    return h.hexdigest()[:16]


def profile(conn, claude, resume: Path, journeys: Path, refresh: bool = True) -> str:
    """Resume text + journeys summary. The summary is rewritten when the files changed (and
    `refresh`); if Claude fails, the last summary (or the resume alone) is used."""
    resume_text = resume.read_text(errors="replace") if resume.exists() else ""
    fp = _fingerprint([resume, journeys])
    summary = SUMMARY.read_text() if SUMMARY.exists() else ""
    if (
        refresh
        and claude is not None
        and journeys.exists()
        and (not summary or db.get_state(conn, "leads_profile_fp") != fp)
    ):
        try:
            out = claude.structured(
                PROMPT.format(journeys=journeys, resume=resume_text),
                SCHEMA,
                add_dirs=[journeys],
                timeout=900,
            )
            summary = out["summary"].strip()
            SUMMARY.parent.mkdir(parents=True, exist_ok=True)
            SUMMARY.write_text(summary)
            db.set_state(conn, "leads_profile_fp", fp)
        except Exception:
            log.exception("profile summary failed; using the last one")
    return f"RESUME\n{resume_text}\n\nWHAT THEY BUILT (from their job notes)\n{summary or '(not available)'}"

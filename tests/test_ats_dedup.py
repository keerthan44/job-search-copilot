"""Dedup across sources: posting keys, and claim() before any job opens."""

import pytest

from jobsearch import db
from jobsearch.finder import already_applied, candidates, claim
from jobsearch.tracker import record_application
from jobsearch.urls import posting_key, role_tokens

UUID = "1d2c3b4a-1111-2222-3333-444455556666"


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "t.db")


@pytest.mark.parametrize(
    "urls",
    [
        [
            "https://boards.greenhouse.io/acme/jobs/555?gh_src=x",
            "https://job-boards.greenhouse.io/acme/jobs/555",
            "https://job-boards.eu.greenhouse.io/acme/jobs/555/",
            "https://acme.com/careers?gh_jid=555",
            "https://boards.greenhouse.io/embed/job_app?for=acme&token=555",
        ],
        [
            f"https://jobs.lever.co/acme/{UUID}",
            f"https://jobs.eu.lever.co/acme/{UUID}/apply",
            f"https://jobs.lever.co/acme/{UUID.upper()}",
        ],
        [
            f"https://jobs.ashbyhq.com/Acme/{UUID}",
            f"https://jobs.ashbyhq.com/acme/{UUID}/application",
            f"https://acme.com/jobs?ashby_jid={UUID}",
        ],
        [
            "https://apply.workable.com/vapi/j/AB12CD/",
            "https://vapi.workable.com/j/ab12cd",
            "https://apply.workable.com/j/AB12CD",
        ],
    ],
)
def test_one_posting_one_key(urls):
    assert len({posting_key(u) for u in urls}) == 1


def test_other_pages_fall_back_to_the_normalized_url():
    assert posting_key("https://acme.com/careers/backend/") == "https://acme.com/careers/backend"
    assert posting_key(None) is None


def test_role_tokens_ignore_order_location_and_spelling():
    assert role_tokens("Backend Engineer (Remote, US)") == role_tokens("Engineer - Back-end")
    assert role_tokens("Sr. Full Stack Engineer") == role_tokens("Senior Fullstack Engineer")


def test_applied_on_another_greenhouse_host_counts(conn):
    record_application(
        conn, "https://boards.greenhouse.io/acme/jobs/555", "Acme", "Backend Engineer"
    )
    assert already_applied(conn, "https://acme.com/careers?gh_jid=555", "Other name", "Other role")
    assert not already_applied(
        conn, "https://acme.com/careers?gh_jid=556", "Other name", "Other role"
    )


def test_applied_through_a_linkedin_jobs_company_link_counts(conn):
    record_application(
        conn, f"https://jobs.lever.co/acme/{UUID}/apply", "Acme", "Voice AI Engineer"
    )
    assert already_applied(
        conn,
        "https://linkedin.com/jobs/view/1",
        None,
        None,
        (f"https://jobs.eu.lever.co/acme/{UUID}",),
    )


def _found(conn, source, jid, url, company="Acme", role="Backend Engineer"):
    candidates(conn, source, [{"id": jid, "url": url, "company": company, "role": role}])
    return f"{source}:{jid}"


def test_an_applied_job_is_never_claimed(conn):
    jid = _found(conn, "ats", "greenhouse:555", "https://job-boards.greenhouse.io/acme/jobs/555")
    record_application(conn, "https://acme.com/careers?gh_jid=555", "Acme Inc", "Backend Engineer")
    assert claim(conn, jid) == {"ok": False, "reason": "already applied"}
    assert (
        conn.execute("SELECT status FROM found_jobs WHERE id = ?", (jid,)).fetchone()["status"]
        == "duplicate"
    )


def test_same_job_in_both_queues_opens_once(conn):
    li = _found(
        conn,
        "linkedin",
        "4012345678",
        "https://linkedin.com/jobs/view/4012345678",
        "Acme Labs",
        "Backend Engineer (Remote)",
    )
    ats = _found(
        conn,
        "ats",
        "greenhouse:555",
        "https://job-boards.greenhouse.io/acme/jobs/555",
        "Acme",
        "Backend Engineer",
    )
    assert claim(
        conn, li, apply_url="https://acme.com/careers?gh_jid=555", now="2026-11-24T10:00:00+00:00"
    )["ok"]
    res = claim(conn, ats, now="2026-11-24T11:00:00+00:00")
    assert not res["ok"] and res["reason"] == f"already open as {li}"


def test_same_company_and_similar_title_opens_once(conn):
    a = _found(
        conn, "ats", "lever:x", "https://jobs.lever.co/acme/x", "Acme", "Software Engineer, Backend"
    )
    b = _found(
        conn,
        "ats",
        "ashby:y",
        "https://jobs.ashbyhq.com/acme/y",
        "Acme",
        "Backend Software Engineer",
    )
    assert claim(conn, a, now="2026-11-24T10:00:00+00:00")["ok"]
    assert not claim(conn, b, now="2026-11-24T10:05:00+00:00")["ok"]


def test_an_opened_job_can_open_again(conn):
    a = _found(conn, "ats", "lever:x", "https://jobs.lever.co/acme/x")
    assert claim(conn, a, now="2026-11-20T10:00:00+00:00")["ok"]
    conn.execute("UPDATE found_jobs SET status = 'skipped' WHERE id = ?", (a,))
    assert claim(conn, a, now="2026-11-24T10:00:00+00:00")["ok"]
    assert conn.execute("SELECT opens FROM found_jobs WHERE id = ?", (a,)).fetchone()["opens"] == 2


def test_another_job_opened_long_ago_does_not_block(conn):
    a = _found(conn, "ats", "lever:x", "https://jobs.lever.co/acme/x")
    b = _found(conn, "ats", "ashby:y", "https://jobs.ashbyhq.com/acme/y")
    assert claim(conn, a, now="2026-11-20T10:00:00+00:00")["ok"]
    assert claim(conn, b, now="2026-11-24T10:00:00+00:00")["ok"]

"""Saved for later: save, match applications, mark, the /saved routes and the Slack nudge."""

from fastapi.testclient import TestClient

from jobsearch import db, saved
from jobsearch.config import Config
from jobsearch.server import create_app
from jobsearch.service import Service
from jobsearch.tracker import record_application


class Notes:
    def __init__(self):
        self.posted = []

    def post(self, text, *a, **k):
        self.posted.append(text)

    def retry_failed(self):
        return None


def make_svc(tmp_path):
    return Service(
        Config({"timezone": "Asia/Kolkata"}), conn=db.connect(tmp_path / "t.db"), notifier=Notes()
    )


WORKABLE = "https://apply.workable.com/medvirtual/j/A6D321B24D/apply?utm_source=himalayas.app"


def test_save_then_save_again_updates_the_same_row(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    row, outcome = saved.save(conn, WORKABLE, "MedVirtual", "Junior Full-Stack Developer")
    assert outcome == "saved" and row["status"] == "saved"
    row2, outcome2 = saved.save(conn, WORKABLE, None, "Junior Full-Stack Developer (AI & API)")
    assert outcome2 == "updated" and row2["id"] == row["id"]
    assert (
        row2["company"] == "MedVirtual" and row2["role"] == "Junior Full-Stack Developer (AI & API)"
    )


def test_a_link_must_be_http(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    for bad in ("javascript:alert(1)", "ftp://x", "  "):
        try:
            saved.save(conn, bad)
        except ValueError:
            continue
        raise AssertionError(f"{bad!r} was saved")


def test_an_application_with_the_same_url_marks_it_applied(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    row, _ = saved.save(conn, WORKABLE, "MedVirtual", "Junior Full-Stack Developer")
    record_application(
        conn, "https://apply.workable.com/medvirtual/j/A6D321B24D/apply", "MedVirtual", "Something"
    )
    d = saved.data(conn)
    assert not d["saved"] and [j["id"] for j in d["applied"]] == [row["id"]]


def test_same_role_at_the_same_company_on_another_site_marks_it_applied(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    saved.save(
        conn,
        "https://himalayas.app/companies/berry-virtual-medvirtual-ai-virtual/jobs/ai-agent-developer",
        "Berry Virtual | MedVirtual | AI Virtual",
        "AI Agent Developer",
    )
    record_application(
        conn,
        "https://apply.workable.com/medvirtual/j/OTHER/apply",
        "MedVirtual",
        "AI Agent Developer",
    )
    assert saved.data(conn)["applied"][0]["role"] == "AI Agent Developer"


def test_a_different_role_at_the_same_company_stays_saved(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    saved.save(conn, "https://x.example/jobs/1", "MedVirtual", "AI Agent Developer")
    record_application(
        conn, "https://x.example/jobs/2", "MedVirtual", "Junior Full-Stack Developer"
    )
    assert len(saved.data(conn)["saved"]) == 1


def test_saving_a_job_already_applied_to_says_so(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    record_application(conn, WORKABLE, "MedVirtual", "Junior Full-Stack Developer")
    _, outcome = saved.save(conn, WORKABLE, "MedVirtual", "Junior Full-Stack Developer")
    assert outcome == "already_applied"


def test_mark_and_put_back(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    row, _ = saved.save(conn, WORKABLE, "MedVirtual", "Junior")
    assert saved.mark(conn, row["id"], "removed")["status"] == "removed"
    assert saved.data(conn)["removed"][0]["id"] == row["id"]
    back = saved.mark(conn, row["id"], "saved")
    assert back["status"] == "saved" and back["done_at"] is None
    assert saved.mark(conn, 999, "applied") is None


def test_nudge_lists_waiting_jobs_and_is_silent_when_none(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    assert saved.nudge_text(conn) is None
    saved.save(conn, WORKABLE, "Berry Virtual | MedVirtual", "Junior <Full-Stack>")
    text = saved.nudge_text(conn, "http://127.0.0.1:8765/saved")
    assert "1 job you haven't applied to yet" in text
    assert f"<{WORKABLE}|Junior Full-Stack at Berry Virtual / MedVirtual>" in text
    assert "<http://127.0.0.1:8765/saved|the saved jobs page>" in text


def test_routes(tmp_path):
    svc = make_svc(tmp_path)
    c = TestClient(create_app(svc))
    r = c.post(
        "/saved",
        json={"url": WORKABLE, "company": "MedVirtual", "role": "Junior Full-Stack Developer"},
    )
    assert r.status_code == 200 and r.json()["outcome"] == "saved"
    sid = r.json()["job"]["id"]
    assert c.post("/saved", json={"url": "javascript:alert(1)"}).status_code == 400
    assert [j["id"] for j in c.get("/saved/data").json()["saved"]] == [sid]
    assert c.post(f"/saved/{sid}", json={"status": "applied"}).json()["job"]["status"] == "applied"
    assert c.post(f"/saved/{sid}", json={"status": "bogus"}).status_code == 400
    assert c.post("/saved/999", json={"status": "applied"}).status_code == 404
    assert c.get("/saved").status_code == 200
    assert (
        c.get("/saved/static/saved.js").status_code == 200
        and c.get("/saved/static/saved.css").status_code == 200
    )
    assert c.get("/saved/static/..%2Fserver.py").status_code == 404


def test_the_page_opens_without_the_token_but_its_data_needs_it(tmp_path):
    svc = make_svc(tmp_path)
    c = TestClient(create_app(svc), headers={})
    assert c.get("/saved").status_code == 200 and c.get("/saved/static/saved.js").status_code == 200
    assert c.get("/saved/data").status_code == 401
    assert c.post("/saved", json={"url": WORKABLE}).status_code == 401

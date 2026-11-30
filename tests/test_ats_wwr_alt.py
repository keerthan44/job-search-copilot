"""WWR's Apply is paywalled, so a WWR job is matched to the same job on the company's own ATS board."""

from jobsearch import db
from jobsearch.ats import wwr_alt
from jobsearch.ats.pipeline import Settings


class Cfg:
    def get(self, key, default=None):
        return default


class FakeFetcher:
    def __init__(self, answers):
        self.answers, self.asked = answers, []

    def get_many(self, urls, as_text=False):
        self.asked += urls
        return [self.answers.get(u, (404, None)) for u in urls]


def _wwr(conn, jid, company, role):
    conn.execute(
        "INSERT INTO found_jobs(id, source, url, company, role, status, found_at, updated_at, board) "
        "VALUES(?, 'ats', ?, ?, ?, 'review', '2026-11-26T00:00:00+00:00', 'x', 'weworkremotely:feed')",
        (jid, f"https://weworkremotely.com/remote-jobs/{jid}", company, role),
    )


def test_wwr_job_is_matched_to_a_known_board_or_a_guessed_one(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    s = Settings(Cfg())
    # Known: the company's Greenhouse job was already read (different suffix and "Sr." spelling).
    conn.execute(
        "INSERT INTO found_jobs(id, source, url, company, role, status, found_at, updated_at, board) VALUES("
        "'ats:greenhouse:1', 'ats', 'https://job-boards.greenhouse.io/acme/jobs/1', 'Acme', 'Sr. Backend Engineer', "
        "'queued', 'x', 'x', 'greenhouse:acme')"
    )
    _wwr(conn, "w1", "Acme Inc", "Senior Backend Engineer")
    # Guessed: Descript's board has the role, posted months ago (still taken: WWR lists it now).
    _wwr(conn, "w2", "Descript", "Software Engineer, Product")
    # A board named like the company but without the role isn't theirs.
    _wwr(conn, "w3", "Stream", "Backend Engineer")
    gh = lambda slug: f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
    old = {
        "jobs": [
            {
                "id": 7,
                "title": "Software Engineer, Product",
                "absolute_url": "https://job-boards.greenhouse.io/descript/jobs/7",
                "location": {"name": "Remote"},
                "updated_at": "2026-08-01T00:00:00-04:00",
                "content": "Remote anywhere.",
            }
        ]
    }
    other = {
        "jobs": [
            {
                "id": 9,
                "title": "Sales Lead",
                "absolute_url": "https://job-boards.greenhouse.io/stream/jobs/9",
                "location": {"name": "Remote"},
                "updated_at": "2026-11-20T00:00:00-04:00",
                "content": "",
            }
        ]
    }
    f = FakeFetcher({gh("descript"): (200, old), gh("stream"): (200, other)})
    out = wwr_alt.run(conn, s, f, now="2026-11-26T12:00:00+00:00")
    assert out == {"looked": 3, "matched": 2, "boards": 1, "none": 1}
    st = {
        r["id"]: (r["status"], r["reason"])
        for r in conn.execute("SELECT id, status, reason FROM found_jobs WHERE id LIKE 'w%'")
    }
    assert st["w1"][0] == "duplicate" and "greenhouse.io/acme/jobs/1" in st["w1"][1]
    assert st["w2"][0] == "duplicate" and "greenhouse.io/descript/jobs/7" in st["w2"][1]
    assert st["w3"] == ("review", None)
    assert conn.execute(
        "SELECT 1 FROM ats_boards WHERE kind = 'greenhouse' AND slug = 'descript'"
    ).fetchone()
    assert not conn.execute("SELECT 1 FROM ats_boards WHERE slug = 'stream'").fetchone()
    # Looked at once: not again until recheck_days pass.
    assert wwr_alt.run(conn, s, f, now="2026-11-27T12:00:00+00:00")["looked"] == 0
    assert wwr_alt.run(conn, s, f, now="2026-12-04T12:00:00+00:00")["looked"] == 1

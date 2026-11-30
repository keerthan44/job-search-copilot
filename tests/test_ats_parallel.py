"""Independent ATS steps overlap."""

import threading
import time

import pytest

from jobsearch import db
from jobsearch.ats import pipeline
from jobsearch.ats.pipeline import Settings, run, score_pending


class Cfg:
    def __init__(self, **over):
        self.over = over

    def get(self, key, default=None):
        return self.over.get(key, default)


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "t.db")


def test_seeds_run_together_and_boards_wait_for_them(conn, monkeypatch):
    seen, polled = [], []

    def slow(name, ret):
        def f(c, *a, **k):
            seen.append((name, threading.current_thread().name))
            time.sleep(0.4)
            return ret

        return f

    monkeypatch.setattr(pipeline, "seed_sheets", slow("sheets", 1))
    monkeypatch.setattr(pipeline, "seed_commoncrawl", slow("cc", 2))
    monkeypatch.setattr(pipeline, "seed_search", slow("search", (3, [])))
    monkeypatch.setattr(pipeline, "poll", lambda *a, **k: polled.append(len(seen)) or {})

    class Svc:
        cfg = Cfg(**{"ats.seed_sheets": ["https://docs.google.com/x"]})

    t0 = time.monotonic()
    out = run(Svc(), conn, search=True, commoncrawl=True, score=False)
    took = time.monotonic() - t0
    assert took < 1.0, took  # three 0.4 s seeds at once, not 1.2 s one after another
    assert (out["sheets"], out["commoncrawl"], out["searched"]) == (1, 2, 3)
    assert polled == [3]  # boards are polled after all seeds are in
    assert all(t != "MainThread" for _, t in seen) and db.get_state(conn, "ats_commoncrawl_at")


def test_a_failing_seed_does_not_stop_the_run(conn, monkeypatch):
    monkeypatch.setattr(
        pipeline, "seed_sheets", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("sheet gone"))
    )
    monkeypatch.setattr(pipeline, "poll", lambda *a, **k: {"ok": 1})

    class Svc:
        cfg = Cfg(**{"ats.seed_sheets": ["https://docs.google.com/x"]})

    out = run(Svc(), conn, search=False, commoncrawl=False, score=False)
    assert out["sheets"] is None and out["poll"] == {"ok": 1}


def test_descriptions_are_fetched_ahead_while_scoring_stays_one_at_a_time(conn, monkeypatch):
    for n in range(6):
        conn.execute(
            "INSERT INTO found_jobs(id, source, url, company, role, easy_apply, status, found_at, updated_at) "
            "VALUES(?, 'ats', ?, 'Acme', 'Backend Engineer', 0, 'found', ?, ?)",
            (
                f"ats:x:{n}",
                f"https://a.example/{n}",
                f"2026-11-26T00:00:0{n}+00:00",
                "2026-11-26T00:00:00+00:00",
            ),
        )
    fetched, busy, overlap = [], [0], [False]

    def slow_desc(c, row, fetcher, max_age):
        fetched.append(threading.current_thread().name)
        time.sleep(0.2)
        return "Python APIs, remote worldwide."

    class LLM:
        def json(self, *a):
            busy[0] += 1
            overlap[0] |= busy[0] > 1
            time.sleep(0.05)
            busy[0] -= 1
            return {"score": 9, "reason": "fits"}

    monkeypatch.setattr(pipeline, "_description", slow_desc)
    t0 = time.monotonic()
    out = score_pending(conn, LLM(), "profile", Settings(Cfg()))
    took = time.monotonic() - t0
    assert out["scored"] == 6 and out["queued"] == 6
    assert took < 0.9, took  # 6 × 0.2 s fetches, 4 at a time, under the scoring
    assert not overlap[0]  # the model is asked one job at a time
    assert all(n.startswith("ats-desc") for n in fetched)


def test_careers_pages_run_beside_scoring_only_when_switched_on(conn, monkeypatch):
    from jobsearch.ats import careers

    calls = []
    monkeypatch.setattr(pipeline, "poll", lambda *a, **k: {})
    monkeypatch.setattr(
        careers,
        "seed_careers",
        lambda c, cs, s, beat=None, should_stop=None: (
            calls.append(threading.current_thread().name) or {"companies": 0}
        ),
    )

    class Off:
        cfg = Cfg()

    class On:
        cfg = Cfg(**{"ats.careers.enabled": True})

    assert (
        "careers" not in run(Off(), conn, search=False, commoncrawl=False, score=False)
        and calls == []
    )
    out = run(On(), conn, search=False, commoncrawl=False, score=False)
    assert out["careers"] == {"companies": 0} and calls and calls[0] != "MainThread"

"""The leads run as a pipeline: Sonnet ranks every few ready companies on its own
thread, paced, while Qwen keeps researching and scoring."""

import re
import threading
import time

from jobsearch import db
from jobsearch.config import Config
from jobsearch.leads import pipeline
from tests.test_leads_server import seed


class FakeClaude:
    def __init__(self, fail_first=0):
        self.calls, self.fail_first, self.at = [], fail_first, []

    def structured(self, prompt, schema, tools=False, timeout=600):
        self.at.append(time.monotonic())
        if len(self.at) <= self.fail_first:
            raise RuntimeError("usage limit")
        new = prompt.split("NEW COMPANIES:")[1]
        ids = [int(x) for x in re.findall(r"\[id (\d+)\]", new)]
        self.calls.append(ids)
        return {"ranks": [{"id": i, "score": 50 + i, "why": "fits"} for i in ids]}


def worker(tmp_path, claude, **leads):
    path = tmp_path / "t.db"
    cfg = Config(
        {
            "timezone": "Asia/Kolkata",
            "db_path": str(path),
            "leads": {
                "sonnet_batch": 2,
                "claude_min_gap_seconds": 0,
                "claude_retry_minutes": 0,
                **leads,
            },
        }
    )
    w = pipeline.RankWorker(cfg, claude, "profile")
    w.POLL = 0.05
    return w


def ready(conn, ids):
    for i in ids:
        conn.execute(
            "UPDATE leads SET status = 'scored', dossier_hash = ?, ranked_hash = NULL WHERE id = ?",
            (f"h{i}", i),
        )


def test_batches_go_as_soon_as_enough_are_ready_and_the_rest_at_the_end(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    ids = seed(conn, 5)
    conn.execute("UPDATE leads SET status = 'enriched', final_score = NULL")
    claude = FakeClaude()
    w = worker(tmp_path, claude)
    w.start()
    ready(conn, ids[:1])
    time.sleep(0.3)
    assert claude.calls == []  # one ready: waits for a full batch while Qwen is still going
    ready(conn, ids[1:3])
    deadline = time.time() + 3
    while not claude.calls and time.time() < deadline:
        time.sleep(0.05)
    assert claude.calls and len(claude.calls[0]) == 2  # ranked before the run is over
    ready(conn, ids[3:])
    w.finish()  # Qwen done: what's left goes, even a short batch
    assert sorted(i for c in claude.calls for i in c) == sorted(ids)
    assert w.ranked == 5 and all(len(c) <= 2 for c in claude.calls)
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM leads WHERE status = 'ranked' AND final_score IS NOT NULL"
        ).fetchone()[0]
        == 5
    )


def test_a_failed_call_waits_and_tries_again(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    ids = seed(conn, 2)
    ready(conn, ids)
    claude = FakeClaude(fail_first=1)
    w = worker(tmp_path, claude)
    w.start()
    w.finish()
    assert w.ranked == 2 and len(claude.at) == 2


def test_failures_are_retried_with_no_cap_until_everything_is_ranked(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    ids = seed(conn, 2)
    ready(conn, ids)
    claude = FakeClaude(fail_first=6)  # a usage limit lasting past the old 3-strike give-up
    pushed = []
    w = worker(tmp_path, claude)
    w.on_done = lambda: pushed.append(1)
    w.start()
    w.finish()
    # sheet pushed once it's all ranked
    assert w.ranked == 2 and len(claude.at) == 7 and pushed == [1]


def test_qwen_side_never_waits_for_sonnet_and_a_newer_run_takes_over(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    ready(conn, seed(conn, 2))
    claude = FakeClaude(fail_first=10**6)
    newer = threading.Event()
    w = worker(tmp_path, claude)
    w.superseded = newer.is_set
    w.start()
    t = time.monotonic()
    w.qwen_done()
    assert time.monotonic() - t < 0.1 and w.is_alive()  # the run returns; ranking carries on
    time.sleep(0.3)
    assert w.is_alive() and len(claude.at) > 1  # still retrying
    newer.set()  # tomorrow's run took the lock
    w.join(2)
    assert not w.is_alive() and w.ranked == 0


def test_calls_are_spaced_by_the_gap(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    ids = seed(conn, 4)
    ready(conn, ids)
    claude = FakeClaude()
    w = worker(tmp_path, claude, claude_min_gap_seconds=0.4)
    w.start()
    w.finish()
    assert len(claude.at) == 2 and claude.at[1] - claude.at[0] >= 0.39

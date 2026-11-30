"""Claude account rotation: try the work account, then the apply account, then local Qwen."""

import json
import subprocess
import time

import pytest

from jobsearch.llm import ClaudeAccounts, ClaudeCLI

LIMIT = json.dumps(
    {"is_error": True, "subtype": "success", "result": "Claude AI usage limit reached|%d"}
)
OK = json.dumps(
    {"is_error": False, "structured_output": {"answers": []}, "usage": {}, "modelUsage": {}}
)


@pytest.fixture
def cli(tmp_path, monkeypatch):
    monkeypatch.setattr(ClaudeAccounts, "STATE_FILE", tmp_path / "claude_accounts.json")
    monkeypatch.setattr("jobsearch.llm.bench.record", lambda *a, **k: None)
    calls = []

    def fake(replies):
        def run(cmd, input, capture_output, text, timeout, check, env, cwd=None):
            acct = "apply" if env.get("CLAUDE_CONFIG_DIR", "").endswith(".claude-apply") else "work"
            calls.append(acct)
            reply = replies[acct]
            if isinstance(reply, Exception):
                raise reply
            return subprocess.CompletedProcess(cmd, 0, stdout=reply)

        monkeypatch.setattr("jobsearch.llm.subprocess.run", run)

    return ClaudeCLI("opus", binary="claude"), fake, calls


def test_work_is_used_first_and_stays_put(cli):
    c, fake, calls = cli
    fake({"work": OK, "apply": OK})
    c.structured("q", {}, tools=False)
    c.structured("q", {}, tools=False)
    assert calls == ["work", "work"]


def test_a_limit_on_work_moves_to_apply_and_work_rests(cli):
    c, fake, calls = cli
    reset = int(time.time()) + 3600
    fake({"work": LIMIT % reset, "apply": OK})
    assert c.structured("q", {}, tools=False) == {"answers": []}
    c.structured("q", {}, tools=False)
    assert calls == ["work", "apply", "apply"]  # work isn't retried while it rests
    assert abs(json.loads(ClaudeAccounts.STATE_FILE.read_text())["work"] - reset) < 1


def test_both_limited_raises_so_the_caller_falls_back_to_qwen(cli):
    c, fake, calls = cli
    reset = int(time.time()) + 3600
    fake({"work": LIMIT % reset, "apply": LIMIT % reset})
    with pytest.raises(RuntimeError, match="usage limit"):
        c.structured("q", {}, tools=False)
    with pytest.raises(RuntimeError, match="every account is resting"):
        c.structured("q", {}, tools=False)  # no wasted calls while both rest
    assert calls == ["work", "apply"]


def test_a_non_limit_error_is_not_retried_on_the_other_account(cli):
    c, fake, calls = cli
    fake({"work": subprocess.TimeoutExpired("claude", 5), "apply": OK})
    with pytest.raises(subprocess.TimeoutExpired):
        c.structured("q", {}, tools=False)
    assert calls == ["work"]


def test_a_limit_printed_on_a_failed_exit_counts(cli):
    c, fake, calls = cli
    err = subprocess.CalledProcessError(
        1, "claude", output="You've hit your limit · resets 5pm", stderr=""
    )
    fake({"work": err, "apply": "hello"})
    assert c.text("hi") == "hello"
    assert calls == ["work", "apply"]


def test_a_resting_account_comes_back_after_its_reset(cli, monkeypatch):
    c, fake, calls = cli
    ClaudeAccounts.STATE_FILE.write_text(json.dumps({"work": time.time() - 1}))
    fake({"work": OK, "apply": OK})
    c.structured("q", {}, tools=False)
    assert calls == ["work"]


def test_qwen_answers_when_both_accounts_are_out(tmp_path, monkeypatch):
    """End to end through the Answerer: both accounts limited -> Qwen writes the answers."""
    from jobsearch import answers

    monkeypatch.setattr(ClaudeAccounts, "STATE_FILE", tmp_path / "claude_accounts.json")
    monkeypatch.setattr("jobsearch.llm.bench.record", lambda *a, **k: None)
    reset = int(time.time()) + 3600
    monkeypatch.setattr(
        "jobsearch.llm.subprocess.run",
        lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, stdout=LIMIT % reset),
    )
    seen = {}

    class A(answers.Answerer):
        def __init__(self):
            self.claude, self.qwen, self.lookup = (
                ClaudeCLI("opus", binary="claude"),
                (lambda: "qwen-llm"),
                None,
            )
            self.region_facts = None
            self.on_fallback = None
            self.retry_minutes = 30
            self.paths = type("P", (), {"journeys": tmp_path})()

        def instructions(self):
            return "x"

        def _claude_resting(self):
            return False

        def _claude_failed(self, err):
            seen["err"] = str(err)

    monkeypatch.setattr(answers, "region_block", lambda job, facts: "")
    monkeypatch.setattr(
        "jobsearch.qwen_answers.answer", lambda llm, *a, **k: {"answers": ["from " + llm]}
    )
    monkeypatch.setattr(answers, "claude_prompt", lambda *a, **k: "p")
    out, by = A()._write([{"id": 1}], {}, "resume", [])
    assert by == "qwen" and out == {"answers": ["from qwen-llm"]} and "usage limit" in seen["err"]


def test_the_weekly_limit_message_counts_and_rests_until_its_reset(cli, monkeypatch):
    """A real weekly-limit message (exit 1, text on stdout). The clock is frozen two days before
    the reset, so the test does not depend on today's date."""
    c, fake, calls = cli
    monkeypatch.setattr(time, "time", lambda: 1795156200.0)  # 2026-11-20 12:00 IST
    msg = "You've hit your weekly limit · resets Nov 22, 4:30pm (Asia/Kolkata)"
    fake({"work": subprocess.CalledProcessError(1, "claude", output=msg, stderr=""), "apply": "ok"})
    assert c.text("hi") == "ok" and calls == ["work", "apply"]
    from datetime import datetime
    from zoneinfo import ZoneInfo

    until = datetime.fromtimestamp(
        json.loads(ClaudeAccounts.STATE_FILE.read_text())["work"], ZoneInfo("Asia/Kolkata")
    )
    assert (until.month, until.day, until.hour, until.minute) == (11, 22, 16, 30)


def test_reset_times_without_a_date_are_the_next_such_time():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from jobsearch.llm import reset_time

    ist = ZoneInfo("Asia/Kolkata")
    now = datetime(2026, 11, 20, 18, 0, tzinfo=ist).timestamp()
    at = datetime.fromtimestamp(reset_time("resets 5pm (Asia/Kolkata)", now), ist)
    assert (at.day, at.hour) == (21, 17)  # 5pm already passed today -> tomorrow
    at = datetime.fromtimestamp(reset_time("resets 9:15pm (Asia/Kolkata)", now), ist)
    assert (at.day, at.hour, at.minute) == (20, 21, 15)
    assert reset_time("limit reached|1795172414") == 1795172414
    assert reset_time("something else") is None

import pytest

from jobsearch import bench, issues, page_pilot
from jobsearch.llm import ClaudeAccounts


@pytest.fixture(autouse=True)
def _issue_log(tmp_path, monkeypatch):
    """Keep tests from writing to the real data/issues.jsonl."""
    monkeypatch.setattr(issues, "PATH", tmp_path / "issues.jsonl")
    monkeypatch.setattr(issues, "SNAPSHOTS", tmp_path / "snapshots")
    return tmp_path / "issues.jsonl"


@pytest.fixture(autouse=True)
def _benchmark_dir(tmp_path, monkeypatch):
    """Keep tests' model calls out of the real data/benchmark."""
    monkeypatch.setattr(bench, "ROOT", tmp_path / "benchmark")
    monkeypatch.setattr(page_pilot, "STEPS_DIR", tmp_path / "benchmark" / "pilot_steps")
    return tmp_path / "benchmark"


@pytest.fixture(autouse=True)
def _claude_accounts(tmp_path, monkeypatch):
    """Keep tests from resting the real Claude accounts (data/claude_accounts.json)."""
    monkeypatch.setattr(ClaudeAccounts, "STATE_FILE", tmp_path / "claude_accounts.json")


@pytest.fixture(autouse=True)
def _no_real_pilot(monkeypatch):
    """A real form-filling model on 8766 must not make tests think the GPU is taken (port 1: nothing listens)."""
    from jobsearch import gpu

    monkeypatch.setattr(gpu, "PILOT_PORT", 1)


@pytest.fixture(autouse=True)
def _ollama_lock(tmp_path, monkeypatch):
    """Each test its own Ollama turn-taking lock: the real data/ollama.lock made parallel workers
    queue 2 s apart behind each other and behind a running jobs serve."""
    from jobsearch import llm

    monkeypatch.setattr(llm, "LOCK_FILE", tmp_path / "ollama.lock")


TEST_TOKEN = "test-token"


@pytest.fixture(autouse=True)
def _local_api_token(tmp_path, monkeypatch):
    """The server's API token (server.LocalGuard): a fixed one, never the real .env or local_token.js.
    TestClient talks to 127.0.0.1:8765 with the token unless a test passes its own base_url/headers."""
    from fastapi.testclient import TestClient

    from jobsearch import server

    monkeypatch.setenv("JOBS_API_TOKEN", TEST_TOKEN)
    monkeypatch.setattr(server, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(server, "_token_files", lambda: [tmp_path / "local_token.js"])
    plain = TestClient.__init__

    def init(self, app, *a, **k):
        k.setdefault("base_url", "http://127.0.0.1:8765")
        k.setdefault("headers", {"X-Jobs-Token": TEST_TOKEN})
        plain(self, app, *a, **k)

    monkeypatch.setattr(TestClient, "__init__", init)
    return TEST_TOKEN

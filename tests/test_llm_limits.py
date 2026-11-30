"""OllamaLLM's time limit and rate limit (no length cap: a rate limit and a timeout instead)."""

import socket
import threading
import time

import pytest

from jobsearch.llm import OllamaLLM, is_timeout


def test_a_reply_that_never_comes_is_dropped_after_the_timeout():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    held = []
    # accepts, never answers
    threading.Thread(target=lambda: held.append(srv.accept()), daemon=True).start()
    llm = OllamaLLM("qwen", host=f"http://127.0.0.1:{srv.getsockname()[1]}", timeout=0.5)
    t0 = time.monotonic()
    with pytest.raises(Exception) as e:
        llm.json("sys", "hi", {"type": "object"})
    # The bound only proves the call didn't hang; it is loose because CI machines run tests in parallel.
    assert is_timeout(e.value) and time.monotonic() - t0 < 20
    srv.close()


def test_calls_start_at_least_min_gap_apart():
    llm = OllamaLLM("qwen", min_gap=0.3, timeout=None)
    starts = []

    class R:
        message = type("M", (), {"content": "{}", "tool_calls": None})()

    def chat(**kw):
        starts.append(time.monotonic())
        return R()

    llm.client.chat = chat
    for _ in range(3):
        llm.json("sys", "hi", {"type": "object"})
    assert all(b - a >= 0.29 for a, b in zip(starts, starts[1:]))


def test_ollama_down_counts_as_try_again_later():
    import httpx

    from jobsearch.llm import ollama_unavailable

    assert ollama_unavailable(ConnectionError("refused"))
    assert ollama_unavailable(
        httpx.RemoteProtocolError("Server disconnected without sending a response.")
    )
    assert ollama_unavailable(httpx.ReadTimeout("slow"))
    assert not ollama_unavailable(ValueError("bad json"))


def test_calls_from_two_clients_take_turns_and_use_one_context_size(tmp_path, monkeypatch):
    import jobsearch.llm as llm_mod

    monkeypatch.setattr(llm_mod, "LOCK_FILE", tmp_path / "ollama.lock")
    spans, opts = [], []

    class R:
        message = type("M", (), {"content": "{}", "tool_calls": None})()

    def chat(**kw):
        t0 = time.monotonic()
        opts.append(kw["options"]["num_ctx"])
        time.sleep(0.2)
        spans.append((t0, time.monotonic()))
        return R()

    a, b = OllamaLLM("qwen", timeout=None), OllamaLLM("qwen", timeout=None)  # like two processes
    a.client.chat = b.client.chat = chat
    ts = [
        threading.Thread(target=x.json, args=("s", "p", {"type": "object"})) for x in (a, b, a, b)
    ]
    [t.start() for t in ts]
    [t.join() for t in ts]
    spans.sort()
    assert all(nxt[0] >= cur[1] for cur, nxt in zip(spans, spans[1:]))  # never two at once
    assert set(opts) == {llm_mod.NUM_CTX}

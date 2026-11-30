"""jobsearch/gpu.py: the local pilot model comes first on the GPU; Ollama goes to the CPU meanwhile."""

import socket
from types import SimpleNamespace

from jobsearch import gpu, llm


def test_ollama_runs_on_the_cpu_only_while_the_pilot_model_port_is_open(monkeypatch):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    monkeypatch.setattr(gpu, "PILOT_PORT", srv.getsockname()[1])
    assert gpu.ollama_options(temperature=0) == {
        "temperature": 0
    }  # bound but not listening: no claim
    srv.listen()
    assert gpu.ollama_options(temperature=0) == {"temperature": 0, "num_gpu": 0}
    # OllamaLLM sends it with every chat.
    sent = []
    model = llm.OllamaLLM.__new__(llm.OllamaLLM)
    model.model, model.schema_format = "qwen2.5:7b-instruct", True
    model.client = SimpleNamespace(
        chat=lambda **kw: (sent.append(kw), SimpleNamespace(message=SimpleNamespace(content="{}")))[
            1
        ]
    )
    monkeypatch.setattr(llm.bench, "record", lambda *a, **k: None)
    model.json("s", "p", {"type": "object"})
    assert sent[0]["options"] == {
        "temperature": 0,
        "num_gpu": 0,
        "num_ctx": llm.NUM_CTX,
    }  # one context size: no reload
    srv.close()
    model.json("s", "p", {"type": "object"})
    assert sent[1]["options"] == {"temperature": 0, "num_ctx": llm.NUM_CTX}


def _fake_ollama(models):
    """A tiny Ollama stand-in: /api/ps lists `models`; /api/generate with keep_alive 0 records an unload."""
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    unloads = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, obj):
            body = json.dumps(obj).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._send({"models": models})

        def do_POST(self):
            unloads.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            models.clear()
            self._send({"done": True})

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}", unloads


def _no_pilot(monkeypatch):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))  # bound, never listening: nobody claims the GPU
    monkeypatch.setattr(gpu, "PILOT_PORT", s.getsockname()[1])
    monkeypatch.setattr(gpu, "_reclaimed", {})
    return s


def test_a_model_left_on_the_cpu_after_the_pilot_exits_is_unloaded_once(monkeypatch):
    """Qwen stayed on the CPU for 4 hours after the pilot exited, because the nightly run
    kept it busy. With the pilot gone and no layers on the GPU, it's unloaded so the next call loads it there."""
    keep = _no_pilot(monkeypatch)
    srv, host, unloads = _fake_ollama(
        [{"name": "qwen2.5:7b-instruct", "size": 5_500_000_000, "size_vram": 0}]
    )
    assert gpu.reclaim_gpu(host, "qwen2.5:7b-instruct") is True
    assert unloads == [{"model": "qwen2.5:7b-instruct", "keep_alive": 0}]
    # Loaded on the CPU again right away (no room on the GPU): not unloaded on every call.
    srv.RequestHandlerClass.do_GET = lambda self: self._send(
        {"models": [{"name": "qwen2.5:7b-instruct", "size": 5_500_000_000, "size_vram": 0}]}
    )
    assert gpu.reclaim_gpu(host, "qwen2.5:7b-instruct") is False
    assert len(unloads) == 1
    srv.shutdown(), keep.close()


def test_nothing_is_unloaded_on_the_gpu_while_the_pilot_runs_or_when_ollama_is_down(monkeypatch):
    keep = _no_pilot(monkeypatch)
    # Already on the GPU (fully or partly), or another model on the CPU (the embedder is CPU by design).
    srv, host, unloads = _fake_ollama(
        [
            {"name": "qwen2.5:7b-instruct", "size": 5_400_000_000, "size_vram": 4_700_000_000},
            {"name": "qwen3-embedding:0.6b", "size": 600_000_000, "size_vram": 0},
        ]
    )
    assert gpu.reclaim_gpu(host, "qwen2.5:7b-instruct") is False
    assert gpu.reclaim_gpu(host, "qwen2.5:7b-instruct") is False
    # The pilot holds the GPU: a CPU copy is exactly what we want.
    srv.RequestHandlerClass.do_GET = lambda self: self._send(
        {"models": [{"name": "qwen2.5:7b-instruct", "size": 5_500_000_000, "size_vram": 0}]}
    )
    keep.listen()
    assert gpu.reclaim_gpu(host, "qwen2.5:7b-instruct") is False
    assert unloads == []
    srv.shutdown(), keep.close()
    keep = _no_pilot(monkeypatch)
    # Ollama down: just carry on
    assert gpu.reclaim_gpu("http://127.0.0.1:9", "qwen2.5:7b-instruct") is False
    keep.close()


def test_ollama_llm_checks_before_each_call(monkeypatch):
    seen = []
    monkeypatch.setattr(llm, "reclaim_gpu", lambda host, model: seen.append((host, model)) or False)
    monkeypatch.setattr(llm.bench, "record", lambda *a, **k: None)
    model = llm.OllamaLLM.__new__(llm.OllamaLLM)
    model.model, model.host, model.schema_format = "qwen2.5:7b-instruct", "http://ollama", True
    model.client = SimpleNamespace(
        chat=lambda **kw: SimpleNamespace(message=SimpleNamespace(content="{}", tool_calls=None))
    )
    model.json("s", "p", {"type": "object"})
    model.agent("s", "p", {}, {"type": "object"})
    # json, one agent step, the agent's answer
    assert seen == [("http://ollama", "qwen2.5:7b-instruct")] * 3

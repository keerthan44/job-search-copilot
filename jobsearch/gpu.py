"""Who gets the 6 GB GPU. The local pilot model comes first: while its process is up
(or loading), every Ollama call from this project runs on the CPU (num_gpu 0), and the process
unloads Ollama's models from the GPU before it loads (jobsearch/pilot_model.py). Once it exits on
idle, Ollama gets the GPU back.

The pilot model's port answering at all is the claim: it binds before loading anything, so a call
made while it's still loading already goes to the CPU. Works across processes (the nightly email
sync is its own process)."""

import socket

PILOT_PORT = 8766


def pilot_claims_gpu(port: int | None = None) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port or PILOT_PORT), timeout=0.3):
            return True
    except OSError:
        return False


def ollama_options(**options) -> dict:
    """Options for an Ollama request: num_gpu 0 (CPU only) while the pilot model holds the GPU."""
    return {**options, "num_gpu": 0} if pilot_claims_gpu() else options


RECLAIM_GAP = 600.0  # seconds between two unloads of the same model, so a model that can't fit is not reloaded every call
_reclaimed: dict[str, float] = {}


def reclaim_gpu(host: str, model: str) -> bool:
    """Unload `model` if Ollama holds it on the CPU only while the pilot model is gone.

    A model loaded with num_gpu 0 while the pilot held the GPU stays on the CPU for as long as it
    is kept busy: Ollama reuses a loaded model and only reloads on unload. The nightly leads run
    calls back to back, so Qwen ran on the CPU for 4 hours after the pilot exited. Unloading it
    (keep_alive 0; Ollama waits for a call in flight) makes the next call load it on the GPU.
    Returns True when it unloaded. Any error (Ollama down, old server) just skips the check."""
    import json
    import time
    import urllib.request

    if pilot_claims_gpu():
        return False
    now = time.monotonic()
    if now - _reclaimed.get(model, -RECLAIM_GAP) < RECLAIM_GAP:
        return False
    host = host.rstrip("/")
    try:
        with urllib.request.urlopen(f"{host}/api/ps", timeout=2) as r:
            loaded = json.loads(r.read()).get("models") or []
        on_cpu = any(
            m.get("name") == model or m.get("model") == model
            for m in loaded
            if m.get("size_vram") == 0 and m.get("size", 0) > 0
        )
        if not on_cpu:
            return False
        _reclaimed[model] = now
        body = json.dumps({"model": model, "keep_alive": 0}).encode()
        req = urllib.request.Request(
            f"{host}/api/generate", data=body, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=60) as r:
            r.read()
        return True
    except (OSError, ValueError):
        return False

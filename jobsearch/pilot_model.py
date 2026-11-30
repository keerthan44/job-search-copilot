"""The local page-pilot model: Qwen3-VL-4B with the LoRA fine-tuned on Claude's pilot choices
(experiments/lab_ft.py), served on 127.0.0.1 for page_pilot.local_step.

Runs in its own venv (Unsloth + CUDA torch), not the project's, and imports nothing from the
project. page_pilot starts it when the pilot first needs it; it exits after --idle-minutes without
a request, so the GPU is free for Ollama the rest of the time.

It has first claim on the GPU (jobsearch/gpu.py): the port opens before anything loads, which sends
the project's Ollama calls to the CPU from then on; then Ollama's models are unloaded from the GPU
(waiting up to 90 s for a running request to finish), and only then the model loads.

  <venv>/bin/python jobsearch/pilot_model.py --lora data/benchmark/ft_all/lora [--port 8766] [--idle-minutes 15]

POST /step {"prompt": str, "image": base64 jpeg or null} -> {"action", "index", "raw", "seconds"}
GET /health -> {"ok": true} once loaded, {"ok": false, "loading": true} before
"""

import argparse
import base64
import io
import json
import re
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_W = 896  # as in training (experiments/lab_ft.py)
BASE = "unsloth/Qwen3-VL-4B-Instruct-unsloth-bnb-4bit"


def free_ollama_gpu(host, wait_s=90):
    """Unloads every Ollama model that has layers on the GPU, and waits until none has."""

    def on_gpu():
        with urllib.request.urlopen(f"{host}/api/ps", timeout=5) as r:
            return [m["name"] for m in json.loads(r.read()).get("models", []) if m.get("size_vram")]

    try:
        names = on_gpu()
    except Exception:
        return  # Ollama isn't running
    for name in names:
        try:
            req = urllib.request.Request(
                f"{host}/api/generate",
                data=json.dumps({"model": name, "keep_alive": 0}).encode(),
                headers={"content-type": "application/json"},
            )
            urllib.request.urlopen(req, timeout=wait_s).read()
        except Exception as e:
            print(f"couldn't unload {name}: {e}", flush=True)
    deadline = time.time() + wait_s
    while time.time() < deadline:
        try:
            if not on_gpu():
                break
        except Exception:
            break
        time.sleep(2)
    print(f"unloaded from the GPU: {names or 'nothing'}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--lora", required=True)
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--idle-minutes", type=float, default=15)
    ap.add_argument("--ollama", default="http://127.0.0.1:11434")
    a = ap.parse_args()

    lock = threading.Lock()
    last = [time.time()]
    state = {}  # model, tok, Image once loaded

    def answer(prompt, image_b64):
        model, tok, Image = state["model"], state["tok"], state["Image"]
        content = [{"type": "text", "text": prompt}]
        imgs = None
        if image_b64:
            im = Image.open(io.BytesIO(base64.b64decode(image_b64.split(",", 1)[-1]))).convert(
                "RGB"
            )
            if im.width > MAX_W:
                im = im.resize((MAX_W, round(im.height * MAX_W / im.width)))
            content.insert(0, {"type": "image", "image": im})
            imgs = [im]
        text = tok.apply_chat_template(
            [{"role": "user", "content": content}], add_generation_prompt=True
        )
        inputs = tok(imgs, text, add_special_tokens=False, return_tensors="pt").to("cuda")
        ids = model.generate(**inputs, max_new_tokens=40, do_sample=False)
        raw = tok.decode(ids[0][inputs["input_ids"].shape[1] :], skip_special_tokens=True)
        m = re.search(r"\{.*\}", raw, re.S)
        try:
            ans = json.loads(m.group(0)) if m else {}
        except Exception:
            ans = {}
        return ans, raw

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path != "/health":
                return self._send(404, {})
            self._send(
                200, {"ok": True, "lora": a.lora} if state else {"ok": False, "loading": True}
            )

        def do_POST(self):
            if self.path != "/step":
                return self._send(404, {})
            if not state:
                return self._send(503, {"error": "still loading"})
            req = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
            t = time.time()
            with lock:  # one page at a time on the GPU
                try:
                    ans, raw = answer(req.get("prompt") or "", req.get("image"))
                except Exception as e:
                    return self._send(500, {"error": str(e)})
                finally:
                    last[0] = time.time()
            self._send(
                200,
                {
                    "action": ans.get("action"),
                    "index": ans.get("index"),
                    "raw": raw,
                    "seconds": round(time.time() - t, 2),
                },
            )

        def log_message(self, *args):
            pass

    # The port first: from here on the project's Ollama calls go to the CPU (gpu.py).
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    free_ollama_gpu(a.ollama)

    from PIL import Image
    from unsloth import FastVisionModel

    model, tok = FastVisionModel.from_pretrained(a.lora, load_in_4bit=True)
    FastVisionModel.for_inference(model)
    state.update(model=model, tok=tok, Image=Image)
    last[0] = time.time()

    def idle_exit():
        while True:
            time.sleep(30)
            if time.time() - last[0] > a.idle_minutes * 60 and not lock.locked():
                print("idle, exiting", flush=True)
                srv.shutdown()
                srv.server_close()
                return

    print(f"ready on {a.port} with {a.lora}", flush=True)
    idle_exit()


if __name__ == "__main__":
    sys.exit(main())

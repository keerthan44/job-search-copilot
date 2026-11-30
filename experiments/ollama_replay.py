"""Replay recorded Ollama JSON calls (data/benchmark/calls) through other local models and compare.

    uv run python experiments/ollama_replay.py MODEL [MODEL ...] [--per-task 30] [--seed 1]

Samples successful qwen2.5:7b-instruct calls per task (the ones whose full prompt is recorded; the
leads agent turns are not), re-runs each through every MODEL with the same system/prompt/schema,
temperature 0 and num_ctx 8192 (thinking off), and writes data/benchmark/replays/ollama-<date>.jsonl.
Re-running skips (model, call) pairs already done. Prints agreement with the recorded Qwen output.
"""
import argparse
import glob
import hashlib
import json
import random
import sys
import time
from collections import defaultdict
from datetime import date
from pathlib import Path

import ollama

ROOT = Path(__file__).resolve().parent.parent
TASKS = ["email_classifier.classify", "email_classifier.confirmed", "matcher.llm_shortlist",
         "leads.score.score_lead", "qwen_answers.extract", "qwen_answers.write"]
BASE = "qwen2.5:7b-instruct"


def load_calls():
    by_task = defaultdict(list)
    for f in sorted(glob.glob(str(ROOT / "data/benchmark/calls/*.jsonl"))):
        for line in open(f):
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if (d.get("backend") == "ollama" and d.get("model") == BASE and d.get("task") in TASKS
                    and not d.get("error") and d.get("schema") and d.get("output")):
                d["key"] = hashlib.sha1((d["system"] or "").encode() + d["prompt"].encode()).hexdigest()[:12]
                by_task[d["task"]].append(d)
    return by_task


def run(client, model, call):
    msgs = [{"role": "system", "content": call["system"] or ""}, {"role": "user", "content": call["prompt"]}]
    t0 = time.time()
    try:
        kw = {"think": False} if model != BASE else {}
        r = client.chat(model=model, messages=msgs, format=call["schema"],
                        options={"temperature": 0, "num_ctx": 8192}, **kw)
        return r.message.content, time.time() - t0, None
    except Exception as e:  # noqa: BLE001
        return None, time.time() - t0, f"{type(e).__name__}: {e}"


def parse(s):
    try:
        return json.loads(s)
    except (TypeError, ValueError):
        return None


def compare(task, a, b):
    """a = recorded Qwen, b = replay. Returns a dict of metrics (None when b isn't valid JSON)."""
    if not isinstance(b, dict):
        return None
    if task == "email_classifier.classify":
        return {"category": a.get("category") == b.get("category"),
                "match": (a.get("match") or "").strip() == (b.get("match") or "").strip()}
    if task == "email_classifier.confirmed":
        return {"answer": a.get("answer") == b.get("answer")}
    if task == "matcher.llm_shortlist":
        x, y = set(a.get("ids") or []), set(b.get("ids") or [])
        return {"exact": x == y, "jaccard": 1.0 if not (x | y) else len(x & y) / len(x | y)}
    if task == "leads.score.score_lead":
        sa, sb = a.get("score"), b.get("score")
        ok = isinstance(sa, int) and isinstance(sb, int)
        return {"same": ok and sa == sb, "within1": ok and abs(sa - sb) <= 1, "absdiff": abs(sa - sb) if ok else None}
    return {"valid": True}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("models", nargs="+")
    ap.add_argument("--per-task", type=int, default=30)
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()

    out = ROOT / f"data/benchmark/replays/ollama-{date.today()}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    done = set()
    if out.exists():
        for line in open(out):
            d = json.loads(line)
            done.add((d["model"], d["key"]))

    by_task = load_calls()
    rng = random.Random(a.seed)
    sample = []
    for t in TASKS:
        uniq = list({c["key"]: c for c in by_task[t]}.values())
        rng.shuffle(uniq)
        sample += uniq[: a.per_task]

    client = ollama.Client(host="http://127.0.0.1:11434", timeout=300)
    with open(out, "a") as f:
        for model in a.models:
            todo = [c for c in sample if (model, c["key"]) not in done]
            for i, c in enumerate(todo, 1):
                text, secs, err = run(client, model, c)
                f.write(json.dumps({"model": model, "task": c["task"], "key": c["key"], "at": c["at"],
                                    "recorded": c["output"], "output": text, "seconds": round(secs, 2),
                                    "error": err}) + "\n")
                f.flush()
                print(f"{model} {i}/{len(todo)} {c['task']} {secs:.1f}s{' ERR ' + err if err else ''}", file=sys.stderr)
    report(out, {c["key"] for c in sample})


def report(path, keys):
    rows = [json.loads(l) for l in open(path)]
    rows = [r for r in rows if r["key"] in keys]
    agg = defaultdict(lambda: defaultdict(list))
    for r in rows:
        b = parse(r["output"])
        m = compare(r["task"], parse(r["recorded"]) or {}, b)
        g = agg[(r["task"], r["model"])]
        g["n"].append(1)
        g["valid"].append(m is not None)
        g["seconds"].append(r["seconds"])
        for k, v in (m or {}).items():
            if v is not None and k != "valid":
                g[k].append(float(v))
    for (task, model), g in sorted(agg.items()):
        parts = [f"n={len(g['n'])}", f"valid={sum(g['valid'])}/{len(g['n'])}",
                 f"s/call={sum(g['seconds']) / len(g['seconds']):.1f}"]
        parts += [f"{k}={sum(v) / len(v):.2f}" for k, v in g.items() if k not in ("n", "valid", "seconds")]
        print(f"{task:28} {model:28} " + "  ".join(parts))


if __name__ == "__main__":
    main()

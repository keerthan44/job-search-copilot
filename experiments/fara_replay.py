"""Replays recorded pilot steps (data/benchmark/pilot_steps) through a local vision model and scores
it against what Claude chose on the same page. Usage: uv run python experiments/fara_replay.py [model] [day]
Writes data/benchmark/replays/<model>-<day>.jsonl and prints a summary."""
import base64, collections, json, re, sys, time, urllib.request
from pathlib import Path
sys.path.insert(0, ".")
from jobsearch import page_pilot

MODEL = sys.argv[1] if len(sys.argv) > 1 else "hf.co/bartowski/Fara1.5-4B-GGUF:Q4_K_M"
DAY = sys.argv[2] if len(sys.argv) > 2 else "2026-11-13"
STEPS = page_pilot.STEPS_DIR
OUT = STEPS.parent / "replays" / f"{re.sub(r'[^A-Za-z0-9.]+', '_', MODEL)}-{DAY}.jsonl"
SCHEMA = {**page_pilot.SCHEMA, "required": ["action", "index", "reason"]}


def prompt_for(row):
    history = "\n".join(f'- clicked {h.get("text")!r}: {h.get("reason", "")}' for h in row.get("history") or []) or "(none)"
    shot = "A screenshot of what's on screen is attached: read it to see the page as the person does.\n" if row.get("screenshot_file") else ""
    return page_pilot.PROMPT.format(url=row.get("url", ""), title=row.get("title", ""), shot=shot,
                                    candidates=page_pilot._candidates(row.get("candidates") or []), history=history,
                                    html=(row.get("html") or "")[:page_pilot.MAX_HTML])


def ctx_for(prompt):
    """Most steps fit 12k tokens (~3 characters a token, plus the screenshot); a smaller context keeps
    more of the model on the 6 GB GPU. Two sizes only, since each change reloads the model."""
    return 12288 if len(prompt) / 3 + 1500 < 11500 else 24576


def ask(prompt, img):
    msg = {"role": "user", "content": prompt}
    if img:
        msg["images"] = [img]
    body = {"model": MODEL, "stream": False, "format": SCHEMA, "think": False,
            "options": {"temperature": 0, "num_ctx": ctx_for(prompt)}, "messages": [msg]}
    req = urllib.request.Request("http://127.0.0.1:11434/api/chat", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    t = time.time()
    with urllib.request.urlopen(req, timeout=600) as r:
        out = json.loads(r.read())
    return json.loads(out["message"]["content"]), time.time() - t, out.get("prompt_eval_count"), out.get("eval_count")


def text_of(row, i):
    return next(((c.get("text") or "").strip().lower() for c in row.get("candidates") or [] if c.get("i") == i), None)


rows = [json.loads(l) for l in (STEPS / f"{DAY}.jsonl").read_text().splitlines()]
OUT.parent.mkdir(parents=True, exist_ok=True)
done = {json.loads(l)["at"] for l in OUT.read_text().splitlines()} if OUT.exists() else set()
with open(OUT, "a") as f:
    for n, row in enumerate(rows, 1):
        if row["at"] in done:
            continue
        img = None
        if row.get("screenshot_file") and (STEPS / row["screenshot_file"]).exists():
            img = base64.b64encode((STEPS / row["screenshot_file"]).read_bytes()).decode()
        try:
            out, secs, tin, tout = ask(prompt_for(row), img)
            err = None
        except Exception as e:
            out, secs, tin, tout, err = {}, None, None, None, f"{type(e).__name__}: {e}"
        f.write(json.dumps({"at": row["at"], "url": row["url"], "claude": row.get("decision"), "local": out,
                            "seconds": secs, "in": tin, "out": tout, "error": err}) + "\n")
        f.flush()
        print(n, len(rows), (out or {}).get("action"), (out or {}).get("index"), "| claude:", (row.get("decision") or {}).get("action"),
              (row.get("decision") or {}).get("index"), err or "", flush=True)

OUT.with_suffix(".done").write_text(f"{len(rows)} steps\n")  # vision_bench.sh skips this model next time

# ---- summary ----
res = [json.loads(l) for l in OUT.read_text().splitlines()]
by_at = {r["at"]: r for r in rows}
score = collections.Counter()
host_score = collections.defaultdict(collections.Counter)
for r in res:
    c, l, row = r["claude"] or {}, r["local"] or {}, by_at.get(r["at"], {})
    host = re.sub(r"^www\.", "", re.match(r"https?://([^/]+)", r["url"]).group(1)) if r["url"] else "?"
    host = "workday" if "myworkday" in host else host
    if r["error"]:
        k = "error"
    elif c.get("action") != l.get("action"):
        k = "different action"
    elif c.get("action") != "click" or c.get("index") == l.get("index"):
        k = "same"
    elif text_of(row, c.get("index")) and text_of(row, c.get("index")) == text_of(row, l.get("index")):
        k = "same (same-named element)"
    else:
        k = "different element"
    score[k] += 1
    host_score[host][k.split(" ")[0]] += 1
total = sum(score.values())
print(f"\n{MODEL} vs Claude on {total} steps ({DAY})")
for k, v in score.most_common():
    print(f"  {k:28} {v:4}  {v / total:.0%}")
secs = [r["seconds"] for r in res if r["seconds"]]
print(f"  {sum(secs) / len(secs):.1f} s/step" if secs else "")
print("\nby site (same / steps):")
for h, cnt in sorted(host_score.items(), key=lambda x: -sum(x[1].values()))[:15]:
    print(f"  {h:40} {cnt['same']:3} / {sum(cnt.values())}")
mix = collections.Counter((r["claude"] or {}).get("action", "?") + " → " + (r["local"] or {}).get("action", "?") for r in res)
print("\nClaude → local action:", dict(mix))

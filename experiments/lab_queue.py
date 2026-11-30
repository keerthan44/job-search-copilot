"""Runs a list of pilot_lab variants in order: pulls each model when it's first needed, removes it once
no later variant uses it (unless it was here before), and stops if the disk gets low.
  uv run python experiments/lab_queue.py experiments/lab/<plan>.json"""
import json, shutil, subprocess, sys, time
from pathlib import Path

sys.path.insert(0, "experiments")
import pilot_lab

MIN_FREE_GB = 4


def have():
    out = subprocess.run(["ollama", "list"], capture_output=True, text=True).stdout.splitlines()[1:]
    return {l.split()[0] for l in out if l.strip()}


def free_gb():
    return shutil.disk_usage("/home").free / 1e9


plan = json.loads(Path(sys.argv[1]).read_text())
before = have()
for i, v in enumerate(plan):
    if (pilot_lab.LAB / f"{v['name']}.jsonl").exists() and \
            len((pilot_lab.LAB / f"{v['name']}.jsonl").read_text().splitlines()) >= len(pilot_lab.ROWS):
        print("skip (done)", v["name"], flush=True)
        continue
    if free_gb() < MIN_FREE_GB:
        print(f"STOP: only {free_gb():.1f} GB free", flush=True)
        break
    if v["model"] not in have():
        print("pull", v["model"], flush=True)
        p = subprocess.run(["ollama", "pull", v["model"]], capture_output=True, text=True)
        if p.returncode:
            print("PULL FAILED", v["model"], p.stderr[-300:], flush=True)
            with open(pilot_lab.LAB / "results.jsonl", "a") as f:
                f.write(json.dumps({"name": v["name"], "error": "pull failed: " + p.stderr[-300:], "variant": v}) + "\n")
            continue
    t = time.time()
    try:
        pilot_lab.run(v)
    except Exception as e:
        print("RUN FAILED", v["name"], e, flush=True)
    print(f"{v['name']} took {(time.time() - t) / 60:.0f} min", flush=True)
    later = {w["model"] for w in plan[i + 1:]}
    if v["model"] not in later and v["model"] not in before and not v.get("keep"):
        subprocess.run(["ollama", "rm", v["model"]], capture_output=True)
        print("removed", v["model"], flush=True)
print("QUEUE DONE", flush=True)

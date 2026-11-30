"""Training/test files for fine-tuning: data/benchmark/ft/{train,test}.jsonl, each line
{at, image, prompt, target}. Test = the first fresh capture (14-Nov, 120 steps); train = 13-Nov steps + the
second capture, minus any job on a site that's in the test set."""
import json, re, sys
from pathlib import Path
sys.path.insert(0, "experiments"); sys.path.insert(0, ".")
import prompts as P
from jobsearch import page_pilot

B = page_pilot.STEPS_DIR.parent
OUT = B / "ft"; OUT.mkdir(exist_ok=True)
fresh_gold = json.loads((B / "pilot_gold_fresh.json").read_text())
host = lambda u: re.sub(r"^www\.", "", u.split("/")[2])

def rows(d):
    return [(d, json.loads(l)) for f in sorted(d.glob("*.jsonl")) for l in f.read_text().splitlines()]

test, train = [], []
for d, r in rows(B / "pilot_steps") + rows(B / "pilot_steps_fresh"):
    (test if r["at"] in fresh_gold else train).append((d, r))
test_hosts = {host(r["url"]) for _, r in test}
train = [(d, r) for d, r in train if host(r["url"]) not in test_hosts]

def line(d, r):
    dec = r.get("decision") or {}
    tgt = {"action": dec.get("action", "none"), "index": dec.get("index", -1) if dec.get("action") == "click" else -1}
    text, _ = P.ft(r, {})
    img = str(d / r["screenshot_file"]) if r.get("screenshot_file") and (d / r["screenshot_file"]).exists() else None
    return {"at": r["at"], "image": img, "prompt": text, "target": json.dumps(tgt)}

if __name__ == "__main__":
  for name, rs in (("train", train), ("test", test)):
      with open(OUT / f"{name}.jsonl", "w") as f:
          for d, r in rs:
              f.write(json.dumps(line(d, r)) + "\n")
      print(name, len(rs))
  import statistics
  print("prompt chars median", statistics.median(len(line(d, r)["prompt"]) for d, r in train))

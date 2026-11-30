"""Cross-validated fine-tuning: every labeled step (13-Nov + both fresh captures [+ feed]) split into K folds
by site; for each fold, train on the rest and predict the fold. Then score all predictions against the keys.
  uv run python experiments/lab_cv_ft.py build [K]   |   uv run python experiments/lab_cv_ft.py score"""
import collections, hashlib, json, re, sys
from pathlib import Path
sys.path.insert(0, "experiments"); sys.path.insert(0, ".")
import prompts as P, pilot_lab as L, lab_combo as C
from pilot_gold_fresh import COOKIE
from jobsearch import page_pilot

B = page_pilot.STEPS_DIR.parent
CV = B / "ft_cv"
host = lambda u: re.sub(r"^www\.", "", u.split("/")[2])


def all_rows():
    out = []
    for d in ("pilot_steps", "pilot_steps_fresh", "pilot_steps_feed", "pilot_steps_c3"):
        for f in sorted((B / d).glob("*.jsonl")) if (B / d).exists() else []:
            out += [(B / d, json.loads(l)) for l in f.read_text().splitlines()]
    return out


def keys():
    g = {}
    for f in ("pilot_gold.json", "pilot_gold_fresh.json"):
        g.update({at: v["ok"] for at, v in json.loads((B / f).read_text()).items()})
    return g


def ok_for(r, gold):
    if r["at"] in gold:
        return gold[r["at"]]
    d = r.get("decision") or {}
    if d.get("action") != "click":
        return [d.get("action", "none")]
    want = L.norm(next((c.get("text") for c in r["candidates"] if c["i"] == d.get("index")), ""))
    if COOKIE.match(want):
        return [f"click:{c['i']}" for c in r["candidates"] if COOKIE.match(L.norm(c.get("text")))]
    return [f"click:{c['i']}" for c in r["candidates"] if want and L.norm(c.get("text")) == want] or [f"click:{d.get('index')}"]


def build(k):
    from lab_ft_data import line
    rows = all_rows()
    fold = lambda r: int(hashlib.md5(host(r["url"]).encode()).hexdigest(), 16) % k
    for i in range(k):
        dd = CV / f"fold{i}"; dd.mkdir(parents=True, exist_ok=True)
        for name, sel in (("train", [x for x in rows if fold(x[1]) != i]), ("test", [x for x in rows if fold(x[1]) == i])):
            with open(dd / f"{name}.jsonl", "w") as f:
                for d, r in sel:
                    f.write(json.dumps(line(d, r)) + "\n")
        print(f"fold{i}: train {sum(1 for x in rows if fold(x[1]) != i)}, test {sum(1 for x in rows if fold(x[1]) == i)}")


def score():
    gold, rows = keys(), {r["at"]: r for _, r in all_rows()}
    src = lambda at: "13-Nov" if at in json.loads((B / "pilot_gold.json").read_text()) else ("fresh-1" if at in json.loads((B / "pilot_gold_fresh.json").read_text()) else "other")
    tot = collections.Counter(); right = collections.Counter(); rg = collections.Counter()
    for p in sorted(CV.glob("fold*/pred_lora.jsonl")):
        for l in p.read_text().splitlines():
            x = json.loads(l); r = rows[x["at"]]; ok = ok_for(r, gold); s = src(x["at"])
            tot[s] += 1; tot["ALL"] += 1
            if L.key(x["answer"]) in ok:
                right[s] += 1; right["ALL"] += 1
            if L.key(C.guard3(r, x["answer"])[0]) in ok:
                rg[s] += 1; rg["ALL"] += 1
    for s in tot:
        print(f"{s:8} raw {right[s]}/{tot[s]} {right[s]/tot[s]:.0%}   +rules {rg[s]}/{tot[s]} {rg[s]/tot[s]:.0%}")


if __name__ == "__main__":
    build(int(sys.argv[2]) if len(sys.argv) > 2 else 3) if sys.argv[1] == "build" else score()

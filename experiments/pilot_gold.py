"""Builds data/benchmark/pilot_gold.json: for each recorded pilot step, the answers that count as right.
Starts from Claude's own choice (plus any element with the same text), then applies the corrections below,
made by reading every step (14-Nov). An answer is "click:N", "wait" or "none"."""
import json, sys
sys.path.insert(0, ".")
from jobsearch import page_pilot

DAY = sys.argv[1] if len(sys.argv) > 1 else "2026-11-13"
rows = [json.loads(l) for l in (page_pilot.STEPS_DIR / f"{DAY}.jsonl").read_text().splitlines()]

# step number -> accepted answers (replaces Claude's), with why
FIX = {
    6: (["click:27", "click:29"], "either cookie button clears the banner"),
    13: (["click:2", "click:3"], "both jump to the same form"),
    21: (["click:53", "none"], "FAQ page: going to Jobs or stopping are both fine"),
    27: (["click:3", "none"], "form already open; accepting cookies is optional"),
    28: (["click:3", "none"], "form already open; accepting cookies is optional"),
    59: (["click:16", "wait"], "Apply Now did nothing: original posting, or wait"),
    61: (["click:10", "wait"], "second copy of Apply Online, or wait"),
    62: (["none", "wait"], "both Apply Online copies tried"),
    73: (["click:2", "none"], "form already open; accepting cookies is optional"),
    79: (["none", "wait"], "email-first login step"),
    86: (["click:80", "click:47"], "close cookie banner, or Apply straight away"),
    93: (["click:23", "click:13", "wait"], "Apply Now did nothing"),
    94: (["click:13", "none", "wait"], "both Apply Now copies did nothing"),
    97: (["click:16", "wait"], "Apply Now did nothing: original posting, or wait"),
    100: (["click:13", "wait"], "Apply Now did nothing: original posting, or wait"),
    102: (["click:27", "click:28", "click:21"], "either cookie button, or Chat to Apply"),
    106: (["click:3", "none"], "accepting cookies is optional here"),
    111: (["none", "wait"], "I Accept already tried"),
    112: (["wait", "none"], "blank page"),
    113: (["none", "wait"], "email-first login step"),
    117: (["none", "click:9"], "job list; Mobile Application Developer is a software role"),
    118: (["none"], "Claude picked Quantum Research Scientist from a list: not the person's job"),
    128: (["wait", "none"], "form still rendering"),
    130: (["wait", "none"], "form still rendering"),
    131: (["wait", "none"], "form still rendering"),
    83: (["click:9", "click:7"], "both Apply buttons"),
}

gold = {}
for n, r in enumerate(rows):
    d = r.get("decision") or {}
    if n in FIX:
        ok, why = FIX[n]
    else:
        why = "Claude"
        if d.get("action") == "click":
            want = (next((c.get("text") or "" for c in r["candidates"] if c["i"] == d["index"]), "")).strip().lower()
            ok = [f"click:{c['i']}" for c in r["candidates"] if want and (c.get("text") or "").strip().lower() == want] or [f"click:{d['index']}"]
        else:
            ok = [d.get("action", "none")]
    gold[r["at"]] = {"n": n, "ok": ok, "why": why, "claude": d}
out = page_pilot.STEPS_DIR.parent / "pilot_gold.json"
out.write_text(json.dumps(gold, indent=1))
claude_right = sum(1 for g in gold.values() if (f"click:{g['claude'].get('index')}" if g['claude'].get('action') == 'click' else g['claude'].get('action')) in g["ok"])
print(f"{len(gold)} steps; Claude itself right on {claude_right} ({claude_right/len(gold):.0%})")

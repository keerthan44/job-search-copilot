"""Answer key for the fresh (held-out) pages, data/benchmark/pilot_gold_fresh.json: Claude's choice plus
same-text elements; any cookie button where Claude clicked one; and the corrections below (14-Nov)."""
import json, os, re, sys
os.environ["LAB_SET"] = "fresh"
sys.path.insert(0, "experiments"); sys.path.insert(0, ".")
import pilot_lab as L

COOKIE = re.compile(r"^(accept( all)?( cookies)?|allow( all)?( cookies)?|reject( all)?|decline( all| non-essential)?|dismiss|close( banner| this consent banner)?|got it|ok|×)$", re.I)
FIX = {
    3: ["wait", "none"], 14: ["wait", "none"], 15: ["wait", "none"], 16: ["wait", "none"], 17: ["wait", "none"],
    9: ["click:4", "click:11"], 10: ["click:6", "none"], 35: ["click:4", "none"], 44: ["wait", "none"], 45: ["wait", "none"],
    47: ["click:9", "click:10"], 48: ["click:5", "none"], 53: ["wait", "click:10"], 58: ["wait", "none"], 59: ["wait", "none"],
    60: ["wait", "none"], 61: ["wait", "none"], 70: ["wait", "none"], 71: ["wait", "none"], 72: ["wait", "none"],
    79: ["click:29", "none"], 98: ["wait", "none"], 99: ["wait", "none"], 114: ["click:2", "none"], 118: ["wait", "none"],
}
if __name__ == "__main__":
    gold = {}
    for n, r in enumerate(L.ROWS):
        d = r.get("decision") or {}
        if n in FIX:
            ok, why = FIX[n], "fix"
        elif d.get("action") == "click":
            want = L.norm(next((c.get("text") for c in r["candidates"] if c["i"] == d.get("index")), ""))
            if COOKIE.match(want):
                ok = [f"click:{c['i']}" for c in r["candidates"] if COOKIE.match(L.norm(c.get("text")))]
            else:
                ok = [f"click:{c['i']}" for c in r["candidates"] if want and L.norm(c.get("text")) == want] or [f"click:{d.get('index')}"]
            why = "Claude"
        else:
            ok, why = [d.get("action", "none")], "Claude"
        gold[r["at"]] = {"n": n, "ok": ok, "why": why, "claude": d}
    (L.BENCH / "pilot_gold_fresh.json").write_text(json.dumps(gold, indent=1))
    print(len(gold), "fresh steps")

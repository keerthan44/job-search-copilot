"""Offline guard experiments on saved lab answers."""
import json, sys
sys.path.insert(0, "experiments")
import pilot_lab as L

def guard3(row, out):
    """Model says what the page is; the element is the model's if it's a plausible one, else pick()."""
    out = dict(out or {})
    if out.get("action") == "click":
        c = {x["i"]: x for x in row.get("candidates") or []}.get(out.get("index"))
        t = L.norm(c.get("text")) if c else ""
        ok = c and (L.APPLY_RE.match(t) or L.COOKIE_RE.match(t) or t in ("autofill with resume", "apply manually")) \
            and t not in {L.norm(h.get("text")) for h in row.get("history") or []}
        if not ok:
            i = L.pick(row, out.get("page"))
            if i is not None:
                out["index"] = i
            elif c is None:
                return {"action": "wait"}, "no-element"
    return L.guard(row, out)

for p in (sys.argv[1:] if __name__ == "__main__" else []):
    a = L.load(p)
    for name, g in (("guard", L.guard), ("guard2", L.guard2), ("guard3", guard3)):
        r, n, rules, _ = L.score(a, True, g)
        print(f"{p.split('/')[-1][:40]:40} {name:7} {r}/{n} {r/n:.0%}")


import re
import prompts as P
NAV = re.compile(r"skip to (main )?content|sign in|search for jobs|follow us|©.*|all rights reserved|privacy( notice| policy)?|"
                 r"cookie (policy|preferences)|english|main menu|careers\S*|home", re.I)
ACCEPT = re.compile(r"^(accept( all)?( cookies)?|allow all( cookies)?|i accept)$", re.I)
TERMINAL = {"login_or_signup", "applied_or_closed"}


def thin(row):
    return len(NAV.sub(" ", P.page_text(row.get("html"))).split()) < 25


def guard4(row, out):
    out = dict(out or {})
    page = out.get("page")
    cands = row.get("candidates") or []
    hist = row.get("history") or []
    last = L.norm(hist[-1].get("text")) if hist else ""
    if page == "not_one_job" and last and L.APPLY_RE.match(last):
        return {"action": "wait"}, "was-a-job-page"
    if out.get("action") == "click":
        c = {x["i"]: x for x in cands}.get(out.get("index"))
        if c and L.norm(c.get("text")) == "apply manually":
            auto = next((x["i"] for x in cands if L.norm(x.get("text")) == "autofill with resume"), None)
            if auto is not None:
                out["index"] = auto
    ans, rule = guard3(row, {k: v for k, v in out.items()})
    if ans.get("action") == "none" and page not in TERMINAL and not L.LOGIN_PAGE.search(row.get("url", "")):
        acc = next((x["i"] for x in cands if ACCEPT.match(L.norm(x.get("text")))), None)
        if acc is not None and L.norm(next(x.get("text") for x in cands if x["i"] == acc)) not in {L.norm(h.get("text")) for h in hist}:
            return {"action": "click", "index": acc}, "cookie-first"
        if thin(row):
            return {"action": "wait"}, "thin-page"
    return ans, rule


if __name__ == "__main__":
    for p in sys.argv[1:]:
        r, n, rules, _ = L.score(L.load(p), True, guard4)
        print(f"{p.split('/')[-1][:40]:40} guard4  {r}/{n} {r/n:.0%} {dict(rules)}")

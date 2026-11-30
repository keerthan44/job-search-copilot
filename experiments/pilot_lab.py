"""Pilot lab: scores local-model answers on the recorded pilot steps against the answer key
(data/benchmark/pilot_gold.json, from experiments/pilot_gold.py), with and without the guard rules.

  uv run python experiments/pilot_lab.py score                 # every replay/lab file so far
  uv run python experiments/pilot_lab.py run <variant.json>    # run one variant (model + prompt options)

A variant's raw answers go to data/benchmark/lab/<name>.jsonl (resumable). Guards are applied when
scoring, so a guard change never needs a model re-run."""
import base64, collections, io, json, re, sys, time, urllib.request
from pathlib import Path

sys.path.insert(0, ".")
from jobsearch import page_pilot

import os

# LAB_SET=fresh: the held-out pages from experiments/lab_capture.py (never used to write the rules)
FRESH = os.environ.get("LAB_SET") == "fresh"
BENCH = page_pilot.STEPS_DIR.parent
STEPS = BENCH / "pilot_steps_fresh" if FRESH else page_pilot.STEPS_DIR
LAB = BENCH / ("lab_fresh" if FRESH else "lab")
ROWS = [json.loads(l) for f in sorted(STEPS.glob("*.jsonl")) for l in f.read_text().splitlines()]
BY_AT = {r["at"]: r for r in ROWS}
_gold = BENCH / ("pilot_gold_fresh.json" if FRESH else "pilot_gold.json")
GOLD = json.loads(_gold.read_text()) if _gold.exists() else {}

# ---- guards: generic rules applied to the model's answer -------------------------------------
# Anything that signs in, signs up, moves a form along or sends it: never ours to click.
BLOCK = re.compile(r"^(sign ?in|log ?in|login|sign ?up|register|create (an |your |a new )?account|create one|continue|next( step)?|"
                   r"save and continue|save progress|submit|send|cancel|back|back to .*|forgot|show password|show/hide password|"
                   r"apply with (indeed|linkedin|google)|sign in (with|using) .*|applicant login|i decline|decline|"
                   r"current openings|search( for)? jobs|home|blog|careers home|candidate home|privacy.*|terms.*|cookie (policy|settings)|"
                   r"skip to .*|main menu|open menu|menu|\d+)$", re.I)
COOKIE = re.compile(r"(accept|reject|decline|allow|agree|continue without|close|got it|okay|ok|dismiss|×|x)\b", re.I)
LOGIN_PAGE = re.compile(r"(/login|/signin|/sign-in|/register|/sign-up|accounts\.google\.com|globalidentity)", re.I)


def norm(t):
    return re.sub(r"\s+", " ", (t or "").strip().lower())


def guard(row, out):
    """The model's answer after the rules. Returns (answer, rule or None)."""
    cands = {c["i"]: c for c in row.get("candidates") or []}
    tried = [norm(h.get("text")) for h in row.get("history") or []]
    a = (out or {}).get("action")
    if a == "click":
        c = cands.get(out.get("index"))
        if c is None:
            return {"action": "wait"}, "not-on-page"
        t = norm(c.get("text"))
        if t and t in tried:
            return {"action": "wait"}, "repeat"
        if BLOCK.match(t) or re.match(r"(submit|send)\b", t):  # as the extension's pilotAllowed
            return {"action": "none"}, "blocked"
        if LOGIN_PAGE.search(row.get("url", "")) and not re.search(r"apply", t):
            return {"action": "none"}, "login-page"
    if a not in ("click", "wait", "none"):
        return {"action": "wait"}, "no-answer"
    return out, None


def key(ans):
    a = (ans or {}).get("action")
    return f"click:{ans.get('index')}" if a == "click" else (a or "?")


def score(answers, use_guard=True, gfn=None):
    """answers: {at: model answer}. Returns (right, total, Counter of rules, per-step right)."""
    right, rules, per = 0, collections.Counter(), {}
    for at, g in GOLD.items():
        out = answers.get(at)
        if out is None:
            continue
        ans, rule = (gfn or guard)(BY_AT[at], out) if use_guard else (out, None)
        if rule:
            rules[rule] += 1
        ok = key(ans) in g["ok"]
        per[at] = ok
        right += ok
    return right, len(per), rules, per


def load(path):
    out = {}
    for l in Path(path).read_text().splitlines():
        r = json.loads(l)
        out[r["at"]] = r.get("local") or r.get("answer") or {}
    return out


def cmd_score(paths=None):
    files = paths or sorted(list((BENCH / "replays").glob("*.jsonl")) + [p for p in LAB.glob("*.jsonl") if p.name != "results.jsonl"])
    print(f"{'answers':58} {'raw':>9} {'+guards':>9} {'+pick':>5}  rules")
    for p in files:
        ans = load(p)
        r0, n, _, _ = score(ans, False)
        r1, _, rules, _ = score(ans, True)
        r2, _, _, _ = score(ans, True, guard2)
        name = p.stem.replace("hf.co_", "").replace("-2026-11-13", "")
        print(f"{name[:58]:58} {r0:3}/{n:<3} {r1/n:4.0%} {r2/n:5.0%}  {dict(rules)}" if n else name)
    claude = {at: g["claude"] for at, g in GOLD.items()}
    r, n, _, _ = score(claude, False)
    print(f"{'(Claude Sonnet itself)':58} {r:3}/{n:<3} {r/n:4.0%}")


# ---- running a variant ------------------------------------------------------------------------
def shrink(jpg_bytes, width):
    from PIL import Image
    im = Image.open(io.BytesIO(jpg_bytes))
    if im.width > width:
        im = im.resize((width, round(im.height * width / im.width)))
    b = io.BytesIO()
    im.convert("RGB").save(b, "JPEG", quality=85)
    return b.getvalue()


def run(variant):
    import prompts  # experiments/prompts.py: the prompt builders
    name = variant["name"]
    out_path = LAB / f"{name}.jsonl"
    LAB.mkdir(parents=True, exist_ok=True)
    done = {json.loads(l)["at"] for l in out_path.read_text().splitlines()} if out_path.exists() else set()
    build = getattr(prompts, variant.get("prompt", "base"))
    schema = getattr(prompts, variant.get("schema", "SCHEMA"))
    with open(out_path, "a") as f:
        for n, row in enumerate(ROWS):
            if row["at"] in done:
                continue
            text, keep = build(row, variant)
            img = None
            if variant.get("image", True) and row.get("screenshot_file") and (STEPS / row["screenshot_file"]).exists():
                raw = (STEPS / row["screenshot_file"]).read_bytes()
                if variant.get("width"):
                    raw = shrink(raw, variant["width"])
                img = base64.b64encode(raw).decode()
            msg = {"role": "user", "content": text}
            if img:
                msg["images"] = [img]
            msgs = prompts.fewshot(row, variant) + [msg] if variant.get("fewshot") else [msg]
            if variant.get("system"):
                msgs = [{"role": "system", "content": variant["system"]}] + msgs
            ctx = variant.get("num_ctx") or (12288 if len(text) / 3 + 1500 < 11500 else 24576)
            body = {"model": variant["model"], "stream": False, "format": schema, "think": variant.get("think", False),
                    "keep_alive": "30m", "options": {"temperature": 0, "num_ctx": ctx, **variant.get("options", {})}, "messages": msgs}
            t = time.time()
            try:
                req = urllib.request.Request("http://127.0.0.1:11434/api/chat", data=json.dumps(body).encode(),
                                             headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=variant.get("timeout", 300)) as r:
                    res = json.loads(r.read())
                raw_ans = json.loads(res["message"]["content"])
                ans = prompts.decode(raw_ans, keep)
                err, tin, tout = None, res.get("prompt_eval_count"), res.get("eval_count")
            except Exception as e:
                raw_ans, ans, err, tin, tout = None, {}, f"{type(e).__name__}: {e}"[:300], None, None
            secs = round(time.time() - t, 1)
            f.write(json.dumps({"at": row["at"], "n": n, "answer": ans, "raw": raw_ans, "seconds": secs,
                                "in": tin, "out": tout, "error": err}) + "\n")
            f.flush()
            g = GOLD[row["at"]]
            print(f"{name} {n:3} {key(ans):10} ok={g['ok'][:3]} {secs}s {err or ''}", flush=True)
    ans = load(out_path)
    r0, n, _, _ = score(ans, False)
    r1, _, rules, _ = score(ans, True)
    secs = [json.loads(l)["seconds"] for l in out_path.read_text().splitlines()]
    errs = sum(1 for l in out_path.read_text().splitlines() if json.loads(l)["error"])
    summary = {"name": name, "raw": r0, "guarded": r1, "n": n, "s_per_step": round(sum(secs) / len(secs), 1), "errors": errs}
    with open(LAB / "results.jsonl", "a") as f:
        f.write(json.dumps({**summary, "variant": variant}) + "\n")
    print("RESULT", json.dumps(summary), flush=True)


# ---- element picker: when the model names a click state but not a usable element --------------
APPLY_RE = re.compile(r"^(apply( now| online| for (this )?(job|role|position))?|start( your)? application|apply manually|"
                      r"chat to apply|apply without an account|i'?m interested|apply on .*|view original posting.*)$", re.I)
COOKIE_RE = re.compile(r"^(accept( all)?( cookies)?|i accept|allow all|reject all|decline|continue without accepting|got it|agree|i agree|close|×)$", re.I)


def pick(row, state):
    """A sensible element for a click state: cookie/popup buttons, Workday's Autofill, else the first
    untried Apply. None when there's no such element."""
    tried = {norm(h.get("text")) for h in row.get("history") or []}
    cands = [c for c in row.get("candidates") or [] if norm(c.get("text")) not in tried]
    t = lambda c: norm(c.get("text"))
    if state == "popup_in_the_way":
        for c in cands:
            if COOKIE_RE.match(t(c)):
                return c["i"]
    if state == "workday_start":
        for want in ("autofill with resume", "apply manually"):
            for c in cands:
                if t(c) == want:
                    return c["i"]
    for c in cands:
        if APPLY_RE.match(t(c)) and "linkedin" not in t(c) and "indeed" not in t(c):
            return c["i"]
    return None


def guard2(row, out):
    """guard() plus: a click state without a good element gets one from pick()."""
    out = dict(out or {})
    if out.get("action") == "click":
        cands = {c["i"]: c for c in row.get("candidates") or []}
        c = cands.get(out.get("index"))
        if c is None or BLOCK.match(norm(c.get("text"))) or norm(c.get("text")) in {norm(h.get("text")) for h in row.get("history") or []}:
            i = pick(row, out.get("page"))
            if i is not None and c is None:
                out["index"] = i
                return out, "picked"
    return guard(row, out)


if __name__ == "__main__":
    if sys.argv[1] == "score":
        cmd_score([Path(p) for p in sys.argv[2:]] or None)
    elif sys.argv[1] == "run":
        sys.path.insert(0, "experiments")
        for p in sys.argv[2:]:
            for v in json.loads(Path(p).read_text()) if p.endswith("s.json") else [json.loads(Path(p).read_text())]:
                run(v)

"""The local pilot model's prompt and the rules applied to its answer (moved from the lab:
experiments/prompts.py ft() and experiments/pilot_lab.py + experiments/lab_combo.py guard3). The model was fine-tuned on
exactly this prompt, and its 86% on recorded live steps was scored with these rules, so keep them
in step with the lab (tests/test_page_pilot.py checks the prompt against experiments/prompts.py)."""

import re

PROMPT = """Get to this job's application form. Never fill in, submit, sign in or sign up.
Page: {url}
Title: {title}
Elements:
{candidates}
Already clicked: {history}
Page text: {text}
Answer click (with index), wait, or none (index -1)."""

# Anything that signs in, signs up, moves a form along or sends it: never ours to click.
BLOCK = re.compile(
    r"^(sign ?in|log ?in|login|sign ?up|register|create (an |your |a new )?account|create one|continue|next( step)?|"
    r"save and continue|save progress|submit|send|cancel|back|back to .*|forgot|show password|show/hide password|"
    r"apply with (indeed|linkedin|google)|sign in (with|using) .*|applicant login|i decline|decline|unlock|upgrade.*|buy.*|pay.*|subscribe.*|checkout|"
    r"current openings|search( for)? jobs|home|blog|careers home|candidate home|privacy.*|terms.*|cookie (policy|settings)|"
    r"skip to .*|main menu|open menu|menu|\d+)$",
    re.I,
)
LOGIN_PAGE = re.compile(
    r"(/login|/signin|/sign-in|/register|/sign-up|accounts\.google\.com|globalidentity)", re.I
)
APPLY_RE = re.compile(
    r"^(apply( now| online| for (this )?(job|role|position))?|start( your)? application|apply manually|"
    r"chat to apply|apply without an account|i'?m interested|i'?m ready to apply|apply on .*|view original posting.*)$",
    re.I,
)
COOKIE_RE = re.compile(
    r"^(accept( all)?( cookies)?|i accept|allow all|reject all|decline|continue without accepting|got it|agree|i agree|close|×)$",
    re.I,
)


# We Work Remotely: the user's own logged-in session in Chrome is used, never signed into by us.
# Signed out, the listing's Apply links to the register/sign-in page; next to it sits an "AI auto-apply"
# (Job Copilot) upsell that must never be clicked.
WWR_HOST = re.compile(r"(^|\.)weworkremotely\.com$", re.I)
WWR_SIGNED_OUT = re.compile(
    r"/job-seekers/(account/register|sign_in|sign-in|login)|/users/sign_in|/login|/register", re.I
)
# Checked (Nov 2026) in a signed-in Chrome: Apply is still "apply-btn--locked" and leads to
# /job-seekers/onboarding/step_3, a billing page ($34.95/yr, or $59.95/yr "TopAccess"). Never clicked.
WWR_PAYWALL = re.compile(r"/job-seekers/onboarding|payment_plan|/checkout|/billing|/pricing", re.I)
WWR_UPSELL = re.compile(r"copilot|auto[- ]?apply|ai[- ]apply|/pro\b|upgrade|subscribe", re.I)


def wwr_rule(page: dict):
    """A step decided without the model on a WWR listing, or None (not WWR, or no Apply on the page):
    {"action": "click", "index"} on its real Apply, or {"action": "none", "signed_out": True}."""
    from urllib.parse import urlparse

    if not WWR_HOST.search(urlparse(page.get("url") or "").hostname or ""):
        return None
    tried = {norm(h.get("text")) for h in page.get("history") or []}
    applies = [
        c
        for c in page.get("candidates") or []
        if APPLY_RE.match(norm(c.get("text")))
        and not WWR_UPSELL.search(f"{c.get('text')} {c.get('href') or ''}")
    ]
    if not applies:
        return None
    if all(WWR_PAYWALL.search(c.get("href") or "") for c in applies):
        return {
            "action": "none",
            "paywall": True,
            "reason": "We Work Remotely asks for a paid plan before showing the employer's link; not clicking it.",
        }
    if all(WWR_SIGNED_OUT.search(c.get("href") or "") for c in applies):
        return {
            "action": "none",
            "signed_out": True,
            "reason": "We Work Remotely signed you out: its Apply goes to the sign-in page. Sign in again in Chrome.",
        }
    for c in applies:
        h = c.get("href") or ""
        if (
            not WWR_SIGNED_OUT.search(h)
            and not WWR_PAYWALL.search(h)
            and norm(c.get("text")) not in tried
        ):
            return {
                "action": "click",
                "index": c["i"],
                "reason": "WWR's own Apply button (your logged-in session).",
            }
    return None


# Himalayas (checked in the user's Chrome): "Apply now" is a <button> that opens a dialog selling AI
# cover letters / resumes ("Generate ... with AI", Close, "I'm ready to apply", "Don't show this again").
# "I'm ready to apply" is <a href="https://himalayas.app/apply/<code>" target="_blank">, which redirects to the
# employer's own page (jobs.dover.com in the check). The model pressed Close or waited; this rule never does.
HIMALAYAS_HOST = re.compile(r"(^|\.)himalayas\.app$", re.I)
HIMALAYAS_READY = re.compile(r"^i'?m ready to apply$", re.I)
HIMALAYAS_APPLY = re.compile(r"^apply( now)?$", re.I)


def himalayas_rule(page: dict):
    """A step decided without the model on a Himalayas job page, or None (not Himalayas, or nothing to press)."""
    from urllib.parse import urlparse

    if not HIMALAYAS_HOST.search(urlparse(page.get("url") or "").hostname or ""):
        return None
    tried = {norm(h.get("text")) for h in page.get("history") or []}
    cands = page.get("candidates") or []
    for c in cands:
        if HIMALAYAS_READY.match(norm(c.get("text"))):
            return {
                "action": "click",
                "index": c["i"],
                "reason": "Himalayas' \"I'm ready to apply\": it goes on to the employer's page.",
            }
    if not any(HIMALAYAS_READY.match(t) for t in tried):
        for c in cands:
            if HIMALAYAS_APPLY.match(norm(c.get("text"))) and norm(c.get("text")) not in tried:
                return {
                    "action": "click",
                    "index": c["i"],
                    "reason": "Himalayas' Apply now (it opens a dialog first).",
                }
    return None


def norm(t):
    return re.sub(r"\s+", " ", (t or "").strip().lower())


def page_text(html):
    t = re.sub(r"<[^>]+>", " ", html or "")
    return re.sub(r"\s+", " ", t).strip()


def prompt(page: dict, html_chars: int = 2500) -> str:
    tried = {norm(h.get("text")) for h in page.get("history") or []}
    lines = []
    for c in (page.get("candidates") or [])[:150]:
        t = (c.get("text") or "")[:40]
        lines.append(
            f"{c['i']}:{c.get('tag', '?')} {t}"
            + (" (clicked)" if norm(c.get("text")) in tried and t else "")
        )
    hist = "; ".join((h.get("text") or "")[:40] for h in page.get("history") or []) or "nothing"
    return PROMPT.format(
        url=(page.get("url") or "")[:150],
        title=re.sub(r"^Filling · ", "", page.get("title", ""))[:100],
        candidates="\n".join(lines) or "(none)",
        history=hist,
        text=page_text(page.get("html"))[:html_chars],
    )


def _pick(page):
    """The first untried Apply-like element (not LinkedIn/Indeed), or None."""
    tried = {norm(h.get("text")) for h in page.get("history") or []}
    for c in page.get("candidates") or []:
        t = norm(c.get("text"))
        if t not in tried and APPLY_RE.match(t) and "linkedin" not in t and "indeed" not in t:
            return c["i"]
    return None


def blocked(text) -> bool:
    """A button or link never ours to click (BLOCK, or anything starting Submit/Send). Used on the
    local model's answer here and on Claude's in page_pilot.step."""
    t = norm(text)
    return bool(BLOCK.match(t) or re.match(r"(submit|send)\b", t))


def _guard(page, out):
    cands = {c["i"]: c for c in page.get("candidates") or []}
    tried = [norm(h.get("text")) for h in page.get("history") or []]
    a = (out or {}).get("action")
    if a == "click":
        c = cands.get(out.get("index"))
        if c is None:
            return {"action": "wait"}, "not-on-page"
        t = norm(c.get("text"))
        if t and t in tried:
            return {"action": "wait"}, "repeat"
        if blocked(t):
            return {"action": "none"}, "blocked"
        if LOGIN_PAGE.search(page.get("url", "")) and not re.search(r"apply", t):
            return {"action": "none"}, "login-page"
    if a not in ("click", "wait", "none"):
        return {"action": "wait"}, "no-answer"
    return out, None


def apply_rules(page: dict, out: dict):
    """The model's answer after the rules: (answer, rule name or None). A click on something that
    isn't an Apply, cookie or Workday start button goes to the first untried Apply instead, if any."""
    out = dict(out or {})
    if out.get("action") == "click":
        c = {x["i"]: x for x in page.get("candidates") or []}.get(out.get("index"))
        t = norm(c.get("text")) if c else ""
        ok = (
            c
            and (
                APPLY_RE.match(t)
                or COOKIE_RE.match(t)
                or t in ("autofill with resume", "apply manually")
            )
            and t not in {norm(h.get("text")) for h in page.get("history") or []}
        )
        if not ok:
            i = _pick(page)
            if i is not None:
                out["index"] = i
            elif c is None:
                return {"action": "wait"}, "no-element"
    return _guard(page, out)

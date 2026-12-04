"""Match an email to a tracked application by company (and role as a tie-breaker)."""

import re
from collections.abc import Iterable

from rapidfuzz import fuzz

from . import status

_SUFFIXES = re.compile(
    r"\b(inc|llc|ltd|corp|corporation|co|labs?|ai|hq|technologies|technology|"
    r"hiring|recruiting|careers|talent|team|jobs)\b\.?",
    re.I,
)


def norm_company(name: str | None) -> str:
    name = (name or "").lower()
    name = _SUFFIXES.sub(" ", name)
    return re.sub(r"[^a-z0-9]+", " ", name).strip()


def shortlist(text: str, apps: Iterable[dict], k: int = 8, min_score: int = 80) -> list[dict]:
    """Tracked applications whose company name appears (roughly) in the email text."""
    haystack = norm_company(text)
    scored = []
    for app in apps:
        name = norm_company(app["company"])
        if len(name) < 3:
            continue
        score = max(
            fuzz.partial_ratio(name, haystack),
            fuzz.partial_ratio(name.replace(" ", ""), haystack.replace(" ", "")),
        )
        if score >= min_score:
            scored.append((score, app))
    scored.sort(key=lambda s: -s[0])
    return [app for _, app in scored[:k]]


def domain_alias(sender_domain: str, apps: Iterable[dict]) -> list[dict]:
    """Applications whose squashed company name is inside the sender's domain (acme.io, mail.acmehq.com)."""
    stem = re.sub(r"[^a-z0-9]", "", ".".join(sender_domain.lower().split(".")[:-1]))
    return [
        a
        for a in apps
        if len(name := norm_company(a["company"]).replace(" ", "")) >= 4 and name in stem
    ]


def embed_shortlist(text: str, apps: Iterable[dict], embed, cache: dict, k: int = 10) -> list[dict]:
    """The k applications ("company, role") nearest the email by embedding: one call per email,
    plus each application's text once (kept in `cache`). Replay of 716 past emails: fuzzy + alias
    + this held the right row for 99.6%, fuzzy alone 92% (it caps at 8 and companies with many
    rows push the right one out)."""
    import math

    apps = [a for a in apps if a.get("company")]
    keys = [f"{a['company']}, {a.get('role') or ''}" for a in apps]
    new = [t for t in dict.fromkeys(keys) if t not in cache]
    if new:
        cache.update(zip(new, embed(new)))
    (mv,) = embed([text[:1700]])

    def cos(v):
        return sum(x * y for x, y in zip(mv, v)) / (
            math.sqrt(sum(x * x for x in mv)) * math.sqrt(sum(y * y for y in v)) or 1
        )

    ranked = sorted(range(len(apps)), key=lambda i: -cos(cache[keys[i]]))
    return [apps[i] for i in ranked[:k]]


DECISION_BATCH = 25  # a choice question takes at most 26 options: 25 applications + "none"


def decide_shortlist(
    text: str, apps: Iterable[dict], decider, k: int = 8, min_prob: float = 0.05
) -> list[dict]:
    """Tracked applications a decision model thinks the email is about, most likely first.

    Asked in batches of 25, each with a "none" option. Raises if the model can't be reached."""
    apps = [a for a in apps if a.get("company")]
    scored = []
    for i in range(0, len(apps), DECISION_BATCH):
        batch = {a["id"]: a for a in apps[i : i + DECISION_BATCH]}
        criteria = {
            aid: f"{a['company']}, {a.get('role') or 'role unknown'}" for aid, a in batch.items()
        }
        criteria["none"] = "None of these: the email is about another company, or no application"
        answers = decider.ask(
            text,
            {
                "app": {
                    "type": "choice",
                    "instructions": "Which of these job applications (company, role) is this email about?",
                    "criteria": criteria,
                }
            },
        )
        for aid, p in answers["app"]["probabilities"].items():
            if aid in batch and p >= min_prob:
                scored.append((p, batch[aid]))
    scored.sort(key=lambda s: -s[0])
    return [app for _, app in scored[:k]]


LLM_BATCH = (
    20  # a 7B model misses rows in longer lists (40 at a time found 8 of 18 misses, 20 found 14)
)
_SHORTLIST_SYSTEM = """You match one email to the job applications a job seeker made. You get the list (id: company, role).
Return the ids of every application whose company is the sender, or is named in the email as the hiring company.
Most likely first. Return an empty list only if no company in the list appears in the email."""
_SHORTLIST_SCHEMA = {
    "type": "object",
    "properties": {"ids": {"type": "array", "items": {"type": "string"}}},
    "required": ["ids"],
}


def llm_shortlist(text: str, apps: Iterable[dict], llm, k: int = 8) -> list[dict]:
    """Tracked applications the LLM thinks the email could be about, asked 20 at a time.

    Raises if the LLM can't be reached."""
    apps = [a for a in apps if a.get("company")]
    picked: list[dict] = []
    for i in range(0, len(apps), LLM_BATCH):
        batch = {a["id"]: a for a in apps[i : i + LLM_BATCH]}
        listing = "\n".join(
            f"{aid}: {a['company']}, {a.get('role') or '?'}" for aid, a in batch.items()
        )
        out = llm.json(
            _SHORTLIST_SYSTEM,
            f"Applications:\n{listing}\n\n--- EMAIL ---\n{text}",
            _SHORTLIST_SCHEMA,
        )
        picked += [batch[aid] for aid in dict.fromkeys(out.get("ids") or []) if aid in batch]
    return picked[:k]


def best_match(
    company: str | None,
    role: str | None,
    apps: Iterable[dict],
    sender_domain: str | None = None,
    min_score: int = 85,
) -> dict | None:
    target = norm_company(company)
    # The domain's own label, not run through the suffix strip: ashbyhq.com is not the company "Ashby".
    domain_word = (
        re.sub(r"[^a-z0-9]+", "", sender_domain.split(".")[0].lower()) if sender_domain else ""
    )
    best, best_key = None, None
    for app in apps:
        name = norm_company(app["company"])
        if not name:
            continue
        score = fuzz.token_set_ratio(target, name) if target else 0
        if domain_word and domain_word == name.replace(" ", ""):
            score = max(score, 95)
        if score < min_score:
            continue
        role_score = fuzz.token_set_ratio(role or "", app.get("role") or "") if role else 0
        open_ = app["status"] != status.REJECTED
        key = (score, role_score, open_, app.get("applied_at") or "")
        if best_key is None or key > best_key:
            best, best_key = app, key
    return best

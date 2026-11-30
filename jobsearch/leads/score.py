"""Qwen scores each lead on separate parameters, one call each. Each gives 0-10, a
reason and the quotes it relied on. Remote/hiring is not one of them: it's the dashboard's
indicator (remote.py). A lead is rescored only when its dossier changes."""

import json
import logging
import re

from ..timeutil import now_utc
from .store import domain_of, lead, set_status, text_hash

log = logging.getLogger(__name__)

SCHEMA = {
    "type": "object",
    "properties": {
        "quotes": {
            "type": "array",
            "items": {"type": "string"},
            "description": "short phrases from the dossier you relied on",
        },
        "reason": {"type": "string", "description": "one or two sentences"},
        "score": {"type": "integer", "minimum": 0, "maximum": 10},
    },
    "required": ["quotes", "reason", "score"],
}

PARAMS = {
    "fit": {
        "label": "Tech + domain fit",
        "uses_profile": True,
        "rubric": """How close is this company's product and engineering work to what the candidate has built?
10 = their core product is the candidate's specialty (e.g. voice AI agents, LLM/agent infrastructure) and the
     engineering roles are backend / full-stack / AI engineering in a stack the candidate has used in depth.
7  = adjacent: AI product or developer/backend-heavy product where the candidate's systems experience transfers.
4  = a software company, but the work is far from the candidate's (mobile games, hardware firmware, pure ML research).
0  = no software engineering work they could do (biotech wet lab, hardware manufacturing, services).""",
    },
    "stage": {
        "label": "Stage + funding recency",
        "uses_profile": False,
        "rubric": """How fresh is the money and how early is the team (a founder reads cold email and must hire)?
Being accepted into YC is funding (YC invests about $500k): use the "Money" line, which already did the date maths.
10 = money in the last 6 months (including a current or upcoming YC batch) and a team of 2-15.
7  = raised in the last year, or team 15-40.
4  = 1-2 years since the last raise, or team 40-100.
0  = no sign of funding in 3 years, or a team over 200.
Today's date is {today}.""",
    },
    "momentum": {
        "label": "Reachability + momentum",
        "uses_profile": False,
        "rubric": """Two things, equally weighted:
Reachability: a founder's own email found (high), only a generic address like hello@ or an "unverified" one (medium),
  nothing (low);
  a technical founder (CTO, engineer) who would read an engineer's email scores higher.
Momentum: real traction (customers, growth numbers, launches, press, a recent large round) in the last year.
10 = founder email found, technical founder, strong recent traction.
5  = one of the two is strong, the other weak.
0  = no contact and no sign of traction.""",
    },
}

SYSTEM = """You score one startup for a software engineer in India who wants a remote job with them.
Judge only from the dossier (and the candidate profile when given). Follow the rubric exactly.
Quote the dossier for what you rely on; if the dossier doesn't say, score low and say what's missing."""


def money_line(co: dict, today: str | None = None) -> str:
    """The date maths done here, not by the 7B model (it scored a just-accepted batch 0)."""
    from datetime import date

    today_d = date.fromisoformat(today) if today else date.today()
    r = co.get("last_round")
    if isinstance(r, str):
        import json

        r = json.loads(r)
    news_line = ""
    if r and r.get("date"):  # funding news
        months = (today_d.year - int(r["date"][:4])) * 12 + today_d.month - int(r["date"][5:7])
        what = " ".join(x for x in (r.get("amount"), r.get("round")) if x) or "a round"
        news_line = f"Money: raised {what} {'this month' if months <= 0 else f'{months} month(s) ago'} (news {r['date']})."
    if co.get("source") == "funding" or not co.get("batch_date"):
        return news_line or "Money: YC batch date unknown."
    months = (
        (today_d.year - int(co["batch_date"][:4])) * 12 + today_d.month - int(co["batch_date"][5:7])
    )
    if months < 0:
        when = f"YC batch starts in {-months} month(s): just accepted, so YC money arrived in the last few months"
    elif months <= 3:
        when = f"YC batch began {months} month(s) ago: in the batch now, freshly funded"
    else:
        when = f"YC money {months} months ago"
    return f"Money: {when}." + (f" {news_line}" if news_line else "")


def dossier(co: dict, today: str | None = None) -> str:
    """Everything known about a lead, as text for the models (no remote indicator: it isn't ranked)."""
    people = []
    for p in co["people"]:
        bits = [p["name"], p.get("title") or ""]
        if p.get("bio"):
            bits.append(p["bio"][:500])
        people.append(" - ".join(b for b in bits if b))
    contacts = [f"{c['kind']} {c['label'] or ''} ({c['source']})".strip() for c in co["contacts"]]
    jobs = [
        f"{j['title']} [{j.get('kind') or ''}] {j.get('salary') or ''}".strip() for j in co["jobs"]
    ][:12]
    m = co.get("momentum") or {}
    funding = [
        f"{f.get('round', '')} {f.get('amount', '')} {f.get('date', '')} {f.get('investors', '')}".strip()
        for f in m.get("funding") or []
    ]
    signals = [f"{s.get('what', '')} ({s.get('date', '')})" for s in m.get("signals") or []]
    news = [f"{n.get('title')} ({n.get('date') or ''})" for n in co.get("news") or []][:8]
    # Short facts first, long text last: the rank's brief cuts the end off (the contacts
    # line fell past the cut and Sonnet said "only generic contacts").
    parts = [
        f"Company: {co['name']} - {co.get('one_liner') or ''}",
        f"Website: {co.get('website') or 'unknown'} | "
        + (
            f"YC batch: {co.get('batch') or '?'} (began {co.get('batch_date') or '?'}) | "
            if co.get("source") != "funding"
            else f"Found in funding news{' (YC company)' if co.get('yc') else ''}{' (major round)' if co.get('major') else ''} | "
        )
        + f"Team size: {co.get('team_size') or '?'} | Location: {co.get('location') or '?'}",
        money_line(co, today),
        "Contacts found (types only): " + (", ".join(contacts) or "none"),
        "Founders:\n" + ("\n".join(f"- {p}" for p in people) or "- unknown"),
        "Open roles:\n" + ("\n".join(f"- {j}" for j in jobs) or "- none listed"),
        "Funding found: " + ("; ".join(funding) or "none found"),
        "Traction found: " + ("; ".join(signals) or "none found"),
        f"Research summary: {m.get('summary') or 'none'}",
        "News: " + ("; ".join(news) or "none"),
        f"Tags: {', '.join(co.get('tags') or [])}",
        f"Description: {(co.get('description') or '')[:1500]}",
        f"From their website:\n{(co.get('site_text') or '')[:2500]}",
    ]
    return "\n".join(parts)


_WEBSITE_LINE = re.compile(r"^Website: (\S+)(.*?)(?: \| Location: .*)?$", re.M)


def score_hash(text: str) -> str:
    """The dossier's hash for "did it change?": the website as its domain only and the location left out
    (yc-oss reworded every location and tracking links, and all 669 leads were re-scored).
    Qwen still sees both; a new domain or any other new fact still rescores."""
    return text_hash(
        _WEBSITE_LINE.sub(
            lambda m: f"Website: {domain_of(m.group(1)) or m.group(1)}{m.group(2)}", text, count=1
        )
    )


def score_lead(conn, llm, co_id: int, profile_text: str, today: str, force: bool = False) -> dict:
    """Scores every parameter whose dossier changed. Returns {param: score}."""
    co = lead(conn, co_id)
    text = dossier(co, today)
    h = score_hash(text)
    out = {}
    for param, p in PARAMS.items():
        old = co["scores"].get(param)
        if old and old["dossier_hash"] == h and not force:
            out[param] = old["score"]
            continue
        prompt = f"RUBRIC ({p['label']}):\n{p['rubric'].format(today=today)}\n\n"
        if p["uses_profile"]:
            prompt += f"CANDIDATE PROFILE:\n{profile_text}\n\n"
        prompt += f"DOSSIER:\n{text}"
        ans = llm.json(SYSTEM, prompt, SCHEMA)
        s = max(0, min(10, int(ans.get("score", 0))))
        reason = (ans.get("reason") or "").strip()
        if ans.get("quotes"):
            reason += "\nQuotes: " + " | ".join(q for q in ans["quotes"][:3] if q)
        save_score(conn, co_id, param, s, reason, getattr(llm, "model", None), h)
        out[param] = s
    set_status(conn, co_id, "scored", dossier_hash=h)
    return out


def save_score(
    conn, co_id: int, param: str, score: int, reason: str, model: str | None, h: str
) -> None:
    conn.execute(
        "INSERT INTO lead_scores(lead_id, param, score, reason, model, dossier_hash, scored_at) "
        "VALUES(?,?,?,?,?,?,?) ON CONFLICT(lead_id, param) DO UPDATE SET score=excluded.score, "
        "reason=excluded.reason, model=excluded.model, dossier_hash=excluded.dossier_hash, "
        "scored_at=excluded.scored_at",
        (co_id, param, score, reason, model, h, now_utc()),
    )


def scores_json(co: dict) -> str:
    return json.dumps(
        {k: {"score": v["score"], "reason": v["reason"]} for k, v in co["scores"].items()},
        ensure_ascii=False,
    )

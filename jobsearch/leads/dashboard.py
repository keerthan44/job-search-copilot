"""What the leads dashboard (/leads) and the Leads Sheet tab show.

Only leads not yet emailed (contacted_at) and not hidden. Ranked ones first, by Sonnet's score;
unranked ones after, by their Qwen scores."""

import json

from . import remote
from .score import PARAMS
from .store import leads

SOURCES = [
    "yc",
    "strictlyvc",
    "alleywatch",
    "tfn",
    "form_d",
]  # the page's Source filter, in this order
HEADER = [
    "Rank",
    "Company",
    "Batch",
    "Score",
    "Why",
    "Remote",
    "Fit",
    "Stage",
    "Reach",
    "Best email",
    "Founders",
    "Website",
    "YC page",
    "Open source",
    "GitHub",
]


def visible(conn) -> list[dict]:
    ids = [
        r["id"]
        for r in conn.execute(
            "SELECT l.id FROM leads l LEFT JOIN (SELECT lead_id, SUM(score) s FROM lead_scores GROUP BY lead_id) q "
            "ON q.lead_id = l.id WHERE l.contacted_at IS NULL AND l.hidden_at IS NULL "
            "ORDER BY l.final_score IS NULL, l.final_score DESC, q.s DESC, l.batch_date DESC, l.id"
        )
    ]
    return leads(conn, ids)


def _best_email(co: dict) -> dict | None:
    emails = [c for c in co["contacts"] if c["kind"] == "email"]
    return emails[0] if emails else None


def _oss(co: dict) -> dict | None:
    """Public GitHub repos and Qwen's open-source score. None until looked up."""
    o, sc = co.get("oss"), co["scores"].get("oss")
    if o is None:
        return None
    return {
        "url": o.get("url"),
        "login": o.get("login"),
        "repo_count": o.get("repo_count", 0),
        "repos": [
            {
                k: r.get(k)
                for k in (
                    "name",
                    "url",
                    "description",
                    "language",
                    "stars",
                    "pushed",
                    "open_issues",
                )
            }
            for r in o.get("repos") or []
        ],
        "starter_issues": o.get("starter_issues", 0),
        "starter_url": o.get("starter_url"),
        "score": sc["score"] if sc else None,
        "reason": sc["reason"] if sc else None,
    }


def card(co: dict) -> dict:
    """A lead as the page's JSON."""
    people = {p["id"]: p for p in co["people"]}
    return {
        "id": co["id"],
        "name": co["name"],
        "website": co.get("website"),
        "source_url": co.get("source_url"),
        "source": co.get("source"),
        "yc": bool(co.get("yc")),
        "major": bool(co.get("major")),
        "last_round": co.get("last_round"),  # funding news: {amount, round, date, url, source}
        "batch": co.get("batch"),
        "batch_date": co.get("batch_date"),
        "one_liner": co.get("one_liner"),
        "description": (co.get("description") or "").strip() or None,  # YC's longer text
        "team_size": co.get("team_size"),
        "location": co.get("location"),
        "score": co.get("final_score"),
        "why": co.get("final_why"),
        "remote": {
            "badge": co.get("remote_badge") or "no_roles",
            "label": remote.LABELS.get(co.get("remote_badge") or "no_roles"),
            "quote": co.get("remote_quote"),
        },
        "params": [
            {
                "param": k,
                "label": PARAMS[k]["label"],
                "score": co["scores"][k]["score"],
                "reason": co["scores"][k]["reason"],
            }
            for k in PARAMS
            if k in co["scores"]
        ],
        "founders": [
            {
                "id": p["id"],
                "name": p["name"],
                "title": p.get("title"),
                "linkedin": p.get("linkedin"),
                "twitter": p.get("twitter"),
                "github": p.get("github"),
            }
            for p in co["people"]
        ],
        "contacts": [
            {
                "kind": c["kind"],
                "value": c["value"],
                "label": c["label"],
                "source": c["source"],
                "source_url": c["source_url"],
                "person": people[c["person_id"]]["name"] if c.get("person_id") in people else None,
            }
            for c in co["contacts"]
        ],
        "jobs": [
            {"title": j["title"], "location": j.get("location"), "url": j.get("url")}
            for j in co["jobs"]
        ],
        "funding": (co.get("momentum") or {}).get("funding") or [],
        "summary": (co.get("momentum") or {}).get("summary"),
        "oss": _oss(co),
        "status": co["status"],
    }


def data(conn) -> dict:
    from ..outreach_send import lead_drafts, person_drafts

    drafts = lead_drafts(conn)  # a first email written on /outreach and not sent yet
    per_person = person_drafts(conn)
    why_in = {
        r["lead_id"]: r["reason"]
        for r in conn.execute(  # the panel's (or Sonnet's) reason, funding leads
            "SELECT lead_id, reason FROM funding_rounds WHERE decision = 'add' AND lead_id IS NOT NULL ORDER BY decided_at"
        )
    }
    sources: dict[
        int, set
    ] = {}  # every feed a lead came from; last_round keeps only the latest one
    for r in conn.execute(
        "SELECT lead_id, source FROM funding_rounds WHERE lead_id IS NOT NULL "
        "AND decision IN ('add', 'attached')"
    ):
        sources.setdefault(r["lead_id"], set()).add(r["source"])
    cards = [
        {
            **card(c),
            "draft": drafts.get(c["id"]),
            "drafts": per_person.get(c["id"], []),
            "panel": why_in.get(c["id"]),
            "sources": [
                s
                for s in SOURCES
                if s in sources.get(c["id"], set()) | ({"yc"} if c.get("source") == "yc" else set())
            ],
        }
        for c in visible(conn)
    ]
    totals = {
        r["k"]: r["n"]
        for r in conn.execute(
            "SELECT CASE WHEN contacted_at IS NOT NULL THEN 'contacted' WHEN hidden_at IS NOT NULL THEN 'hidden' "
            "ELSE 'open' END k, COUNT(*) n FROM leads GROUP BY k"
        )
    }
    return {"leads": cards, "totals": totals, "remote_labels": remote.LABELS}


def hide(conn, lead_id: int, hidden: bool = True) -> bool:
    from ..timeutil import now_utc

    cur = conn.execute(
        "UPDATE leads SET hidden_at = ? WHERE id = ?", (now_utc() if hidden else None, lead_id)
    )
    return cur.rowcount == 1


def sheet_rows(conn) -> list[list]:
    rows = [HEADER]
    for n, co in enumerate(visible(conn), 1):
        best = _best_email(co)
        s = co["scores"]
        rows.append(
            [
                n,
                co["name"],
                co.get("batch") or "",
                co.get("final_score") if co.get("final_score") is not None else "",
                co.get("final_why") or "",
                remote.LABELS.get(co.get("remote_badge") or "no_roles"),
                *(s[k]["score"] if k in s else "" for k in ("fit", "stage", "momentum")),
                best["value"] if best else "",
                "; ".join(f"{p['name']} ({p.get('title') or ''})" for p in co["people"]),
                co.get("website") or "",
                co.get("source_url") or "",
                s["oss"]["score"] if "oss" in s else "",
                (co.get("oss") or {}).get("url") or "",
            ]
        )
    return rows


def push_sheet(svc) -> int:
    rows = sheet_rows(svc.conn)
    svc.tabs.put_leads(rows, svc.cfg.get("leads.sheet_tab", "Leads"))
    return len(rows) - 1


def as_json(conn) -> str:
    return json.dumps(data(conn), ensure_ascii=False)

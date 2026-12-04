"""Replay: would a cheap shortlist (fuzzy names + sender-domain alias + embeddings) hold the right
application for every past email, without the 47-call Qwen scan? Read-only: Gmail and the DB.

  uv run python experiments/shortlist_replay.py <cache.json>

Truth = email_events.application_id (what the tracker recorded, audited 20-Nov)."""

import json
import math
import re
import sys
from pathlib import Path

from jobsearch import db, gmail
from jobsearch.config import load_config
from jobsearch.email_classifier import _who, company_from_sender, company_from_subject
from jobsearch.google_auth import gmail_service
from jobsearch.lookup import Embedder
from jobsearch.matcher import norm_company, shortlist
from jobsearch.tracker import all_apps

EMBED_K = 10


def fetch_all(conn, cache: Path) -> dict:
    got = json.loads(cache.read_text()) if cache.exists() else {}
    rows = conn.execute(
        "select gmail_id, application_id from email_events where application_id is not null"
    ).fetchall()
    api = gmail_service()
    for n, (gid, _) in enumerate(rows):
        if gid in got:
            continue
        try:
            msg = api.users().messages().get(userId="me", id=gid, format="full").execute()
            e = gmail.to_email(msg)
            got[gid] = {k: getattr(e, k) for k in e.__dataclass_fields__}
        except Exception as ex:  # deleted mail etc.
            got[gid] = {"error": str(ex)[:200]}
        if n % 100 == 0:
            cache.write_text(json.dumps(got))
            print(f"fetched {n}/{len(rows)}", flush=True)
    cache.write_text(json.dumps(got))
    return {gid: app for gid, app in rows}, got


def domain_alias(email, apps):
    """Apps whose squashed company name is in the sender's domain stem (acme.io, mail.acmehq.com)."""
    dom = email.sender_domain.lower()
    stem = re.sub(r"[^a-z0-9]", "", ".".join(dom.split(".")[:-1]))
    out = []
    for a in apps:
        name = norm_company(a["company"]).replace(" ", "")
        if len(name) >= 4 and name in stem:
            out.append(a)
    return out


def cos(a, b):
    return sum(x * y for x, y in zip(a, b)) / (
        math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)) or 1
    )


def main():
    cache = Path(sys.argv[1])
    cfg = load_config()
    conn = db.connect(cfg.get("db_path"))
    apps = [a for a in all_apps(conn) if a.get("company")]
    truth, raw = fetch_all(conn, cache)

    from jobsearch.email_classifier import Email

    emails = {gid: Email(**d) for gid, d in raw.items() if "error" not in d and gid in truth}
    print(f"{len(emails)} emails with a recorded application, {len(apps)} applications")

    emb = Embedder(cfg.get("llm.host") or "http://127.0.0.1:11434")
    app_vecs = emb([f"{a['company']}, {a.get('role') or ''}" for a in apps])
    ids = list(emails)
    mail_vecs = emb(
        [
            f"From: {emails[g].sender}\nSubject: {emails[g].subject}\n{emails[g].body[:1500]}"
            for g in ids
        ]
    )

    res = {"fuzzy": 0, "alias": 0, "embed": 0, "union": 0, "fuzzy_company": 0, "union_company": 0}
    sizes, misses = [], []
    by_id = {a["id"]: a for a in apps}
    for g, mv in zip(ids, mail_vecs):
        e, want = emails[g], truth[g]
        hint = company_from_subject(e.subject) or company_from_sender(e)
        fz = shortlist(f"{e.subject} {_who(e)} {hint or ''} {e.body[:1500]}", apps)
        al = domain_alias(e, apps)
        top = sorted(range(len(apps)), key=lambda i: -cos(mv, app_vecs[i]))[:EMBED_K]
        em = [apps[i] for i in top]
        union = {a["id"]: a for a in fz + al + em}
        sizes.append(len(union))
        want_co = norm_company(by_id[want]["company"]) if want in by_id else None
        for name, lst in (("fuzzy", fz), ("alias", al), ("embed", em)):
            res[name] += want in {a["id"] for a in lst}
        res["union"] += want in union
        res["fuzzy_company"] += any(norm_company(a["company"]) == want_co for a in fz)
        res["union_company"] += any(norm_company(a["company"]) == want_co for a in union.values())
        if want not in union:
            misses.append(
                {
                    "gmail_id": g,
                    "want": f"{by_id.get(want, {}).get('company')} / {by_id.get(want, {}).get('role')}",
                    "from": e.sender,
                    "subject": e.subject,
                    "same_company_on_list": any(
                        norm_company(a["company"]) == want_co for a in union.values()
                    ),
                }
            )
    n = len(ids)
    print(json.dumps({k: f"{v}/{n} ({v / n:.1%})" for k, v in res.items()}, indent=1))
    print(f"shortlist size: avg {sum(sizes) / n:.1f}, max {max(sizes)}")
    out = cache.with_name("shortlist_misses.json")
    out.write_text(json.dumps(misses, indent=1))
    print(f"{len(misses)} misses -> {out}")


if __name__ == "__main__":
    main()

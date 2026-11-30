"""Claude Sonnet's final rank: it gets each lead's Qwen scores and reasons, a short
dossier and the candidate profile, and gives 0-100, with fit counting most.

Leads go in batches of `batch_size`; each batch also carries a few already-ranked leads (top,
middle, bottom) with their scores, so scores from different batches and nights stay comparable."""

import logging

from ..timeutil import now_utc
from .score import PARAMS, dossier
from .store import lead

log = logging.getLogger(__name__)

SCHEMA = {
    "type": "object",
    "properties": {
        "ranks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "score": {"type": "integer", "minimum": 0, "maximum": 100},
                    "why": {"type": "string", "description": "one sentence, the main reason"},
                },
                "required": ["id", "score", "why"],
            },
        }
    },
    "required": ["ranks"],
}

PROMPT = """You rank startups for a software engineer in India looking for a remote job; they will cold-email the
founders. Give each NEW company a score from 0 to 100.

Weights: fit with the candidate's work counts most (about half). Then stage + funding recency (about a quarter)
and reachability + momentum (about a quarter). The local model's scores below are hints; correct them when the
dossier says otherwise.

Keep the scale steady: the CALIBRATION companies already have scores from earlier batches. Score the new ones on
the same scale. Don't return the calibration companies.

CANDIDATE PROFILE:
{profile}

CALIBRATION (already scored):
{anchors}

NEW COMPANIES:
{companies}"""


def _brief(co: dict, chars: int = 2200) -> str:
    scores = "; ".join(
        f"{PARAMS[k]['label']}: {v['score']}/10 ({(v['reason'] or '').splitlines()[0][:200]})"
        for k, v in co["scores"].items()
        if k in PARAMS
    )
    return f"[id {co['id']}] {dossier(co)[:chars]}\nLocal model: {scores}"


def to_rank(conn) -> list[int]:
    return [
        r["id"]
        for r in conn.execute(
            "SELECT id FROM leads WHERE status IN ('scored', 'ranked') AND contacted_at IS NULL AND hidden_at IS NULL "
            "AND (ranked_hash IS NULL OR ranked_hash != dossier_hash) ORDER BY id"
        )
    ]


def anchors(conn, n: int = 4) -> list[dict]:
    rows = [
        r
        for r in conn.execute(
            "SELECT id, final_score FROM leads WHERE final_score IS NOT NULL ORDER BY final_score DESC"
        )
    ]
    if not rows:
        return []
    picks = {
        rows[round(i * (len(rows) - 1) / max(1, n - 1))]["id"] for i in range(min(n, len(rows)))
    }
    return [lead(conn, i) for i in picks]


def rank(conn, claude, profile_text: str, batch_size: int = 5, limit: int | None = None) -> int:
    """Ranks leads whose dossier changed since their last rank. Returns how many got a score.
    A failed batch is logged and left for the next run."""
    ids = to_rank(conn)[:limit] if limit else to_rank(conn)
    done = 0
    for i in range(0, len(ids), batch_size):
        batch = [lead(conn, x) for x in ids[i : i + batch_size]]
        anc = [a for a in anchors(conn) if a["id"] not in {b["id"] for b in batch}]
        prompt = PROMPT.format(
            profile=profile_text,
            anchors="\n\n".join(f"{_brief(a, 600)}\nScore: {a['final_score']}" for a in anc)
            or "(none yet: this is the first batch)",
            companies="\n\n".join(_brief(c) for c in batch),
        )
        try:
            out = claude.structured(prompt, SCHEMA, tools=False, timeout=600)
        except Exception:
            log.exception("Sonnet rank failed for a batch of %d; retried next run", len(batch))
            continue
        by_id = {c["id"]: c for c in batch}
        for r in out.get("ranks") or []:
            co = by_id.get(r.get("id"))
            if not co:
                continue
            conn.execute(
                "UPDATE leads SET final_score = ?, final_why = ?, ranked_hash = dossier_hash, ranked_at = ?, "
                "status = 'ranked', updated_at = ? WHERE id = ?",
                (
                    max(0, min(100, int(r["score"]))),
                    r.get("why", ""),
                    now_utc(),
                    now_utc(),
                    co["id"],
                ),
            )
            done += 1
    return done

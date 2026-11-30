"""Data for the /ats page: the jobs by state, and where the boards came from."""

LIMIT = 400
GROUPS = {  # tab -> statuses
    "review": ("review",),
    "queued": ("queued",),
    "opened": ("opened", "ready", "skipped"),
    "applied": ("applied",),
    "filtered": ("filtered", "duplicate"),
    "dropped": ("dropped",),
}


def data(conn) -> dict:
    jobs = {}
    for tab, statuses in GROUPS.items():
        marks = ",".join("?" * len(statuses))
        order = "score DESC, found_at DESC" if tab in ("review", "queued") else "updated_at DESC"
        rows = conn.execute(
            f"SELECT id, url, company, role, status, reason, score, score_reason, location, board, opens, found_at, "
            f"updated_at, last_opened_at FROM found_jobs WHERE source = 'ats' AND status IN ({marks}) ORDER BY {order} LIMIT ?",
            (*statuses, LIMIT),
        )
        jobs[tab] = [dict(r) for r in rows]
    totals = {
        r["status"]: r["n"]
        for r in conn.execute(
            "SELECT status, COUNT(*) AS n FROM found_jobs WHERE source = 'ats' GROUP BY status"
        )
    }
    boards = [
        dict(r)
        for r in conn.execute(
            "SELECT kind, status, found_via, COUNT(*) AS boards, SUM(COALESCE(open_jobs, 0)) AS jobs, "
            "SUM(last_polled IS NOT NULL) AS polled FROM ats_boards GROUP BY kind, status, found_via ORDER BY kind, boards DESC"
        )
    ]
    return {"jobs": jobs, "totals": totals, "boards": boards}

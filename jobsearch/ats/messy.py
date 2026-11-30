"""Pages with no API, read by Claude with a small call budget per page. Search hits on company careers pages or ATSs we have no reader for are judged by Claude
(claude -p, the subscription), at most ats.claude_calls_per_page calls for one starting page:

  call 1     what is this page? a job posting (read it and score it), a list of jobs (pick up to 3
             links worth opening), or unrelated
  next calls one per picked link, the same question

A link on a portal with an API reader isn't sent to Claude: its board is registered and polled.
Every start page is remembered in ats_pages and never judged again."""

import hashlib
import logging

from ..finder import already_applied, job_key
from ..form_record import save_job_text
from ..leads.web import Blocked, Web, host_of
from ..timeutil import now_utc
from ..urls import posting_key
from .boards import slug_from_url
from .discover import register
from .relevance import DEFAULT_REGIONS, regions_of, route, rubric, rules

log = logging.getLogger(__name__)

PAGE_CHARS = 12000
MAX_LINKS = 80

SCHEMA = {
    "type": "object",
    "properties": {
        "page": {"type": "string", "enum": ["posting", "list", "unrelated"]},
        "company": {"type": "string"},
        "title": {"type": "string"},
        "location": {"type": "string"},
        "remote": {"type": "boolean"},
        "description": {
            "type": "string",
            "description": "for a posting: the job text, up to ~3000 characters",
        },
        "score": {
            "type": "integer",
            "minimum": 0,
            "maximum": 10,
            "description": "for a posting: fit 0-10 per the rubric",
        },
        "reason": {"type": "string"},
        "links": {
            "type": "array",
            "items": {"type": "string"},
            "description": "for a list: up to 3 job links from LINKS that fit the candidate best",
        },
    },
    "required": ["page", "reason"],
}

PROMPT = """You help a software engineer in India find remote jobs at US startups. Below is one web page.
Say what it is:
- "posting": one job's own page. Fill company, title, location, remote, description (the job text, trimmed),
  and score it 0-10 with the rubric.
- "list": a careers page listing several jobs. Pick up to 3 links from LINKS (copy them exactly) to jobs that
  fit the candidate best: remote, backend / full-stack / AI / voice engineering, junior or mid level. None fit: [].
- "unrelated": anything else (a blog, a job aggregator, a closed posting, a login page).

RUBRIC:
{rubric}

CANDIDATE PROFILE:
{profile}

PAGE: {url}
TITLE: {title}

TEXT:
{text}

LINKS:
{links}"""


def _ask(claude, profile_text: str, page: dict, title: str, regions=DEFAULT_REGIONS) -> dict:
    links = [h for t, h in page["links"] if h and host_of(h) and not h.startswith("mailto:")][
        :MAX_LINKS
    ]
    prompt = PROMPT.format(
        rubric=rubric(regions),
        profile=profile_text,
        url=page["url"],
        title=title or "",
        text=(page["text"] or "")[:PAGE_CHARS],
        links="\n".join(links) or "(none)",
    )
    ans = claude.structured(prompt, SCHEMA, tools=False, timeout=300)
    ans["links"] = [l for l in ans.get("links") or [] if l in links][
        :3
    ]  # only links that are really on the page
    return ans


def judge(
    conn, web, claude, profile_text: str, start: dict, budget: int = 6, regions=DEFAULT_REGIONS
) -> dict:
    """Follows one search hit with at most `budget` Claude calls. Returns {calls, jobs: [...], boards}."""
    todo, seen, calls, jobs, boards = [(start["url"], start.get("title") or "")], set(), 0, [], 0
    while todo and calls < budget:
        url, title = todo.pop(0)
        if url in seen:
            continue
        seen.add(url)
        if found := slug_from_url(url):  # an API portal: poll the board instead of reading the page
            boards += register(conn, *found, "search")
            continue
        try:
            page = web.page(url)
        except Blocked as e:
            log.info("messy page %s refused: %s", url, e)
            continue
        if page["status"] != 200 or not page["text"]:
            continue
        for _, href in page["links"]:  # a careers page that links to its board on an API portal
            if found := slug_from_url(href):
                boards += register(conn, *found, "search")
        calls += 1
        try:
            ans = _ask(claude, profile_text, page, title, regions)
        except Exception as e:
            log.warning("claude on %s failed: %s", url, e)
            continue
        if ans["page"] == "posting" and ans.get("title"):
            jobs.append({**ans, "url": url})
        elif ans["page"] == "list":
            todo.extend((l, "") for l in ans["links"])
    return {"calls": calls, "jobs": jobs, "boards": boards}


def save_jobs(conn, jobs: list[dict], s) -> dict:
    out = {"queued": 0, "review": 0, "filtered": 0, "duplicate": 0}
    now = now_utc()
    for j in jobs:
        jid = "ats:page:" + hashlib.sha1(posting_key(j["url"]).encode()).hexdigest()[:16]
        if conn.execute("SELECT 1 FROM found_jobs WHERE id = ?", (jid,)).fetchone():
            continue
        company, title = j.get("company") or host_of(j["url"]), j["title"]
        save_job_text(conn, j["url"], company, title, j.get("description"))
        score = int(j.get("score") or 0)
        if already_applied(conn, j["url"], company, title):
            status, reason = "duplicate", "already applied"
        elif why := rules(
            {
                "title": title,
                "location": j.get("location"),
                "remote": j.get("remote"),
                "description": j.get("description") or "",
            },
            s.rules,
        ):
            status, reason = "filtered", why
        else:
            status = route(score, s.queue_min, s.review_min)
            reason = f"score {score}" if status == "filtered" else None
        out[status] += 1
        conn.execute(
            "INSERT INTO found_jobs(id, source, url, company, role, easy_apply, status, reason, apply_url, found_at, updated_at, "
            "posting_key, job_key, board, score, score_reason, location) VALUES(?, 'ats', ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, 'page', ?, ?, ?)",
            (
                jid,
                j["url"],
                company,
                title,
                status,
                reason,
                j["url"],
                now,
                now,
                posting_key(j["url"]),
                job_key(company, title),
                score,
                f"(Claude) {j.get('reason') or ''}".strip(),
                j.get("location"),
            ),
        )
    return out


def judge_pages(
    conn,
    svc,
    hits: list[dict],
    profile_text: str,
    s,
    should_stop=lambda: False,
    web=None,
    claude=None,
) -> dict:
    from ..llm import ClaudeCLI

    web = web or Web(conn, s.searxng_url)
    claude = claude or ClaudeCLI(
        svc.cfg.get("ats.claude_model", "sonnet"), accounts=svc.cfg.get("claude.accounts")
    )
    totals = {
        "pages": 0,
        "calls": 0,
        "boards": 0,
        "queued": 0,
        "review": 0,
        "filtered": 0,
        "duplicate": 0,
    }
    for hit in hits:
        if should_stop():
            break
        if conn.execute("SELECT 1 FROM ats_pages WHERE url = ?", (hit["url"],)).fetchone():
            continue
        res = judge(
            conn, web, claude, profile_text, hit, s.claude_calls_per_page, regions_of(s.rules)
        )
        saved = save_jobs(conn, res["jobs"], s)
        verdict = (
            "job"
            if res["jobs"]
            else ("list" if res["boards"] else ("unrelated" if res["calls"] else "failed"))
        )
        conn.execute(
            "INSERT OR REPLACE INTO ats_pages(url, verdict, calls, note, checked_at) VALUES(?, ?, ?, ?, ?)",
            (
                hit["url"],
                verdict,
                res["calls"],
                f"{len(res['jobs'])} jobs, {res['boards']} boards",
                now_utc(),
            ),
        )
        totals["pages"] += 1
        totals["calls"] += res["calls"]
        totals["boards"] += res["boards"]
        for k, v in saved.items():
            totals[k] += v
    return totals

"""Y Combinator companies.

The list comes from yc-oss/api (https://yc-oss.github.io/api), public JSON rebuilt daily from YC's
directory. Each company's own page on ycombinator.com carries its founders (name, title, bio,
LinkedIn, X), job posts (location, visa) and news, in the page's `data-page` JSON.

Scope: Active, hiring, batch began in the last `batches_back_years` (3)."""

import html
import json
import logging
import re
from datetime import UTC, date, datetime

from ...timeutil import now_utc
from ..store import CompanyRecord, lead, replace_jobs, set_status, upsert_person

log = logging.getLogger(__name__)

LIST_URL = "https://yc-oss.github.io/api/companies/hiring.json"
SEASON_MONTH = {"winter": 1, "spring": 4, "summer": 6, "fall": 9, "autumn": 9}


def batch_date(batch: str | None) -> date | None:
    """'Winter 2026' -> 2026-01-01; 'W24' / 'S23' / 'F25' / 'X25' also read."""
    if not batch:
        return None
    m = re.match(r"\s*(winter|spring|summer|fall|autumn)\s+(\d{4})", batch, re.I)
    if m:
        return date(int(m.group(2)), SEASON_MONTH[m.group(1).lower()], 1)
    m = re.match(r"\s*([WSFX])(\d{2})\b", batch)
    if m:
        return date(2000 + int(m.group(2)), {"W": 1, "X": 4, "S": 6, "F": 9}[m.group(1)], 1)
    return None


def in_scope(
    c: dict, years_back: float, today: date | None = None, hiring_only: bool = True
) -> bool:
    if c.get("status") != "Active":
        return False
    if hiring_only and not c.get("isHiring"):
        return False
    d = batch_date(c.get("batch"))
    today = today or datetime.now(UTC).date()
    return bool(d) and (today - d).days <= years_back * 365.25


def record(c: dict) -> CompanyRecord:
    d = batch_date(c.get("batch"))
    return CompanyRecord(
        source="yc",
        source_key=c["slug"],
        name=c.get("name") or c["slug"],
        website=c.get("website") or None,
        source_url=c.get("url") or f"https://www.ycombinator.com/companies/{c['slug']}",
        batch=c.get("batch"),
        batch_date=d.isoformat() if d else None,
        one_liner=c.get("one_liner"),
        description=c.get("long_description"),
        team_size=c.get("team_size"),
        location=c.get("all_locations"),
        tags=[*(c.get("tags") or []), *(c.get("industries") or [])],
        is_hiring=bool(c.get("isHiring")),
    )


def page_props(page_html: str) -> dict | None:
    m = re.search(r'data-page="([^"]+)"', page_html)
    if not m:
        return None
    try:
        return json.loads(html.unescape(m.group(1))).get("props")
    except ValueError:
        return None


def parse_page(props: dict) -> dict:
    """{founders: [...], jobs: [...], news: [...], launches: [...], links: {...}} from a company page."""
    co = props.get("company") or {}
    founders = []
    for f in co.get("founders") or []:
        if f.get("is_active") is False:
            continue
        founders.append(
            {
                "name": (f.get("full_name") or "").strip(),
                "title": f.get("title"),
                "bio": f.get("founder_bio"),
                "linkedin": f.get("linkedin_url") or None,
                "twitter": f.get("twitter_url") or None,
            }
        )
    jobs = []
    for j in props.get("jobPostings") or []:
        url = j.get("url") or ""
        jobs.append(
            {
                "title": j.get("title") or "",
                "location": j.get("location"),
                "visa": j.get("visa"),
                "salary": j.get("salaryRange"),
                "kind": j.get("roleSpecificType") or j.get("prettyRole"),
                "url": ("https://www.ycombinator.com" + url) if url.startswith("/") else url,
                "role": j.get("role"),
                "min_experience": j.get("minExperience"),
            }
        )
    news = [
        {"title": n.get("title"), "url": n.get("url"), "date": n.get("date") or n.get("created_at")}
        for n in props.get("newsItems") or []
        if n.get("title")
    ]
    launches = [
        {
            "title": l.get("title"),
            "url": l.get("url") or l.get("launch_url"),
            "date": l.get("created_at"),
        }
        for l in props.get("launches") or []
        if l.get("title")
    ]
    links = {k: co.get(f"{k}_url") for k in ("linkedin", "twitter", "github") if co.get(f"{k}_url")}
    return {
        "founders": [f for f in founders if f["name"]],
        "jobs": jobs,
        "news": news + launches,
        "links": links,
        "location": co.get("location"),
        "year_founded": co.get("year_founded"),
    }


class YCSource:
    name = "yc"

    def __init__(
        self, web, years_back: float = 3, hiring_only: bool = True, list_url: str = LIST_URL
    ):
        self.web, self.years_back, self.hiring_only, self.list_url = (
            web,
            years_back,
            hiring_only,
            list_url,
        )

    def companies(self) -> list[CompanyRecord]:
        r = self.web.raw(self.list_url, accept_json=True)
        r.raise_for_status()
        recs = [
            record(c)
            for c in r.json()
            if in_scope(c, self.years_back, hiring_only=self.hiring_only)
        ]
        return sorted(recs, key=lambda c: c.batch_date or "", reverse=True)  # newest money first

    def detail(self, conn, lead_id: int) -> None:
        """Reads the company's YC page into lead_people / lead_jobs / news / links."""
        row = lead(conn, lead_id)
        r = self.web.raw(row["source_url"])
        props = page_props(r.text) if r.status_code == 200 else None
        if not props:
            set_status(
                conn,
                lead_id,
                row["status"],
                error=f"YC page unreadable (HTTP {r.status_code})",
                detail_at=now_utc(),
            )
            return
        d = parse_page(props)
        for f in d["founders"]:
            upsert_person(
                conn,
                lead_id,
                f["name"],
                title=f["title"],
                bio=f["bio"],
                linkedin=f["linkedin"],
                twitter=f["twitter"],
            )
        replace_jobs(conn, lead_id, d["jobs"])
        news = {n["url"] or n["title"]: n for n in [*row["news"], *d["news"]]}
        conn.execute(
            "UPDATE leads SET links = ?, news = ?, detail_at = ?, error = NULL, "
            "status = CASE status WHEN 'new' THEN 'detailed' ELSE status END, "
            "location = COALESCE(?, location) WHERE id = ?",
            (
                json.dumps(d["links"]),
                json.dumps(list(news.values())),
                now_utc(),
                d["location"],
                lead_id,
            ),
        )

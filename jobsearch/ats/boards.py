"""ATS job boards read through their public JSON APIs. One place that knows each portal's
URL shapes and fields; leads/ats.py reads boards through here too.

Every job comes back as {native_id, url, title, company, location, remote, workplace, department,
description, posted_at, desc_url}. remote is True/False when the board says, None when it doesn't.
desc_url is set when the list has no description (SmartRecruiters, Rippling, Breezy, BambooHR): it's
fetched only for jobs that pass the title rules (description()).

Teamtailor, Breezy HR, Rippling, BambooHR and Gem added. Teamtailor's JSON Feed (jobs.json) carries
schema.org JobPosting data, which says TELECOMMUTE for remote jobs (its RSS has more fields but would
need text polling)."""

import html
import json
import logging
import re
from urllib.parse import quote, unquote

log = logging.getLogger(__name__)

KINDS = (
    "ashby",
    "greenhouse",
    "lever",
    "workable",
    "smartrecruiters",
    "recruitee",
    "teamtailor",
    "breezy",
    "rippling",
    "bamboohr",
    "gem",
)
# Kinds whose desc_url answers HTML rather than JSON (fetched as text).
HTML_DESC = {"breezy"}

# (kind, regex for a board or job URL whose group 1 is the board slug)
BOARD_URLS = [
    ("ashby", re.compile(r"https?://jobs\.ashbyhq\.com/([^/?#\"'\s,]+)", re.I)),
    (
        "greenhouse",
        re.compile(
            r"https?://(?:job-)?boards(?:\.eu)?\.greenhouse\.io/(?:embed/job_board\?for=)?([^/?#&\"'\s,]+)",
            re.I,
        ),
    ),
    ("lever", re.compile(r"https?://jobs\.(?:eu\.)?lever\.co/([^/?#\"'\s,]+)", re.I)),
    ("workable", re.compile(r"https?://apply\.workable\.com/([^/?#\"'\s,]+)", re.I)),
    # {account}.workable.com
    (
        "workable",
        re.compile(r"https?://([a-z0-9-]+)\.workable\.com", re.I),
    ),
    (
        "smartrecruiters",
        re.compile(r"https?://(?:jobs|careers)\.smartrecruiters\.com/([^/?#\"'\s,]+)", re.I),
    ),
    ("recruitee", re.compile(r"https?://([a-z0-9-]+)\.recruitee\.com", re.I)),
    # North American accounts live on {slug}.na.teamtailor.com: ".na" stays part of the slug.
    ("teamtailor", re.compile(r"https?://([a-z0-9-]+(?:\.na)?)\.teamtailor\.com", re.I)),
    ("breezy", re.compile(r"https?://([a-z0-9-]+)\.breezy\.hr", re.I)),
    ("bamboohr", re.compile(r"https?://([a-z0-9-]+)\.bamboohr\.com/(?:careers|jobs)", re.I)),
    ("gem", re.compile(r"https?://jobs\.gem\.com/([^/?#\"'\s,]+)", re.I)),
    (
        "rippling",
        re.compile(
            r"https?://ats\.rippling\.com/(?:(?-i:[a-z]{2}-[A-Z]{2})/)?([^/?#\"'\s,]+)", re.I
        ),
    ),
]
SKIP_SLUGS = {
    "embed",
    "api",
    "v1",
    "jobs",
    "careers",
    "boards",
    "j",
    "job",
    "www",
    "app",
    "static",
    "assets",
    "search",
    "login",
    "signup",
    "oneclick-ui",
    "company",
    "companies",
    "sitemap.xml",
    "robots.txt",
    "favicon.ico",
    "help",
    "support",
    "docs",
    "status",
    "partner",
    "partners",
    "developer",
    "marketplace",
    "internal",
}


def slug_from_url(url: str | None) -> tuple[str, str] | None:
    """(kind, slug) of the board a board or job URL belongs to."""
    for kind, rx in BOARD_URLS:
        m = rx.match(url or "")
        if m:
            slug = unquote(html.unescape(m.group(1)))
            if slug.lower() in SKIP_SLUGS or len(slug) < 2:
                return None
            return kind, slug
    return None


def api_url(kind: str, slug: str) -> str:
    s = quote(slug, safe="")
    return {
        "ashby": f"https://api.ashbyhq.com/posting-api/job-board/{s}?includeCompensation=true",
        "greenhouse": f"https://boards-api.greenhouse.io/v1/boards/{s}/jobs?content=true",
        "lever": f"https://api.lever.co/v0/postings/{s}?mode=json",
        "workable": f"https://apply.workable.com/api/v1/widget/accounts/{s}?details=true",
        "smartrecruiters": f"https://api.smartrecruiters.com/v1/companies/{s}/postings?limit=100",
        "recruitee": f"https://{s}.recruitee.com/api/offers/",
        "teamtailor": f"https://{slug}.teamtailor.com/jobs.json",  # slug may hold ".na", so not quoted
        "breezy": f"https://{s}.breezy.hr/json",
        "rippling": f"https://ats.rippling.com/api/v2/board/{s}/jobs?pageSize=1000",  # one page: 20 is the default
        "bamboohr": f"https://{s}.bamboohr.com/careers/list",
        "gem": f"https://api.gem.com/job_board/v0/{s}/job_posts/",
    }[kind]


def board_url(kind: str, slug: str) -> str:
    return {
        "ashby": f"https://jobs.ashbyhq.com/{slug}",
        "greenhouse": f"https://job-boards.greenhouse.io/{slug}",
        "lever": f"https://jobs.lever.co/{slug}",
        "workable": f"https://apply.workable.com/{slug}",
        "smartrecruiters": f"https://jobs.smartrecruiters.com/{slug}",
        "recruitee": f"https://{slug}.recruitee.com",
        "teamtailor": f"https://{slug}.teamtailor.com/jobs",
        "breezy": f"https://{slug}.breezy.hr",
        "rippling": f"https://ats.rippling.com/{slug}/jobs",
        "bamboohr": f"https://{slug}.bamboohr.com/careers",
        "gem": f"https://jobs.gem.com/{slug}",
    }[kind]


_TAG = re.compile(r"<[^>]+>")
_BLOCK = re.compile(r"</?(p|div|br|li|h[1-6]|ul|ol|tr)\b[^>]*>", re.I)


def plain(text: str | None) -> str:
    """HTML (or HTML-escaped HTML, as Greenhouse sends it) to plain text."""
    if not text:
        return ""
    if "&lt;" in text:
        text = html.unescape(text)
    text = _BLOCK.sub("\n", text)
    text = html.unescape(_TAG.sub("", text))
    return re.sub(r"\n\s*\n+", "\n\n", re.sub(r"[ \t\xa0]+", " ", text)).strip()


def _has_remote(*texts) -> bool:
    return any(re.search(r"\bremote\b", t or "", re.I) for t in texts)


def _job(**kw) -> dict:
    base = {
        "native_id": None,
        "url": None,
        "title": "",
        "company": None,
        "location": None,
        "remote": None,
        "workplace": None,
        "department": None,
        "description": "",
        "posted_at": None,
        "desc_url": None,
    }
    return {**base, **kw}


def parse(kind: str, slug: str, data, company: str | None = None) -> list[dict]:
    """A board's API answer → its listed jobs."""
    jobs = []
    if kind == "ashby":
        for j in (data or {}).get("jobs") or []:
            if not j.get("isListed", True):
                continue
            locs = [j.get("location")] + [
                x.get("location") for x in j.get("secondaryLocations") or [] if isinstance(x, dict)
            ]
            loc = "; ".join(x for x in locs if x)
            wp = j.get("workplaceType")
            jobs.append(
                _job(
                    native_id=j.get("id"),
                    url=j.get("jobUrl"),
                    title=j.get("title") or "",
                    company=company,
                    location=loc or None,
                    # Ashby sets isRemote on Hybrid jobs too (OpenAI's), so the workplace type decides.
                    remote=(wp == "Remote")
                    if wp
                    else (bool(j.get("isRemote")) or _has_remote(loc)),
                    workplace=wp,
                    department=j.get("department") or j.get("team"),
                    description=j.get("descriptionPlain") or plain(j.get("descriptionHtml")),
                    posted_at=j.get("publishedAt"),
                )
            )
    elif kind == "greenhouse":
        for j in (data or {}).get("jobs") or []:
            loc = (j.get("location") or {}).get("name")
            types = [
                str(m.get("value"))
                for m in j.get("metadata") or []
                if isinstance(m, dict)
                and re.search(r"location type|workplace|remote", m.get("name") or "", re.I)
            ]
            remote = True if _has_remote(loc, *types) else (False if types else None)
            jobs.append(
                _job(
                    native_id=str(j.get("id")),
                    url=j.get("absolute_url"),
                    title=j.get("title") or "",
                    company=j.get("company_name") or company,
                    location=loc,
                    remote=remote,
                    workplace=types[0] if types else None,
                    department=", ".join(
                        d.get("name") for d in j.get("departments") or [] if d.get("name")
                    )
                    or None,
                    description=plain(j.get("content")),
                    posted_at=j.get("first_published") or j.get("updated_at"),
                )
            )
    elif kind == "lever":
        for j in data or []:
            cat = j.get("categories") or {}
            loc = "; ".join(cat.get("allLocations") or []) or cat.get("location")
            wp = j.get("workplaceType")
            desc = "\n\n".join(
                x
                for x in (
                    j.get("descriptionPlain"),
                    *(
                        f"{li.get('text')}\n{plain(li.get('content'))}"
                        for li in j.get("lists") or []
                    ),
                    j.get("additionalPlain"),
                )
                if x
            )
            jobs.append(
                _job(
                    native_id=j.get("id"),
                    url=j.get("hostedUrl"),
                    title=j.get("text") or "",
                    company=company,
                    location=loc,
                    remote=(wp == "remote")
                    if wp and wp != "unspecified"
                    else (True if _has_remote(loc) else None),
                    workplace=wp,
                    department=cat.get("team") or cat.get("department"),
                    description=desc,
                    posted_at=j.get("createdAt"),
                )
            )
    elif kind == "workable":
        for j in (data or {}).get("jobs") or []:
            locs = [
                ", ".join(x for x in (l.get("city"), l.get("country")) if x)
                for l in j.get("locations") or []
            ]
            loc = (
                "; ".join(x for x in locs if x)
                or ", ".join(x for x in (j.get("city"), j.get("country")) if x)
                or None
            )
            jobs.append(
                _job(
                    native_id=j.get("shortcode"),
                    url=j.get("shortlink") or j.get("url"),
                    title=j.get("title") or "",
                    company=(data or {}).get("name") or company,
                    location=loc,
                    remote=bool(j.get("telecommuting")) or _has_remote(j.get("title")),
                    workplace="Remote" if j.get("telecommuting") else None,
                    department=j.get("department"),
                    description=plain(j.get("description")),
                    posted_at=j.get("published_on") or j.get("created_at"),
                )
            )
    elif kind == "smartrecruiters":
        for j in (data or {}).get("content") or []:
            loc = j.get("location") or {}
            where = loc.get("fullLocation") or ", ".join(
                x for x in (loc.get("city"), loc.get("region"), loc.get("country")) if x
            )
            name = (j.get("company") or {}).get("name") or company
            jobs.append(
                _job(
                    native_id=str(j.get("id")),
                    url=f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}",
                    title=j.get("name") or "",
                    company=name,
                    location=where or None,
                    remote=bool(loc.get("remote")) or _has_remote(where),
                    workplace="Remote" if loc.get("remote") else None,
                    department=(j.get("department") or {}).get("label"),
                    posted_at=j.get("releasedDate"),
                    desc_url=j.get("ref"),
                )
            )
    elif kind == "recruitee":
        for j in (data or {}).get("offers") or []:
            if j.get("status", "published") != "published":
                continue
            jobs.append(
                _job(
                    native_id=str(j.get("id")),
                    url=j.get("careers_url"),
                    title=j.get("title") or "",
                    company=j.get("company_name") or company,
                    location=j.get("location"),
                    remote=bool(j.get("remote")) or _has_remote(j.get("location")),
                    workplace="Remote"
                    if j.get("remote")
                    else ("Hybrid" if j.get("hybrid") else None),
                    department=j.get("department"),
                    description=plain(
                        (j.get("description") or "") + "\n" + (j.get("requirements") or "")
                    ),
                    posted_at=j.get("published_at"),
                )
            )
    elif kind == "teamtailor":
        for j in (data or {}).get("items") or []:
            p = j.get("_jobposting") or {}
            remote = p.get("jobLocationType") == "TELECOMMUTE"
            places = [
                ", ".join(x for x in (a.get("addressLocality"), a.get("addressCountry")) if x)
                for a in ((l or {}).get("address") or {} for l in p.get("jobLocation") or [])
            ]
            # A remote job's applicant requirement ("United Kingdom") says more than its office address.
            reqs = p.get("applicantLocationRequirements") or []
            reqs = [
                r.get("name")
                for r in (reqs if isinstance(reqs, list) else [reqs])
                if isinstance(r, dict) and r.get("name")
            ]
            loc = "; ".join(reqs if remote and reqs else [x for x in places if x])
            jobs.append(
                _job(
                    native_id=str((p.get("identifier") or {}).get("value") or j.get("id")),
                    url=j.get("url"),
                    title=j.get("title") or "",
                    company=(p.get("hiringOrganization") or {}).get("name") or company,
                    location=loc or None,
                    remote=remote or _has_remote(loc, j.get("title")),
                    workplace="Remote" if remote else None,
                    description=plain(j.get("content_html")),
                    posted_at=j.get("date_published"),
                )
            )
    elif kind == "breezy":
        for j in data or []:
            locs = j.get("locations") or [j.get("location") or {}]
            loc = "; ".join(dict.fromkeys(l.get("name") for l in locs if l.get("name")))
            flags = [l.get("is_remote") for l in locs if l.get("is_remote") is not None]
            remote = (
                True
                if any(flags) or re.search(r"\b(remote|worldwide|anywhere)\b", loc, re.I)
                else (False if flags else None)
            )
            jobs.append(
                _job(
                    native_id=j.get("id"),
                    url=j.get("url"),
                    title=j.get("name") or "",
                    company=(j.get("company") or {}).get("name") or company,
                    location=loc or None,
                    remote=remote,
                    workplace="Remote" if remote else None,
                    department=j.get("department"),
                    posted_at=j.get("published_date"),
                    desc_url=j.get("url"),
                )
            )
    elif kind == "rippling":
        if ((data or {}).get("totalPages") or 1) > 1:
            log.warning(
                "rippling %s: %s jobs on %s pages, only the first is read",
                slug,
                data.get("totalItems"),
                data["totalPages"],
            )
        merged = {}  # one item per (job, location): merged back into one job
        for j in (data or {}).get("items") or []:
            merged.setdefault(j.get("id"), {**j, "locations": []})["locations"] += (
                j.get("locations") or []
            )
        for jid, j in merged.items():
            locs = j["locations"]
            loc = "; ".join(dict.fromkeys(l.get("name") for l in locs if l.get("name")))
            types = [l.get("workplaceType") for l in locs if l.get("workplaceType")]
            jobs.append(
                _job(
                    native_id=jid,
                    url=j.get("url"),
                    title=j.get("name") or "",
                    company=company,
                    location=loc or None,
                    remote=("REMOTE" in types) if types else (True if _has_remote(loc) else None),
                    workplace="Remote"
                    if "REMOTE" in types
                    else (types[0].replace("_", "-").capitalize() if types else None),
                    department=(j.get("department") or {}).get("name"),
                    desc_url=f"https://api.rippling.com/platform/api/ats/v1/board/{quote(slug, safe='')}/jobs/{jid}",
                )
            )
    elif kind == "bamboohr":
        for j in (data or {}).get("result") or []:
            a, b = j.get("atsLocation") or {}, j.get("location") or {}
            loc = ", ".join(
                x
                for x in (
                    a.get("city") or b.get("city"),
                    a.get("state") or a.get("province") or b.get("state"),
                    a.get("country"),
                )
                if x
            )
            # locationType: "0" on site, "1" remote, "2" hybrid (checked against the boards)
            lt = str(j.get("locationType") or "")
            remote = {"1": True, "0": False, "2": False}.get(
                lt, True if j.get("isRemote") or _has_remote(loc) else None
            )
            base = f"https://{slug}.bamboohr.com/careers/{j.get('id')}"
            jobs.append(
                _job(
                    native_id=f"{slug.lower()}:{j.get('id')}"
                    if j.get("id")
                    else None,  # ids count from 1 per company
                    url=base,
                    title=(j.get("jobOpeningName") or "").strip("\u200b "),
                    company=company,
                    location=loc or None,
                    remote=remote,
                    workplace={"0": "On-site", "1": "Remote", "2": "Hybrid"}.get(lt),
                    department=j.get("departmentLabel"),
                    desc_url=f"{base}/detail",
                )
            )
    elif kind == "gem":
        for j in data or []:
            loc = (j.get("location") or {}).get("name")
            lt = j.get("location_type")  # "remote", "hybrid" or "in_office"
            jobs.append(
                _job(
                    native_id=str(j.get("id") or "") or None,
                    url=j.get("absolute_url"),
                    title=j.get("title") or "",
                    company=company,
                    location=loc,
                    remote=(lt == "remote") if lt else (True if _has_remote(loc) else None),
                    workplace={"remote": "Remote", "hybrid": "Hybrid", "in_office": "On-site"}.get(
                        lt
                    ),
                    department=", ".join(
                        d.get("name") for d in j.get("departments") or [] if d.get("name")
                    )
                    or None,
                    description=j.get("content_plain") or plain(j.get("content")),
                    posted_at=j.get("first_published_at") or j.get("created_at"),
                )
            )
    return [j for j in jobs if j["native_id"] and j["url"] and j["title"]]


def description(kind: str, data) -> str:
    """The text behind a job's desc_url: JSON for SmartRecruiters, Rippling and BambooHR, the job page for Breezy."""
    if kind == "smartrecruiters":
        return smartrecruiters_description(data)
    if kind == "rippling":
        d = (data or {}).get("description") or {}
        return plain("\n".join(d.values()) if isinstance(d, dict) else str(d))
    if kind == "breezy":
        return page_description(data or "")
    if kind == "bamboohr":
        return plain(
            (((data or {}).get("result") or {}).get("jobOpening") or {}).get("description")
        )
    return ""


_LD = re.compile(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", re.S | re.I)


def page_description(page: str) -> str:
    """A job page's text from its schema.org JobPosting (Breezy puts one on every job page for Google Jobs),
    else from its description block."""
    for m in _LD.finditer(page):
        try:
            d = json.loads(m.group(1))
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("@type") == "JobPosting" and d.get("description"):
            return plain(d["description"])
    m = re.search(r'class="description">(.*?)<div class="apply-container"', page, re.S)
    return plain(m.group(1)) if m else ""


def smartrecruiters_description(data) -> str:
    """The text of one SmartRecruiters posting (its `ref` URL's answer)."""
    sections = ((data or {}).get("jobAd") or {}).get("sections") or {}
    return plain(
        "\n".join(
            f"{s.get('title') or ''}\n{s.get('text') or ''}"
            for s in sections.values()
            if isinstance(s, dict)
        )
    )

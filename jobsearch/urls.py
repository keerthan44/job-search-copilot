"""Job URL normalization and ATS/company detection."""

import re
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

# Query params that identify a job and must survive normalization.
_KEEP_PARAMS = {"gh_jid", "for", "token", "currentjobid", "jobid"}
_TRAILING = re.compile(r"/(apply|application|thanks|thank-you|confirmation|submitted)/?$", re.I)

# ATS -> hosts its job pages live on. Add a platform here (and in extension/extract.js).
ATS_HOSTS = {
    "greenhouse": ("greenhouse.io",),
    "lever": ("lever.co",),
    "ashby": ("ashbyhq.com",),
    "workable": ("workable.com",),
    "linkedin": ("linkedin.com",),
    "wellfound": ("wellfound.com", "angel.co"),
    "rippling": ("rippling.com",),
    "gem": ("gem.com",),
    "workday": ("myworkdayjobs.com", "myworkday.com"),
    "icims": ("icims.com",),
    "smartrecruiters": ("smartrecruiters.com",),
    "bamboohr": ("bamboohr.com",),
    "jobscore": ("jobscore.com",),
    "jobvite": ("jobvite.com",),
    "breezy": ("breezy.hr",),
    "recruitee": ("recruitee.com",),
    "teamtailor": ("teamtailor.com",),
    "pinpoint": ("pinpointhq.com",),
    "micro1": ("micro1.ai",),
    # a job board, not an ATS: the ATS feed's apply links are its pages
    "himalayas": ("himalayas.app",),
}
# ATS -> domains its emails come from, when different from its job-page hosts.
ATS_EMAIL_DOMAINS = {
    "greenhouse": ("greenhouse-mail.io",),
    "workable": ("workablemail.com",),
    "pinpoint": ("pinpoint.email",),
}
# Shown in the sheet's Platform column. "careers" = a company's own careers page.
PLATFORM_NAMES = {
    "linkedin": "LinkedIn",
    "greenhouse": "Greenhouse",
    "lever": "Lever",
    "ashby": "Ashby",
    "workable": "Workable",
    "wellfound": "Wellfound",
    "rippling": "Rippling",
    "gem": "Gem",
    "workday": "Workday",
    "icims": "iCIMS",
    "smartrecruiters": "SmartRecruiters",
    "bamboohr": "BambooHR",
    "jobscore": "JobScore",
    "jobvite": "Jobvite",
    "breezy": "Breezy",
    "recruitee": "Recruitee",
    "teamtailor": "Teamtailor",
    "pinpoint": "Pinpoint",
    "himalayas": "Himalayas",
    "careers": "Careers Page",
}


def _host_matches(host: str, suffixes) -> bool:
    return any(host == s or host.endswith("." + s) for s in suffixes)


def ats_from_email_domain(domain: str) -> str | None:
    domain = domain.lower()
    for ats, hosts in ATS_HOSTS.items():
        if _host_matches(domain, hosts + ATS_EMAIL_DOMAINS.get(ats, ())):
            return ats
    return None


def detect_ats(url: str) -> str | None:
    host = urlsplit(url).hostname or ""
    for ats, suffixes in ATS_HOSTS.items():
        if _host_matches(host, suffixes):
            return ats
    return None


def normalize_url(url: str) -> str:
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower().removeprefix("www.")
    path = parts.path

    query = {k.lower(): v for k, v in parse_qs(parts.query).items()}
    if host.endswith("linkedin.com"):
        job_id = (query.get("currentjobid") or [None])[0]
        m = re.search(r"/jobs/view/(?:[^/]*-)?(\d+)", path)
        job_id = job_id or (m.group(1) if m else None)
        if job_id:
            return f"https://linkedin.com/jobs/view/{job_id}"

    while _TRAILING.search(path):
        path = _TRAILING.sub("", path)
    path = path.rstrip("/") or "/"
    kept = sorted((k, v[0]) for k, v in query.items() if k in _KEEP_PARAMS)
    return urlunsplit(("https", host, path, urlencode(kept), ""))


def company_from_url(url: str) -> str | None:
    """Best-effort company name from an ATS URL slug."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    segments = [s for s in parts.path.split("/") if s]
    query = parse_qs(parts.query)
    slug = None
    if host.endswith("greenhouse.io"):
        slug = (query.get("for") or [None])[0] or (
            segments[0] if segments and segments[0] != "embed" else None
        )
    elif host.endswith(("lever.co", "ashbyhq.com")) and segments:
        slug = segments[0]
    elif host == "micro1.ai" or host.endswith(".micro1.ai"):
        return "micro1"  # micro1 hires for itself; its pages have no company slug
    elif host.endswith("workable.com"):
        sub = host.split(".")[0]
        slug = segments[0] if sub in ("apply", "jobs") and segments else sub
    return prettify(slug) if slug else None


def prettify(slug: str) -> str:
    words = re.split(r"[-_\s]+", slug)
    return " ".join(w if w.isupper() else w.capitalize() for w in words if w)


_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def posting_key(url: str | None) -> str | None:
    """One key per job posting, whatever page it was reached from (dedup across sources).
    A Greenhouse job is the same on boards., job-boards., .eu and a company site's ?gh_jid=; a Lever
    one on jobs. and jobs.eu.; a Workable one on apply. and {company}.workable.com. Used only to
    compare jobs: normalize_url stays the link that's stored and shown in the sheet."""
    if not url:
        return None
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    path = parts.path
    query = {k.lower(): v[0] for k, v in parse_qs(parts.query).items()}
    if "gh_jid" in query and query["gh_jid"].isdigit():
        return f"greenhouse:{query['gh_jid']}"
    if "ashby_jid" in query:
        return f"ashby:{query['ashby_jid'].lower()}"
    if "lever-jid" in query:
        return f"lever:{query['lever-jid'].lower()}"
    if _host_matches(host, ("greenhouse.io",)):
        m = re.search(r"/jobs/(\d+)", path)
        token = m.group(1) if m else query.get("token")
        if token and token.isdigit():
            return f"greenhouse:{token}"
    if _host_matches(host, ("lever.co", "ashbyhq.com")):
        m = re.search(_UUID, path, re.I)
        if m:
            return f"{'lever' if 'lever' in host else 'ashby'}:{m.group(0).lower()}"
    if _host_matches(host, ("workable.com",)):
        m = re.search(r"/j/([0-9A-Za-z]+)", path)
        if m:
            return f"workable:{m.group(1).upper()}"
    if _host_matches(host, ("smartrecruiters.com",)):
        m = re.search(r"/(\d{6,})(?:-|/|$)", path)
        if m:
            return f"smartrecruiters:{m.group(1)}"
    if _host_matches(host, ("recruitee.com",)):
        m = re.search(r"/o/([^/]+)", path)
        if m:
            return f"recruitee:{host.split('.')[0]}:{m.group(1).lower()}"
    # Teamtailor, Breezy and Rippling ids are unique across companies; BambooHR's count from 1 in each.
    if _host_matches(host, ("teamtailor.com",)):
        m = re.search(r"/jobs/(\d+)", path)
        if m:
            return f"teamtailor:{m.group(1)}"
    if _host_matches(host, ("breezy.hr",)):
        m = re.search(r"/p/([0-9a-f]{12})(?:-|/|$)", path, re.I)
        if m:
            return f"breezy:{m.group(1).lower()}"
    if _host_matches(host, ("rippling.com",)):
        m = re.search(_UUID, path, re.I)
        if m:
            return f"rippling:{m.group(0).lower()}"
    if _host_matches(host, ("bamboohr.com",)):
        m = re.search(r"/careers/(\d+)", path)
        if m:
            return f"bamboohr:{host.split('.')[0]}:{m.group(1)}"
    if _host_matches(host, ("linkedin.com",)):
        norm = normalize_url(url)
        m = re.search(r"/jobs/view/(\d+)$", norm)
        if m:
            return f"linkedin:{m.group(1)}"
    return normalize_url(url)


_ROLE_NOISE = re.compile(
    r"\b(remote|hybrid|onsite|on-site|usa?|united states|india|anywhere|worldwide|global|"
    r"emea|americas|apac|contract|full[- ]?time|part[- ]?time|f/m/d|m/f/d|m/w/d|all genders)\b",
    re.I,
)


def role_tokens(role: str | None) -> str:
    """A title reduced to its words, sorted: "Backend Engineer (Remote, US)" == "Engineer - Backend"."""
    text = _ROLE_NOISE.sub(" ", (role or "").lower())
    text = re.sub(r"\bsr\b\.?", "senior", text)
    text = re.sub(r"\bjr\b\.?", "junior", text)
    text = re.sub(r"\bfull[\s-]?stack\b", "fullstack", text)
    text = re.sub(r"\bback[\s-]?end\b", "backend", text)
    text = re.sub(r"\bfront[\s-]?end\b", "frontend", text)
    return " ".join(sorted(set(re.findall(r"[a-z0-9+#]+", text))))

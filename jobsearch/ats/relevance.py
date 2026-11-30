"""Does an ATS job fit the user? (free rules first, then Qwen 0-10.)

rules() is free and runs on every listed job. Only jobs it passes are scored by Qwen against the
resume summary (leads/profile.py). Score 8+ is queued for the runner, 5-7 waits for the user's
review, lower is filtered. Every rule can be overridden under ats.rules in config.yaml."""

import hashlib
import re

from ..eligibility import check as us_only_check

# A role noun is required: "AI", "voice" or "backend" alone let in "Airbnb Co-Host: Grow With an AI Startup".
TITLE_INCLUDE = (
    r"engineer|developer|\bswe\b|\bsde\b|programmer|"
    r"\b(sdet|qa|qe|quality|tester|testing|test automation|automation test\w*|playwright|selenium|cypress)\b"
)
# Any remote role is wanted, testing included: QA / test automation titles count (QA Analyst, SDET,
# Automation Tester have no "engineer"), and "specialist" isn't excluded, so "QA Specialist" passes
# (a title without a role word still fails above). Senior/sr are allowed (the years rule below still
# drops jobs asking more than MAX_YEARS). Staff, principal, lead and up stay out.
TITLE_EXCLUDE = (
    r"\b(staff|principal|lead|manager|director|head|vp|vice president|chief|architect|"
    r"distinguished|fellow|intern|internship|co-?op|"
    # Roles far from backend / full-stack / voice AI that "engineer" or "AI" let in
    r"curriculum|marketing|geotechnical|soc|co-?founder|ceo|coo|cto|cco|cmo|cro|account executive|product owner|counsel|legal|"
    r"security|appsec|devsecops|grc|privacy|compliance|analytics|etl|sql|data warehouse|administrator|"
    r"gtm|devrel|developer relations|documentation|writer|content|mobile|game|gamedev|igaming|design|"
    r"sales|solutions?|support|customer|success|pre-?sales|field|hardware|mechanical|electrical|"
    r"firmware|embedded|civil|manufacturing|process|chemical|recruit\w*|"
    r"ios|android|data analyst|designer|security clearance|cleared|ts/sci)\b"
)
# Where a remote job may be tied to (ats.rules.regions). "initially India or worldwide,
# later I should be able to enable US-only remote as well" — so each region is named, and DEFAULT_REGIONS
# is worldwide + india; add "us" in config.yaml to let US-only remote jobs through again. A location that
# names places must name one in an allowed region (a blocklist let China, KSA, Korea... through).
REGIONS = {
    "worldwide": r"anywhere|worldwide|world ?wide|global(ly)?|international|any (country|location|timezone)",
    "india": (
        r"india|indian|ist|utc ?\+ ?5([:.]5|[:.]30)?|gmt ?\+ ?5([:.]5|[:.]30)?|asia|apac|asia[- ]pacific|"
        r"bangalore|bengaluru|hyderabad|pune|mumbai|delhi|chennai|gurgaon|gurugram|noida|kolkata|ahmedabad|kochi"
    ),
    "us": (
        r"united states|usa?|u\.s\.?|(?<!latin )americas?|north america|namer|"
        r"east coast|west coast|eastern time|pacific time|central time|est|pst|cst|mst|"
        r"new york|nyc|san francisco|sf|bay area|seattle|austin|boston|chicago|los angeles|denver|atlanta|miami|"
        r"dallas|houston|washington|california|texas|florida|colorado|massachusetts|illinois|georgia|virginia|"
        r"new jersey|pennsylvania|ohio|michigan|oregon|tennessee|north carolina|arizona|utah|minnesota"
    ),
    # US and UK remote count; India and worldwide remote are preferred when scoring.
    # Europe / EMEA alone isn't the UK (often EU right-to-work only), so it doesn't count here.
    "uk": (
        r"united kingdom|uk|u\.k\.?|great britain|britain|british|england|scotland|wales|northern ireland|"
        r"london|manchester|edinburgh|glasgow|bristol|cambridge|oxford|birmingham|leeds|belfast|cardiff|"
        r"bst|gmt(?!\s*[+-]\s*\d)|utc ?[+-]? ?0(?![:.]?\d)"
    ),
}
DEFAULT_REGIONS = ("worldwide", "india")
# Opened first when the queue mixes regions (ats.rules.prefer): a job named for India or worldwide, then one that
# names no place (bare "Remote"), then the rest (US, UK).
DEFAULT_PREFER = ("worldwide", "india")
NAMES = {"worldwide": "worldwide", "india": "India", "us": "the US", "uk": "the UK"}
# "Mountain View, CA": a US state code after a comma (upper case, so ", in" or ", de" in prose don't count). Region "us" only.
US_STATE = re.compile(
    r",\s*(AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|"
    r"NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC)\b"
)


SCOPED = re.compile(
    r"\b(anywhere|worldwide|global(ly)?)\b(?=\s*(\(|-|,)?\s*(in|within|across|from|but)\b(?!\s+(the\s+)?(world|globe)\b)|\s*\(?\s*(us|usa|u\.s\.?|eu|uk|europe|emea|latam|americas?|canada)\b(\s+only)?\)?)",
    re.I,
)


def regions_of(cfg_rules: dict | None) -> tuple:
    return tuple((cfg_rules or {}).get("regions") or DEFAULT_REGIONS)


def prefer_of(cfg_rules: dict | None) -> tuple:
    return tuple((cfg_rules or {}).get("prefer") or DEFAULT_PREFER)


def region_tier(loc: str | None, prefer=DEFAULT_PREFER) -> int:
    """0 = names a preferred region (India / worldwide), 1 = names no place, 2 = anything else."""
    parts = [p.strip() for p in re.split(r"[;|/]|\bor\b", loc or "") if p.strip()]
    if not [p for p in parts if NOT_A_PLACE.sub(" ", p).strip()]:
        return 1
    return 0 if location_ok(loc, prefer) else 2


def location_ok(loc: str | None, regions=DEFAULT_REGIONS, pattern: str | None = None) -> bool:
    """True when the location names no place (bare "Remote", nothing), or one of its parts is in an allowed region."""
    parts = [p.strip() for p in re.split(r"[;|/]|\bor\b", loc or "") if p.strip()]
    places = [p for p in parts if NOT_A_PLACE.sub(" ", p).strip()]
    if not places:
        return True
    rx = re.compile(
        pattern or r"\b(" + "|".join(REGIONS[r] for r in regions if r in REGIONS) + r")\b", re.I
    )
    # "Anywhere in the US", "Global (US only)" passed on the worldwide word alone; the
    # place after it decides ("Anywhere in India" still passes).
    places = [SCOPED.sub(" ", p) for p in places]
    return any(rx.search(p) or ("us" in regions and US_STATE.search(p)) for p in places)


NOT_A_PLACE = re.compile(
    r"\b(remote|hybrid|on-?site|job|work|from|home|anywhere|distributed|hq|hub|fully|100\s*%|"
    r"trabajo a distancia|teletrabajo|t[ée]l[ée]travail|homeoffice)\b|[()\-–,:|]",
    re.I,
)
# "6+ years of experience", "7-10 years of professional experience", "at least 8 years' experience".
YEARS = re.compile(
    r"(?<![\d.])(\d{1,2})\s*(?:\+|plus)?\s*(?:(?:-|–|to)\s*\d{1,2}\s*\+?\s*)?years?\b(?!\s+ago)[^.\n]{0,40}?\b(?:experience|exp\b)",
    re.I,
)
MAX_YEARS = (
    5  # the user has about 4 years; a job whose every "N years" asks for more than this is out
)
REMOTE_IN_TEXT = re.compile(
    r"\b(fully remote|100% remote|remote[- ]first|remote[- ]friendly|work from anywhere|"
    r"distributed team|remote position|this (role|position) is remote)\b",
    re.I,
)


def _rx(cfg_rules: dict, key: str, default: str) -> re.Pattern:
    return re.compile(cfg_rules.get(key) or default, re.I)


def rules(job: dict, cfg_rules: dict | None = None) -> str | None:
    """Why the job is out, or None when it passes. job: boards.parse's shape."""
    r = cfg_rules or {}
    title = job.get("title") or ""
    if not _rx(r, "title_include", TITLE_INCLUDE).search(title):
        return "title: not an engineering role"
    m = _rx(r, "title_exclude", TITLE_EXCLUDE).search(title)
    if m:
        return f"title: {m.group(0).lower()}"
    loc = job.get("location") or ""
    remote = job.get("remote")
    if remote is None:
        remote = bool(
            re.search(r"\bremote\b", f"{loc} {title} {job.get('workplace') or ''}", re.I)
            or REMOTE_IN_TEXT.search(job.get("description") or "")
        )
    if not remote:
        return f"not remote ({job.get('workplace') or loc or 'no location'})"
    regions = regions_of(r)
    if not location_ok(loc, regions, r.get("location_ok")):
        return f"location: {loc}"
    asked = [int(m.group(1)) for m in YEARS.finditer(job.get("description") or "")]
    if asked and min(asked) > int(r.get("max_years", MAX_YEARS)):
        return f"asks {min(asked)}+ years"
    # US-only is fine once "us" is allowed
    flag = None if "us" in regions else us_only_check(job.get("description"))
    if flag and flag["level"] == "strong":
        return f"US only: {flag['quote']}"
    return None


def desc_hash(job: dict) -> str:
    return hashlib.sha1(
        f"{job.get('title')}\n{job.get('location')}\n{job.get('description')}".encode()
    ).hexdigest()[:16]


# No "quotes" array here (leads/score.py has one): on job postings Qwen nested JSON inside it and kept
# writing until the context was full, 4-5 minutes a job. Reason first, then the score.
SCHEMA = {
    "type": "object",
    "properties": {
        "reason": {"type": "string", "maxLength": 400, "description": "one or two sentences"},
        "score": {"type": "integer", "minimum": 0, "maximum": 10},
    },
    "required": ["reason", "score"],
}

SYSTEM = """You decide whether one job posting is worth applying to for a software engineer in India who applies
to remote roles at US startups. Judge only from the posting and the candidate profile. Answer in JSON."""

RUBRIC = """Score 0-10 how well this job fits the candidate.
10 = the work is the candidate's specialty (voice AI, conversational/LLM agents, backend or full-stack in a stack
     they have used), the level fits (roughly 1-5 years asked; a senior title is fine), and someone in {where} can be hired.
8  = clearly a backend / full-stack / AI engineering role at their level, in a stack they know or can pick up fast;
     or a QA / test automation / SDET role (Playwright, Selenium, Cypress, API testing, manual QA): the candidate
     wants these too.
6  = an engineering role they could do, but the domain or stack is further from what they've built, or the years
     asked are a stretch.
3  = the role is mostly something else (data science, mobile, devops-only, frontend-only), or asks for far more
     experience (7+ years, staff level).
0  = not a software engineering role, or it says it can only hire in specific countries outside {where},
     or needs {citizen}.
Senior titles are welcome; staff/lead and above were already filtered. Read the years of experience asked in the text."""


def rubric(regions=DEFAULT_REGIONS) -> str:
    """RUBRIC for the allowed regions: "India" by default, "India or the US" once "us" is allowed, and so on."""
    names = ["India"] + [NAMES[r] for r in ("us", "uk") if r in regions]
    where = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " or " + names[-1]
    return RUBRIC.format(
        where=where,
        citizen="a security clearance" if "us" in regions else "US citizenship / a clearance",
    )


def score_job(
    llm, profile_text: str, job: dict, max_chars: int = 3500, regions=DEFAULT_REGIONS
) -> tuple[int, str]:
    """(score, reason) from the local model."""
    desc = (job.get("description") or "").strip()
    if len(desc) > max_chars:
        desc = desc[:max_chars] + " …"
    posting = (
        f"Company: {job.get('company') or '?'}\nTitle: {job.get('title')}\nLocation: {job.get('location') or '?'}\n"
        f"Workplace: {job.get('workplace') or '?'}\nTeam: {job.get('department') or '?'}\n\n{desc or '(no description)'}"
    )
    prompt = f"RUBRIC:\n{rubric(regions)}\n\nCANDIDATE PROFILE:\n{profile_text}\n\nJOB POSTING:\n{posting}"
    ans = llm.json(SYSTEM, prompt, SCHEMA)
    score = max(0, min(10, int(ans.get("score", 0) or 0)))
    return score, (ans.get("reason") or "").strip()[:600]


def route(score: int, queue_min: int = 8, review_min: int = 5) -> str:
    return "queued" if score >= queue_min else "review" if score >= review_min else "filtered"

"""Hacker News "Ask HN: Who is hiring?". One thread a month by user whoishiring; each top-level
comment is one company's post, usually "Company | Role(s) | Location | REMOTE | ..." on its first line
and free text with links after it.

Read through Algolia's free HN API: one search finds the newest thread(s), one items/{id} call returns the
whole thread (~400 KB, every comment), so a read is two requests.

Parsing is heuristics only, no LLM: Qwen takes ~6 s a call and already reads every description when it
scores, and a wrong title costs little (the description, with the whole post, goes to Qwen unchanged).
The header line is split on "|" (or " - " when there is no "|"): the first field is the company, fields
with REMOTE/ONSITE/HYBRID or a place are the location, fields with a role word are the roles. A role
field listing several roles ("Backend, Frontend Engineer, SRE") becomes one job per role. A header with
no role, or only "Multiple positions", takes its roles from the body's short title lines
("- Backend Engineer: https://...").

Links:
- A post that links a company ATS board (a grnh.se short link counts: one request reads where it points) (Greenhouse, Ashby, ...) gives no jobs of its own by default:
  it comes back as a dict with no title and its board links in "links", poll_feeds registers the
  boards, and the board reader then lists the same roles with their real locations and descriptions.
  Keeping both would be two Qwen calls for each role. ats.feed_options.hn.ats_posts: true keeps them.
- Otherwise url is the link on the role's own line, else the post's careers/jobs link, else the HN
  comment: many posts only say "email jobs@...", and the comment is where the user reads how to apply.

- A job whose url is the HN comment is never opened by the runner: ats.review_only_hosts sends it to review.

Skipped: posts that say the roles are filled or closed, job seekers' posts left in the wrong thread
("I'm a software engineer...", "Technical Skills:", "Willing to relocate"), and posts with no header to
split or no role to name."""

import html
import re
from datetime import UTC, datetime

from ..boards import _job, plain, slug_from_url

NAME = "hn"
EVERY_HOURS = 12  # the thread grows all month; most posts come in its first two days

SEARCH = "https://hn.algolia.com/api/v1/search_by_date?tags=story,author_whoishiring&hitsPerPage=10"
ITEM = "https://hn.algolia.com/api/v1/items/{id}"
COMMENT = "https://news.ycombinator.com/item?id={id}"
THREAD_TITLE = re.compile(r"^Ask HN: Who is hiring\?", re.I)
MAX_THREAD_DAYS = 45  # no newer thread (whoishiring stopped?): read nothing rather than old posts

# A noun names a job; an adjective only qualifies one ("Backend", "Founding"); a generic word only says
# there are jobs ("Multiple positions"). A title needs a noun.
NOUN = (
    r"engineers?|engineering|eng|developers?|devs?|swes?|sdes?|sres?|sdets?|devops|mlops|programmers?|scientists?|"
    r"researchers?|designers?|managers?|pms?|leads?|head of|architects?|analysts?|consultants?|cto|vp|director|"
    r"specialists?|recruiters?|interns?|internships?|operators?|administrators?|admins?|technicians?|advocates?|"
    r"executives?|aes?|marketers?|writers?|accountants?|counsel|csms?|representatives?|reps?|coordinators?|"
    r"strategists?|officers?|associates?|generalists?|postdocs?|phd|fellows?|member of technical staff|mts"
)
ADJ = (
    r"backend|back-end|frontend|front-end|full[- ]?stack|fullstack|ml|ai|llm|mobile|ios|android|data|infra|"
    r"infrastructure|platform|product|founding|qa|security|sales|growth|gtm|web|cloud|python|rust|java"
)
ROLE_NOUN = re.compile(rf"\b({NOUN})\b", re.I)
ROLE_ADJ = re.compile(rf"\b({ADJ})\b", re.I)
GENERIC = re.compile(r"\b(positions?|roles?|openings?|jobs?|opportunities)\b", re.I)
REMOTE = re.compile(r"\bremote\b", re.I)
NOT_REMOTE = re.compile(r"\b(no|not|non)[- ]remote\b", re.I)
ONSITE = re.compile(r"\b(on-?site|in-?office|in office|in-person|in person|hybrid)\b", re.I)
PLACE = re.compile(
    r"\b(anywhere|worldwide|global|international|timezones?|time zones?|gmt|utc|cet|est|pst|cst|us|usa|u\.s\.?|"
    r"uk|eu|emea|apac|latam|americas?|europe|asia|canada|united states|united kingdom|germany|france|spain|"
    r"netherlands|switzerland|sweden|denmark|norway|finland|poland|portugal|ireland|italy|austria|belgium|israel|"
    r"india|singapore|japan|australia|brazil|mexico|new york|nyc|san francisco|sf|bay area|seattle|austin|boston|"
    r"chicago|los angeles|denver|london|berlin|paris|amsterdam|munich|toronto|vancouver|montreal|zurich|"
    r"stockholm|tel aviv|bangalore|bengaluru)\b",
    re.I,
)
US_STATE = re.compile(r",\s*[A-Z]{2}\b")
NOT_ROLE = re.compile(
    r"[$€£]\s?\d|\d\s?k\b|https?://|^(www\.)?[\w-]+\.[a-z]{2,}\S*$|\bfull[- ]?time\b", re.I
)
# "Hiring Java Developer" → "Java Developer", but "Hiring Coordinator" is a role (one word left: kept).
LEAD_IN = re.compile(
    r"^(?:(?:now )?hiring|open roles?|roles?|positions?)\s*[:\-–]?\s+(?=\S+\s+\S)", re.I
)
CLOSED = re.compile(
    r"\b(no longer (taking|accepting|hiring)|(position|role|roles|positions) (has|have) been filled|"
    r"(position|role|roles|positions) (is|are) (now )?(filled|closed)|hiring is closed|we('ve| have) filled)\b",
    re.I,
)
# Someone looking for work, posted in the wrong thread ("Name | Software Engineer | India" + skills).
SEEKER = re.compile(
    r"\b(willing to relocate|technical skills\s*:|r[ée]sum[ée]\s*(/\s*cv)?\s*:|cv\s*:|my github|my portfolio|"
    r"open to work|hire me|looking for (my next|a new) (role|job|position|opportunity)|"
    # "I'm a software engineer ..." but not "I'm an independent recruiter" / "I'm a co-founder at ..."
    r"(i'?m|i am) an?\s(?!(\S+\s){0,2}(recruiter|founder|co-?founder|cto|ceo|hiring|engineering manager|partner)))|"
    r"^\W*seeking\b",
    re.I,
)
CAREERS = re.compile(
    r"career|/jobs?\b|jobs\.|/join|hiring|/apply|apply\.|position|opening|work-?with-?us|recruit|"
    r"wellfound\.com|workatastartup\.com|ycombinator\.com/companies/.+/jobs|breezy\.hr|bamboohr|"
    r"jobvite|teamtailor|personio|homerun\.co|dover\.com|rippling|notion\.site|tally\.so|forms\.gle|"
    r"typeform|grnh\.se",
    re.I,
)
NOT_CAREERS = re.compile(
    r"news\.ycombinator\.com|arxiv\.org|youtube\.com|youtu\.be|twitter\.com|//x\.com", re.I
)
BULLET = re.compile(r"^\s*(?:[-*•·–—>]+|\d+[.)])\s*")
SENTENCE_START = re.compile(
    r"^(we|we're|you|your|our|if|the|this|these|a|an|i|i'm|it|in|at|for|and|or|to|with|about|"
    r"what|why|how|who|please|email|apply|send|check|see|view|join|more|location|remote|"
    r"salary|compensation|tech|stack|hiring|looking)\b",
    re.I,
)
COMPANY_IN_SENTENCE = re.compile(
    r"\b([A-Z][\w.&'-]*(?: [A-Z][\w.&'-]*){0,3}) (?:is|are) (?:the|a|an|building|hiring)\b"
)
MAX_BODY_ROLES = 12


def fetch(ctx) -> list[dict]:
    """The jobs in the newest thread (ats.feed_options.hn.threads: 2 reads the previous month's too)."""
    opts = ctx.options or {}
    out = []
    for story in threads(ctx.fetcher, int(opts.get("threads", 1))):
        status, data = ctx.fetcher.get(ITEM.format(id=story["id"]))
        if status != 200 or not isinstance(data, dict):
            raise RuntimeError(f"HN thread {story['id']}: HTTP {status}")
        for c in data.get("children") or []:
            out += parse_post(c, keep_ats=bool(opts.get("ats_posts")), resolve=ctx.fetcher.location)
    return out


def threads(fetcher, n: int = 1, now: datetime | None = None) -> list[dict]:
    """The newest n "Who is hiring?" threads, newest first: [{id, title, created_at}]."""
    status, data = fetcher.get(SEARCH)
    if status != 200 or not isinstance(data, dict):
        raise RuntimeError(f"HN search: HTTP {status}")
    now = now or datetime.now(UTC)
    hits = [h for h in data.get("hits") or [] if THREAD_TITLE.match(h.get("title") or "")]
    hits.sort(key=lambda h: h.get("created_at_i") or 0, reverse=True)
    hits = hits[: max(1, n)]
    if hits and now.timestamp() - (hits[0].get("created_at_i") or 0) > MAX_THREAD_DAYS * 86400:
        return []
    return [
        {"id": h["objectID"], "title": h.get("title"), "created_at": h.get("created_at")}
        for h in hits
    ]


def parse_post(c: dict, keep_ats: bool = False, resolve=None) -> list[dict]:
    """One top-level comment ({id, text (HTML), created_at}) → its jobs; [] when it's skipped.
    resolve(url) → the URL a short link redirects to (Fetcher.location), for the post's first grnh.se link."""
    raw = c.get("text") or ""
    cid = str(c.get("id") or "")
    if not raw or not cid:
        return []
    text = plain(raw)
    if CLOSED.search(text[:400]) or SEEKER.search(text[:300]):
        return []
    fields = _header(raw)
    if not fields:
        return []
    company, fields = _company(fields)
    if not company:
        return []
    links = _links(raw)
    ats = [u for u in links if slug_from_url(u)]
    short = next((u for u in links if re.match(r"https?://grnh\.se/", u, re.I)), None)
    if short and not ats and resolve and (target := resolve(short)) and slug_from_url(target):
        ats = [target]  # one request a post: the board it names lists all the post's roles
    if ats and not keep_ats:
        return [_job(native_id=cid, url=ats[0], title="", company=company, links=ats)]

    roles, places = [], []
    for f in fields:
        if REMOTE.search(f) or ONSITE.search(f):
            places.append(f)  # "Remote Engineer" is rare; "REMOTE (US)" is in most headers
        elif _role_field(f):
            roles.append(f)
        elif PLACE.search(f) or US_STATE.search(f):
            places.append(f)
    head = " | ".join(fields)
    remote = (
        True
        if REMOTE.search(head) and not NOT_REMOTE.search(head)
        else False
        if ONSITE.search(head) or NOT_REMOTE.search(head)
        else None
    )
    workplace = (
        "Remote"
        if remote
        else "Hybrid"
        if re.search(r"\bhybrid\b", head, re.I)
        else "Onsite"
        if remote is False
        else None
    )

    titles = [t for f in roles for t in _split_roles(f)]
    named = [t for t in titles if ROLE_NOUN.search(t) or not GENERIC.search(t)]
    found = (
        [(t, _link_near(raw, t)) for t in named] or _body_roles(raw) or [(t, None) for t in titles]
    )
    if not found:
        return []
    hn_url = COMMENT.format(id=cid)
    default = _careers(links) or hn_url
    jobs, ids = [], set()
    for title, link in found:
        # Keyed on the title, not its place in the post: an edit that adds or reorders roles keeps the ids.
        nid = base = f"{cid}-{re.sub(r'[^a-z0-9]+', '-', title.lower()).strip('-')[:60] or 'role'}"
        n = 1
        while nid in ids:
            n += 1
            nid = f"{base}-{n}"
        ids.add(nid)
        jobs.append(
            _job(
                native_id=nid,
                url=link or default,
                title=title,
                company=company,
                location="; ".join(places) or None,
                remote=remote,
                workplace=workplace,
                description=f"{text}\n\n(Hacker News post: {hn_url})",
                posted_at=c.get("created_at"),
                links=ats,
            )
        )
    return jobs


def _links(raw: str) -> list[str]:
    out = []
    for h in re.findall(r'href="([^"]+)"', raw):
        u = html.unescape(h).strip()
        if u.startswith(("http://", "https://")) and u not in out:
            out.append(u)
    return out


def _text(p: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", p)).strip()


def _split_outside_parens(text: str, seps: str) -> list[str]:
    depth, cur, out = 0, "", []
    for ch in text:
        depth += ch == "("
        depth -= ch == ")" and depth > 0
        if depth == 0 and ch in seps:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    return out + [cur]


def _header(raw: str) -> list[str] | None:
    """The header's fields: the first of the first three paragraphs with a "|" (an "UPDATE: ..." line
    can come first), else the first paragraph split on " - " when that gives 3+ fields."""
    paras = [t for t in (_text(p) for p in re.split(r"<p>|\n", raw)) if t][:3]
    line = next((p for p in paras if "|" in p), None)
    if line is not None:
        parts = _split_outside_parens(line, "|")
    elif paras and (
        (n := len(parts := re.split(r"\s[-–—]\s", paras[0]))) >= 3
        or (n == 2 and len(parts[0].split()) <= 3)
    ):
        pass  # "UNICEF - REMOTE backend dev - ...", "DuckDuckGo - we are looking for ..." (roles then come from the body)
    else:
        return None
    fields = []
    for i, f in enumerate(parts):
        f = f.strip(" \t*_")
        # a header run into the post's first sentence ("Full-Time MixRank processes ...")
        if len(f) > 90:
            cut = re.split(r"(?<=[a-z0-9)])\s+(?=[A-Z][a-z]+ [a-z]+ [a-z])|\.\s", f)[0]
            # a long list of roles stays
            f = cut if len(cut) <= 90 or "," in cut else (f if i == 0 else "")
        if f:
            fields.append(f)
    return fields if len(fields) >= 2 else None


def _company(fields: list[str]) -> tuple[str | None, list[str]]:
    """(company, the other fields). "MixRank (YC S11)" → "MixRank". "Cologne, Germany | UMH | ..." → "UMH".
    "Backed by Sequoia, Peregrine is the ... platform" → "Peregrine"."""
    first, rest = fields[0], fields[1:]
    if (
        (PLACE.search(first) or US_STATE.search(first))
        and rest
        and not (
            _role_field(rest[0])
            or PLACE.search(rest[0])
            or REMOTE.search(rest[0])
            or ONSITE.search(rest[0])
        )
    ):
        first, rest = rest[0], [first] + rest[1:]
    name = re.sub(r"\s*\([^)]*\)?", "", first)
    name = re.sub(r"https?://\S+", "", name).strip(" -–—:,")
    name = re.sub(r"\s+(is|are) hiring\b.*$", "", name, flags=re.I).strip()
    if len(name) > 60 and (m := COMPANY_IN_SENTENCE.search(name)):
        name = m.group(1)
    return (name if 1 < len(name) <= 60 else None), rest


def _role_field(f: str) -> bool:
    # "Junior SWE ($300k + equity)": the pay in brackets doesn't make it a pay field
    f = re.sub(r"\([^)]*\)", "", f)
    pieces = re.split(r"[,;]", f)
    if (
        NOT_ROLE.search(f)
        or max(len(p.split()) for p in pieces) > 8
        or (f.strip().endswith(".") and len(f.split()) > 4)
    ):
        return False
    return bool(
        ROLE_NOUN.search(f) or GENERIC.search(f) or (ROLE_ADJ.search(f) and len(f.split()) <= 3)
    )


def _split_roles(field: str) -> list[str]:
    """ "Technical CSMs, SRE, Product Manager" → three roles. "Backend / Frontend Engineer" → "Backend
    Engineer", "Frontend Engineer". Kept whole: "Senior / Lead Backend Engineer", "Software Engineer, Full
    Stack", "Engineers – Full-Stack, Data, Infra" (a piece that names no role is a qualifier, not a role)."""
    field = re.sub(r"\s+", " ", field).strip(" .")
    pieces = [
        q for p in _split_outside_parens(field, ",;&+") for q in re.split(r"\s+(?:and|or)\s+", p)
    ]
    pieces = [p.strip(" .-–") for p in pieces if p.strip(" .-–")]
    out = []
    for p in (_split(pieces) if len(pieces) > 1 else None) or [field]:
        sub = [s.strip() for s in _split_outside_parens(p, "/") if s.strip()]
        out += (_split(sub) if len(sub) > 1 else None) or [p]
    return [LEAD_IN.sub("", t) for t in out]


def _split(pieces: list[str]) -> list[str] | None:
    """The pieces as separate roles, or None when they are one role with qualifiers."""
    last = ROLE_NOUN.search(pieces[-1])
    if not last:
        return None
    noun = pieces[-1][last.start() :]
    out = []
    for p in pieces[:-1]:
        if ROLE_NOUN.search(p):
            out.append(p)
        elif ROLE_ADJ.fullmatch(p) or all(ROLE_ADJ.fullmatch(w) for w in p.split()):
            # "Backend / Frontend Engineer" ("Founding Commercial Hire" is no role)
            out.append(f"{p} {noun}")
        else:
            return None
    return out + [pieces[-1]]


def _link_near(raw: str, title: str) -> str | None:
    """A link on the title's own line in the body ("Backend Engineer: https://...")."""
    for p in re.split(r"<p>|\n", raw)[1:]:
        if title.lower() in _text(p).lower() and len(_text(p)) <= len(title) + 160:
            links = _links(p)
            if links:
                return links[0]
    return None


def _body_roles(raw: str) -> list[tuple[str, str | None]]:
    """Short title lines in the body: "- Senior Backend Engineer: https://...", "Founding Engineer (Remote)"."""
    out, seen = [], set()
    for p in re.split(r"<p>|\n", raw)[1:]:
        line = _text(p)
        if not line or len(line) > 220:
            continue
        bulleted = bool(BULLET.match(line))
        line = BULLET.sub("", line)
        title = re.split(r":\s|\s[-–—|]\s|\s\(|https?://|,\s", LEAD_IN.sub("", line))[0].strip(
            " *_:."
        )
        if (
            not 1 <= len(title.split()) <= 8
            or not ROLE_NOUN.search(title)
            or SENTENCE_START.match(title)
        ):
            continue
        if not title[:1].isupper() or title.lower() in seen:
            continue
        if not (bulleted or len(line) < 100 or "http" in line):
            continue
        seen.add(title.lower())
        links = _links(p)
        out.append((title, links[0] if links else None))
        if len(out) >= MAX_BODY_ROLES:
            break
    return out


def _careers(links: list[str]) -> str | None:
    return next((u for u in links if CAREERS.search(u) and not NOT_CAREERS.search(u)), None)

"""Funding news: US/UK startups that just raised, read daily from free feeds.

Kept after a validation run: StrictlyVC (its beehiiv RSS carries the
whole newsletter), AlleyWatch (daily NYC funding report + weekly US report) and Tech Funding News.
Each feed is split by its own structure into one deal per piece (a newsletter paragraph, a report
block, a feed item); regex reads most of them and `needs_llm` marks the rest for Qwen.

A deal is not a lead: jobsearch/leads/funding.py dedupes, matches, finds the website and asks the
panel. Leads that get in have source "funding"; `FundingSource.detail` reads their open jobs."""

import email.utils
import html
import json
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from ...timeutil import now_utc
from .. import ats
from ..store import lead, replace_jobs

log = logging.getLogger(__name__)

FEEDS = {
    "strictlyvc": "https://rss.beehiiv.com/feeds/BfSxBgXtTy.xml",
    "alleywatch": "https://www.alleywatch.com/feed/",
    "tfn": "https://techfundingnews.com/feed/",
}
CONTENT = "{http://purl.org/rss/1.0/modules/content/}encoded"
# not "new funds"
STRICTLYVC_SECTIONS = (
    "massive-fundings",
    "big-but-not-crazy-big-fundings",
    "smaller-fundings",
)

US = re.compile(
    r"\b(?:CA|NY|TX|MA|WA|CO|FL|IL|GA|NC|VA|UT|PA|OH|MI|MN|AZ|OR|NJ|DE|MD|TN|DC|CT|RI|NH|WI|MO|KY|SC|NV|NM)\b|"
    r"San Francisco|New York|NYC|Brooklyn|Manhattan|Boston|Austin|Seattle|Los Angeles|Palo Alto|Miami|Chicago|Denver|"
    r"Atlanta|Silicon Valley|Bay Area|U\.S\.|United States|Mountain View|Menlo Park|Cambridge, MA|Pittsburgh|"
    r"Washington|Oakland|San Diego|Dallas|Salt Lake|Houston|Phoenix|Portland|Philadelphia|Nashville|Detroit|"
    r"Minneapolis|San Jose|Berkeley|Santa Monica|Redwood City|Irvine|Raleigh|Durham|Texas|California|Florida|"
    r"\bUS\b|\bUSA\b|America|Delaware|Massachusetts|Colorado|Georgia|Virginia|Utah|Arizona|Oregon|Michigan|"
    r"Ohio|Illinois|Minnesota|Tennessee|Maryland|Connecticut|New Jersey|North Carolina|Wisconsin|Missouri|Nevada"
)
UK = re.compile(
    r"London|U\.K\.|\bUK\b|United Kingdom|Britain|British|Manchester|Edinburgh|Oxford|Cambridge, (?:UK|U\.K\.|England)|"
    r"Bristol|Scotland|Glasgow|Belfast|Leeds|Birmingham|England"
)
ELSEWHERE = re.compile(
    r"\b(?:India|Bengaluru|Bangalore|Mumbai|Delhi|Israel|Tel Aviv|Germany|Berlin|Munich|France|Paris|"
    r"Netherlands|Amsterdam|Spain|Madrid|Barcelona|Sweden|Stockholm|Denmark|Copenhagen|Finland|Helsinki|"
    r"Switzerland|Zurich|Ireland|Dublin|Singapore|Japan|Tokyo|China|Brazil|Canada|Toronto|Vancouver|"
    r"Australia|Sydney|Nigeria|Kenya|Egypt|Dubai|UAE|Saudi|Belgium|Italy|Poland|Estonia|Portugal|Lisbon)\b"
)
AMOUNT = re.compile(r"([$€£])\s?(\d[\d,]*(?:\.\d+)?)\s?(billion|million|bn|mn|[mbk])?\b", re.I)
ROUND = re.compile(r"\b(pre-seed|seed|series [a-h]\+?|growth|bridge|extension)\b", re.I)
NOT_A_RAISE = re.compile(
    r"\b(?:acquir\w*|in talks|reportedly|is said to|seeks?|seeking|new fund|closes? (?:a |its )?fund|"
    r"fund (?:i|ii|iii|iv|v)\b|ipo)\b",
    re.I,
)


@dataclass
class Deal:
    source: str
    url: str  # the article (or report) it came from
    name: str | None
    published: str  # ISO date
    text: str  # the deal's own sentence(s), plain text
    amount: str | None = None  # as written: "$22 million"
    amount_usd: float | None = None
    round: str | None = None  # "Seed", "Series A", ...
    country: str | None = None  # US | UK | other | None (unknown)
    location: str | None = None
    company_url: str | None = (
        None  # a link the source gives for the company (its site, or a page that has it)
    )
    investors: list = field(default_factory=list)
    lead_text: str | None = None  # what follows "led by"
    founders: list = field(default_factory=list)
    needs_llm: bool = False  # regex couldn't read the name

    def as_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


def strip(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def clean_url(u: str) -> str:
    """Drops utm_* tracking from a link."""
    p = urlparse(html.unescape(u or ""))
    q = [
        (k, v)
        for k, v in parse_qsl(p.query, keep_blank_values=True)
        if not k.lower().startswith("utm_")
    ]
    return urlunparse(p._replace(query=urlencode(q)))


def iso(pub: str) -> str:
    """ISO date of a feed date; "" when it can't be read (the raw string passed every
    `since` check and broke the money line), so the item is left out."""
    try:
        return email.utils.parsedate_to_datetime(pub).date().isoformat()
    except (TypeError, ValueError, IndexError):
        return pub[:10] if re.match(r"\d{4}-\d{2}-\d{2}", pub or "") else ""


def items(xml_text: str) -> list[dict]:
    root = ET.fromstring(xml_text.encode() if isinstance(xml_text, str) else xml_text)
    out = []
    for it in root.iter("item"):
        g = lambda k, it=it: (it.findtext(k) or "").strip()
        out.append(
            {
                "title": g("title"),
                "link": g("link"),
                "date": iso(g("pubDate")),
                "desc": g("description"),
                "content": it.findtext(CONTENT) or "",
                "cats": [c.text or "" for c in it.findall("category")],
            }
        )
    return out


FX = {"$": 1.0, "€": 1.08, "£": 1.27}


RAISE_VERB = re.compile(
    r"\b(?:rais(?:ed|es|ing)|secur(?:ed|es)|land(?:ed|s)|bag(?:ged|s)|clos(?:ed|es)|clinch\w*|"
    r"nab(?:bed|s)|picks? up|picked up|announc(?:ed|es)|gets|got)\b",
    re.I,
)


ASIDE = re.compile(r",\s*(?:which|who|that|after|having)\b[^,]{0,160},|\((?:[^()]{0,160})\)", re.I)


def main_clause(text: str) -> str:
    """Asides like ", which raised a seed round last year," removed: the round just raised is in the
    main clause. Same length, so positions still line up."""
    return ASIDE.sub(lambda m: " " * len(m.group(0)), text or "")


def _near_raise(text: str, matches: list):
    """The match nearest after the first "raised"-type verb (the round just raised, not an earlier one
    mentioned in passing), else the first."""
    if not matches:
        return None
    v = RAISE_VERB.search(text or "")
    after = [m for m in matches if v and m.start() >= v.start()]
    return min(after, key=lambda m: m.start() - v.start()) if after else matches[0]


def _usd(m, fx) -> float | None:
    n = float(m.group(2).replace(",", ""))
    unit = (m.group(3) or "").lower()
    n *= {"billion": 1e9, "bn": 1e9, "b": 1e9, "million": 1e6, "mn": 1e6, "m": 1e6, "k": 1e3}.get(
        unit, 1
    )
    # "$20/month" is not a round
    return round(n * (fx or FX).get(m.group(1), 1.0)) if n >= 1000 else None


def money(text: str, fx: dict | None = None) -> tuple[str | None, float | None]:
    text = main_clause(text)
    ms = [m for m in AMOUNT.finditer(text) if _usd(m, fx)]
    m = _near_raise(text, ms)
    return (m.group(0).strip(), _usd(m, fx)) if m else (None, None)


GROWTH_ROUND = re.compile(r"\bgrowth (?:round|equity|funding|investment)\b", re.I)


def round_of(text: str) -> str | None:
    clean = main_clause(text)
    ms = [m for m in ROUND.finditer(clean) if m.group(1).lower() != "growth"]
    m = _near_raise(clean, ms) or _near_raise(
        text, [m for m in ROUND.finditer(text or "") if m.group(1).lower() != "growth"]
    )
    if m:
        r = m.group(1).lower()
        return "Pre-seed" if r == "pre-seed" else r.title()
    return "Growth" if GROWTH_ROUND.search(text or "") else None  # "growth" alone is just a word


def country_of(text: str) -> str | None:
    """US / UK from the place words in `text`; "other" when only another country is named; None when unknown."""
    t = text or ""
    uk, us, other = UK.search(t), US.search(t), ELSEWHERE.search(t)
    hits = [(m.start(), c) for m, c in ((uk, "UK"), (us, "US"), (other, "other")) if m]
    return min(hits)[1] if hits else None  # the first place named is the company's, usually


LOCATION = re.compile(
    r"\b(?:an?|the) (?:[\w-]+-old |newly (?:founded|formed) |stealth )?((?:[A-Z][\w.]+ ?){1,3}(?:, [A-Z]{2,})?)"
    r"[- ](?:based )?(?:startup|company|outfit|firm)|\bbased in ((?:[A-Z][\w.]+ ?){1,3}(?:, [A-Z]{2,})?)"
)


def location_of(text: str) -> str | None:
    m = LOCATION.search(text or "")
    return (m.group(1) or m.group(2)).strip(" ,") if m else None


def led_by(text: str) -> str | None:
    m = re.search(r"\b(?:co-)?led by (.+?)(?:,? with |, and |\.(?:\s|$)|;)", text or "")
    return m.group(1).strip() if m else None


# ---- StrictlyVC ------------------------------------------------------------------------------
def parse_strictlyvc(xml_text: str, since: str = "") -> list[Deal]:
    deals = []
    for it in items(xml_text):
        if it["date"] < since:
            continue
        c = it["content"]
        for sec in STRICTLYVC_SECTIONS:
            i = c.find(f'id="{sec}"')
            if i < 0:
                continue
            j = c.find("<h2", i + 10)
            body = c[i : j if j > 0 else len(c)]
            for p in re.findall(r'<p class="paragraph"[^>]*>(.*?)</p>', body, re.S):
                bold = [strip(b) for b in re.findall(r"<b>(.*?)</b>", p, re.S)]
                t = strip(p)
                t = re.sub(r"\s*More here\.?$", "", t).strip()
                if not bold or not t.startswith(bold[0]) or NOT_A_RAISE.search(t[:300]):
                    continue
                links = [clean_url(l) for l in re.findall(r'href="([^"]+)"', p)]
                amount, usd = money(t)
                head = t[:300]
                deals.append(
                    Deal(
                        "strictlyvc",
                        links[0] if links else it["link"],
                        bold[0],
                        it["date"],
                        t,
                        amount,
                        usd,
                        round_of(t),
                        country_of(head),
                        location_of(head),
                        links[0] if links else None,
                        bold[1:],
                        led_by(t),
                    )
                )
    return deals


# ---- AlleyWatch ------------------------------------------------------------------------------
def _founders(t: str) -> list[str]:
    m = re.search(r"Founded by (.+?) in (?:19|20)\d\d", t)
    if not m:
        return []
    return [n.strip() for n in re.split(r",\s*(?:and\s+)?|\s+and\s+", m.group(1)) if n.strip()]


# newsletter boxes
ALLEY_SIGNUP = re.compile(r"\bsign(?:ing)? up\b|\bsubscribe\b|join thousands|hottest list", re.I)


def _alley_deal(it: dict, head_html: str, body_html: str, kind: str) -> Deal | None:
    name, _, amt = strip(head_html).partition(" – ")
    if not amt:
        name, _, amt = strip(head_html).partition(" - ")
    t = strip(body_html)
    if not name or NOT_A_RAISE.search(t[:300]) or ALLEY_SIGNUP.search(name + " " + t[:200]):
        return None
    amount, usd = money(amt) if amt else money(t)
    # The company page (some written www.funding..., which doesn't resolve), else the first link that isn't
    # AlleyWatch's own (tag pages and the newsletter aren't the company).
    link = re.search(
        r'href="https?://(?:www\.)?(funding\.alleywatch\.com/companies/[^"]+)"', body_html
    )
    if link:
        link_url = "https://" + link.group(1)
    else:
        link_url = next(
            (
                l
                for l in re.findall(r'href="(https?://[^"]+)"', body_html)
                if "alleywatch.com" not in (urlparse(html.unescape(l)).hostname or "")
            ),
            None,
        )
    tag = re.search(r"aw-industry-tag[^>]*>(.*?)<", body_html)
    text = (f"[{strip(tag.group(1))}] " if tag else "") + t
    return Deal(
        "alleywatch",
        it["link"],
        name.strip(),
        it["date"],
        text,
        amount or amt.strip() or None,
        usd,
        round_of(t),
        "US",
        "New York" if kind == "daily" else location_of(t),
        clean_url(link_url) if link_url else None,
        [strip(s) for s in re.findall(r"<strong>(.*?)</strong>", body_html, re.S)][1:],
        led_by(t),
        _founders(t),
    )


def parse_alleywatch(xml_text: str, since: str = "") -> list[Deal]:
    deals = []
    for it in items(xml_text):
        if it["date"] < since:
            continue
        c = it["content"]
        if "Daily Funding Report" in it["title"]:
            for blk in re.findall(r'<div class="funding-item".*?</div>', c, re.S):
                h = re.search(r"<h3[^>]*>(.*?)</h3>(.*)", blk, re.S)
                if h and (d := _alley_deal(it, h.group(1), h.group(2), "daily")):
                    deals.append(d)
        elif "Weekly Notable" in it["title"] or "Funding Report" in it["title"]:
            for part in re.split(r"<h3[^>]*>", c)[1:]:
                head, _, rest = part.partition("</h3>")
                if d := _alley_deal(it, head, rest, "weekly"):
                    deals.append(d)
    return deals


# ---- Tech Funding News -----------------------------------------------------------------------
TFN_NAME = re.compile(
    r"(?:^|’s |'s |: )([A-Z][\w.&\- ]{1,40}?) (?:raises|lands|bags|secures|hits|scoops|closes|nabs|gets|picks up)"
)
TFN_BACKED = re.compile(
    r"(?:backs?|leads?|co-leads?)\s+(?:[$€£][\d.]+[MBK]?\s+(?:for|round for|Series \w+ (?:in|for))\s+)?"
    r"([A-Z][\w.&\-]*(?: [A-Z][\w.&\-]*){0,3}?)(?:’s|'s| to |$)"
)
NOT_COMPANY_HOSTS = re.compile(
    r"techfundingnews|linkedin|twitter|(?:^|\.)x\.com$|facebook|instagram|youtube|google|crunchbase|wikipedia|apple\.com|"
    r"wp\.com|wordpress|gravatar|doubleclick|(?:^|\.)t\.co$|bit\.ly|substack|medium\.com|prnewswire|businesswire|globenewswire|"
    r"techcrunch|reuters|bloomberg|forbes|sifted|tech\.eu|eu-startups|yahoo|beehiiv"
)


def first_company_link(html_text: str) -> str | None:
    for l in re.findall(r'href="(https?://[^"]+)"', html_text or ""):
        host = (urlparse(html.unescape(l)).hostname or "").removeprefix("www.")
        if host and not NOT_COMPANY_HOSTS.search(host):
            return clean_url(l)
    return None


def parse_tfn(xml_text: str, since: str = "") -> list[Deal]:
    deals = []
    for it in items(xml_text):
        cats = " ".join(it["cats"])
        if it["date"] < since or "Funding News" not in cats or "Sponsored" in cats:
            continue
        title, body = it["title"], strip(it["content"] or it["desc"])
        if NOT_A_RAISE.search(title):
            continue
        m = TFN_NAME.search(title) or TFN_BACKED.search(title)
        name = m.group(1).strip() if m else None
        country = (
            "US"
            if "US Tech News" in cats
            else "UK"
            if "UK Tech News" in cats
            else country_of(title + " " + body[:600])
        )
        amount, usd = money(title) if money(title)[0] else money(body[:600])
        text = f"{title}. {body[:1500]}"
        deals.append(
            Deal(
                "tfn",
                it["link"],
                name,
                it["date"],
                text,
                amount,
                usd,
                round_of(title) or round_of(body[:600]),
                country,
                location_of(title + ". " + body[:400]),
                first_company_link(it["content"]),
                [],
                led_by(body[:800]),
                [],
                needs_llm=not name,
            )
        )
    return deals


PARSERS = {"strictlyvc": parse_strictlyvc, "alleywatch": parse_alleywatch, "tfn": parse_tfn}


def fetch_all(web, since: str, feeds: dict | None = None, pages: int = 3) -> list[Deal]:
    """Every feed's deals published on or after `since`. A feed that fails is logged and skipped.
    Feeds with short pages (TFN, AlleyWatch: 10 items) are read a few pages back."""
    deals: list[Deal] = []
    for name, url in (feeds or FEEDS).items():
        got = 0
        for page in range(1, (pages if name != "strictlyvc" else 1) + 1):
            u = url if page == 1 else f"{url}?paged={page}"
            try:
                r = web.raw(u)
                if r.status_code != 200:
                    log.warning("funding feed %s: HTTP %s", u, r.status_code)
                    break
                found = PARSERS[name](r.text, since)
            except Exception:
                log.exception("funding feed %s failed", u)
                break
            deals += found
            got += len(found)
            try:
                oldest = min(i["date"] for i in items(r.text))
            except (ValueError, ET.ParseError):
                break
            if oldest < since:
                break
        log.info("funding feed %s: %d deals since %s", name, got, since)
    return deals


class FundingSource:
    """The `source` of leads the panel let in. `detail` reads the company's open jobs from its job
    board (Ashby, Greenhouse, Lever, Workable, YC; jobsearch/leads/ats.py)."""

    name = "funding"

    def __init__(self, web):
        self.web = web

    def companies(self) -> list:
        return []  # deals come in through jobsearch/leads/funding.py, not the list fetch

    def detail(self, conn, lead_id: int) -> None:
        co = lead(conn, lead_id)
        jobs, board = [], None
        if co.get("website"):
            try:
                board, jobs = ats.find_jobs(self.web, co["website"], co["name"])
            except Exception:
                log.exception("job board lookup failed for %s", co["name"])
        if jobs:
            replace_jobs(conn, lead_id, jobs)
        links = co.get("links") or {}
        if board:
            links["jobs"] = board
        conn.execute(
            "UPDATE leads SET links = ?, is_hiring = ?, detail_at = ?, "
            "status = CASE status WHEN 'new' THEN 'detailed' ELSE status END WHERE id = ?",
            (json.dumps(links), int(bool(jobs)), now_utc(), lead_id),
        )

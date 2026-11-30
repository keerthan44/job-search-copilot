"""Funding news into leads. Runs inside the nightly leads run,
right after the YC fetch, with no daily cap.

  feeds -> deals (sources/funding.py) -> funding_rounds rows (deduped per feed item)
  per company (name_key), not yet decided:
    an existing lead with the same domain or name -> attach the round to it (no new lead)
    not US/UK -> skipped
    website: the source's company link, yc-oss, else a search (never a guess from the name)
    tags (code): YC / major
    facts (chunked Qwen reads of the site) -> panel of four Qwen judges -> add / reject / unsure
  unsure -> Sonnet breaks the tie; while Sonnet can't, they wait for the next run
  add -> a lead with source "funding": the usual enrich, score and Sonnet rank follow."""

import json
import logging
import re
from datetime import UTC, date, datetime, timedelta
from urllib.parse import urlparse

from ..timeutil import now_utc
from . import chunks, panel
from .contacts import site_pages
from .sources import funding as feeds
from .store import CompanyRecord, domain_of, upsert_company, upsert_person
from .web import Blocked

log = logging.getLogger(__name__)

YC_ALL = "https://yc-oss.github.io/api/companies/all.json"
LOOKBACK_DAYS = 3  # each run reads this far back (rows already seen are skipped)
FIRST_LOOKBACK_DAYS = 7
NO_SITE_RETRY_DAYS = (
    7  # a company with no website found is looked for again on later runs, this long
)
MAX_TRIES = 3  # Qwen failures before a company is left alone
TIER1 = [
    "Sequoia",
    "Andreessen",
    "a16z",
    "Accel",
    "Benchmark",
    "Founders Fund",
    "Greylock",
    "Kleiner",
    "Lightspeed",
    "Index Ventures",
    "General Catalyst",
    "Thrive",
    "Khosla",
    "Insight Partners",
    "ICONIQ",
    "Coatue",
    "Greenoaks",
    "GV",
    "Google Ventures",
    "NEA",
    "New Enterprise Associates",
    "Bessemer",
    "Redpoint",
    "Felicis",
    "Balderton",
    "Atomico",
]
LATE = re.compile(r"Series [B-H]", re.I)
SUFFIX = re.compile(
    r"\b(?:inc|llc|ltd|limited|corp|corporation|co|technologies|technology|labs|hq|plc|gmbh)\b\.?",
    re.I,
)


def name_key(name: str | None) -> str:
    n = chunks.norm(name or "")
    n = SUFFIX.sub(" ", n)
    n = re.sub(r"\.(?:ai|io|com|co|dev|app)\b", " ", n)
    return re.sub(r"[^a-z0-9]+", "", n)


# ---- tags ----------------------------------------------------------------------------------------
class YCIndex:
    """yc-oss's full company list (rebuilt daily), by website domain and by normalised name."""

    def __init__(self, companies: list[dict]):
        self.by_domain, self.by_name = {}, {}
        for c in companies:
            if d := domain_of(c.get("website")):
                self.by_domain[d] = c
            if k := name_key(c.get("name")):
                self.by_name.setdefault(k, c)

    @classmethod
    def fetch(cls, web) -> "YCIndex":
        try:
            r = web.raw(YC_ALL, accept_json=True)
            r.raise_for_status()
            return cls(r.json())
        except Exception as e:
            log.warning("yc-oss full list unavailable (%s): YC tags from the news text only", e)
            return cls([])


def tags(
    deals: list[feeds.Deal],
    domain: str | None,
    yc: YCIndex,
    tier1: list[str] = TIER1,
    major_usd: float = 50e6,
) -> dict:
    """{yc, major, why, yc_company}. YC (a name match alone was wrong 9 times in ~20):
    the domain is a YC company's, or the text says "(YC W25)" / "YC-backed", or the exact name is YC's
    and the text names Y Combinator. Major: Series B or later, >= $50M, or a tier-1 lead."""
    text = " ".join(d.text for d in deals)
    why, ycc = [], None
    if domain and domain in yc.by_domain:
        ycc = yc.by_domain[domain]
        why.append(f"YC {ycc.get('batch') or ''} (domain)".replace("  ", " "))
    elif re.search(r"\(YC [WSFX]\d{2}\)|\bYC[- ]backed\b|\bYC \w+ \d{4} batch", text):
        why.append("YC (named in the news)")
    elif (k := name_key(deals[0].name)) in yc.by_name and "Y Combinator" in text:
        ycc = yc.by_name[k]
        why.append(
            f"YC {ycc.get('batch') or ''} (name + Y Combinator in the news)".replace("  ", " ")
        )
    is_yc = bool(why)
    rounds = [d.round or "" for d in deals]
    usd = max([d.amount_usd or 0 for d in deals] or [0])
    leads_txt = " ".join(d.lead_text or "" for d in deals)
    major = []
    if any(LATE.search(r) for r in rounds):
        major.append(next(r for r in rounds if LATE.search(r)))
    if usd >= major_usd:
        major.append(f"${usd / 1e6:.0f}M")
    if t := next((t for t in tier1 if re.search(rf"\b{re.escape(t)}\b", leads_txt)), None):
        major.append(f"led by {t}")
    return {"yc": is_yc, "major": bool(major), "why": "; ".join(why + major), "yc_company": ycc}


# ---- website -------------------------------------------------------------------------------------
NEWS_HOSTS = feeds.NOT_COMPANY_HOSTS


def _tokens(name: str) -> list[str]:
    t = [
        w
        for w in re.sub(r"[^a-z0-9 ]", " ", (name or "").lower()).split()
        if w
        not in {
            "inc",
            "ai",
            "labs",
            "the",
            "technologies",
            "health",
            "corp",
            "systems",
            "hq",
            "app",
        }
    ]
    return t or [re.sub(r"[^a-z0-9]", "", (name or "").lower())]


def host_matches(name: str, host: str) -> bool:
    """The site's host looks like the company's name: contains it, or is very close to it (spkeasy.com for
    Speakeasy). Short names (3 letters or fewer) must match the host's name exactly
    ("Ro" matched rocketlawyer.com)."""
    from difflib import SequenceMatcher

    base = re.sub(r"[^a-z0-9]", "", (host or "").removeprefix("www.").split(".")[0])
    toks = _tokens(name)
    key, first = "".join(toks), toks[0]
    if not base or not key:
        return False
    if len(key) <= 3:
        return base in (key, f"get{key}", f"{key}hq", f"{key}ai", f"try{key}")
    if key in base or (len(first) >= 4 and first in base) or (len(base) >= 5 and base in key):
        return True
    return SequenceMatcher(None, base, key).ratio() >= 0.8


MEDIA_HOSTS = re.compile(
    r"cdn|website-files|cloudfront|amazonaws|googleusercontent|imgix|cloudinary|wp\.com|gravatar"
)


def _alleywatch_site(web, url: str, name: str = "") -> str | None:
    """funding.alleywatch.com company pages carry the company's site in their JSON-LD "url". Logos,
    images and social links in the same JSON are skipped; one that looks like the
    name wins, else the first plain site."""
    r = web.raw(url)
    if r.status_code != 200:
        return None
    sites = []
    for m in re.finditer(r'"url"\s*:\s*"(https?://[^"]+)"', r.text):
        u = m.group(1).replace("\\/", "/")
        host = (urlparse(u).hostname or "").removeprefix("www.")
        if (
            not host
            or "alleywatch" in host
            or NEWS_HOSTS.search(host)
            or MEDIA_HOSTS.search(host)
            or re.search(r"\.(?:png|jpe?g|gif|svg|webp|ico)(?:$|\?)", u, re.I)
        ):
            continue
        sites.append(u)
    named = next(
        (u for u in sites if name and host_matches(name, urlparse(u).hostname or "")), None
    )
    return named or (sites[0] if sites else None)


def _from_article(web, url: str, name: str) -> str | None:
    """The first link in an article whose host looks like the company's name."""
    try:
        page = web.page(url)
    except Blocked:
        return None
    for _, href in page["links"]:
        host = (urlparse(href).hostname or "").removeprefix("www.")
        if host and not NEWS_HOSTS.search(host) and host_matches(name, host):
            return f"https://{host}"
    return None


def find_website(
    web, deals: list[feeds.Deal], yc: YCIndex
) -> tuple[str | None, str | None, list[str]]:
    """(website, how, other candidates). Candidates from a search are only candidates: the panel's
    Identity judge must confirm the site is the company."""
    name = deals[0].name or ""
    for d in deals:
        u = d.company_url
        if not u:
            continue
        # www. doesn't resolve
        u = u.replace("://www.funding.alleywatch.com", "://funding.alleywatch.com")
        host = (urlparse(u).hostname or "").removeprefix("www.")
        try:
            if "funding.alleywatch.com" in host:
                if site := _alleywatch_site(web, u, name):
                    return site, "AlleyWatch company page", []
            elif host and not NEWS_HOSTS.search(host) and host_matches(name, host):
                return f"https://{host}", f"{d.source} link", []
        except Exception as e:
            log.info("website from %s for %s failed: %s", u, name, e)
    k = name_key(name)
    text = " ".join(d.text for d in deals)
    if k in yc.by_name and "Y Combinator" in text and yc.by_name[k].get("website"):
        return yc.by_name[k]["website"], "yc-oss (name + Y Combinator in the news)", []
    for d in deals:  # the article itself (press releases link the company)
        if (
            d.source in ("strictlyvc", "tfn")
            and d.url
            and not d.url.startswith("https://techfundingnews.com")
        ):
            try:
                if site := _from_article(web, d.url, name):
                    return site, "link in the article", []
            except Exception as e:
                log.info("article %s unreadable: %s", d.url, e)
    loc = next((d.location for d in deals if d.location), "")
    cands = []
    person = next((d.founders[0] for d in deals if d.source == "form_d" and d.founders), "")
    # Form D: no link, but its people
    query = f'"{name}" {loc} {person}' if person else f'"{name}" {loc} startup'
    for r in web.search(query.strip(), 8, strict=True):  # SearchDown → transient: not "no website"
        host = (urlparse(r["url"]).hostname or "").removeprefix("www.")
        if (
            host
            and not NEWS_HOSTS.search(host)
            and host_matches(name, host)
            and f"https://{host}" not in cands
        ):
            cands.append(f"https://{host}")
    if cands:
        return cands[0], "search (to be confirmed by the panel)", cands[1:3]
    return None, None, []


NAME_SUFFIX = {"jr", "sr", "ii", "iii", "iv", "v", "phd", "md", "esq"}


def _last_name(full: str) -> str | None:
    parts = [w for w in re.sub(r"[.,]", " ", full).split() if w.lower() not in NAME_SUFFIX]
    return parts[-1] if parts and len(parts[-1]) >= 3 else None


def form_d_site_ok(deals: list[feeds.Deal], pages: list[dict]) -> bool:
    """A Form D company has no link to its site, so a site found by search counts only when it names one
    of the filing's executives (full name, or last name), or names both the company and its city (a
    city alone is on half the web)."""
    text = chunks.norm(" ".join(p["text"] for p in pages))
    if not text:
        return False
    has = lambda w: (
        bool(w) and re.search(rf"(?<!\w){re.escape(chunks.norm(w))}(?!\w)", text) is not None
    )
    people = [n for d in deals for n in d.founders]
    if any(has(n) or has(_last_name(n) or "") for n in people):
        return True
    cities = [(d.location or "").split(",")[0] for d in deals if d.location]
    return any(has(c) for c in cities) and any(has(d.name or "") for d in deals)


def read_site(web, website: str) -> list[dict]:
    """Home page plus up to three about/team/careers pages (a careers page always among them when the
    site links one), as [{url, text}]."""
    try:
        home = web.page(website)
    except Blocked:
        return []
    if not home["status"] or home["status"] >= 400:
        return []
    pages = [home]
    links = site_pages(website, home["links"])
    careers = [u for u in links if re.search(r"career|jobs|join|hiring", u, re.I)][:1]
    for url in list(dict.fromkeys(careers + [u for u in links if u not in careers]))[:3]:
        try:
            p = web.page(url)
        except Blocked:
            continue
        if p["status"] and p["status"] < 400:
            pages.append(p)
    return [{"url": p["url"], "text": p["text"]} for p in pages]


# ---- storing -------------------------------------------------------------------------------------
def save_deals(conn, deals: list[feeds.Deal]) -> int:
    new = 0
    for d in deals:
        if not d.name:
            continue
        cur = conn.execute(
            "INSERT OR IGNORE INTO funding_rounds(source, url, name, name_key, published, amount, amount_usd, round, "
            "country, deal, first_seen) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                d.source,
                d.url,
                d.name,
                name_key(d.name),
                d.published,
                d.amount,
                d.amount_usd,
                d.round,
                d.country,
                d.as_json(),
                now_utc(),
            ),
        )
        new += cur.rowcount
    return new


def _deal(row) -> feeds.Deal:
    return feeds.Deal(**json.loads(row["deal"]))


def latest_round(deals: list[feeds.Deal]) -> dict:
    d = max(deals, key=lambda x: (x.published or "", x.amount_usd or 0))
    return {
        "amount": d.amount,
        "amount_usd": d.amount_usd,
        "round": d.round,
        "date": d.published,
        "url": d.url,
        "source": d.source,
    }


def existing_lead(conn, key: str, domain: str | None, by_name: bool = False) -> int | None:
    """The lead with this domain; by name only when `by_name` (the news names Y Combinator and the lead
    is a YC one): a name alone matched the wrong company about half the time."""
    if domain:
        row = conn.execute("SELECT id FROM leads WHERE domain = ?", (domain,)).fetchone()
        if row:
            return row["id"]
    if by_name:
        for row in conn.execute("SELECT id, name FROM leads WHERE source = 'yc'"):
            if name_key(row["name"]) == key:
                return row["id"]
    return None


def attach(conn, lead_id: int, deals: list[feeds.Deal], t: dict) -> None:
    """A round for a company already on the dashboard: its latest round, flags and news (the dossier
    changes, so it's scored and ranked again)."""
    row = conn.execute("SELECT last_round, news FROM leads WHERE id = ?", (lead_id,)).fetchone()
    new = latest_round(deals)
    old = json.loads(row["last_round"]) if row["last_round"] else None
    if not old or (new["date"] or "") >= (old.get("date") or ""):
        news = json.loads(row["news"]) if row["news"] else []
        if not any(n.get("url") == new["url"] for n in news):
            news.insert(
                0,
                {
                    "title": f"Raised {new['amount'] or ''} {new['round'] or ''}".strip(),
                    "url": new["url"],
                    "date": new["date"],
                },
            )
        conn.execute(
            "UPDATE leads SET last_round = ?, news = ?, major = MAX(major, ?), yc = MAX(yc, ?), updated_at = ? "
            "WHERE id = ?",
            (json.dumps(new), json.dumps(news), int(t["major"]), int(t["yc"]), now_utc(), lead_id),
        )


def add_lead(conn, deals: list[feeds.Deal], website: str, t: dict, site: dict | None) -> int:
    d0 = max(deals, key=lambda x: len(x.text))
    rnd = latest_round(deals)
    one_liner = (site or {}).get("what_they_do") or re.sub(
        rf"^{re.escape(d0.name or '')},?\s*", "", d0.text
    )[:200]
    rec = CompanyRecord(
        source="funding",
        source_key=domain_of(website) or name_key(d0.name),
        name=d0.name,
        website=website,
        source_url=rnd["url"],
        batch=None,
        batch_date=rnd["date"],
        one_liner=one_liner,
        description="\n\n".join(f"({d.source}) {d.text}" for d in deals)[:3000],
        location=next((d.location for d in deals if d.location), None)
        or (site or {}).get("location"),
        tags=[
            x
            for x in (rnd["round"], "Major" if t["major"] else None, "YC" if t["yc"] else None)
            if x
        ],
    )
    lead_id, _ = upsert_company(conn, rec)
    news = [
        {
            "title": f"Raised {rnd['amount'] or ''} {rnd['round'] or ''}".strip(),
            "url": rnd["url"],
            "date": rnd["date"],
        }
    ]
    conn.execute(
        "UPDATE leads SET yc = ?, major = ?, last_round = ?, news = ? WHERE id = ?",
        (int(t["yc"]), int(t["major"]), json.dumps(rnd), json.dumps(news), lead_id),
    )
    for d in deals:  # AlleyWatch names founders; a Form D names executive officers
        for f in d.founders:
            upsert_person(
                conn,
                lead_id,
                f,
                title="Executive officer (SEC Form D)" if d.source == "form_d" else "Founder",
            )
    return lead_id


# ---- the stage -----------------------------------------------------------------------------------
def _decide(conn, ids: list[int], decision: str, reason: str, **cols) -> None:
    sets = ", ".join(["decision = ?", "reason = ?", "decided_at = ?", *(f"{k} = ?" for k in cols)])
    conn.execute(
        f"UPDATE funding_rounds SET {sets} WHERE id IN ({','.join('?' * len(ids))})",
        (decision, reason, now_utc(), *cols.values(), *ids),
    )


def _country(rows) -> str | None:
    known = {r["country"] for r in rows if r["country"] in ("US", "UK")}
    return (
        next(iter(known))
        if len(known) == 1
        else ("other" if {r["country"] for r in rows} == {"other"} else None)
    )


def _pending(conn) -> list[list]:
    """Undecided rows (and no_site ones still within their retry window), one list per company.
    A company is its name_key plus its country ("Atlas" in Austin and "Atlas" in London
    are two companies); rows with no country join the name's only known-country group."""
    cut = (datetime.now(UTC) - timedelta(days=NO_SITE_RETRY_DAYS)).isoformat(timespec="seconds")
    conn.execute(
        "UPDATE funding_rounds SET decision = NULL WHERE decision = 'no_site' AND first_seen >= ?",
        (cut,),
    )
    by_name: dict[str, list] = {}
    for row in conn.execute(
        "SELECT * FROM funding_rounds WHERE decision IS NULL AND tries < ? AND name_key != '' "
        "ORDER BY published DESC, id",
        (MAX_TRIES,),
    ):
        by_name.setdefault(row["name_key"], []).append(row)
    groups = []
    for rows in by_name.values():
        by_c: dict = {}
        for r in rows:
            by_c.setdefault(
                r["country"] if r["country"] in ("US", "UK", "other") else None, []
            ).append(r)
        if None in by_c and len([c for c in by_c if c in ("US", "UK")]) == 1:
            by_c[next(c for c in by_c if c in ("US", "UK"))] += by_c.pop(None)
        groups += list(by_c.values())
    return groups


def earlier(conn, key: str, country: str | None):
    """The latest decided row for the same company (same name, same or unknown country), if any."""
    return conn.execute(
        "SELECT * FROM funding_rounds WHERE name_key = ? AND decision IN ('add', 'attached', 'reject', 'skipped', 'unsure') "
        "AND (? IS NULL OR country IS NULL OR country = ?) ORDER BY decided_at DESC, id DESC LIMIT 1",
        (key, country, country),
    ).fetchone()


def transient(e: BaseException) -> bool:
    """Ollama or the network briefly down: tried again next run without using up a try."""
    import httpx

    from ..llm import ollama_unavailable

    return ollama_unavailable(e) or isinstance(
        e, (httpx.TransportError, ConnectionError, TimeoutError)
    )


EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "is_funding_round": {
            "type": "boolean",
            "description": "true only when one startup raised money",
        },
        "company": {
            "type": "string",
            "description": "the startup that raised, written exactly as in the text",
        },
        "round": {"type": "string", "description": "Pre-seed, Seed, Series A..., or empty"},
    },
    "required": ["is_funding_round", "company", "round"],
}
EXTRACT_SYSTEM = """You read one funding-news item. Say which startup raised money, copying its name exactly as written.
Investors are not the startup. If the item is not about one startup raising (a fund closing, an acquisition,
a list of many deals, an opinion piece), set is_funding_round to false."""


def name_with_llm(llm, d: feeds.Deal) -> str | None:
    """Qwen reads the name when regex couldn't (about 30% of Tech Funding News titles). One deal per
    call; the name must be written in the item."""
    text = d.text[:3000]
    ans = llm.json(EXTRACT_SYSTEM, f"ITEM:\n{text}", EXTRACT_SCHEMA)
    name = (ans.get("company") or "").strip()
    if not ans.get("is_funding_round") or not chunks.quoted(name, text, min_len=2):
        return None
    if not d.round and (ans.get("round") or "").strip():
        d.round = feeds.round_of(ans["round"]) or d.round
    return name


def _since(conn, state: str, today_d: date) -> str:
    """Read back to the last good read (so days offline aren't lost), at least LOOKBACK_DAYS, at most 14."""
    from .. import db

    last = db.get_state(conn, state)
    back = (
        FIRST_LOOKBACK_DAYS
        if not last
        else max(LOOKBACK_DAYS, (today_d - date.fromisoformat(last)).days + 1)
    )
    return (today_d - timedelta(days=min(back, 14))).isoformat()


def collect_form_d(conn, web, cfg=None, today: str | None = None, beat=None) -> int:
    """Stage 2: SEC Form D filings that pass sources/form_d.py's filters. Returns new rows.
    Off with leads.form_d.enabled: false. When the SEC refuses every User-Agent it's logged and skipped."""
    from .. import db
    from .sources import form_d

    if cfg is not None and not cfg.get("leads.form_d.enabled", True):
        return 0
    today_d = date.fromisoformat(today) if today else date.today()
    deals, seen, complete = form_d.fetch(
        web,
        conn,
        _since(conn, "form_d_collected", today_d),
        today_d.isoformat(),
        cfg.get("leads.form_d.user_agents") if cfg else None,
        int(cfg.get("leads.form_d.daily_cap", 8)) if cfg else 8,
        beat,
    )
    new = save_deals(conn, deals)
    # after the deals: a filing is never "seen" without its deal stored
    form_d.save_seen(conn, seen)
    if complete:
        db.set_state(conn, "form_d_collected", today_d.isoformat())
    log.info(
        "Form D: %d filings kept%s",
        len(deals),
        "" if complete else " (stopped early; the rest next run)",
    )
    return new


def collect(conn, web, llm=None, today: str | None = None, cfg=None, beat=None) -> int:
    """Reads the feeds (and, stage 2, SEC Form D); returns how many new deal rows were stored. Items
    regex couldn't name go to Qwen (only ones not stored before)."""
    from .. import db

    today_d = date.fromisoformat(today) if today else date.today()
    since = _since(conn, "funding_collected", today_d)
    deals = feeds.fetch_all(web, since)
    seen = {r["url"] for r in conn.execute("SELECT url FROM funding_rounds WHERE source = 'tfn'")}
    for d in deals:
        if d.needs_llm and llm is not None and d.url not in seen:
            try:
                d.name = name_with_llm(llm, d)
            except Exception as e:
                log.info("Qwen couldn't read the company in %s: %s", d.url, e)
                continue
            if not d.name:  # not one startup's round: stored as skipped, so it isn't asked again
                conn.execute(
                    "INSERT OR IGNORE INTO funding_rounds(source, url, name, name_key, published, deal, decision, "
                    "reason, first_seen, decided_at) VALUES(?,?,NULL,'',?,?,'skipped',?,?,?)",
                    (
                        d.source,
                        d.url,
                        d.published,
                        d.as_json(),
                        "Qwen: not one startup's funding round",
                        now_utc(),
                        now_utc(),
                    ),
                )
    new = save_deals(conn, deals)
    if deals:
        db.set_state(conn, "funding_collected", today_d.isoformat())
    try:
        return new + collect_form_d(conn, web, cfg, today_d.isoformat(), beat)
    except Exception:  # A Form D error kept the stored news deals from ever being reviewed
        log.exception("Form D step failed; the news deals go on to the panel")
        return new


def process(conn, web, llm, claude=None, cfg=None, beat=None) -> dict:
    """Decides every pending company. Returns counts. `beat()` is called between companies and between
    the panel's calls (the nightly run's heartbeat)."""
    stats = {
        "companies": 0,
        "attached": 0,
        "added": 0,
        "rejected": 0,
        "unsure": 0,
        "no_site": 0,
        "skipped": 0,
        "same_as_before": 0,
        "sonnet": 0,
    }
    beat = beat or (lambda: None)
    tier1 = (cfg.get("leads.funding.tier1", None) if cfg else None) or TIER1
    major_usd = float(cfg.get("leads.funding.major_usd", 50e6) if cfg else 50e6)
    yc = YCIndex.fetch(web)
    unsure: list[dict] = []
    for rows in _pending(conn):
        beat()
        stats["companies"] += 1
        key, ids, country = rows[0]["name_key"], [r["id"] for r in rows], _country(rows)
        deals = [_deal(r) for r in rows]
        t = tags(deals, None, yc, tier1, major_usd)
        try:
            if prev := earlier(conn, key, country):
                # The same company in another article: one company, one outcome, no second panel.
                stats["same_as_before"] += 1
                why = f"same company as an earlier article ({prev['decision']})"
                if prev["decision"] in ("add", "attached") and prev["lead_id"]:
                    attach(conn, prev["lead_id"], deals, t)
                    _decide(
                        conn,
                        ids,
                        "attached",
                        why,
                        lead_id=prev["lead_id"],
                        website=prev["website"],
                        yc=int(t["yc"]),
                        major=int(t["major"]),
                        tag_why=t["why"],
                    )
                    stats["attached"] += 1
                else:
                    _decide(
                        conn,
                        ids,
                        prev["decision"],
                        why,
                        website=prev["website"],
                        found_by=prev["found_by"],
                        panel=prev["panel"],
                        grp=prev["grp"] or str(prev["id"]),
                    )
                continue
            named_yc = any(
                "Y Combinator" in d.text or re.search(r"\(YC [WSFX]\d{2}\)", d.text) for d in deals
            )
            if lid := existing_lead(conn, key, None, by_name=named_yc):
                attach(conn, lid, deals, t)
                _decide(
                    conn,
                    ids,
                    "attached",
                    "already a lead",
                    lead_id=lid,
                    yc=int(t["yc"]),
                    major=int(t["major"]),
                    tag_why=t["why"],
                )
                stats["attached"] += 1
                continue
            if country == "other":  # unknown places go on: the site often says
                _decide(conn, ids, "skipped", "not US/UK")
                stats["skipped"] += 1
                continue
            website, how, others = find_website(web, deals, yc)
            domain = domain_of(website)
            only_form_d = all(d.source == "form_d" for d in deals)
            pages = None
            # a searched domain must be confirmed before anything is attached to it
            if website and only_form_d:
                pages = read_site(web, website)
                if not form_d_site_ok(deals, pages):
                    _decide(
                        conn,
                        ids,
                        "no_site",
                        f"{website} doesn't name the filing's people (or company and city) "
                        "(Form D: the site must, since the filing has no link)",
                        website=website,
                        found_by=how,
                    )
                    stats["no_site"] += 1
                    continue
            if domain and (lid := existing_lead(conn, key, domain)):
                t = tags(deals, domain, yc, tier1, major_usd)
                attach(conn, lid, deals, t)
                _decide(
                    conn,
                    ids,
                    "attached",
                    f"already a lead ({domain})",
                    lead_id=lid,
                    website=website,
                    found_by=how,
                    yc=int(t["yc"]),
                    major=int(t["major"]),
                    tag_why=t["why"],
                )
                stats["attached"] += 1
                continue
            if not website:
                _decide(
                    conn,
                    ids,
                    "no_site",
                    "no website found yet (looked again on later runs for a week)",
                )
                stats["no_site"] += 1
                continue
            t = tags(deals, domain, yc, tier1, major_usd)
            if pages is None:
                pages = read_site(web, website)
            beat()
            site = panel.site_facts(llm, pages, beat=beat) if pages else None
            news = [
                {"source": d.source, "date": d.published, "url": d.url, "text": d.text}
                for d in deals
            ]
            facts = panel.fact_sheet(
                news,
                site,
                website,
                how + (f"; other candidates: {', '.join(others)}" if others else ""),
                t,
            )
            result = panel.run(llm, facts, beat=beat)
            record = {
                "facts": facts,
                "site": site,
                "rounds": result["rounds"],
                "decision": result["decision"],
            }
            grp = str(ids[0])
            cols = dict(
                website=website,
                found_by=how,
                yc=int(t["yc"]),
                major=int(t["major"]),
                tag_why=t["why"],
                panel=panel.as_json(record),
                grp=grp,
            )
            if result["decision"] == "add":
                lid = add_lead(conn, deals, website, t, site)
                _decide(conn, ids, "add", panel.summary(record), lead_id=lid, **cols)
                stats["added"] += 1
            elif result["decision"] == "reject":
                _decide(conn, ids, "reject", panel.summary(record), **cols)
                stats["rejected"] += 1
            else:
                _decide(conn, ids, "unsure", panel.summary(record), **cols)
                unsure.append({"key": grp, "facts": facts, "rounds": result["rounds"]})
                stats["unsure"] += 1
        except Exception as e:
            if transient(e):  # not counted: a few bad nights mustn't drop a deal
                log.warning(
                    "funding panel for %s: Qwen or the network was down (%s); retried next run",
                    key,
                    type(e).__name__,
                )
            else:
                conn.execute(
                    f"UPDATE funding_rounds SET tries = tries + 1 WHERE id IN ({','.join('?' * len(ids))})",
                    ids,
                )
                log.exception("funding panel failed for %s", key)
    if claude is not None:
        stats["sonnet"] = tiebreak(
            conn,
            web,
            claude,
            unsure + parked(conn, {u["key"] for u in unsure}),
            yc,
            tier1,
            major_usd,
            cfg,
            beat,
        )
    return stats


def parked(conn, skip: set) -> list[dict]:
    """Unsure companies from earlier runs that Sonnet hasn't ruled on yet (it failed or hit a limit)."""
    out = []
    for row in conn.execute(
        "SELECT grp, panel FROM funding_rounds WHERE decision = 'unsure' AND panel IS NOT NULL "
        "AND grp IS NOT NULL AND json_extract(panel, '$.sonnet') IS NULL GROUP BY grp"
    ):
        if row["grp"] not in skip:
            p = json.loads(row["panel"])
            out.append({"key": row["grp"], "facts": p["facts"], "rounds": p["rounds"]})
    return out


def tiebreak(
    conn, web, claude, cases: list[dict], yc, tier1, major_usd, cfg=None, beat=None
) -> int:
    """Sonnet rules on unsure companies (`key` = their group), in batches. A failed batch stays parked."""
    batch = int(cfg.get("leads.sonnet_batch", 5)) if cfg else 5
    ruled = 0
    for i in range(0, len(cases), batch):
        if beat:
            beat()
        part = cases[i : i + batch]
        try:
            rulings = panel.sonnet_tiebreak(claude, part)
        except Exception:
            log.exception(
                "Sonnet tie-break failed for %d companies; they stay parked until the next run",
                len(part),
            )
            break  # likely a usage limit: don't spend more calls tonight
        for c in part:
            r = rulings.get(c["key"])
            if not r:
                continue
            rows = conn.execute(
                "SELECT * FROM funding_rounds WHERE grp = ? AND decision = 'unsure'", (c["key"],)
            ).fetchall()
            if not rows:
                continue
            p = json.loads(rows[0]["panel"])
            p["sonnet"] = r
            p["final"] = r["decision"]
            lid = None
            if r["decision"] == "add":
                deals = [_deal(x) for x in rows]
                website = rows[0]["website"]
                t = tags(deals, domain_of(website), yc, tier1, major_usd)
                if lid := existing_lead(conn, rows[0]["name_key"], domain_of(website)):
                    attach(conn, lid, deals, t)  # never overwrite a lead that's already there
                else:
                    lid = add_lead(conn, deals, website, t, p.get("site"))
            conn.execute(
                "UPDATE funding_rounds SET decision = ?, reason = ?, panel = ?, lead_id = ?, decided_at = ? "
                "WHERE grp = ? AND decision = 'unsure'",
                (
                    r["decision"],
                    f"Sonnet: {r['why']} | panel: {rows[0]['reason']}",
                    json.dumps(p, ensure_ascii=False),
                    lid,
                    now_utc(),
                    c["key"],
                ),
            )
            ruled += 1
    return ruled

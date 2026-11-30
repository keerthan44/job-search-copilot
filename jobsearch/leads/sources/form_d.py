"""SEC Form D filings.

A US company that sells shares privately files a Form D within 15 days, whether or not it tells the
press. So these are rounds the news feeds miss (91% unique in a validation run), often earlier,
always with the executives' names and the amount sold. No website, no round name, no investors.

  1. EDGAR full-text search: every Form D filed since `since` (efts.sec.gov, 100 per page).
  2. Cheap filters on the search hit: an original filing (not D/A), a US address, no fund / LP /
     real-estate / SPV name.
  3. The filing itself (primary_doc.xml) for what's left: industry Other Technology, Computers or
     Telecommunications, not an amendment, incorporated within the last five years (a filing gives the
     year only then: older ones say just "overFiveYears"), at least $1M sold, first sale in the last
     STALE_DAYS (a late filing for an old round isn't news), a corporation or LLC.
  4. At most `daily_cap` (8) a filing day, largest amount first, counted across runs.
Every filing looked at is remembered (form_d_seen), so it's fetched once; the rows are written only
after the deals are saved, so a read that breaks part-way loses nothing.

The SEC asks automated clients to declare themselves in the User-Agent. `user_agents` are tried in
order (a generic one first, then the user's emails, kept only in config.yaml); the next
one is used only when the SEC refuses the current one ("undeclared automated tool"), and the one that
works is remembered. A rate limit (the SEC's is per IP, ~10 minutes) is not a refusal: the read stops
for tonight and nothing is marked read."""

import logging
import re
import xml.etree.ElementTree as ET
from datetime import date

from ... import db
from ...timeutil import now_utc
from .funding import Deal

log = logging.getLogger(__name__)

SEARCH = "https://efts.sec.gov/LATEST/search-index?forms=D&dateRange=custom&startdt={start}&enddt={end}&from={frm}"
DOC = "https://www.sec.gov/Archives/edgar/data/{cik}/{folder}/primary_doc.xml"
INDEX = "https://www.sec.gov/Archives/edgar/data/{cik}/{folder}/{adsh}-index.htm"
DEFAULT_UAS = ["jobsearch-funding-reader"]
TECH = {"Other Technology", "Computers", "Telecommunications"}
ENTITY_TYPES = {"Corporation", "Limited Liability Company"}
# Fund-like names only ("Capital Rx", "Trust & Will", "Kin Insurance", "Foundation Robotics" are
# startups; the industry filter already drops pooled funds and real estate).
NOT_A_STARTUP = re.compile(
    r"\b(?:fund|funds|l\.?\s?p\.?|spv|feeder|master fund|offshore|reit|realty|apartments|co-?invest\w*)\b|"
    r"\bseries \d+\b|[-–,]\s*series [a-z0-9]{1,3}\s*$|\b\w+ (?:capital|ventures|equity) partners\b|"
    r"\bpartners,? (?:llc|lp|l\.p\.)|\bopportunit(?:y|ies) (?:fund|zone)\b|\breal estate\b",
    re.I,
)
US_STATES = set(
    [
        "AL",
        "AK",
        "AZ",
        "AR",
        "CA",
        "CO",
        "CT",
        "DE",
        "DC",
        "FL",
        "GA",
        "HI",
        "ID",
        "IL",
        "IN",
        "IA",
        "KS",
        "KY",
        "LA",
        "ME",
        "MD",
        "MA",
        "MI",
        "MN",
        "MS",
        "MO",
        "MT",
        "NE",
        "NV",
        "NH",
        "NJ",
        "NM",
        "NY",
        "NC",
        "ND",
        "OH",
        "OK",
        "OR",
        "PA",
        "RI",
        "SC",
        "SD",
        "TN",
        "TX",
        "UT",
        "VT",
        "VA",
        "WA",
        "WV",
        "WI",
        "WY",
    ]
)
REFUSED = re.compile(r"undeclared automated tool", re.I)
THROTTLED = re.compile(r"request rate threshold|rate limit|too many requests", re.I)
MIN_SOLD = 1_000_000
STALE_DAYS = 180


class Refused(Exception):
    """The SEC refused every User-Agent we have."""


class Throttled(Exception):
    """The SEC's rate limit (per IP): stop for tonight, change nothing."""


class Edgar:
    def __init__(self, web, conn, user_agents: list[str] | None = None):
        self.web, self.conn = web, conn
        self.uas = [u for u in (user_agents or DEFAULT_UAS) if u]
        saved = db.get_state(conn, "form_d_ua")
        self.i = self.uas.index(saved) if saved in self.uas else 0
        self.tried: set[int] = set()

    def get(self, url: str, accept_json: bool = False):
        """GET with the current User-Agent. Refused ("undeclared automated tool"): the next one, wrapping
        round the list, each tried once per run. Throttled (429, a 403 without that
        page, or a rate-threshold page): raises Throttled, the User-Agent stays as it is."""
        while True:
            r = self.web.raw(url, accept_json=accept_json, headers={"User-Agent": self.uas[self.i]})
            body = r.text[:3000] if r.status_code in (200, 403, 429) else ""
            is_data = body.lstrip().startswith(("{", "<?xml", "<edgarSubmission"))
            if r.status_code in (200, 403) and not is_data and REFUSED.search(body):
                self.tried.add(self.i)
                log.warning("SEC refused User-Agent #%d; trying the next one", self.i + 1)
                left = [j for j in range(len(self.uas)) if j not in self.tried]
                if not left:
                    raise Refused("the SEC refused every User-Agent in leads.form_d.user_agents")
                self.i = next((j for j in left if j > self.i), left[0])
                continue
            if r.status_code in (403, 429) or (not is_data and THROTTLED.search(body)):
                raise Throttled(f"SEC rate limit (HTTP {r.status_code})")
            if r.status_code == 200:
                db.set_state(self.conn, "form_d_ua", self.uas[self.i])
            return r


class SearchFailed(Exception):
    pass


def search_hits(edgar: Edgar, start: str, end: str, max_pages: int = 60) -> list[dict]:
    """Every hit, 100 a page. A failed page raises (the window isn't marked read); more than
    `max_pages` pages is logged loudly."""
    hits, frm, total = [], 0, 0
    for _ in range(max_pages):
        r = edgar.get(SEARCH.format(start=start, end=end, frm=frm), accept_json=True)
        if r.status_code != 200:
            raise SearchFailed(f"EDGAR search HTTP {r.status_code}")
        try:
            d = r.json().get("hits") or {}
        except ValueError as e:
            raise SearchFailed("EDGAR search gave no JSON") from e
        page = d.get("hits") or []
        total = (d.get("total") or {}).get("value") or 0
        hits += page
        frm += len(page)
        if not page or frm >= total:
            return hits
    log.warning(
        "EDGAR search %s..%s: %d of %d hits read (page limit); the rest are skipped",
        start,
        end,
        frm,
        total,
    )
    return hits


def worth_fetching(src: dict) -> bool:
    """Step 2: from the search hit alone."""
    name = re.sub(r"\s*\(CIK \d+\)\s*$", "", (src.get("display_names") or [""])[0])
    return (
        src.get("form") == "D"
        and bool(set(src.get("biz_states") or []) & US_STATES)
        and not NOT_A_STARTUP.search(name)
    )


def _t(root, path: str) -> str:
    return (root.findtext(path) or "").strip()


def parse_filing(xml_text: str) -> dict | None:
    try:
        r = ET.fromstring(xml_text.encode() if isinstance(xml_text, str) else xml_text)
    except ET.ParseError:
        return None
    people = []
    for p in r.findall(".//relatedPersonInfo"):
        name = " ".join(
            x for x in (_t(p, ".//firstName"), _t(p, ".//middleName"), _t(p, ".//lastName")) if x
        )
        rel = [x.text for x in p.findall(".//relationship") if x.text]
        if name:
            people.append({"name": name.title() if name.isupper() else name, "roles": rel})
    sold = _t(r, ".//offeringSalesAmounts/totalAmountSold")
    year = _t(r, ".//yearOfInc/value")
    secs = [
        e.tag.removeprefix("is").removesuffix("Type")
        for e in r.findall(".//typesOfSecuritiesOffered/*")
        if e.tag.startswith("is") and (e.text or "").strip() == "true"
    ]
    other = _t(r, ".//typesOfSecuritiesOffered/descriptionOfOtherType")
    return {
        "name": _t(r, ".//primaryIssuer/entityName"),
        "city": _t(r, ".//primaryIssuer/issuerAddress/city").title(),
        "state": _t(r, ".//primaryIssuer/issuerAddress/stateOrCountry"),
        "entity_type": _t(r, ".//primaryIssuer/entityType"),
        "year": int(year) if year.isdigit() else None,
        "within_five": _t(r, ".//yearOfInc/withinFiveYears") == "true",
        "industry": _t(r, ".//industryGroup/industryGroupType"),
        "amendment": _t(r, ".//typeOfFiling/newOrAmendment/isAmendment") == "true",
        "first_sale": _t(r, ".//typeOfFiling/dateOfFirstSale/value"),
        "sold": int(float(sold)) if re.fullmatch(r"\d+(?:\.\d+)?", sold) else None,
        "offering": _t(r, ".//offeringSalesAmounts/totalOfferingAmount"),
        "securities": [s for s in secs if s not in ("SecurityToBeAcquired", "Other")]
        + ([other] if other else []),
        "investors": _t(r, ".//investors/totalNumberAlreadyInvested"),
        "people": people,
    }


def keep(f: dict | None, filed: str | None = None) -> tuple[bool, str]:
    """Step 3. (keep?, why not). `filed`: the filing date, for the stale-round check."""
    if not f or not f["name"]:
        return False, "unreadable"
    if f["amendment"]:
        return False, "amendment"
    if f["industry"] not in TECH:
        return False, f"industry {f['industry'] or '?'}"
    if f["entity_type"] not in ENTITY_TYPES:
        return False, f"entity {f['entity_type'] or '?'}"
    if NOT_A_STARTUP.search(f["name"]):
        return False, "fund-like name"
    if not f["within_five"]:
        return False, "incorporated over five years ago"
    if (f["sold"] or 0) < MIN_SOLD:
        return False, f"sold ${f['sold'] or 0:,}"
    if filed and re.fullmatch(r"\d{4}-\d{2}-\d{2}", f["first_sale"] or ""):
        age = (date.fromisoformat(filed[:10]) - date.fromisoformat(f["first_sale"])).days
        if age > STALE_DAYS:
            return False, f"first sale {f['first_sale']} ({age} days before filing)"
    return True, ""


SUFFIX = re.compile(
    r",?\s+(?:inc|incorporated|corp|corporation|llc|l\.l\.c|ltd|co|company|pbc)\.?$", re.I
)


def display_name(legal: str) -> str:
    n = SUFFIX.sub("", legal.strip()).strip(" ,")
    return n.title() if n.isupper() and len(n) > 4 else n


def to_deal(f: dict, src: dict, url: str) -> Deal:
    name = display_name(f["name"])
    execs = [
        p for p in f["people"] if "Executive Officer" in p["roles"]
    ]  # never directors (often investors)
    people = "; ".join(f"{p['name']} ({', '.join(p['roles'])})" for p in f["people"][:6])
    since = f"incorporated {f['year']}" if f["year"] else "incorporated within the last five years"
    text = (
        f"{name} ({f['name']}), a company in {f['city']}, {f['state']} ({since}), sold ${f['sold']:,} in a private "
        f"offering ({', '.join(f['securities']) or 'securities'}; total offering {f['offering'] or '?'}; "
        f"{f['investors'] or '?'} investors; first sale {f['first_sale'] or '?'}) according to an SEC Form D filed "
        f"{src.get('file_date')}. Industry: {f['industry']}. People: {people or 'none listed'}."
    )
    return Deal(
        source="form_d",
        url=url,
        name=name,
        published=src.get("file_date") or "",
        text=text,
        amount=f"${f['sold'] / 1e6:.1f}M" if f["sold"] >= 1e5 else f"${f['sold']:,}",
        amount_usd=float(f["sold"]),
        round=None,
        country="US",
        location=f"{f['city']}, {f['state']}",
        company_url=None,
        investors=[],
        lead_text=None,
        founders=[p["name"] for p in execs[:4]],
    )


def fetch(
    web,
    conn,
    since: str,
    until: str,
    user_agents: list[str] | None = None,
    daily_cap: int = 8,
    beat=None,
) -> tuple[list[Deal], list[tuple], bool]:
    """(deals, seen rows, complete). Form D deals filed between `since` and `until` that pass the
    filters, at most `daily_cap` per filing day across runs (largest first). Nothing is written here:
    the caller saves the deals, then the seen rows (`save_seen`), so a read that breaks part-way loses
    nothing. `complete` is False when it stopped early (rate limit, refusal, network): the window
    isn't marked read and is read again next run."""
    edgar = Edgar(web, conn, user_agents)
    kept: dict[str, list[tuple[float, Deal, str]]] = {}
    seen: list[tuple] = []
    done = set()
    complete, errors = True, 0
    try:
        for n, h in enumerate(search_hits(edgar, since, until)):
            if beat and n % 20 == 0:
                beat()
            src = h.get("_source") or {}
            adsh, ciks, filed = src.get("adsh"), src.get("ciks") or [], src.get("file_date") or ""
            if not adsh or not ciks or adsh in done:
                continue
            done.add(adsh)
            if conn.execute("SELECT 1 FROM form_d_seen WHERE adsh = ?", (adsh,)).fetchone():
                continue
            if not worth_fetching(src):
                seen.append((adsh, 0, "search filter", filed))
                continue
            cik, folder = ciks[0].lstrip("0"), adsh.replace("-", "")
            try:
                r = edgar.get(DOC.format(cik=cik, folder=folder))
            except (Refused, Throttled):
                raise
            # one filing that won't load: skipped (read next run); three in a row: stop
            except Exception as e:
                errors += 1
                complete = False
                log.info("Form D %s unreadable (%s); tried again next run", adsh, type(e).__name__)
                if errors >= 3:
                    raise
                continue
            errors = 0
            if r.status_code != 200:
                log.info("Form D %s: HTTP %s (tried again next run)", adsh, r.status_code)
                complete = False
                continue
            f = parse_filing(r.text)
            ok, why = keep(f, filed)
            if not ok:
                seen.append((adsh, 0, why, filed))
                continue
            deal = to_deal(f, src, INDEX.format(cik=cik, folder=folder, adsh=adsh))
            kept.setdefault(filed, []).append((deal.amount_usd or 0, deal, adsh))
    except (Refused, Throttled, SearchFailed) as e:
        log.warning("Form D read stopped: %s. What was read so far is kept; the rest next run.", e)
        complete = False
    except Exception as e:
        log.warning(
            "Form D read stopped (%s: %s). What was read so far is kept; the rest next run.",
            type(e).__name__,
            e,
        )
        complete = False
    out = []
    for day, items in kept.items():
        used = conn.execute(
            "SELECT COUNT(*) FROM form_d_seen WHERE kept = 1 AND file_date = ?", (day,)
        ).fetchone()[0]
        room = max(0, daily_cap - used)
        items.sort(key=lambda x: -x[0])
        for i, (_, d, adsh) in enumerate(items):
            if i < room:
                out.append(d)
                seen.append((adsh, 1, None, day))
            else:
                seen.append((adsh, 0, "over the daily cap", day))
        if len(items) > room:
            log.info(
                "Form D %s: %d passed, %d room left today (cap %d)",
                day,
                len(items),
                room,
                daily_cap,
            )
    return out, seen, complete


def save_seen(conn, seen: list[tuple]) -> None:
    for adsh, kept, why, filed in seen:
        conn.execute(
            "INSERT OR IGNORE INTO form_d_seen(adsh, kept, why, file_date, seen_at) VALUES(?,?,?,?,?)",
            (adsh, kept, why, filed, now_utc()),
        )

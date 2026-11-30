"""The panel: should a newly funded
company go on the leads dashboard?

1. Facts. The company site is split (chunks.py); Qwen reads one window at a time and returns facts
   with quotes; facts whose quote isn't in the window are dropped; the windows are merged in code.
   The funding news is added as written. The judges get this fact sheet, never raw pages.
2. Four judges, one Qwen call each, one narrow question each (JUDGES). Each answers yes / no / unsure
   with quotes from the fact sheet; a yes or no with no real quote counts as unsure.
3. Discussion: when round 1 is undecided, or Identity and Relevance disagree, each judge sees the
   others' verdicts, reasons and quotes and answers again (round 2).
4. `decide` (code): add / reject / unsure. Unsure ones go to Sonnet in batches (`sonnet_tiebreak`);
   while Sonnet is unavailable they stay parked and are retried next run.
Remote is neutral: US-only or Europe-only remote roles don't count against a company.
"""

import json
import logging

from . import chunks

log = logging.getLogger(__name__)

FACT_ITEM = {
    "type": "object",
    "properties": {"value": {"type": "string"}, "quote": {"type": "string"}},
    "required": ["value", "quote"],
}
FACTS_SCHEMA = {
    "type": "object",
    "properties": {
        "what_they_do": {
            "type": "string",
            "description": "one sentence, from the page; empty if the page doesn't say",
        },
        "location": {
            "type": "string",
            "description": "city/country the company is in, if the page says",
        },
        "people": {
            "type": "array",
            "items": FACT_ITEM,
            "description": "founders/team members named: value 'Name - title'",
        },
        "product": {
            "type": "array",
            "items": FACT_ITEM,
            "description": "what they build / sell / their customers",
        },
        "hiring": {
            "type": "array",
            "items": FACT_ITEM,
            "description": "signs they hire: open roles, 'we're hiring', careers",
        },
        "remote": {
            "type": "array",
            "items": FACT_ITEM,
            "description": "remote, distributed, office-only or location signs",
        },
        "stage": {
            "type": "array",
            "items": FACT_ITEM,
            "description": "funding, team size, founding year, customers count",
        },
    },
    "required": ["what_they_do", "location", "people", "product", "hiring", "remote", "stage"],
}
FACTS_SYSTEM = """You read one part of a company's website and list facts for a job seeker.
Only facts written in THIS text. Every fact needs a quote copied word for word from the text (a few words
are enough). Leave a list empty when the text says nothing about it. Don't guess."""
LISTS = ("people", "product", "hiring", "remote", "stage")


PAGE_CHARS = (
    9000  # per page, so the last page (often careers: hiring and remote facts) still gets read
)


def site_facts(llm, pages: list[dict], max_windows: int = 6, beat=None) -> dict:
    """Merged facts from the site's pages [{url, text}] (home first). Each page is cut to PAGE_CHARS and
    split on its own, and the windows are taken one from each page in turn, so a long home page can't
    push the careers page out. At most `max_windows` Qwen calls."""
    per_page = [
        chunks.split(f"[page {p['url']}]\n{p['text'][:PAGE_CHARS]}")
        for p in pages
        if (p.get("text") or "").strip()
    ]
    windows = []
    for i in range(max(map(len, per_page), default=0)):
        windows += [ws[i] for ws in per_page if i < len(ws)]
    windows = windows[:max_windows]
    sheets = []
    for w in windows:
        if beat:
            beat()
        ans = llm.json(FACTS_SYSTEM, f"WEBSITE TEXT:\n{w}", FACTS_SCHEMA)
        sheet = {k: chunks.keep_quoted(ans.get(k), w) for k in LISTS}
        for f in ("what_they_do", "location"):
            sheet[f] = (ans.get(f) or "").strip()
        sheets.append(sheet)
    merged = chunks.merge(sheets, LISTS, ("what_they_do", "location"))
    merged["windows"] = len(windows)
    return merged


def fact_sheet(
    news: list[dict], site: dict | None, website: str | None, found_by: str | None, tags: dict
) -> str:
    """The text every judge reads. `news`: [{source, date, url, text}]."""
    lines = ["FUNDING NEWS:"]
    for n in news:
        lines.append(f"- ({n['source']}, {n['date']}) {n['text'][:1200]}")
    lines.append(
        f"\nTAGS (from code): YC={'yes' if tags.get('yc') else 'no'}; major round={'yes' if tags.get('major') else 'no'}"
        + (f" ({tags['why']})" if tags.get("why") else "")
    )
    if not website:
        lines.append("\nCOMPANY WEBSITE: not found")
        return "\n".join(lines)
    lines.append(f"\nCOMPANY WEBSITE: {website} (found by: {found_by})")
    if not site:
        lines.append("The website could not be read.")
        return "\n".join(lines)
    lines.append(f"What they do (site): {site.get('what_they_do') or 'not stated'}")
    lines.append(f"Location (site): {site.get('location') or 'not stated'}")
    for k, label in (
        ("product", "Product"),
        ("people", "People named"),
        ("hiring", "Hiring signs"),
        ("remote", "Remote / location signs"),
        ("stage", "Stage signs"),
    ):
        facts = site.get(k) or []
        lines.append(
            f"{label}: "
            + ("; ".join(f'{f["value"]} ["{f["quote"]}"]' for f in facts[:8]) or "none on the site")
        )
    for f, vals in (site.get("conflicts") or {}).items():
        lines.append(f"Site pages disagree on {f}: {' | '.join(vals)}")
    return "\n".join(lines)


VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["yes", "no", "unsure"]},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "reason": {"type": "string", "description": "one or two sentences"},
        "quotes": {
            "type": "array",
            "items": {"type": "string"},
            "description": "words copied from the FACTS",
        },
    },
    "required": ["verdict", "confidence", "reason", "quotes"],
}
JUDGE_SYSTEM = """You are one judge on a panel deciding whether a newly funded startup goes on the lead list of a software
engineer in India who wants a remote backend / full-stack / voice-AI job and will cold-email founders.
Answer ONLY your own question, ONLY from the FACTS. Copy the words you rely on into "quotes".
Say "unsure" when the facts don't settle it; don't guess."""
JUDGES = {
    "identity": """Is the COMPANY WEBSITE the same company as the one in the FUNDING NEWS?
yes = the name matches and what the site says they do (or their location / people) agrees with the news.
no = the site is a different company (other product, other industry, a domain for sale, a news site, an investor).
unsure = the website is missing or unreadable, or the facts are too thin to tell.""",
    "relevance": """Is this a software / AI company that would hire backend, full-stack or AI engineers?
yes = they build software, an AI product, a platform, an API or a developer tool (any industry: fintech, health,
legal, etc. count when the product is software).
no = a fund or investor, biotech / drug or medical-device lab, hardware-only maker, real estate, energy project,
consumer goods or services company with no software product.
unsure = the facts don't say what they build.""",
    "reachability": """Is the company small and early enough that a cold email to a founder could get a reply?
yes = seed to Series B, or a young company (founded in the last ~6 years), or a small team, or founders named.
no = a large late-stage company (Series D or later, raising hundreds of millions, thousands of staff, public).
unsure = no stage or size facts.""",
    "remote": """Could this company plausibly hire a remote engineer?
yes = any remote, distributed or "work from anywhere" sign, remote roles (US-only or Europe-only remote still counts
as yes), or a team spread across places.
no = only a clear in-office-only sign ("in-person only", "5 days in office", "no remote").
unsure = nothing about remote or office either way (this is common and fine).""",
}


CODE_LINES = ("TAGS (from code)", "COMPANY WEBSITE:", "FUNDING NEWS:")


def evidence(facts: str) -> str:
    """The fact sheet minus the lines code wrote (tags, the website line): quotes must come from the facts."""
    return "\n".join(l for l in facts.splitlines() if not l.startswith(CODE_LINES))


def _ask(llm, name: str, facts: str, others: dict | None = None, mine: dict | None = None) -> dict:
    prompt = f"YOUR QUESTION ({name}):\n{JUDGES[name]}\n\nFACTS:\n{facts}"
    if others:
        prompt += (
            "\n\nTHE OTHER JUDGES' FIRST ANSWERS (discussion round: keep or change your verdict, and say why "
            "in your reason; follow them only when their quotes convince you):\n"
            + "\n".join(
                f"- {k}: {v['verdict']} ({v['confidence']:.1f}) {v['reason']} Quotes: {v['quotes'][:3]}"
                for k, v in others.items()
            )
        )
        if mine:
            prompt += f"\nYOUR FIRST ANSWER: {mine['verdict']} - {mine['reason']}"
    ans = llm.json(JUDGE_SYSTEM, prompt, VERDICT_SCHEMA)
    v = ans.get("verdict") if ans.get("verdict") in ("yes", "no", "unsure") else "unsure"
    # A real quote: 12+ characters of the news or site facts, not just the company's name.
    ev = evidence(facts)
    quotes = [
        q
        for q in ans.get("quotes") or []
        if isinstance(q, str) and chunks.quoted(q, ev, min_len=12)
    ]
    out = {
        "verdict": v,
        "confidence": max(0.0, min(1.0, float(ans.get("confidence") or 0))),
        "reason": (ans.get("reason") or "").strip()[:500],
        "quotes": quotes[:4],
    }
    if v != "unsure" and not quotes:  # a firm answer with nothing real behind it
        out.update(
            verdict="unsure",
            reason=out["reason"] + " [no quote found in the facts: counted as unsure]",
        )
    return out


def decide(v: dict) -> str:
    """add / reject / unsure from the judges' verdicts {name: {verdict}}."""
    g = lambda k: v.get(k, {}).get("verdict", "unsure")
    if g("identity") == "no" or g("relevance") == "no":
        return "reject"
    if (
        g("identity") == "yes"
        and g("relevance") == "yes"
        and not (g("reachability") == "no" and g("remote") == "no")
    ):
        return "add"
    return "unsure"


def run(llm, facts: str, beat=None) -> dict:
    """{rounds: [verdicts, ...], decision}. Round 2 only when round 1 is undecided or Identity and
    Relevance split (one yes, one no)."""

    def ask(*a):
        if beat:
            beat()
        return _ask(llm, *a)

    r1 = {k: ask(k, facts) for k in JUDGES}
    rounds = [r1]
    split = {r1["identity"]["verdict"], r1["relevance"]["verdict"]} == {"yes", "no"}
    if decide(r1) == "unsure" or split:
        r2 = {}
        for k in JUDGES:
            r2[k] = ask(k, facts, {o: r1[o] for o in JUDGES if o != k}, r1[k])
        rounds.append(r2)
    return {"rounds": rounds, "decision": decide(rounds[-1])}


TIEBREAK_SCHEMA = {
    "type": "object",
    "properties": {
        "rulings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "decision": {"type": "string", "enum": ["add", "reject"]},
                    "why": {"type": "string", "description": "one sentence"},
                },
                "required": ["key", "decision", "why"],
            },
        }
    },
    "required": ["rulings"],
}
TIEBREAK_PROMPT = """A panel of four small local models could not agree whether these newly funded startups belong on the
lead list of a software engineer in India looking for a remote backend / full-stack / voice-AI job (they will
cold-email founders). For each company decide "add" or "reject", with one sentence why.

Add when: the website really is the company in the news, and it builds software / AI (so it hires engineers), and it
is not a huge late-stage company. Remote limited to the US or Europe is fine (not a reason to reject).
Reject when: the site is a different company, or it is a fund / biotech lab / hardware-only / non-software business.

{companies}"""


def sonnet_tiebreak(claude, cases: list[dict]) -> dict:
    """{key: {decision, why}} for cases [{key, facts, rounds}]. Raises when Sonnet fails (callers keep them parked)."""
    blocks = []
    for c in cases:
        last = c["rounds"][-1]
        votes = "\n".join(f"  {k}: {v['verdict']} - {v['reason']}" for k, v in last.items())
        blocks.append(f"=== key: {c['key']} ===\n{c['facts'][:3500]}\nPANEL (last round):\n{votes}")
    out = claude.structured(
        TIEBREAK_PROMPT.format(companies="\n\n".join(blocks)),
        TIEBREAK_SCHEMA,
        tools=False,
        timeout=600,
    )
    keys = {c["key"] for c in cases}
    return {
        r["key"]: {"decision": r["decision"], "why": r.get("why", "")}
        for r in out.get("rulings") or []
        if r.get("key") in keys and r.get("decision") in ("add", "reject")
    }


def summary(panel: dict) -> str:
    last = panel["rounds"][-1]
    s = ", ".join(f"{k} {v['verdict']}" for k, v in last.items())
    return f"{panel.get('final', panel['decision'])} ({len(panel['rounds'])} round{'s' if len(panel['rounds']) > 1 else ''}: {s})"


def as_json(panel: dict) -> str:
    return json.dumps(panel, ensure_ascii=False)

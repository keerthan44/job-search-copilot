"""Does a job look US-only?

Many "US remote" jobs hire only people who live in, or may work in, the US. An application from
India is then rejected unread. Such a job is never skipped, only flag it with the
sentence that says so, so the decision is made before Submit.

check() reads the job text and the form's questions:
  strong  the text says so plainly: must live / be based in the US, US citizens only, a clearance,
          must be authorized to work in the US
  weak    a hint: no visa sponsorship, US time zones or hours, "Remote (US)"
  form    the form asks whether you may work in, or need sponsorship for, the United States
A line that opens the job to people abroad (worldwide, outside the US, from India) lowers strong
to weak and drops weak, keeping the quote.

The patterns come from the job texts saved in job_texts. They skip the lines every US
job carries (equal-opportunity text that lists "citizenship", E-Verify, US-only salary ranges).
"""

import re

US = r"(?:the\s+)?(?:us|usa|united\s+states(?:\s+of\s+america)?)\b"

STRONG = [
    rf"\b(?:must|need\s+to|required\s+to|should|have\s+to)\s+(?:currently\s+)?(?:be\s+)?(?:reside|residing|live|living|located|based)\s+(?:with)?in\s+{US}",
    rf"\b(?:candidates?|applicants?|engineers?|you)\s+(?:who\s+are\s+)?(?:based|located|residing)\s+in\s+{US}",
    rf"\blooking\s+for\s+an?\s+[^.]{{0,80}}?\bbased\s+in\s+{US}",
    rf"\b(?:open|available|limited)\s+(?:only\s+)?to\s+[^.]{{0,40}}?\b(?:us\s+citizens|{US}\s*(?:based|residents|candidates|citizens))",
    r"\bus\s+citizens?(?:hip)?\s+(?:only|(?:is\s+)?required)\b",
    r"\b(?:us\s+)?citizenship\s+(?:is\s+)?required\b",
    r"\bmust\s+be\s+an?\s+us\s+(?:citizen|person)\b",
    r"\b(?:us\s+)?citizens\s+(?:\(usc\)\s+)?(?:and|or)\s+green\s+card\s+holders\b",
    r"\b(?:security|secret|ts/sci|top\s+secret)\s+clearance\b[^.]{0,40}\b(?:required|must|active)|\bactive\s+(?:us\s+)?(?:government\s+)?(?:secret|ts/sci|top\s+secret)\b",
    rf"\b(?:{US}|us-based|us\s+based)\s*[-–]?\s*(?:candidates|applicants|residents)?\s*only\b",
    rf"\bonly\s+(?:consider|accept|hire|hiring|open\s+to)\s+[^.]{{0,40}}?{US}",
    rf"\bmust\s+(?:be\s+)?(?:legally\s+)?(?:authori[sz]ed|eligible|permitted)\s+to\s+work\s+(?:in|for)\s+{US}",
    rf"\b(?:requires?|requirement)[^.]{{0,20}}\b(?:work\s+)?authori[sz]ation\s+to\s+work\s+in\s+{US}",
]

WEAK = [
    r"\b(?:(?:not|unable\s+to|cannot|can't|won't|will\s+not|do\s+not|does\s+not)\s+(?:able\s+to\s+)?(?:provide|offer|support|sponsor)|no)\s+(?:or\s+take\s+over\s+)?(?:visa\s+|immigration\s+|employment\s+)?sponsor(?:ship)?\b",
    r"\bvisa\s+sponsorship\s+is\s+not\s+(?:available|provided|offered)\b",
    r"\b(?:us|pst|pt|est|et|cst|ct|mst|mt|pacific|eastern|central|mountain)\s*(?:,\s*(?:pt|mt|ct|et)\s*)*(?:or\s+(?:pt|mt|ct|et)\s+)?(?:time\s?zones?|business\s+hours|working\s+hours|hours)\b[^.]{0,30}",
    r"\bremote\s*[-–(]\s*(?:us|usa|united\s+states)\s*\)?(?!\s*(?:or|and|&|/|,))",
]

FORM = [
    rf"\b(?:authori[sz]ed|eligible|legal(?:ly)?\s+(?:right|able|permitted))\b[^?]{{0,40}}\bwork\b[^?]{{0,30}}\b(?:in|for)\s+{US}",
    rf"\bsponsor(?:ship)?\b[^?]{{0,80}}\b(?:in|for)\s+{US}",
    rf"\bright\s+to\s+work\s+in\s+{US}",
    rf"\b(?:reside|located|based|live)\s+in\s+{US}\s*\?",
]

# A line that opens the job to people outside the US.
ABROAD = re.compile(
    r"\b(?:worldwide|anywhere\s+in\s+the\s+world|work\s+from\s+anywhere|globally\s+remote|remote\s*[-–(]\s*(?:global|worldwide|anywhere)"
    r"|outside\s+(?:of\s+)?(?:the\s+)?(?:us|usa|united\s+states)|international\s+(?:candidates|contractors|applicants)"
    r"|(?:in|from|across|including)\s+india\b|india\s+time\s?zones?|\bist\b)",
    re.I,
)

# Lines every US job carries; they say nothing about where the job hires.
BOILERPLATE = re.compile(
    r"e-?verify|equal\s+(?:employment\s+)?opportunit|without\s+regard\s+to|regardless\s+of|national\s+origin|i-9"
    r"|salary|compensation|pay\s+range|base\s+pay|reporting\s+requirements"
    # LinkedIn's lists of other jobs, read along with the page.
    r"|be\s+an\s+early\s+applicant|\(verified\s+job\)|you.d\s+be\s+a\s+top\s+applicant|actively\s+reviewing\s+applicants|posted\s+\d+\s+\w+\s+ago",
    re.I,
)
# Your own answers, cover letter or resume, when the page's text includes the filled form.
FIRST_PERSON = re.compile(
    r"\bI(?:'ve|'m|\s+am|\s+have|\s+can|\s+worked)\b|\bmy\s+(?:resume|experience)\b"
)

_RES = {
    lvl: [re.compile(p, re.I) for p in pats]
    for lvl, pats in (("strong", STRONG), ("weak", WEAK), ("form", FORM))
}
QUOTE_MAX = 200


def _plain(text: str) -> str:
    """One line of text, with U.S. / U.S.A. spelled without dots so sentences split cleanly."""
    text = re.sub(
        r"\bU\.\s?S\.(?:\s?A\.)?",
        lambda m: "USA" if "A" in m.group(0).upper()[2:] else "US",
        text or "",
        flags=re.I,
    )
    return re.sub(r"\s+", " ", text).strip()


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?;•·])\s+|\s[•·]\s", _plain(text)) if s.strip()]


def _quote(sentence: str, m: re.Match) -> str:
    if len(sentence) <= QUOTE_MAX:
        return sentence
    start = max(0, min(m.start() - 60, len(sentence) - QUOTE_MAX))
    return ("…" if start else "") + sentence[start : start + QUOTE_MAX].strip() + "…"


def _first(level: str, sentences: list[str]) -> str | None:
    for s in sentences:
        if BOILERPLATE.search(s) or FIRST_PERSON.search(s):
            continue
        for rx in _RES[level]:
            m = rx.search(s)
            if m:
                return _quote(s, m)
    return None


def check(description: str | None, labels: list[str] | None = None) -> dict | None:
    """{level: strong|weak|form, quote, source: description|form} for the clearest US-only sign, or None."""
    sentences = _sentences(description or "")
    found = None
    for level in ("strong", "weak"):
        quote = _first(level, sentences)
        if quote:
            found = {"level": level, "quote": quote, "source": "description"}
            break
    if not found or found["level"] == "weak":
        for label in labels or []:
            quote = _first("form", [_plain(label)])
            if quote:
                found = {"level": "form", "quote": quote, "source": "form"}
                break
    if not found:
        return None
    if found["source"] == "description" and ABROAD.search(_plain(description)):
        if found["level"] == "weak":
            return None
        found = {**found, "level": "weak", "note": "the job also mentions hiring outside the US"}
    return found


def holds_submit(flag: dict | None) -> bool:
    """A flag clear enough that the runner shouldn't submit an Easy Apply on its own."""
    return bool(flag) and flag["level"] in ("strong", "form")

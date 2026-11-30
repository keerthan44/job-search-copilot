"""The dashboard's remote indicator: read from the job posts, never scored or ranked.

YC job locations read like "San Francisco, CA, US / Remote (US)", "Remote", "Remote (Worldwide)",
"Bengaluru, KA, IN"; the visa field says "US citizen/visa only", "Will sponsor", "Any (...)".
The best badge over the company's posts wins:
  worldwide   Remote open outside the US (Worldwide, Global, Anywhere, IN/India, EU...)
  unstated    Remote with no region, and no US-only sign
  us_only     Remote, but only in the US (Remote (US), US citizen/visa only, or eligibility.py says so)
  not_remote  posts, none remote
  no_roles    no posts listed
India-located posts count as worldwide: the user is in India."""

import re

from ..eligibility import check

ORDER = ["worldwide", "unstated", "us_only", "not_remote", "no_roles"]
LABELS = {
    "worldwide": "Remote, open outside the US",
    "unstated": "Remote, region not stated",
    "us_only": "Remote, US only",
    "not_remote": "Not remote",
    "no_roles": "No open roles listed",
}
OPEN = re.compile(
    r"\b(?:worldwide|global(?:ly)?|anywhere|international|india|apac|asia|emea|europe|eu|uk|canada|"
    r"latam|americas)\b",
    re.I,
)


def job_badge(job: dict) -> tuple[str, str]:
    loc = job.get("location") or ""
    visa = job.get("visa") or ""
    text = f"{loc}. {visa}"
    if re.search(r",\s*IN\b|\bindia\b|bengaluru|bangalore", loc, re.I):
        return "worldwide", loc
    remote = [m.group(0) for m in re.finditer(r"remote(?:\s*\([^)]*\))?", loc, re.I)]
    if not remote:
        return "not_remote", loc
    us_visa = bool(re.search(r"us citizen", visa, re.I))
    for r in remote:
        region = re.search(r"\(([^)]*)\)", r)
        if (
            region
            and (OPEN.search(region.group(1)) or re.search(r"\bIN\b", region.group(1)))
            and not re.fullmatch(r"\s*us\s*", region.group(1), re.I)
        ):
            return ("us_only", f"{loc} · {visa}") if us_visa else ("worldwide", loc)
    if any(re.search(r"\((?:us|usa|united states)\)", r, re.I) for r in remote) or us_visa:
        return "us_only", f"{loc} · {visa}".strip(" ·")
    flag = check(text)
    if flag and flag["level"] == "strong":
        return "us_only", flag["quote"]
    return "unstated", loc


def company_badge(jobs: list[dict]) -> tuple[str, str]:
    if not jobs:
        return "no_roles", ""
    best = min((job_badge(j) for j in jobs), key=lambda b: ORDER.index(b[0]))
    return best

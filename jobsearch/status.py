"""Application status rules. Status only moves forward; Rejected can follow anything."""

FOUND = "Found"
APPLIED = "Applied"
CONFIRMED = "Confirmed"
ASSESSMENT = "Assessment"
INTERVIEW = "Interview"
OFFER = "Offer"
REJECTED = "Rejected"

ORDER = [FOUND, APPLIED, CONFIRMED, ASSESSMENT, INTERVIEW, OFFER]

# Email classifier categories -> status they imply.
CATEGORY_STATUS = {
    "confirmation": CONFIRMED,
    "assessment": ASSESSMENT,
    "interview": INTERVIEW,
    "offer": OFFER,
    "rejection": REJECTED,
}

_ALIASES = {s.lower(): s for s in ORDER + [REJECTED]}
_ALIASES.update(
    {"rejection": REJECTED, "interviewing": INTERVIEW, "offered": OFFER, "filled": APPLIED}
)


def normalize(raw: str | None) -> str | None:
    """Map a free-form status from the sheet to a known one, or None."""
    if not raw:
        return None
    return _ALIASES.get(raw.strip().lower())


def advance(current: str | None, new: str) -> str | None:
    """Return the status to store, or None if `new` would not be a change."""
    current = normalize(current)
    if current == new:
        return None
    if new == REJECTED:
        return REJECTED
    if current == REJECTED:
        # Something after a rejection (e.g. an interview invite) reopens it.
        return new if new in (INTERVIEW, OFFER) else None
    if current is None:
        return new
    return new if ORDER.index(new) > ORDER.index(current) else None

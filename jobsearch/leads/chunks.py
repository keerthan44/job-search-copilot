"""Long text for a small model.

Qwen 2.5 7B runs with an 8k context, so no page goes to it whole:
  1. split by structure first (the caller's: one deal paragraph, one feed item), then
  2. `split` here: windows of about `size` characters cut at paragraph (else sentence) breaks, each
     overlapping the previous by about `overlap` characters so a fact on a boundary is in one piece;
  3. map: Qwen reads one window and returns facts, each with a quote; `quoted` drops a fact whose
     quote isn't in that window (so a made-up fact can't get in);
  4. reduce: `merge` in code, not by another model call.
"""

import re
import unicodedata

SIZE = 7000  # characters (~2,200 tokens): room for the instructions, a schema and the reply in 8k
OVERLAP = 800


def split(text: str, size: int = SIZE, overlap: int = OVERLAP) -> list[str]:
    text = (text or "").strip()
    if len(text) <= size:
        return [text] if text else []
    parts = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
    pieces: list[str] = []
    for p in parts:  # a paragraph longer than a window is cut at sentences, then hard
        while len(p) > size:
            cut = max(p.rfind(". ", 0, size), p.rfind("\n", 0, size))
            cut = cut + 1 if cut > size // 2 else size
            pieces.append(p[:cut])
            p = p[cut:].lstrip()
        if p.strip():
            pieces.append(p)
    windows, cur = [], ""
    for p in pieces:
        if cur and len(cur) + len(p) + 2 > size:
            windows.append(cur)
            tail = cur[-overlap:]
            cut = tail.find("\n")
            cur = (tail[cut + 1 :] if 0 <= cut < len(tail) - 1 else tail) + "\n\n" + p
        else:
            cur = f"{cur}\n\n{p}" if cur else p
    if cur:
        windows.append(cur)
    return windows


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").lower()
    s = (
        s.replace("’", "'")
        .replace("‘", "'")
        .replace("“", '"')
        .replace("”", '"')
        .replace("–", "-")
        .replace("—", "-")
    )
    return re.sub(r"\s+", " ", s).strip()


def quoted(quote: str, text: str, min_len: int = 4) -> bool:
    """The quote is in the text (case, spacing and curly quotes ignored), and long enough to mean something."""
    q = norm(quote).strip(" .\"'")
    return len(q) >= min_len and q in norm(text)


def keep_quoted(items: list[dict], text: str, quote_key: str = "quote") -> list[dict]:
    return [i for i in items or [] if isinstance(i, dict) and quoted(i.get(quote_key) or "", text)]


def merge(sheets: list[dict], lists: tuple[str, ...], fields: tuple[str, ...]) -> dict:
    """Fact sheets from several windows into one. List facts are unioned (deduped by their normalised
    value); a single field takes the longest value seen, and the other different values are kept under
    `conflicts` so the panel sees them."""
    out: dict = {k: [] for k in lists}
    conflicts: dict[str, list[str]] = {}
    for k in lists:
        seen = set()
        for s in sheets:
            for item in s.get(k) or []:
                key = (
                    norm(item.get("value") or item.get("quote") or "")
                    if isinstance(item, dict)
                    else norm(str(item))
                )
                if key and key not in seen:
                    seen.add(key)
                    out[k].append(item)
    for f in fields:
        vals = [s[f] for s in sheets if isinstance(s.get(f), str) and s[f].strip()]
        uniq = list(dict.fromkeys(v.strip() for v in vals))
        out[f] = max(uniq, key=len) if uniq else None
        others = [v for v in uniq if v != out[f] and norm(v) not in norm(out[f] or "")]
        if others:
            conflicts[f] = others
    out["conflicts"] = conflicts
    return out

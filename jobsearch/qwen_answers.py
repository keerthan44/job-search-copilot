"""The fallback when Claude can't answer (usage limit, out of tokens, an error): the local Qwen.

Qwen is far weaker than Claude and can't take the whole resume, job and journey notes in one prompt
and keep track of it, so the work is cut small:
  1. Sections: the resume by heading, the job description, the journey-note chunks that share the
     most words with the questions, and the Q&A examples.
  2. One extraction call per section: "which facts here help with which question?" (quotes, not prose).
  3. The findings are grouped per question.
  4. One writing call per question, with only its grouped facts, its closest Q&A examples and the
     answering rules. The answer is checked like Claude's (answers.fits); a missing fact becomes a
     Slack ask, as with Claude.
"""

import logging
import re
from pathlib import Path

from rapidfuzz import fuzz

from .llm import contains_secret

log = logging.getLogger(__name__)

SECTION_WORDS = 700  # a chunk Qwen reads in one go
JOURNEY_CHUNKS = 4  # journey-note chunks kept (the best keyword matches)
MAX_FACTS = 12  # per question, into the writing call
STOP = set(
    [
        "the",
        "a",
        "an",
        "and",
        "or",
        "of",
        "to",
        "in",
        "for",
        "on",
        "with",
        "at",
        "by",
        "from",
        "is",
        "are",
        "was",
        "be",
        "as",
        "it",
        "this",
        "that",
        "your",
        "you",
        "our",
        "we",
        "i",
        "my",
        "me",
        "what",
        "why",
        "how",
        "do",
        "does",
        "did",
        "have",
        "has",
        "will",
        "would",
        "can",
        "could",
        "tell",
        "us",
        "about",
        "please",
        "describe",
    ]
)

EXTRACT_SYSTEM = """You help answer job application questions for Keerthan Gopalakrishnan, a software engineer.
You get ONE section of source material and a list of questions. For each question, copy the facts from
THIS section that would help answer it: names, numbers, technologies, dates, results. Copy them close to
how they are written. When a fact is about work at a job or a project, start it with that employer or
project name ("Blue Machines AI: ..."). Never add anything that isn't in the section. Most questions will
have no facts in a given section: give them an empty list."""

WRITE_SYSTEM = """{instructions}

You are answering ONE question, and you only have the facts listed under FACTS (gathered from Keerthan's
resume, notes and the job description) and his example answers. Use nothing else.
- THE JOB is the company Keerthan is applying to. He has NOT worked there. Each fact says where it came from:
  work in "Resume" or "Notes" facts was done at the employer named in that fact, never at THE JOB's company.
- For a years-of-experience question with no more specific number, use his overall years from the resume.
- If the question needs a fact that isn't there (salary, notice period, a start date, a visa detail), set
  "answer" to null and write a short plain question for Keerthan in "ask". Otherwise "ask" is null."""


def _words(text: str) -> set[str]:
    return {
        w for w in re.findall(r"[a-z0-9][a-z0-9+#.\-]{2,}", (text or "").lower()) if w not in STOP
    }


def chunk(text: str, size: int = SECTION_WORDS) -> list[str]:
    words = text.split()
    return [" ".join(words[i : i + size]) for i in range(0, len(words), size)] if words else []


def resume_sections(resume: str) -> list[tuple[str, str]]:
    """(name, text) per heading (a line in capitals), and within one, per entry: a job or project starts
    at a title line like "Blue Machines AI | Forward Deployed Engineer | ...". The entry's name goes in
    the section name, so every fact Qwen finds there says where the work was done."""
    out, heading, name, lines = [], "Resume top", "Resume top", []

    def flush():
        if "".join(lines).strip():
            out.append((name, "\n".join(lines)))

    for line in resume.splitlines():
        text = line.strip()
        if re.fullmatch(r"[A-Z][A-Z &/]{3,}", text):
            flush()
            heading = f"Resume: {text.title()}"
            name, lines = heading, []
        elif " | " in text and not text.startswith(("-", "•")) and heading != "Resume top":
            flush()
            name, lines = f"{heading}: {text.split(' | ')[0].strip()}", [line]
        else:
            lines.append(line)
    flush()
    sections = []
    for n, t in out:
        parts = chunk(t)
        sections += [(n if len(parts) == 1 else f"{n} ({i + 1})", p) for i, p in enumerate(parts)]
    return sections


def journey_chunks(journeys: Path, about: str, keep: int = JOURNEY_CHUNKS) -> list[tuple[str, str]]:
    """The journey-note chunks sharing the most words with `about` (the questions and the job)."""
    want = _words(about)
    scored = []
    for f in sorted(Path(journeys).rglob("*.md")) if journeys and Path(journeys).exists() else []:
        try:
            text = f.read_text(errors="ignore")
        except OSError:
            continue
        for i, part in enumerate(chunk(text)):
            score = len(want & _words(part))
            if score:
                scored.append((score, f"Notes: {f.parent.name}/{f.name} ({i + 1})", part))
    scored.sort(key=lambda s: -s[0])
    return [(name, part) for _, name, part in scored[:keep]]


def closest_examples(label: str, qa: list[tuple[str, str]], n: int = 3) -> list[tuple[str, str]]:
    ranked = sorted(qa, key=lambda r: -fuzz.token_set_ratio(label.lower(), (r[0] or "").lower()))
    return [
        r for r in ranked[:n] if fuzz.token_set_ratio(label.lower(), (r[0] or "").lower()) >= 40
    ]


def _questions(fields: list[dict]) -> str:
    return "\n".join(f"- {f['id']}: {f.get('label') or '?'}" for f in fields)


def extract(llm, name: str, text: str, fields: list[dict]) -> dict[str, list[str]]:
    """{field id: [facts]} from one section."""
    ids = [f["id"] for f in fields]
    schema = {
        "type": "object",
        "properties": {
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "enum": ids},
                        "facts": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["id", "facts"],
                },
            }
        },
        "required": ["findings"],
    }
    prompt = f"SECTION: {name}\n{text}\n\nQUESTIONS (id: question)\n{_questions(fields)}\n\nList the facts per question id."
    try:
        out = llm.json(EXTRACT_SYSTEM, prompt, schema)
    except Exception:
        log.exception("Qwen couldn't read section %s", name)
        return {}
    found = {}
    for item in out.get("findings") or []:
        facts = [str(x).strip() for x in item.get("facts") or [] if str(x).strip()]
        if item.get("id") in ids and facts:
            found.setdefault(item["id"], []).extend(facts)
    return found


def write(
    llm, instructions: str, f: dict, facts: list[str], examples: list[tuple[str, str]], job: dict
) -> dict:
    """{answer, ask} for one question from its facts."""
    spec = [f"Question: {f.get('label') or '?'}", f"Field type: {f.get('type') or 'text'}"]
    if f.get("options"):
        spec.append("Answer with exactly one of: " + " | ".join(f["options"]))
    if f.get("max_len"):
        spec.append(f"At most {f['max_len']} characters.")
    if f.get("required"):
        spec.append("Required.")
    ex = "\n\n".join(f"Q: {q}\nA: {a}" for q, a in examples) or "(none)"
    facts_text = "\n".join(f"- {x}" for x in facts) or "(none found)"
    prompt = (
        f"THE JOB\nCompany: {job.get('company') or '?'}\nRole: {job.get('role') or '?'}\n"
        f"{(job.get('description') or '')[:1500]}\n\nFACTS\n{facts_text}\n\nEXAMPLE ANSWERS (his voice)\n{ex}\n\n"
        + "\n".join(spec)
        + "\n\nWrite the answer."
    )
    schema = {
        "type": "object",
        "properties": {"answer": {"type": ["string", "null"]}, "ask": {"type": ["string", "null"]}},
        "required": ["answer", "ask"],
    }
    try:
        out = llm.json(WRITE_SYSTEM.format(instructions=instructions), prompt, schema)
    except Exception:
        log.exception("Qwen couldn't write the answer to %s", f.get("label"))
        return {"answer": None, "ask": None}
    if contains_secret(out.get("answer")):  # never typed into a form; a person answers it
        log.warning(
            "dropped Qwen's answer to %r: it looks like it contains a secret (key/token)",
            (f.get("label") or "?")[:80],
        )
        return {"answer": None, "ask": f.get("label") or "?"}
    return {"answer": out.get("answer"), "ask": out.get("ask")}


def answer(
    llm,
    instructions: str,
    fields: list[dict],
    job: dict,
    resume: str,
    qa: list[tuple[str, str]],
    journeys: Path,
    notes: list[tuple[str, str]] | None = None,
) -> dict:
    """The same shape as Claude's answer: {"answers": [{id, answer, ask}]}."""
    about = " ".join(
        [
            *(f.get("label") or "" for f in fields),
            job.get("company") or "",
            job.get("role") or "",
            (job.get("description") or "")[:2000],
        ]
    )
    sections = resume_sections(resume)
    sections += [
        (f"Job description ({i + 1})", part)
        for i, part in enumerate(chunk((job.get("description") or "")[:12000]))
    ]
    # The lookup's excerpts (by meaning) when there are any, else the best keyword matches.
    sections += [(f"Notes: {n}", t) for n, t in notes] if notes else journey_chunks(journeys, about)
    facts: dict[str, list[str]] = {f["id"]: [] for f in fields}
    for name, text in sections:
        for fid, found in extract(llm, name, text, fields).items():
            facts[fid] += [f"[{name}] {x}" for x in found if f"[{name}] {x}" not in facts[fid]]
    log.info("Qwen fallback: %d sections read for %d questions", len(sections), len(fields))
    return {
        "answers": [
            {
                "id": f["id"],
                **write(
                    llm,
                    instructions,
                    f,
                    facts[f["id"]][:MAX_FACTS],
                    closest_examples(f.get("label") or "", qa),
                    job,
                ),
            }
            for f in fields
        ]
    }

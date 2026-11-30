"""Finds what a form's questions need, so only that goes to the model.

Before this, Claude got all ~75 Q&A rows and browsed the journey-notes folder itself, file by file:
about 5 turns and 130k tokens a form. Now the notes and the Q&A rows are indexed once with a small
local embedding model (Ollama, qwen3-embedding:0.6b), which matches by meaning, so a note that
describes the same work in other words is still found. Each question's best note excerpts and
closest example answers are picked here and pasted into one prompt, with no file tools.

Ranking is hybrid: embedding similarity and shared words, merged by reciprocal rank, so an exact
name ("Temporal", "Kraftx") still counts. If the embedding model can't be reached, it's words only.
The index lives in the tracker DB (lookup_chunks) and re-embeds only files or rows that changed.
"""

import hashlib
import json
import logging
import math
import re
import sqlite3
import urllib.request
from array import array
from pathlib import Path

log = logging.getLogger(__name__)

EMBED_MODEL = "qwen3-embedding:0.6b"
CHUNK_WORDS = 250  # one note excerpt
NOTE_WORDS = 7000  # note excerpts per form, in all
# Per question: 8 excerpts for a written answer, 2 for a short field. Tested on 107 past long
# answers: 8 excerpts held 45% more of the facts the submitted answer used than 4 did. A reranker on top
# (Qwen3-Reranker-0.6B, jina-reranker-v3.5) didn't help: Qwen's picks were worse, jina's a tie.
NOTES_LONG, NOTES_SHORT = 8, 2
EXAMPLES_PER_QUESTION = 3
MIN_EXAMPLE_SIM = 0.45  # an example answer this unlike the question isn't worth its tokens
RRF_K = 60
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
        "any",
    ]
)
QUERY_TASK = "Given a job application question, find notes and past answers that help answer it"


def _words(text: str) -> set[str]:
    return {
        w for w in re.findall(r"[a-z0-9][a-z0-9+#.\-]{2,}", (text or "").lower()) if w not in STOP
    }


def _cos(a, b) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class Embedder:
    """Ollama embeddings. On the CPU by default: the 0.6B model is quick there, and the
    6 GB GPU is left to the text and page-reading models. gpu=True puts it back on the GPU."""

    def __init__(
        self,
        host: str = "http://127.0.0.1:11434",
        model: str = EMBED_MODEL,
        timeout: int = 120,
        gpu: bool = False,
    ):
        self.host, self.model, self.timeout, self.gpu = host.rstrip("/"), model, timeout, gpu

    def __call__(self, texts: list[str]) -> list[list[float]]:
        out = []
        for i in range(0, len(texts), 32):
            payload = {"model": self.model, "input": texts[i : i + 32]}
            if not self.gpu:
                payload["options"] = {"num_gpu": 0}  # no layers on the GPU
            else:
                from .gpu import ollama_options

                # CPU only while the pilot model holds the GPU
                payload["options"] = ollama_options()
            body = json.dumps(payload).encode()
            req = urllib.request.Request(
                f"{self.host}/api/embed", data=body, headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                out += json.loads(r.read())["embeddings"]
        return out


def note_chunks(path: Path, text: str, size: int = CHUNK_WORDS) -> list[tuple[str, str]]:
    """(name, text) excerpts of one notes file: split at markdown headings, then into `size`-word
    pieces, each named after its file and heading so the model knows where it's from."""
    name = f"{path.parent.name}/{path.name}"
    out, heading, lines = [], "", []

    def flush():
        words = " ".join(lines).split()
        for i in range(0, len(words), size):
            out.append(
                (f"{name}{' › ' + heading if heading else ''}", " ".join(words[i : i + size]))
            )

    for line in text.splitlines():
        if m := re.match(r"#{1,4}\s+(.+)", line):
            flush()
            heading, lines = m.group(1).strip()[:80], []
        else:
            lines.append(line)
    flush()
    return out


class Lookup:
    def __init__(self, conn: sqlite3.Connection, journeys: Path | None, embed=None):
        self.conn, self.journeys, self.embed = conn, Path(journeys) if journeys else None, embed
        conn.execute(
            "CREATE TABLE IF NOT EXISTS lookup_chunks (kind TEXT NOT NULL, source TEXT NOT NULL, "
            "stamp TEXT NOT NULL, name TEXT, text TEXT NOT NULL, extra TEXT, vec BLOB)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_lookup_source ON lookup_chunks(kind, source)")

    # ---- the index ----------------------------------------------------------------------
    def _vectors(self, texts: list[str]) -> list[bytes | None]:
        if not self.embed or not texts:
            return [None] * len(texts)
        try:
            return [array("f", v).tobytes() for v in self.embed(texts)]
        except Exception as e:
            log.warning("embedding model unavailable (%s): lookup by words only", e)
            self.embed = None
            return [None] * len(texts)

    def _replace(
        self,
        kind: str,
        source: str,
        stamp: str,
        rows: list[tuple[str, str, str | None]],
        embed_texts: list[str],
    ):
        vecs = self._vectors(embed_texts)
        self.conn.execute("DELETE FROM lookup_chunks WHERE kind = ? AND source = ?", (kind, source))
        self.conn.executemany(
            "INSERT INTO lookup_chunks(kind, source, stamp, name, text, extra, vec) VALUES(?, ?, ?, ?, ?, ?, ?)",
            [(kind, source, stamp, n, t, x, v) for (n, t, x), v in zip(rows, vecs)],
        )

    def _stale(self, kind: str, source: str, stamp: str) -> bool:
        row = self.conn.execute(
            "SELECT stamp, MIN(vec IS NOT NULL) AS embedded FROM lookup_chunks WHERE kind = ? AND source = ?",
            (kind, source),
        ).fetchone()
        return not row or row["stamp"] != stamp or (self.embed is not None and not row["embedded"])

    def refresh(self, qa: list[tuple[str, str]]) -> dict:
        """Index changed notes files and Q&A rows; drop gone ones. Returns counts re-indexed."""
        done = {"notes": 0, "qa": 0}
        files = (
            sorted(self.journeys.rglob("*.md")) if self.journeys and self.journeys.exists() else []
        )
        keep = set()
        for f in files:
            source, stamp = str(f), str(int(f.stat().st_mtime))
            keep.add(source)
            if not self._stale("note", source, stamp):
                continue
            chunks = note_chunks(f, f.read_text(errors="ignore"))
            self._replace(
                "note",
                source,
                stamp,
                [(n, t, None) for n, t in chunks],
                [f"{n}\n{t}" for n, t in chunks],
            )
            done["notes"] += 1
        for (source,) in self.conn.execute(
            "SELECT DISTINCT source FROM lookup_chunks WHERE kind = 'note'"
        ).fetchall():
            if source not in keep:
                self.conn.execute(
                    "DELETE FROM lookup_chunks WHERE kind = 'note' AND source = ?", (source,)
                )
        stamp = hashlib.sha1(json.dumps(qa).encode()).hexdigest()
        if self._stale("qa", "sheet", stamp):
            self._replace("qa", "sheet", stamp, [(None, q, a) for q, a in qa], [q for q, _ in qa])
            done["qa"] = len(qa)
        return done

    # ---- finding ------------------------------------------------------------------------
    def _rank(self, kind: str, query: str, qvec) -> list[tuple[float, float, sqlite3.Row]]:
        """(merged score, similarity, row), best first."""
        rows = self.conn.execute(
            "SELECT rowid, name, text, extra, vec FROM lookup_chunks WHERE kind = ?", (kind,)
        ).fetchall()
        want = _words(query)
        by_words = sorted(rows, key=lambda r: -len(want & _words(f"{r['name'] or ''} {r['text']}")))
        sims = {
            r["rowid"]: _cos(qvec, array("f", r["vec"]))
            for r in rows
            if qvec is not None and r["vec"]
        }
        by_vec = sorted(rows, key=lambda r: -sims.get(r["rowid"], -1)) if sims else []
        score = {}
        for ranking, weight in ((by_vec, 1.0), (by_words, 0.6 if sims else 1.0)):
            for i, r in enumerate(ranking):
                score[r["rowid"]] = score.get(r["rowid"], 0) + weight / (RRF_K + i)
        return sorted(
            ((score[r["rowid"]], sims.get(r["rowid"], 0.0), r) for r in rows), key=lambda x: -x[0]
        )

    def find(self, fields: list[dict], job: dict, note_words: int = NOTE_WORDS) -> dict:
        """{"notes": [(name, text)], "examples": [(question, answer)]} for these fields."""
        about = f"{job.get('role') or ''} at {job.get('company') or ''}"
        queries = [f"{f.get('label') or ''} ({about})" for f in fields]
        qvecs = [None] * len(queries)
        if self.embed:
            try:
                qvecs = self.embed([f"Instruct: {QUERY_TASK}\nQuery: {q}" for q in queries])
            except Exception as e:
                log.warning("embedding model unavailable (%s): lookup by words only", e)
        examples, seen_q = [], set()
        notes_per_q, wants = [], []
        for f, q, v in zip(fields, queries, qvecs):
            long = f.get("type") == "textarea" or (f.get("max_len") or 0) > 300
            wants.append(NOTES_LONG if long else NOTES_SHORT)
            # The 2 closest always (they carry his voice), a third only when it's really about this.
            for i, (_, sim, r) in enumerate(self._rank("qa", q, v)[:EXAMPLES_PER_QUESTION]):
                if (i < 2 or v is None or sim >= MIN_EXAMPLE_SIM) and r["text"] not in seen_q:
                    seen_q.add(r["text"])
                    examples.append((r["text"], r["extra"]))
            notes_per_q.append(
                [
                    r
                    for _, _, r in self._rank(
                        "note", f"{q} {(job.get('description') or '')[:300]}", v
                    )[: NOTES_LONG * 2]
                ]
            )
        # Round-robin over the questions, so each gets its best excerpts before any gets more.
        notes, seen, words = [], set(), 0
        for depth in range(NOTES_LONG * 2):
            for ranked, want in zip(notes_per_q, wants):
                if depth < len(ranked) and ranked[depth]["rowid"] not in seen:
                    r = ranked[depth]
                    n = len(r["text"].split())
                    if words + n > note_words or depth >= want:
                        continue
                    seen.add(r["rowid"])
                    notes.append((r["name"], r["text"]))
                    words += n
        return {"notes": notes, "examples": examples}

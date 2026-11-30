"""Every model call, kept as a benchmark: the aim is to move the work from
Claude to open models, and that needs Claude's own calls to test them against.

Each call to Claude (`claude -p`) or a local model (Ollama chat, the decision model) appends one JSON
line to data/benchmark/calls/<date>.jsonl:
  at, backend (claude | ollama | decision), model, task (the calling function), prompt, system,
  schema / args, output (raw), usage (tokens), seconds, error, files (copied images).
Images Claude was pointed at (page screenshots) are copied beside it, since their temp folder goes.
The page pilot also keeps its page structure in data/benchmark/pilot_steps (page_pilot.record).

The folder is kept under benchmark.max_gb (default 12 GB): past it, the oldest days go first.
Local only (data/ is gitignored); nothing here is sent anywhere.
"""

import datetime
import inspect
import json
import logging
import shutil
import threading
from pathlib import Path

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent / "data" / "benchmark"
MAX_GB = 12.0
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp"}
# a folder bigger than this (the notes folder) is named, not copied
MAX_COPY_BYTES = 20 * 1024 * 1024

_lock = threading.Lock()
_writes = 0


def configure(root: Path | None = None, max_gb: float | None = None) -> None:
    global ROOT, MAX_GB
    if root is not None:
        ROOT = Path(root)
    if max_gb is not None:
        MAX_GB = float(max_gb)


def caller(skip: tuple[str, ...] = ("jobsearch.llm", "jobsearch.bench")) -> str:
    """The first function outside the model wrappers: what the call was for."""
    for f in inspect.stack()[2:12]:
        mod = f.frame.f_globals.get("__name__", "")
        if mod not in skip:
            return f"{mod.removeprefix('jobsearch.')}.{f.function}"
    return "?"


def _images(dirs) -> list[Path]:
    out = []
    for d in dirs or ():
        d = Path(d)
        if not d.is_dir():
            continue
        files = [p for p in d.rglob("*") if p.is_file()]
        if sum(p.stat().st_size for p in files) > MAX_COPY_BYTES:
            continue
        out += [p for p in files if p.suffix.lower() in IMAGE_EXT]
    return out


def record(
    backend: str,
    model: str | None,
    task: str,
    prompt,
    *,
    system: str | None = None,
    schema=None,
    args=None,
    output=None,
    usage=None,
    seconds: float | None = None,
    error: str | None = None,
    image_dirs=(),
    images_b64: list[str] | None = None,
) -> None:
    """Append one call. Never raises: recording must not break the work."""
    global _writes
    try:
        now = datetime.datetime.now(datetime.UTC)
        stamp = now.strftime("%Y%m%dT%H%M%S%f")
        day = ROOT / "calls"
        files = []
        with _lock:
            day.mkdir(parents=True, exist_ok=True)
            for i, p in enumerate(_images(image_dirs)):
                dest = day / "files" / f"{stamp}-{i}{p.suffix.lower()}"
                dest.parent.mkdir(exist_ok=True)
                shutil.copyfile(p, dest)
                files.append({"name": p.name, "file": str(dest.relative_to(ROOT))})
            for i, b in enumerate(images_b64 or ()):
                import base64

                dest = day / "files" / f"{stamp}-b{i}.jpg"
                dest.parent.mkdir(exist_ok=True)
                dest.write_bytes(base64.b64decode(b.split(",", 1)[-1]))
                files.append({"name": f"image{i}", "file": str(dest.relative_to(ROOT))})
            row = {
                "at": now.isoformat(),
                "backend": backend,
                "model": model,
                "task": task,
                "system": system,
                "prompt": prompt,
                "schema": schema,
                "args": args,
                "output": output,
                "usage": usage,
                "seconds": None if seconds is None else round(seconds, 2),
                "error": error,
                "files": files,
            }
            with open(day / f"{now:%Y-%m-%d}.jsonl", "a") as f:
                f.write(json.dumps(row, default=str) + "\n")
            _writes += 1
            if _writes % 50 == 1:
                prune()
    except Exception:
        log.exception("couldn't record the model call")


def size_bytes(root: Path | None = None) -> int:
    root = root or ROOT
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file()) if root.exists() else 0


def prune(root: Path | None = None, max_gb: float | None = None) -> int:
    """Delete the oldest days (their .jsonl and files) until the folder is under the cap."""
    root = root or ROOT
    cap = (max_gb if max_gb is not None else MAX_GB) * 1024**3
    total = size_bytes(root)
    if total <= cap:
        return 0
    by_day: dict[str, list[Path]] = {}
    for p in root.rglob("*"):
        if p.is_file():
            # 2026-11-13.jsonl | 20261113T…
            key = p.name[:10] if p.suffix == ".jsonl" else p.name[:8]
            by_day.setdefault(key.replace("-", ""), []).append(p)
    removed = 0
    for day in sorted(by_day):
        if total <= cap:
            break
        for p in by_day[day]:
            total -= p.stat().st_size
            p.unlink()
            removed += 1
    log.info("benchmark folder over %.1f GB: removed %d oldest files", cap / 1024**3, removed)
    return removed

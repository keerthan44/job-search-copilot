"""jobsearch/bench.py: every model call is kept, with its prompt, output, tokens and images."""

import json
import os
import stat

from jobsearch import bench
from jobsearch.llm import ClaudeCLI

FAKE_CLAUDE = """#!/bin/sh
cat > /dev/null
echo '{"structured_output": {"answer": "hi"}, "usage": {"input_tokens": 12, "output_tokens": 3}, "num_turns": 1, "total_cost_usd": 0.01, "modelUsage": {"claude-sonnet-5-5": {}}}'
"""


def _calls(root):
    return [
        json.loads(x)
        for f in sorted((root / "calls").glob("*.jsonl"))
        for x in f.read_text().splitlines()
    ]


def test_a_claude_call_is_kept_with_prompt_schema_tokens_task_and_screenshot(
    tmp_path, _benchmark_dir
):
    exe = tmp_path / "claude"
    exe.write_text(FAKE_CLAUDE)
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    shots = tmp_path / "shots"
    shots.mkdir()
    (shots / "page.jpg").write_bytes(b"\xff\xd8jpeg")
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}}
    out = ClaudeCLI("sonnet", binary=str(exe)).structured("Which button?", schema, add_dirs=[shots])
    assert out == {"answer": "hi"}
    (row,) = _calls(_benchmark_dir)
    assert (
        row["backend"] == "claude"
        and row["model"] == "claude-sonnet-5-5"
        and row["prompt"] == "Which button?"
    )
    assert row["schema"] == schema and row["output"]["structured_output"] == {"answer": "hi"}
    assert row["usage"]["input_tokens"] == 12 and row["usage"]["total_cost_usd"] == 0.01
    assert (
        row["task"]
        == "tests.test_bench.test_a_claude_call_is_kept_with_prompt_schema_tokens_task_and_screenshot"
        or row["task"].endswith(
            "test_a_claude_call_is_kept_with_prompt_schema_tokens_task_and_screenshot"
        )
    )
    (f,) = row["files"]
    assert (
        _benchmark_dir / f["file"]
    ).read_bytes() == b"\xff\xd8jpeg"  # kept after its temp folder goes


def test_a_failed_call_is_kept_with_its_error(tmp_path, _benchmark_dir):
    exe = tmp_path / "claude"
    exe.write_text(
        '#!/bin/sh\necho \'{"is_error": true, "result": "usage limit reached"}\'\necho oops >&2\nexit 3\n'
    )
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    try:
        # one account: one call to check
        ClaudeCLI(binary=str(exe), accounts=["work"]).text("hello")
    except Exception:
        pass
    (row,) = _calls(_benchmark_dir)
    assert (
        row["prompt"] == "hello"
        and "CalledProcessError" in row["error"]
        and "stderr: oops" in row["error"]
    )
    assert row["output"]["result"] == "usage limit reached"  # why it failed is kept


def test_past_the_size_cap_the_oldest_days_go_first(tmp_path):
    root = tmp_path / "b"
    (root / "calls" / "files").mkdir(parents=True)
    for day, stamp in (
        ("2026-11-01", "20261101"),
        ("2026-11-02", "20261102"),
        ("2026-11-03", "20261103"),
    ):
        (root / "calls" / f"{day}.jsonl").write_bytes(b"x" * 400)
        (root / "calls" / "files" / f"{stamp}T000000-0.jpg").write_bytes(b"y" * 400)
    removed = bench.prune(root, max_gb=1700 / 1024**3)  # room for two days
    assert removed == 2
    left = sorted(p.name for p in root.rglob("*") if p.is_file())
    assert left == sorted(
        ["20261102T000000-0.jpg", "20261103T000000-0.jpg", "2026-11-02.jsonl", "2026-11-03.jsonl"]
    )
    assert os.path.exists(root / "calls" / "2026-11-03.jsonl")

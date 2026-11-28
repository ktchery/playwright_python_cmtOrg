"""MCP server that exposes the thecmt.org test suite to an AI agent.

Three tools, read-mostly by design:

    run_smoke_suite          run the smoke set (headless) and return a pass/fail summary
    fetch_last_failure_trace return the newest trace, screenshots and videos, and what failed
    query_flaky_tests        report which tests have unstable history

What it will NOT do, and why:

* It cannot run anything that posts to the live contact form. The marker expression is a
  constant in suite_tools.py, not a parameter. The site has no staging environment, so a
  real submission lands in a real nonprofit's inbox.
* It cannot edit a test file. The suite was built to catch tests that pass while verifying
  nothing, and an agent allowed to rewrite tests can recreate that at speed. Proposals stay
  with a human, the same rule heal_selector.py follows.
* It rate limits itself. The suite runs against production, so a loop gets a cooldown.

Run it:   mcp_server/.venv/bin/python mcp_server/server.py        (stdio transport)
"""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from mcp.server.mcpserver import MCPServer

sys.path.insert(0, str(Path(__file__).resolve().parent))
import suite_tools as st  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
SUITE_PYTHON = REPO / "venv" / "bin" / "python"      # the suite's own environment
HISTORY = REPO / ".mcp_runs" / "history.jsonl"
LOCK = REPO / ".mcp_runs" / "run.lock"
RUN_TIMEOUT_SECONDS = 300

mcp = MCPServer("cmtorg-test-suite")


@mcp.tool()
def run_smoke_suite() -> dict:
    """Run the thecmt.org smoke tests headless against the live site and summarize the result.

    Never runs tests that submit the real contact form. Refuses to start while another run is
    in progress or within the cooldown window after the last run.
    """
    records = st.load_history(HISTORY)
    wait = st.cooldown_remaining(st.last_run_epoch(records))
    if wait:
        return {"ran": False, "reason": f"cooldown: the suite hits live production, retry in {wait}s"}

    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with LOCK.open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"ran": False, "reason": "another run is already in progress"}

        with tempfile.TemporaryDirectory() as tmp:
            junit = Path(tmp) / "junit.xml"
            cmd = [
                str(SUITE_PYTHON), "-m", "pytest",
                "-m", st.SMOKE_EXPR,
                "-p", "no:cacheprovider",
                "--junitxml", str(junit),
                "-q",
            ]
            env = {**os.environ, "HEADLESS": "1"}
            try:
                proc = subprocess.run(
                    cmd, cwd=REPO, env=env, capture_output=True, text=True, timeout=RUN_TIMEOUT_SECONDS
                )
            except subprocess.TimeoutExpired:
                return {"ran": True, "ok": False, "reason": f"timed out after {RUN_TIMEOUT_SECONDS}s"}

            if not junit.exists():
                return {
                    "ran": True, "ok": False, "exit_code": proc.returncode,
                    "reason": "pytest produced no result file",
                    "stderr_tail": proc.stderr[-600:],
                }
            summary = st.parse_junit(junit.read_text(encoding="utf-8"))

    st.append_history(HISTORY, st.history_record(summary))
    bad = [t for t in summary["tests"] if t["outcome"] in ("failed", "error")]
    return {
        "ran": True,
        "ok": proc.returncode == 0,
        "exit_code": proc.returncode,
        "marker_expression": st.SMOKE_EXPR,
        "counts": summary["counts"],
        "failures": bad,
        "all_tests": [{"test": t["test"], "outcome": t["outcome"], "seconds": t["seconds"]} for t in summary["tests"]],
    }


@mcp.tool()
def fetch_last_failure_trace() -> dict:
    """Return where the newest Playwright trace, failure screenshots and videos are, and what failed last.

    Open a trace with:  npx playwright show-trace <path>   (or the playwright show-trace command).
    """
    records = st.load_history(HISTORY)
    last_failed = []
    if records:
        last_failed = [t for t, o in records[-1]["outcomes"].items() if o in ("failed", "error")]

    shots = sorted(REPO.glob("error_*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
    videos = sorted((REPO / "videos").glob("*")) if (REPO / "videos").exists() else []
    return {
        "last_run_failed_tests": last_failed,
        "last_run_recorded": records[-1]["ts"] if records else None,
        "trace": st.describe_file(st.newest([REPO / "trace.zip"])),
        "screenshots": [st.describe_file(p) for p in shots[:5]],
        "newest_video": st.describe_file(st.newest(videos)),
    }


@mcp.tool()
def query_flaky_tests(min_runs: int = 2) -> dict:
    """Report which tests have an unstable history.

    A test that both passed and failed is flaky. A test that only ever fails is broken, and is
    listed separately. Documented known-flaky tests are included even without history.
    """
    return st.flaky_report(st.load_history(HISTORY), max(1, int(min_runs)))


if __name__ == "__main__":
    mcp.run()

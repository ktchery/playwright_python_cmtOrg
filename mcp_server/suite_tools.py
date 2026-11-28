"""Pure, offline helpers behind the MCP server. Standard library only.

Kept apart from server.py so they can be unit tested without the MCP SDK, a browser, or
the network. The server is a thin wrapper that adds the transport and runs the suite.

Safety rules that live here, not in the server, so a test can pin them:

* SMOKE_EXPR is a constant. The caller cannot widen the marker expression, so an agent
  cannot ask for a run that posts to the real contact form.
* A cooldown between runs. The suite hits live production (there is no staging site), so
  an agent in a loop must not be able to hammer it.
"""

from __future__ import annotations

import json
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

# Hard-coded on purpose. `submits_real_form` tests land in a real nonprofit's inbox.
SMOKE_EXPR = "smoke and not submits_real_form"
COOLDOWN_SECONDS = 120

# Known instability that is documented rather than derived. The smoke run does not
# include this test, so run history alone would never surface it.
DOCUMENTED_FLAKY = {
    "test_contact_page_negative": (
        "About 4 in 5 reliable headless. The React form binds its handlers after load with "
        "no dependable readiness signal. Excluded from CI and documented rather than "
        "papered over with a longer sleep."
    ),
}


def cooldown_remaining(last_run_epoch: float | None, now: float | None = None) -> int:
    """Seconds still to wait before another run is allowed. 0 means go."""
    if last_run_epoch is None:
        return 0
    now = time.time() if now is None else now
    return max(0, int(COOLDOWN_SECONDS - (now - last_run_epoch)))


def parse_junit(xml_text: str) -> dict:
    """Turn pytest's junit XML into a plain summary.

    Outcome per test is one of passed, failed, error, skipped. Failure messages are
    truncated so a long traceback cannot flood the agent's context.
    """
    root = ET.fromstring(xml_text)
    cases = []
    for case in root.iter("testcase"):
        outcome, message = "passed", ""
        for child in case:
            if child.tag == "failure":
                outcome, message = "failed", child.get("message") or (child.text or "")
            elif child.tag == "error":
                outcome, message = "error", child.get("message") or (child.text or "")
            elif child.tag == "skipped":
                outcome, message = "skipped", child.get("message") or ""
        cases.append(
            {
                "test": case.get("name", ""),
                "outcome": outcome,
                "seconds": round(float(case.get("time", "0") or 0), 2),
                "message": " ".join(message.split())[:300],
            }
        )
    counts = {k: sum(1 for c in cases if c["outcome"] == k) for k in ("passed", "failed", "error", "skipped")}
    return {"counts": counts, "tests": cases}


def history_record(summary: dict, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    return {
        "ts": now.isoformat(timespec="seconds"),
        "epoch": now.timestamp(),
        "outcomes": {c["test"]: c["outcome"] for c in summary["tests"]},
    }


def append_history(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")


def load_history(path: Path) -> list[dict]:
    if not path.exists():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # a torn write must not break the query
    return records


def last_run_epoch(records: list[dict]) -> float | None:
    return records[-1]["epoch"] if records else None


def flaky_report(records: list[dict], min_runs: int = 2) -> dict:
    """Which tests have an unstable history.

    A test is flaky when it has BOTH passed and failed across the recorded runs. A test that
    only ever fails is broken, not flaky, and is reported separately: that distinction is the
    whole point of the query, because the fix for each is different.
    """
    per_test: dict[str, list[str]] = {}
    for rec in records:
        for test, outcome in rec.get("outcomes", {}).items():
            if outcome in ("passed", "failed", "error"):
                per_test.setdefault(test, []).append(outcome)

    flaky, always_failing = [], []
    for test, outcomes in per_test.items():
        runs = len(outcomes)
        if runs < min_runs:
            continue
        bad = sum(1 for o in outcomes if o != "passed")
        row = {"test": test, "runs": runs, "failures": bad, "failure_rate": round(bad / runs, 2)}
        if bad == runs:
            always_failing.append(row)
        elif bad > 0:
            flaky.append(row)

    flaky.sort(key=lambda r: (-r["failure_rate"], -r["runs"]))
    return {
        "runs_recorded": len(records),
        "flaky": flaky,
        "always_failing": always_failing,
        "documented_flaky": DOCUMENTED_FLAKY,
        "note": (
            "History covers only runs started through this server. The documented entries come "
            "from the project notes and are not derived from history."
        ),
    }


def newest(paths: list[Path]) -> Path | None:
    paths = [p for p in paths if p.exists()]
    return max(paths, key=lambda p: p.stat().st_mtime) if paths else None


def describe_file(path: Path | None, now: float | None = None) -> dict | None:
    if path is None:
        return None
    now = time.time() if now is None else now
    st = path.stat()
    return {
        "path": str(path),
        "bytes": st.st_size,
        "modified": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(timespec="seconds"),
        "age_minutes": round((now - st.st_mtime) / 60, 1),
    }

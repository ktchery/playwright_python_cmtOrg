"""Offline tests for the MCP server's helpers. No browser, no network, no MCP SDK.

These pin the rules that make an agent-triggered run safe: the marker expression cannot be
widened, runs are rate limited, and a test that only ever fails is not called flaky.
"""

import json
from datetime import datetime, timezone

import pytest

import suite_tools as st

pytestmark = pytest.mark.unit

JUNIT = """<?xml version="1.0"?>
<testsuites><testsuite name="pytest" tests="4">
  <testcase classname="t" name="test_ok" time="1.2"/>
  <testcase classname="t" name="test_bad" time="0.5">
    <failure message="assert 1 == 2
  where it broke">trace</failure>
  </testcase>
  <testcase classname="t" name="test_err" time="0.1"><error message="boom"/></testcase>
  <testcase classname="t" name="test_skip" time="0"><skipped message="no browser"/></testcase>
</testsuite></testsuites>"""


def test_smoke_expression_excludes_real_form_submissions():
    assert "not submits_real_form" in st.SMOKE_EXPR
    assert st.SMOKE_EXPR.startswith("smoke")


def test_parse_junit_counts_and_outcomes():
    out = st.parse_junit(JUNIT)
    assert out["counts"] == {"passed": 1, "failed": 1, "error": 1, "skipped": 1}
    by_name = {t["test"]: t for t in out["tests"]}
    assert by_name["test_bad"]["outcome"] == "failed"
    assert "\n" not in by_name["test_bad"]["message"]


def test_failure_message_is_truncated():
    long_msg = "x" * 5000
    xml = f'<testsuite><testcase name="t" time="0"><failure message="{long_msg}"/></testcase></testsuite>'
    assert len(st.parse_junit(xml)["tests"][0]["message"]) <= 300


def test_cooldown_blocks_a_second_run_inside_the_window():
    assert st.cooldown_remaining(None) == 0
    assert st.cooldown_remaining(1000.0, now=1000.0 + 30) == st.COOLDOWN_SECONDS - 30
    assert st.cooldown_remaining(1000.0, now=1000.0 + st.COOLDOWN_SECONDS + 1) == 0


def _rec(**outcomes):
    return {"ts": "t", "epoch": 0.0, "outcomes": outcomes}


def test_flaky_means_both_passed_and_failed():
    records = [_rec(a="passed", b="failed"), _rec(a="failed", b="failed"), _rec(a="passed", b="failed")]
    report = st.flaky_report(records)
    assert [r["test"] for r in report["flaky"]] == ["a"]
    assert [r["test"] for r in report["always_failing"]] == ["b"]


def test_a_test_with_too_little_history_is_not_judged():
    assert st.flaky_report([_rec(a="failed")], min_runs=2)["flaky"] == []


def test_skipped_runs_do_not_count_against_a_test():
    records = [_rec(a="skipped"), _rec(a="passed"), _rec(a="passed")]
    report = st.flaky_report(records)
    assert report["flaky"] == [] and report["always_failing"] == []


def test_documented_flaky_test_is_reported_even_with_no_history():
    assert "test_contact_page_negative" in st.flaky_report([])["documented_flaky"]


def test_history_roundtrip_survives_a_torn_line(tmp_path):
    path = tmp_path / "h.jsonl"
    st.append_history(path, st.history_record(st.parse_junit(JUNIT), now=datetime(2026, 1, 1, tzinfo=timezone.utc)))
    with path.open("a") as fh:
        fh.write('{"half written\n')
    records = st.load_history(path)
    assert len(records) == 1 and records[0]["outcomes"]["test_ok"] == "passed"
    assert st.last_run_epoch(records) == records[0]["epoch"]


def test_describe_file_handles_a_missing_trace(tmp_path):
    assert st.describe_file(st.newest([tmp_path / "nope.zip"])) is None

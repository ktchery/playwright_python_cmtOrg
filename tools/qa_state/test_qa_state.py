"""Offline tests for qa_state.py. No network, no Jira, no model. Run: python3 -m pytest -q"""
import json
from pathlib import Path

import pytest

import qa_state as q

YES = lambda prompt, expected: True     # stands in for a human typing at a terminal
NO_TTY = lambda prompt, expected: False  # what an agent's shell gets
HUMAN = "Kironde Chery"

TICKET = """**Problem.** The three video tests always pass.

**Acceptance criteria**
1. Each video test loads the venue page under test, and fails if that page doesn't embed the expected video.
2. Each test also confirms that the embedded video's address responds successfully.
3. **Proof of the fix:** when pointed at a video that exists on YouTube but isn't on the page, the test fails.
4. A test that checks only whether YouTube is reachable isn't counted as coverage of the page.
"""


def criteria_echo():
    return [{"id": c["id"], "text": c["text"]} for c in q.extract_criteria(TICKET)]


def case(cid, covers, **kw):
    base = {"id": cid, "covers": covers, "priority": "P1", "type": "positive",
            "automation": "automated", "steps": ["load page"], "expected": "video embedded"}
    base.update(kw)
    return base


def good_plan():
    return {"ticket": "CMT-6", "criteria": criteria_echo(),
            "cases": [case("TC1", ["AC1"]), case("TC2", ["AC2"]),
                      case("TC3", ["AC3"], type="negative"), case("TC4", ["AC4"], type="negative")],
            "does_not_cover": ["playback quality"]}


@pytest.fixture
def env(tmp_path):
    issue = tmp_path / "CMT-6.md"
    issue.write_text(TICKET)
    store = q.Store(tmp_path / "qa_state.json")
    return tmp_path, issue, store


def write(tmp_path, name, obj):
    p = tmp_path / name
    p.write_text(json.dumps(obj))
    return p


def to_coverage_verified(env):
    tmp, issue, store = env
    q.cmd_extract(store, "CMT-6", issue, "qa-agent")
    return q.cmd_submit_plan(store, "CMT-6", write(tmp, "plan.json", good_plan()), "designer")


# ---- extraction -------------------------------------------------------------

def test_extracts_numbered_criteria_verbatim():
    c = q.extract_criteria(TICKET)
    assert [x["id"] for x in c] == ["AC1", "AC2", "AC3", "AC4"]
    assert c[2]["text"].startswith("Proof of the fix:")        # markdown bold stripped


def test_extracts_from_jira_adf_json(tmp_path):
    adf = {"fields": {"description": {"type": "doc", "content": [
        {"type": "heading", "content": [{"type": "text", "text": "Acceptance criteria"}]},
        {"type": "orderedList", "content": [
            {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "First rule."}]}]},
            {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Second rule."}]}]},
        ]}]}}}
    p = write(tmp_path, "issue.json", adf)
    assert [c["text"] for c in q.extract_criteria(q.load_description(p))] == ["First rule.", "Second rule."]


def test_no_criteria_goes_to_needs_clarification(env):
    tmp, _, store = env
    vague = tmp / "vague.md"
    vague.write_text("Make the gallery work properly.")
    t = q.cmd_extract(store, "CMT-99", vague, "qa-agent")
    assert t["state"] == q.NEEDS_CLARIFICATION


# ---- the handoff and coverage gates -------------------------------------------

def test_happy_path_reaches_coverage_verified(env):
    t = to_coverage_verified(env)
    assert t["state"] == "COVERAGE_VERIFIED"
    assert t["coverage"]["covered"] == t["coverage"]["total"] == 4


def test_missing_criterion_blocks(env):
    tmp, issue, store = env
    q.cmd_extract(store, "CMT-6", issue, "qa-agent")
    plan = good_plan()
    plan["cases"] = [c for c in plan["cases"] if c["covers"] != ["AC4"]]
    with pytest.raises(q.GateFailure, match="3/4 criteria covered.*AC4"):
        q.cmd_submit_plan(store, "CMT-6", write(tmp, "plan.json", plan), "designer")
    assert store.get("CMT-6")["state"] == "CRITERIA_EXTRACTED"


def test_paraphrased_criterion_is_a_handoff_mismatch(env):
    tmp, issue, store = env
    q.cmd_extract(store, "CMT-6", issue, "qa-agent")
    plan = good_plan()
    plan["criteria"][1]["text"] = "The video URL works."            # paraphrase
    with pytest.raises(q.GateFailure, match=r"HANDOFF MISMATCH.*AC2"):
        q.cmd_submit_plan(store, "CMT-6", write(tmp, "plan.json", plan), "designer")
    assert store.get("CMT-6")["state"] == "CRITERIA_EXTRACTED"


def test_dropped_criterion_in_echo_is_a_handoff_mismatch(env):
    tmp, issue, store = env
    q.cmd_extract(store, "CMT-6", issue, "qa-agent")
    plan = good_plan()
    plan["criteria"] = plan["criteria"][:3]
    with pytest.raises(q.GateFailure, match=r"HANDOFF MISMATCH.*AC4"):
        q.cmd_submit_plan(store, "CMT-6", write(tmp, "plan.json", plan), "designer")


def test_case_citing_a_criterion_not_on_the_ticket_blocks(env):
    tmp, issue, store = env
    q.cmd_extract(store, "CMT-6", issue, "qa-agent")
    plan = good_plan()
    plan["cases"].append(case("TC9", ["AC7"]))
    with pytest.raises(q.GateFailure, match="not on the ticket"):
        q.cmd_submit_plan(store, "CMT-6", write(tmp, "plan.json", plan), "designer")


def test_designer_questions_route_to_clarification(env):
    tmp, issue, store = env
    q.cmd_extract(store, "CMT-6", issue, "qa-agent")
    plan = good_plan()
    plan["questions"] = ["AC2: does 'responds successfully' mean HTTP 200 only?"]
    t = q.cmd_submit_plan(store, "CMT-6", write(tmp, "plan.json", plan), "designer")
    assert t["state"] == q.NEEDS_CLARIFICATION


def test_invalid_plan_shape_blocks(env):
    tmp, issue, store = env
    q.cmd_extract(store, "CMT-6", issue, "qa-agent")
    plan = good_plan()
    plan["cases"][0]["priority"] = "urgent"
    plan["cases"][1]["automation"] = "not_provable_in_ci"           # no reason given
    with pytest.raises(q.GateFailure, match="priority must be.*needs a reason"):
        q.cmd_submit_plan(store, "CMT-6", write(tmp, "plan.json", plan), "designer")


# ---- order is enforced ------------------------------------------------------------

def test_cannot_skip_straight_to_approval(env):
    _, issue, store = env
    q.cmd_extract(store, "CMT-6", issue, "qa-agent")
    with pytest.raises(q.GateFailure, match="not allowed from CRITERIA_EXTRACTED"):
        q.cmd_approve(store, "CMT-6", HUMAN, confirm=YES)


# ---- the quality gate (judge scores) ---------------------------------------------

def scores(low=None):
    s = {f"TC{i}": {"score": 0.92, "reason": "tests its criterion directly"} for i in range(1, 5)}
    if low:
        s[low] = {"score": 0.4, "reason": "checks YouTube, not the page"}
    return s


def test_low_score_is_flagged_and_human_can_accept(env):
    tmp, _, store = env
    to_coverage_verified(env)
    with pytest.raises(q.GateFailure, match="TC4 \\(0.40"):
        q.cmd_score(store, "CMT-6", write(tmp, "s.json", scores(low="TC4")), 0.8, "judge")
    assert store.get("CMT-6")["state"] == "COVERAGE_VERIFIED"
    t = q.cmd_accept_low(store, "CMT-6", "TC4", by=HUMAN, reason="intended negative check", confirm=YES)
    assert t["state"] == "PLAN_SCORED"


def test_judge_must_score_every_case(env):
    tmp, _, store = env
    to_coverage_verified(env)
    s = scores()
    del s["TC3"]
    with pytest.raises(q.GateFailure, match="missing: \\['TC3'\\]"):
        q.cmd_score(store, "CMT-6", write(tmp, "s.json", s), 0.8, "judge")


def test_agent_cannot_approve(env):
    tmp, _, store = env
    to_coverage_verified(env)
    q.cmd_score(store, "CMT-6", write(tmp, "s.json", scores()), 0.8, "judge")
    for name in ["claude", "Claude Code", "qa-agent", "AI Reviewer", "Kironde", ""]:
        with pytest.raises(q.GateFailure, match="must name the human"):
            q.cmd_approve(store, "CMT-6", name, confirm=YES)
    assert store.get("CMT-6")["state"] == "PLAN_SCORED"


def test_refused_approval_is_logged(env):
    tmp, _, store = env
    to_coverage_verified(env)
    q.cmd_score(store, "CMT-6", write(tmp, "s.json", scores()), 0.8, "judge")
    with pytest.raises(q.GateFailure):
        q.cmd_approve(store, "CMT-6", "Claude Code", confirm=YES)
    saved = json.loads((tmp / "qa_state.json").read_text())
    assert "GATE FAILED (approve)" in saved["tickets"]["CMT-6"]["history"][-1]["note"]


def test_approval_without_a_terminal_is_refused(env):
    tmp, _, store = env
    to_coverage_verified(env)
    q.cmd_score(store, "CMT-6", write(tmp, "s.json", scores()), 0.8, "judge")
    with pytest.raises(q.GateFailure, match="human at a terminal"):
        q.cmd_approve(store, "CMT-6", HUMAN, confirm=NO_TTY)
    assert store.get("CMT-6")["state"] == "PLAN_SCORED"


def test_agent_cannot_accept_low_scores(env):
    tmp, _, store = env
    to_coverage_verified(env)
    with pytest.raises(q.GateFailure):
        q.cmd_score(store, "CMT-6", write(tmp, "s.json", scores(low="TC4")), 0.8, "judge")
    with pytest.raises(q.GateFailure, match="must name the human"):
        q.cmd_accept_low(store, "CMT-6", "TC4", by="claude", reason="fine", confirm=YES)
    with pytest.raises(q.GateFailure, match="human at a terminal"):
        q.cmd_accept_low(store, "CMT-6", "TC4", by=HUMAN, reason="fine", confirm=NO_TTY)
    assert store.get("CMT-6")["state"] == "COVERAGE_VERIFIED"


# ---- revised plans ------------------------------------------------------------

def test_plan_blocked_at_coverage_can_be_resubmitted(env):
    tmp, issue, store = env
    q.cmd_extract(store, "CMT-6", issue, "qa-agent")
    bad = good_plan()
    bad["cases"] = [c for c in bad["cases"] if c["covers"] != ["AC4"]]
    with pytest.raises(q.GateFailure, match="COVERAGE GATE"):
        q.cmd_submit_plan(store, "CMT-6", write(tmp, "bad.json", bad), "designer")
    t = q.cmd_submit_plan(store, "CMT-6", write(tmp, "good.json", good_plan()), "designer")
    assert t["state"] == "COVERAGE_VERIFIED"


def test_no_resubmit_after_scoring_is_complete(env):
    tmp, _, store = env
    to_coverage_verified(env)
    with pytest.raises(q.GateFailure):
        q.cmd_score(store, "CMT-6", write(tmp, "s.json", scores(low="TC4")), 0.8, "judge")
    q.cmd_accept_low(store, "CMT-6", "TC4", by=HUMAN, reason="ok", confirm=YES)  # now PLAN_SCORED
    with pytest.raises(q.GateFailure, match="not allowed from PLAN_SCORED"):
        q.cmd_submit_plan(store, "CMT-6", write(tmp, "p2.json", good_plan()), "designer")


def test_revised_plan_from_quality_gate_needs_fresh_scores(env):
    tmp, _, store = env
    to_coverage_verified(env)
    with pytest.raises(q.GateFailure):
        q.cmd_score(store, "CMT-6", write(tmp, "s.json", scores(low="TC4")), 0.8, "judge")
    revised = good_plan()
    revised["cases"][3]["expected"] = "test fails when the page lacks the expected video ID"
    t = q.cmd_submit_plan(store, "CMT-6", write(tmp, "p2.json", revised), "designer")
    assert t["state"] == "COVERAGE_VERIFIED"
    assert "scores" not in t and "accepted_low" not in t
    with pytest.raises(q.GateFailure, match="not allowed from COVERAGE_VERIFIED"):
        q.cmd_approve(store, "CMT-6", HUMAN, confirm=YES)


# ---- requirement drift ---------------------------------------------------------

def test_changed_ticket_invalidates_the_plan(env):
    tmp, issue, store = env
    to_coverage_verified(env)
    issue.write_text(TICKET.replace("responds successfully", "returns HTTP 200"))
    t = q.cmd_extract(store, "CMT-6", issue, "qa-agent")
    assert t["state"] == "CRITERIA_EXTRACTED"
    assert "plan" not in t and len(t["drift"]) == 1
    assert any("REQUIREMENT DRIFT" in h["note"] for h in t["history"])


# ---- review side: map, CI, verdict -------------------------------------------------

def to_fix_named(env):
    tmp, _, store = env
    to_coverage_verified(env)
    q.cmd_score(store, "CMT-6", write(tmp, "s.json", scores()), 0.8, "judge")
    q.cmd_approve(store, "CMT-6", HUMAN, confirm=YES)
    return q.cmd_fix(store, "CMT-6", "b3cd861", "developer")


def mapping(**override):
    m = {f"TC{i}": {"test": f"test_video_{i}", "status": "covered", "reason": "asserts on the page"}
         for i in range(1, 5)}
    m.update(override)
    return m


def test_full_path_ready_for_done(env):
    tmp, _, store = env
    to_fix_named(env)
    q.cmd_map(store, "CMT-6", write(tmp, "m.json", mapping()), "qa-agent")
    results = {f"test_video_{i}": "passed" for i in range(1, 5)}
    t = q.cmd_ci(store, "CMT-6", write(tmp, "r.json", results), "https://github.com/x/y/actions/runs/1", "qa-agent")
    assert t["verdict"] == "ready for Done"
    assert "| AC1:" in q.render_trace(t)
    assert q.cmd_posted(store, "CMT-6", "https://jira/comment/1", "qa-agent")["state"] == "TRACE_POSTED"


def test_failed_or_partial_sends_it_back(env):
    tmp, _, store = env
    to_fix_named(env)
    m = mapping(TC2={"test": "test_video_2", "status": "partial", "reason": "checks status code only"})
    q.cmd_map(store, "CMT-6", write(tmp, "m.json", m), "qa-agent")
    results = {"test_video_1": "passed", "test_video_2": "passed", "test_video_3": "failed", "test_video_4": "passed"}
    t = q.cmd_ci(store, "CMT-6", write(tmp, "r.json", results), "https://ci/run/2", "qa-agent")
    assert t["verdict"].startswith("back to In Progress") and "TC2" in t["verdict"] and "TC3" in t["verdict"]


def test_mapper_cannot_relabel_a_case_as_not_provable(env):
    tmp, _, store = env
    to_fix_named(env)
    m = mapping(TC3={"test": None, "status": "not_provable_in_ci", "reason": "hard to test"})
    with pytest.raises(q.GateFailure, match="needs a plan change"):
        q.cmd_map(store, "CMT-6", write(tmp, "m.json", m), "qa-agent")


def test_fix_must_be_a_sha_or_pr(env):
    tmp, _, store = env
    to_coverage_verified(env)
    q.cmd_score(store, "CMT-6", write(tmp, "s.json", scores()), 0.8, "judge")
    q.cmd_approve(store, "CMT-6", HUMAN, confirm=YES)
    with pytest.raises(q.GateFailure, match="not a commit SHA"):
        q.cmd_fix(store, "CMT-6", "fixed it", "developer")


def test_every_gate_failure_is_in_the_history(env):
    tmp, issue, store = env
    q.cmd_extract(store, "CMT-6", issue, "qa-agent")
    plan = good_plan()
    plan["criteria"][0]["text"] = "something else"
    with pytest.raises(q.GateFailure):
        q.cmd_submit_plan(store, "CMT-6", write(tmp, "plan.json", plan), "designer")
    saved = json.loads((tmp / "qa_state.json").read_text())
    assert "GATE FAILED" in saved["tickets"]["CMT-6"]["history"][-1]["note"]


# ---- a rejected revision must not damage the record ---------------------------

def test_rejected_revision_keeps_the_old_plan(env):
    tmp, _, store = env
    to_coverage_verified(env)
    reworded = good_plan()
    reworded["criteria"][1]["text"] = "The video URL works."
    with pytest.raises(q.GateFailure, match="HANDOFF MISMATCH"):
        q.cmd_submit_plan(store, "CMT-6", write(tmp, "p2.json", reworded), "designer")
    t = store.get("CMT-6")
    assert t["state"] == "COVERAGE_VERIFIED" and "plan" in t
    q.cmd_score(store, "CMT-6", write(tmp, "s.json", scores()), 0.8, "judge")   # no KeyError
    assert store.get("CMT-6")["state"] == "PLAN_SCORED"


# ---- clarifications must be quotes of real ticket comments --------------------

ANSWER = "A removed video fails even if YouTube still answers."


def issue_with_comment(tmp, comment_text):
    adf = lambda txt: {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": txt}]}]}
    issue = {"fields": {"description": TICKET, "comment": {"comments": [{"body": adf(comment_text)}]}}}
    return write(tmp, "issue.json", issue)


def test_verbatim_clarification_is_accepted(tmp_path):
    store = q.Store(tmp_path / "qa_state.json")
    q.cmd_extract(store, "CMT-6", issue_with_comment(tmp_path, "Product answers: 2. " + ANSWER), "qa-agent")
    plan = good_plan()
    plan["clarifications"] = [{"source": "Jira comment", "text": ANSWER}]
    assert q.cmd_submit_plan(store, "CMT-6", write(tmp_path, "p.json", plan), "designer")["state"] == "COVERAGE_VERIFIED"


def test_invented_clarification_is_refused(tmp_path):
    store = q.Store(tmp_path / "qa_state.json")
    q.cmd_extract(store, "CMT-6", issue_with_comment(tmp_path, ANSWER), "qa-agent")
    plan = good_plan()
    plan["clarifications"] = [{"source": "Jira comment", "text": "Any response counts as success."}]
    with pytest.raises(q.GateFailure, match="UNVERIFIED CLARIFICATION"):
        q.cmd_submit_plan(store, "CMT-6", write(tmp_path, "p.json", plan), "designer")


def test_new_comment_is_picked_up_without_drift(tmp_path):
    store = q.Store(tmp_path / "qa_state.json")
    q.cmd_extract(store, "CMT-6", issue_with_comment(tmp_path, "nothing yet"), "qa-agent")
    t = q.cmd_extract(store, "CMT-6", issue_with_comment(tmp_path, ANSWER), "qa-agent")
    assert t["state"] == "CRITERIA_EXTRACTED" and not t.get("drift")
    assert any(q.normalize(ANSWER) in c for c in t["comments"])


def test_revision_with_a_coverage_gap_keeps_the_old_plan(env):
    tmp, _, store = env
    to_coverage_verified(env)
    gap = good_plan()
    gap["cases"] = [c for c in gap["cases"] if c["covers"] != ["AC4"]]
    with pytest.raises(q.GateFailure, match="COVERAGE GATE"):
        q.cmd_submit_plan(store, "CMT-6", write(tmp, "gap.json", gap), "designer")
    t = store.get("CMT-6")
    assert t["state"] == "COVERAGE_VERIFIED" and len(t["plan"]["cases"]) == 4


def test_clipped_quote_is_refused(tmp_path):
    store = q.Store(tmp_path / "qa_state.json")
    full = "2. Redirects are allowed if the final response is 200."
    q.cmd_extract(store, "CMT-6", issue_with_comment(tmp_path, full), "qa-agent")
    for clipped in ["Redirects are allowed", "Redirects are allowed."]:
        plan = good_plan()
        plan["clarifications"] = [{"source": "Jira comment", "text": clipped}]
        with pytest.raises(q.GateFailure, match="UNVERIFIED CLARIFICATION"):
            q.cmd_submit_plan(store, "CMT-6", write(tmp_path, "p.json", plan), "designer")
    plan = good_plan()
    plan["clarifications"] = [{"source": "Jira comment", "text": "Redirects are allowed if the final response is 200."}]
    assert q.cmd_submit_plan(store, "CMT-6", write(tmp_path, "p.json", plan), "designer")["state"] == "COVERAGE_VERIFIED"


def test_manual_case_counts_only_when_a_human_records_a_pass(env):
    tmp, _, store = env
    to_coverage_verified(env)
    t = store.get("CMT-6")
    t["plan"]["cases"][3]["automation"] = "manual"
    store.save()
    q.cmd_score(store, "CMT-6", write(tmp, "s.json", scores()), 0.8, "judge")
    q.cmd_approve(store, "CMT-6", HUMAN, confirm=YES)
    q.cmd_fix(store, "CMT-6", "b3cd861", "developer")
    m = mapping(TC4={"test": None, "status": "missing", "reason": "manual check"})
    q.cmd_map(store, "CMT-6", write(tmp, "m.json", m), "qa-agent")
    with pytest.raises(q.GateFailure, match="must name the human"):
        q.cmd_manual(store, "CMT-6", "TC4", "passed", "looked fine", "claude", confirm=YES)
    with pytest.raises(q.GateFailure, match="not a manual case"):
        q.cmd_manual(store, "CMT-6", "TC1", "passed", "x", HUMAN, confirm=YES)
    q.cmd_manual(store, "CMT-6", "TC4", "passed", "screenshot tc4.png", HUMAN, confirm=YES)
    results = {f"test_video_{i}": "passed" for i in range(1, 4)}
    t = q.cmd_ci(store, "CMT-6", write(tmp, "r.json", results), "https://ci/run/9", "qa-agent")
    assert t["verdict"] == "ready for Done"
    assert "manual: passed by Kironde Chery" in q.render_trace(t)


def test_unrecorded_manual_case_blocks_done(env):
    tmp, _, store = env
    to_coverage_verified(env)
    store.get("CMT-6")["plan"]["cases"][3]["automation"] = "manual"
    q.cmd_score(store, "CMT-6", write(tmp, "s.json", scores()), 0.8, "judge")
    q.cmd_approve(store, "CMT-6", HUMAN, confirm=YES)
    q.cmd_fix(store, "CMT-6", "b3cd861", "developer")
    q.cmd_map(store, "CMT-6", write(tmp, "m.json", mapping(TC4={"test": None, "status": "missing", "reason": "manual"})), "qa-agent")
    t = q.cmd_ci(store, "CMT-6", write(tmp, "r.json", {f"test_video_{i}": "passed" for i in range(1, 4)}), "https://ci/run/9", "qa-agent")
    assert "TC4" in t["verdict"] and t["verdict"].startswith("back to In Progress")


def test_accept_several_low_scores_with_one_confirmation(env):
    tmp, _, store = env
    to_coverage_verified(env)
    s = scores(low="TC4"); s["TC1"] = {"score": 0.5, "reason": "weak"}
    with pytest.raises(q.GateFailure):
        q.cmd_score(store, "CMT-6", write(tmp, "s.json", s), 0.8, "judge")
    asked = []
    t = q.cmd_accept_low(store, "CMT-6", ["TC1", "TC4"], HUMAN, "covered elsewhere",
                         confirm=lambda p, e: asked.append(p) or True)
    assert len(asked) == 1 and t["state"] == "PLAN_SCORED"


def test_signoff_accepts_and_approves_with_one_confirmation(env):
    tmp, _, store = env
    to_coverage_verified(env)
    with pytest.raises(q.GateFailure):
        q.cmd_score(store, "CMT-6", write(tmp, "s.json", scores(low="TC4")), 0.8, "judge")
    with pytest.raises(q.GateFailure, match="not listed"):
        q.cmd_signoff(store, "CMT-6", HUMAN, [], "", confirm=YES)
    asked = []
    t = q.cmd_signoff(store, "CMT-6", HUMAN, ["TC4"], "negative check",
                      confirm=lambda p, e: asked.append(p) or True)
    assert len(asked) == 1 and t["state"] == "PLAN_APPROVED"


def test_signoff_refuses_an_agent(env):
    tmp, _, store = env
    to_coverage_verified(env)
    q.cmd_score(store, "CMT-6", write(tmp, "s.json", scores()), 0.8, "judge")
    with pytest.raises(q.GateFailure, match="human at a terminal"):
        q.cmd_signoff(store, "CMT-6", HUMAN, confirm=NO_TTY)
    assert store.get("CMT-6")["state"] == "PLAN_SCORED"


def test_write_during_the_prompt_is_not_erased(env):
    """Another process writes to the file while signoff waits for the human."""
    tmp, issue, store = env
    to_coverage_verified(env)
    q.cmd_score(store, "CMT-6", write(tmp, "s.json", scores()), 0.8, "judge")
    def human_while_other_writes(prompt, expected):
        other = q.Store(store.path)
        q.cmd_extract(other, "CMT-13", issue, "qa-agent")
        return True
    q.cmd_signoff(store, "CMT-6", HUMAN, confirm=human_while_other_writes)
    after = q.Store(store.path)
    assert after.get("CMT-6")["state"] == "PLAN_APPROVED"
    assert "CMT-13" in after.data["tickets"]


def test_refusal_after_the_prompt_keeps_the_other_write(env):
    tmp, issue, store = env
    to_coverage_verified(env)
    q.cmd_score(store, "CMT-6", write(tmp, "s.json", scores()), 0.8, "judge")
    def wrong_key_while_other_writes(prompt, expected):
        q.cmd_extract(q.Store(store.path), "CMT-13", issue, "qa-agent")
        return "typed 'x'"
    with pytest.raises(q.GateFailure):
        q.cmd_approve(store, "CMT-6", HUMAN, confirm=wrong_key_while_other_writes)
    assert "CMT-13" in q.Store(store.path).data["tickets"]

#!/usr/bin/env python3
"""
qa_state.py: the state machine for the requirements-to-verified-coverage pipeline.

Every handoff between agents goes through this file as structured data, never
free text. A ticket can only move forward when the gate for that move passes.
The gates are code, not model judgement, except the plan-quality score, which
comes from a separate judge and is checked against a threshold here.

State is kept in qa_state.json (one record per ticket, with a full history).

States, in order:
  PULLED -> CRITERIA_EXTRACTED -> PLAN_DRAFTED -> COVERAGE_VERIFIED -> PLAN_SCORED
  -> PLAN_APPROVED -> FIX_NAMED -> SUITE_MAPPED -> CI_PROVEN -> TRACE_POSTED
Side state:
  NEEDS_CLARIFICATION  (no testable criteria, or the designer asked questions)

Standard library only, so it can be copied into any repo.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import sys
from pathlib import Path

STATES = [
    "PULLED",
    "CRITERIA_EXTRACTED",
    "PLAN_DRAFTED",
    "COVERAGE_VERIFIED",
    "PLAN_SCORED",
    "PLAN_APPROVED",
    "FIX_NAMED",
    "SUITE_MAPPED",
    "CI_PROVEN",
    "TRACE_POSTED",
]
NEEDS_CLARIFICATION = "NEEDS_CLARIFICATION"

# Which states each command may start from. Anything else is an illegal skip.
ALLOWED_FROM = {
    # A revised plan may replace a blocked or flagged one. Anything scored or
    # accepted for the old plan is discarded (see cmd_submit_plan).
    "submit-plan": {"CRITERIA_EXTRACTED", NEEDS_CLARIFICATION, "PLAN_DRAFTED", "COVERAGE_VERIFIED"},
    "score": {"COVERAGE_VERIFIED"},
    "accept-low": {"COVERAGE_VERIFIED"},
    "approve": {"PLAN_SCORED"},
    "signoff": {"COVERAGE_VERIFIED", "PLAN_SCORED"},
    "fix": {"PLAN_APPROVED"},
    "map": {"FIX_NAMED"},
    "manual": {"SUITE_MAPPED"},
    "ci": {"SUITE_MAPPED"},
    "posted": {"CI_PROVEN"},
}

PRIORITIES = {"P1", "P2", "P3"}
CASE_TYPES = {"positive", "negative", "boundary", "regression"}
AUTOMATION = {"automated", "manual", "not_provable_in_ci"}
MAP_STATUS = {"covered", "partial", "missing", "not_provable_in_ci"}
DEFAULT_THRESHOLD = 0.8


class GateFailure(Exception):
    """A gate refused the move. The ticket stays where it is."""


# --------------------------------------------------------------------------
# Criteria extraction (code, not a model)
# --------------------------------------------------------------------------

def _adf_to_text(node, depth=0) -> str:
    """Flatten Atlassian Document Format to text, numbering ordered lists."""
    if isinstance(node, list):
        return "".join(_adf_to_text(n, depth) for n in node)
    if not isinstance(node, dict):
        return ""
    t = node.get("type")
    if t == "text":
        return node.get("text", "")
    if t == "hardBreak":
        return "\n"
    if t == "orderedList":
        start = (node.get("attrs") or {}).get("order", 1)
        out = []
        for i, item in enumerate(node.get("content", []), start):
            out.append(f"{i}. " + _adf_to_text(item.get("content", []), depth + 1).strip())
        return "\n".join(out) + "\n"
    if t == "bulletList":
        return "\n".join("- " + _adf_to_text(i.get("content", []), depth + 1).strip()
                         for i in node.get("content", [])) + "\n"
    inner = _adf_to_text(node.get("content", []), depth)
    if t in ("paragraph", "heading", "listItem"):
        return inner + "\n"
    return inner


def load_description(path: Path) -> str:
    """Accept a Jira issue as JSON (REST or MCP output) or as plain/markdown text."""
    raw = path.read_text(encoding="utf-8")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    desc = data
    for key in ("fields", "description"):
        if isinstance(desc, dict) and key in desc:
            desc = desc[key]
    if isinstance(desc, dict):          # ADF document
        return _adf_to_text(desc)
    if isinstance(desc, str):
        return desc
    raise GateFailure("Could not find a description in the issue JSON.")


def load_comments(path: Path) -> list[str]:
    """Comment bodies from a Jira issue JSON (REST or MCP output). Plain text issues have none."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    fields = data.get("fields", data) if isinstance(data, dict) else {}
    block = fields.get("comment") or fields.get("comments") or data.get("comments") or []
    items = block.get("comments", []) if isinstance(block, dict) else block
    out = []
    for c in items if isinstance(items, list) else []:
        body = c.get("body") if isinstance(c, dict) else c
        text = _adf_to_text(body) if isinstance(body, (dict, list)) else (body or "")
        if text.strip():
            out.append(normalize(text))
    return out


_HEADING = re.compile(r"^\s*(?:#+\s*|\*\*)?\s*acceptance criteria\b", re.I)
_NUMBERED = re.compile(r"^\s*(\d+)[.)]\s+(.*\S)\s*$")
_NEXT_SECTION = re.compile(r"^\s*(?:#+\s+\S|\*\*[^*]+\*\*\s*$|[A-Z][A-Za-z ]{2,40}:\s*$)")


def normalize(text: str) -> str:
    """Whitespace and markdown emphasis do not count as a change to a criterion."""
    text = re.sub(r"[*_`]+", "", text)
    return re.sub(r"\s+", " ", text).strip()


def extract_criteria(description: str) -> list[dict]:
    lines = description.splitlines()
    start = next((i for i, l in enumerate(lines) if _HEADING.match(l)), None)
    if start is None:
        return []
    criteria, current = [], None
    for line in lines[start + 1:]:
        m = _NUMBERED.match(line)
        if m:
            current = {"id": f"AC{m.group(1)}", "text": m.group(2)}
            criteria.append(current)
        elif not line.strip():
            continue
        elif _NEXT_SECTION.match(line) and criteria:
            break
        elif current is not None:            # wrapped continuation line
            current["text"] += " " + line.strip()
    for c in criteria:
        c["text"] = normalize(c["text"])
    return criteria


def criteria_hash(criteria: list[dict]) -> str:
    body = "\n".join(f"{c['id']}:{normalize(c['text'])}" for c in criteria)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# State file
# --------------------------------------------------------------------------

def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path):
        self.path = path
        self.data = json.loads(path.read_text()) if path.exists() else {"tickets": {}}

    def reload(self):
        """Re-read the file. Used after waiting on a human, so a write made by another
        process during the wait is not erased by this one's save."""
        self.data = json.loads(self.path.read_text()) if self.path.exists() else {"tickets": {}}

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=False) + "\n")
        os.replace(tmp, self.path)

    def get(self, key: str) -> dict:
        try:
            return self.data["tickets"][key]
        except KeyError:
            raise GateFailure(f"{key} is not tracked yet. Run `extract` first.")

    def move(self, t: dict, to: str, actor: str, note: str, evidence=None):
        t["history"].append({"at": _now(), "from": t["state"], "to": to,
                             "actor": actor, "note": note, "evidence": evidence})
        t["state"] = to

    def refuse(self, t: dict, command: str, actor: str, reason: str):
        t["history"].append({"at": _now(), "from": t["state"], "to": t["state"],
                             "actor": actor, "note": f"GATE FAILED ({command}): {reason}"})
        self.save()
        raise GateFailure(reason)


def _require_state(t: dict, command: str):
    allowed = ALLOWED_FROM[command]
    if t["state"] not in allowed:
        raise GateFailure(
            f"`{command}` is not allowed from {t['state']}. "
            f"It needs one of: {', '.join(sorted(allowed))}. No step may be skipped.")


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

def cmd_extract(store: Store, key: str, issue: Path, actor: str) -> dict:
    criteria = extract_criteria(load_description(issue))
    comments = load_comments(issue)
    h = criteria_hash(criteria) if criteria else None
    t = store.data["tickets"].get(key)
    if t is None:
        t = {"key": key, "state": "PULLED", "criteria": [], "criteria_hash": None,
             "history": [{"at": _now(), "from": None, "to": "PULLED", "actor": actor,
                          "note": f"ticket pulled from {issue.name}"}]}
        store.data["tickets"][key] = t
    elif t["criteria_hash"] and h != t["criteria_hash"]:
        # The requirement changed under an existing plan: requirement drift.
        t["drift"] = t.get("drift", []) + [{"at": _now(), "old_hash": t["criteria_hash"], "new_hash": h,
                                            "old_criteria": t["criteria"]}]
        for k in ("plan", "scores", "accepted_low", "approval", "fix", "mapping", "ci", "verdict"):
            t.pop(k, None)
        store.move(t, "PULLED", actor, "REQUIREMENT DRIFT: criteria changed, plan invalidated")
    elif t["criteria_hash"] and h == t["criteria_hash"]:
        t["comments"] = comments                   # same criteria; new Product answers may have arrived
        store.save()
        return t

    t["criteria"], t["criteria_hash"], t["comments"] = criteria, h, comments
    if not criteria:
        store.move(t, NEEDS_CLARIFICATION, actor,
                   "No numbered acceptance criteria found under an 'Acceptance criteria' heading")
    else:
        store.move(t, "CRITERIA_EXTRACTED", actor, f"{len(criteria)} criteria extracted",
                   {"criteria_hash": h})
    store.save()
    return t


def validate_plan(plan: dict, key: str) -> list[str]:
    errors = []
    if plan.get("ticket") != key:
        errors.append(f"plan.ticket is {plan.get('ticket')!r}, expected {key!r}")
    if not isinstance(plan.get("criteria"), list) or not plan["criteria"]:
        errors.append("plan.criteria must echo every criterion as {id, text}")
    cases = plan.get("cases")
    if not isinstance(cases, list) or not cases:
        errors.append("plan.cases must be a non-empty list")
        return errors
    seen = set()
    for i, c in enumerate(cases):
        where = f"cases[{i}] ({c.get('id', '?')})"
        if not c.get("id"):
            errors.append(f"{where}: missing id")
        elif c["id"] in seen:
            errors.append(f"{where}: duplicate id")
        seen.add(c.get("id"))
        covers = c.get("covers")
        if isinstance(covers, str):
            c["covers"] = [covers]
        elif not isinstance(covers, list) or not covers:
            errors.append(f"{where}: covers must name at least one criterion id")
        if c.get("priority") not in PRIORITIES:
            errors.append(f"{where}: priority must be one of {sorted(PRIORITIES)}")
        if c.get("type") not in CASE_TYPES:
            errors.append(f"{where}: type must be one of {sorted(CASE_TYPES)}")
        if c.get("automation") not in AUTOMATION:
            errors.append(f"{where}: automation must be one of {sorted(AUTOMATION)}")
        if c.get("automation") == "not_provable_in_ci" and not c.get("reason"):
            errors.append(f"{where}: not_provable_in_ci needs a reason")
        for f in ("steps", "expected"):
            if not c.get(f):
                errors.append(f"{where}: missing {f}")
    if not isinstance(plan.get("does_not_cover", []), list):
        errors.append("plan.does_not_cover must be a list")
    return errors


def coverage_report(criteria: list[dict], cases: list[dict]) -> dict:
    ids = [c["id"] for c in criteria]
    by_ac = {i: [] for i in ids}
    unknown = []
    for case in cases:
        for ac in case["covers"]:
            (by_ac[ac].append(case["id"]) if ac in by_ac else unknown.append((case["id"], ac)))
    uncovered = [i for i in ids if not by_ac[i]]
    return {"by_criterion": by_ac, "uncovered": uncovered, "unknown_refs": unknown,
            "covered": len(ids) - len(uncovered), "total": len(ids)}


def cmd_submit_plan(store: Store, key: str, plan_path: Path, actor: str) -> dict:
    t = store.get(key)
    _require_state(t, "submit-plan")
    plan = json.loads(plan_path.read_text())

    errors = validate_plan(plan, key)
    if errors:
        store.refuse(t, "submit-plan", actor, "plan is not valid structured data: " + "; ".join(errors))

    # Handoff check: the designer pulled the ticket itself. Its echo of the
    # criteria must match what code extracted, word for word.
    echoed = [{"id": c.get("id"), "text": c.get("text", "")} for c in plan["criteria"]]
    if criteria_hash(echoed) != t["criteria_hash"]:
        theirs = {c["id"]: normalize(c["text"]) for c in echoed}
        diffs = [c["id"] for c in t["criteria"] if theirs.get(c["id"]) != c["text"]]
        extra = [i for i in theirs if i not in {c["id"] for c in t["criteria"]}]
        store.refuse(t, "submit-plan", actor,
                     f"HANDOFF MISMATCH: the plan's copy of the criteria differs from the ticket "
                     f"(changed or missing: {diffs or 'none'}; extra: {extra or 'none'}). "
                     f"The designer must work from the ticket text exactly.")

    report = coverage_report(t["criteria"], plan["cases"])
    if report["unknown_refs"]:
        store.refuse(t, "submit-plan", actor,
                     f"cases cite criteria that are not on the ticket: {report['unknown_refs']}")

    # Clarifications steer the judge, so each must be a verbatim quote of a ticket comment.
    clar = plan.get("clarifications", [])
    if not isinstance(clar, list):
        store.refuse(t, "submit-plan", actor, "plan.clarifications must be a list")
    comments = t.get("comments", [])
    bad = []
    for i, c in enumerate(clar):
        text = normalize(c.get("text", "")) if isinstance(c, dict) else ""
        if not text or not (isinstance(c, dict) and c.get("source")) or not any(_whole_quote(text, cm) for cm in comments):
            bad.append(i)
    if bad:
        store.refuse(t, "submit-plan", actor,
                     f"UNVERIFIED CLARIFICATION: clarifications {bad} are not word-for-word quotes of a "
                     f"comment on the ticket (or lack a source). Re-run `extract` if Product answered recently.")

    if report["uncovered"]:
        store.refuse(t, "coverage", actor,
                     f"COVERAGE GATE: {report['covered']}/{report['total']} criteria covered. "
                     f"No case for: {', '.join(report['uncovered'])}")

    # Every check passed. Only now may a revised plan replace the old one.
    if "plan" in t:
        for stale in ("plan", "coverage", "scores", "scores_threshold", "accepted_low", "questions"):
            t.pop(stale, None)
        t["history"].append({"at": _now(), "from": t["state"], "to": t["state"], "actor": actor,
                             "note": "REVISED PLAN accepted; previous plan, scores and acceptances discarded"})

    t["plan"] = plan
    store.move(t, "PLAN_DRAFTED", actor, f"{len(plan['cases'])} cases", {"plan": str(plan_path)})

    if plan.get("questions"):
        t["questions"] = plan["questions"]
        store.move(t, NEEDS_CLARIFICATION, actor,
                   f"designer asked {len(plan['questions'])} question(s); a human answers before planning resumes")
        store.save()
        return t


    t["coverage"] = report
    store.move(t, "COVERAGE_VERIFIED", actor,
               f"{report['covered']}/{report['total']} criteria have at least one case")
    store.save()
    return t


def _whole_quote(quote: str, comment: str) -> bool:
    """The quote must be whole sentences of the comment: no clipped clauses."""
    if not quote or quote[-1] not in ".!?":
        return False
    start = comment.find(quote)
    while start != -1:
        before = comment[:start].rstrip()
        if not before or before[-1] in ".!?:" or re.search(r"\d[.)]$", before):
            return True
        start = comment.find(quote, start + 1)
    return False


def _score_gate(t: dict) -> list[str]:
    threshold = t["scores_threshold"]
    accepted = set(t.get("accepted_low", {}))
    return [cid for cid, s in t["scores"].items() if s["score"] < threshold and cid not in accepted]


def cmd_score(store: Store, key: str, scores_path: Path, threshold: float, actor: str) -> dict:
    t = store.get(key)
    _require_state(t, "score")
    scores = json.loads(scores_path.read_text())
    case_ids = {c["id"] for c in t["plan"]["cases"]}
    missing = sorted(case_ids - set(scores))
    if missing:
        store.refuse(t, "score", actor, f"judge did not score every case; missing: {missing}")
    for cid, s in scores.items():
        if cid not in case_ids:
            store.refuse(t, "score", actor, f"judge scored an unknown case {cid}")
        if not isinstance(s.get("score"), (int, float)) or not 0 <= s["score"] <= 1:
            store.refuse(t, "score", actor, f"{cid}: score must be a number from 0 to 1")
        if not s.get("reason"):
            store.refuse(t, "score", actor, f"{cid}: every score needs a reason")
    t["scores"], t["scores_threshold"] = scores, threshold
    low = _score_gate(t)
    if low:
        t["history"].append({"at": _now(), "from": t["state"], "to": t["state"], "actor": actor,
                             "note": f"FLAGGED FOR HUMAN: {len(low)} case(s) below {threshold}: {low}"})
        store.save()
        raise GateFailure(
            "QUALITY GATE: below threshold " + ", ".join(
                f"{c} ({scores[c]['score']:.2f}: {scores[c]['reason']})" for c in low)
            + ". A human can fix the plan or run `accept-low`.")
    store.move(t, "PLAN_SCORED", actor, f"all {len(scores)} cases at or above {threshold}")
    store.save()
    return t


AGENT_WORDS = {"agent", "claude", "ai", "bot", "gpt", "llm", "copilot", "assistant", "model",
               "codex", "gemini", "automation", "script", "ci", "qa-agent", "designer", "judge"}


def _tty_confirm(prompt: str, expected: str):
    """Ask on the controlling terminal. An agent's shell has no terminal, so this fails for it.
    Returns True, or a string saying why not."""
    try:
        with open("/dev/tty", "r+") as tty:
            tty.write(prompt)
            tty.flush()
            got = tty.readline().strip()
    except OSError:
        return "no terminal: it cannot be run from an agent's shell"
    if got == expected:
        return True
    return (f"typed {got[:40]!r}, expected {expected!r}. Run ONE command per paste: "
            f"pasted lines after it are read as your answer")


def _require_human(store: Store, t: dict, command: str, by: str, confirm) -> None:
    """Deterrent, not proof. A name check cannot prove a human typed it; the
    terminal confirmation means an agent's non-interactive shell cannot pass
    without deliberately faking a terminal. Every refusal is logged."""
    words = set(re.split(r"[^a-z0-9-]+", (by or "").lower())) - {""}
    if not words or words & AGENT_WORDS or len((by or "").split()) < 2:
        store.refuse(t, command, by or "unknown",
                     f"{command} must name the human, first and last name (got {by!r})")
    ok = confirm(f"{by}: type {t['key']} to confirm {command}: ", t["key"])
    store.reload()                       # the file may have changed while the prompt waited
    fresh = store.get(t["key"])
    if ok is not True:
        why = ok if isinstance(ok, str) else "no terminal: it cannot be run from an agent's shell"
        store.refuse(fresh, command, by, f"{command} needs a human at a terminal to type the ticket key ({why})")
    _require_state(fresh, command)
    return fresh


def cmd_accept_low(store: Store, key: str, case_ids, by: str, reason: str,
                   confirm=_tty_confirm) -> dict:
    """Accept one or more low-scored cases with ONE terminal confirmation."""
    case_ids = [case_ids] if isinstance(case_ids, str) else list(case_ids)
    t = store.get(key)
    _require_state(t, "accept-low")
    unknown = [c for c in case_ids if c not in t.get("scores", {})]
    if unknown:
        raise GateFailure(f"no score to accept for: {unknown}")
    t = _require_human(store, t, "accept-low", by, confirm)
    for case_id in case_ids:
        t.setdefault("accepted_low", {})[case_id] = {"by": by, "reason": reason, "at": _now()}
        t["history"].append({"at": _now(), "from": t["state"], "to": t["state"], "actor": by,
                             "note": f"human accepted low score on {case_id}: {reason}"})
    if not _score_gate(t):
        store.move(t, "PLAN_SCORED", by, "all low scores accepted by a human")
    store.save()
    return t


def cmd_approve(store: Store, key: str, by: str, confirm=_tty_confirm) -> dict:
    t = store.get(key)
    _require_state(t, "approve")
    t = _require_human(store, t, "approve", by, confirm)
    t["approval"] = {"by": by, "at": _now()}
    store.move(t, "PLAN_APPROVED", by, "plan approved by a human")
    store.save()
    return t


def cmd_signoff(store: Store, key: str, by: str, accept=(), reason: str = "",
                confirm=_tty_confirm) -> dict:
    """Accept the listed low scores AND approve the plan, with ONE terminal confirmation."""
    t = store.get(key)
    _require_state(t, "signoff")
    accept = list(accept or [])
    if accept and not reason:
        raise GateFailure("--reason is required when accepting low scores")
    unknown = [c for c in accept if c not in t.get("scores", {})]
    if unknown:
        raise GateFailure(f"no score to accept for: {unknown}")
    leftover = [c for c in _score_gate(t) if c not in accept] if "scores" in t else ["(not scored)"]
    if leftover:
        raise GateFailure(f"still below threshold and not listed in --accept: {leftover}")
    _require_human(store, t, "signoff", by, confirm)
    done = lambda p, e: True                      # the human already confirmed once
    if accept:
        cmd_accept_low(store, key, accept, by, reason, confirm=done)
    return cmd_approve(store, key, by, confirm=done)


def cmd_fix(store: Store, key: str, commit: str, actor: str) -> dict:
    t = store.get(key)
    _require_state(t, "fix")
    if not re.fullmatch(r"[0-9a-f]{7,40}", commit or "") and not re.match(r"https?://\S+/pull/\d+", commit or ""):
        store.refuse(t, "fix", actor, f"{commit!r} is not a commit SHA or a pull request URL")
    t["fix"] = commit
    store.move(t, "FIX_NAMED", actor, f"fix named: {commit}")
    store.save()
    return t


def cmd_map(store: Store, key: str, mapping_path: Path, actor: str) -> dict:
    t = store.get(key)
    _require_state(t, "map")
    mapping = json.loads(mapping_path.read_text())
    cases = {c["id"]: c for c in t["plan"]["cases"]}
    missing = sorted(set(cases) - set(mapping))
    if missing:
        store.refuse(t, "map", actor, f"every planned case must be mapped; missing: {missing}")
    for cid, m in mapping.items():
        if cid not in cases:
            store.refuse(t, "map", actor, f"mapped an unknown case {cid}")
        if m.get("status") not in MAP_STATUS:
            store.refuse(t, "map", actor, f"{cid}: status must be one of {sorted(MAP_STATUS)}")
        if m["status"] in ("covered", "partial") and not m.get("test"):
            store.refuse(t, "map", actor, f"{cid}: {m['status']} must name the test function")
        if not m.get("reason"):
            store.refuse(t, "map", actor, f"{cid}: every mapping needs one line of reasoning")
        if m["status"] == "not_provable_in_ci" and cases[cid].get("automation") != "not_provable_in_ci":
            store.refuse(t, "map", actor,
                         f"{cid}: the plan said {cases[cid].get('automation')}; relabeling a case "
                         f"not provable after the fact needs a plan change, not a mapping")
    t["mapping"] = mapping
    store.move(t, "SUITE_MAPPED", actor, "every case mapped to the suite")
    store.save()
    return t


def cmd_manual(store: Store, key: str, case_id: str, result: str, evidence: str, by: str,
               confirm=_tty_confirm) -> dict:
    """A named human records the result of a manual case, with evidence. Same gate as approve."""
    t = store.get(key)
    _require_state(t, "manual")
    t = _require_human(store, t, "manual", by, confirm)
    case = next((c for c in t["plan"]["cases"] if c["id"] == case_id), None)
    if not case or case.get("automation") != "manual":
        store.refuse(t, "manual", by, f"{case_id} is not a manual case in the approved plan")
    if result not in ("passed", "failed"):
        store.refuse(t, "manual", by, "result must be passed or failed")
    if not evidence:
        store.refuse(t, "manual", by, "a manual result needs evidence (link, screenshot path or observation)")
    t.setdefault("manual", {})[case_id] = {"result": result, "evidence": evidence, "by": by, "at": _now()}
    t["history"].append({"at": _now(), "from": t["state"], "to": t["state"], "actor": by,
                         "note": f"manual result {case_id}: {result} ({evidence})"})
    store.save()
    return t


def cmd_ci(store: Store, key: str, results_path: Path, run_url: str, actor: str) -> dict:
    t = store.get(key)
    _require_state(t, "ci")
    if not run_url:
        store.refuse(t, "ci", actor, "a CI run link is required as evidence")
    results = json.loads(results_path.read_text())      # {"test_name": "passed"|"failed"|"skipped"}
    rows, blocking = [], []
    for case in t["plan"]["cases"]:
        m = t["mapping"][case["id"]]
        test = m.get("test")
        outcome = results.get(test, "not run") if test else "not run"
        if m["status"] == "not_provable_in_ci":
            outcome = f"not run ({case.get('reason')})"
        ok = m["status"] == "not_provable_in_ci" or (m["status"] == "covered" and outcome == "passed")
        if case.get("automation") == "manual":
            mr = t.get("manual", {}).get(case["id"])
            outcome = f"manual: {mr['result']} by {mr['by']} ({mr['evidence']})" if mr else "manual: not recorded"
            ok = bool(mr) and mr["result"] == "passed"
        rows.append({"case": case["id"], "covers": case["covers"], "priority": case["priority"],
                     "test": test, "status": m["status"], "ci": outcome, "ok": ok})
        if not ok:
            blocking.append(case["id"])
    t["ci"] = {"run": run_url, "rows": rows}
    t["verdict"] = ("ready for Done" if not blocking else
                    f"back to In Progress: {', '.join(blocking)} not covered-and-passing")
    store.move(t, "CI_PROVEN", actor, t["verdict"], {"run": run_url})
    store.save()
    return t


def render_trace(t: dict) -> str:
    text = {c["id"]: c["text"] for c in t["criteria"]}
    out = [f"### Traceability: {t['key']}  (fix {t.get('fix', '?')}, CI {t['ci']['run']})", "",
           "| Criterion | Case | Priority | Test function | Status | CI |", "|---|---|---|---|---|---|"]
    for r in t["ci"]["rows"]:
        for ac in r["covers"]:
            out.append(f"| {ac}: {text[ac][:70]} | {r['case']} | {r['priority']} | "
                       f"{r['test'] or 'none'} | {r['status']} | {r['ci']} |")
    out += ["", f"**Verdict:** {t['verdict']}"]
    if t["plan"].get("does_not_cover"):
        out += ["", "**This plan does not cover:** " + "; ".join(t["plan"]["does_not_cover"])]
    return "\n".join(out)


def cmd_posted(store: Store, key: str, comment_url: str, actor: str) -> dict:
    t = store.get(key)
    _require_state(t, "posted")
    if not comment_url:
        store.refuse(t, "posted", actor, "the Jira comment link is required as evidence")
    store.move(t, "TRACE_POSTED", actor, "traceability comment posted", {"comment": comment_url})
    store.save()
    return t


def next_step(t: dict) -> str:
    return {
        "PULLED": "extract",
        NEEDS_CLARIFICATION: "a human answers the questions on the ticket, then `extract` again",
        "CRITERIA_EXTRACTED": "designer writes the plan, then `submit-plan`",
        "PLAN_DRAFTED": "fix the plan and `submit-plan` again",
        "COVERAGE_VERIFIED": "judge scores the cases, then `score` (or `accept-low`)",
        "PLAN_SCORED": "a human reviews the plan, then `approve --by NAME`",
        "PLAN_APPROVED": "developer names the fix, then `fix --commit SHA`",
        "FIX_NAMED": "QA agent maps the plan to the suite, then `map`",
        "SUITE_MAPPED": "a human records each manual case with `manual`; run CI once, then `ci`",
        "CI_PROVEN": "post `trace` to Jira, then `posted`",
        "TRACE_POSTED": "done. A human moves the ticket in Jira",
    }[t["state"]]


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--state", default=os.environ.get("QA_STATE", "qa_state.json"), type=Path)
    p.add_argument("--actor", default=os.environ.get("QA_ACTOR", "qa-agent"))
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("extract"); s.add_argument("key"); s.add_argument("issue", type=Path)
    s = sub.add_parser("submit-plan"); s.add_argument("key"); s.add_argument("plan", type=Path)
    s = sub.add_parser("score"); s.add_argument("key"); s.add_argument("scores", type=Path)
    s.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    s = sub.add_parser("accept-low"); s.add_argument("key"); s.add_argument("cases", nargs="+")
    s.add_argument("--by", required=True); s.add_argument("--reason", required=True)
    s = sub.add_parser("approve"); s.add_argument("key"); s.add_argument("--by", required=True)
    s = sub.add_parser("signoff"); s.add_argument("key"); s.add_argument("--by", required=True)
    s.add_argument("--accept", nargs="*", default=[]); s.add_argument("--reason", default="")
    s = sub.add_parser("fix"); s.add_argument("key"); s.add_argument("--commit", required=True)
    s = sub.add_parser("map"); s.add_argument("key"); s.add_argument("mapping", type=Path)
    s = sub.add_parser("manual"); s.add_argument("key"); s.add_argument("case")
    s.add_argument("--result", required=True, choices=["passed", "failed"])
    s.add_argument("--evidence", required=True); s.add_argument("--by", required=True)
    s = sub.add_parser("ci"); s.add_argument("key"); s.add_argument("results", type=Path)
    s.add_argument("--run", required=True)
    s = sub.add_parser("trace"); s.add_argument("key")
    s = sub.add_parser("posted"); s.add_argument("key"); s.add_argument("--comment", required=True)
    s = sub.add_parser("status"); s.add_argument("key", nargs="?")

    a = p.parse_args(argv)
    store = Store(a.state)
    try:
        if a.cmd == "extract":
            t = cmd_extract(store, a.key, a.issue, a.actor)
        elif a.cmd == "submit-plan":
            t = cmd_submit_plan(store, a.key, a.plan, a.actor)
        elif a.cmd == "score":
            t = cmd_score(store, a.key, a.scores, a.threshold, a.actor)
        elif a.cmd == "accept-low":
            t = cmd_accept_low(store, a.key, a.cases, a.by, a.reason)
        elif a.cmd == "approve":
            t = cmd_approve(store, a.key, a.by)
        elif a.cmd == "signoff":
            t = cmd_signoff(store, a.key, a.by, a.accept, a.reason)
        elif a.cmd == "fix":
            t = cmd_fix(store, a.key, a.commit, a.actor)
        elif a.cmd == "map":
            t = cmd_map(store, a.key, a.mapping, a.actor)
        elif a.cmd == "manual":
            t = cmd_manual(store, a.key, a.case, a.result, a.evidence, a.by)
        elif a.cmd == "ci":
            t = cmd_ci(store, a.key, a.results, a.run, a.actor)
        elif a.cmd == "trace":
            print(render_trace(store.get(a.key)))
            return 0
        elif a.cmd == "posted":
            t = cmd_posted(store, a.key, a.comment, a.actor)
        else:
            keys = [a.key] if a.key else sorted(store.data["tickets"])
            for k in keys:
                t = store.get(k)
                print(f"{k}: {t['state']}  ->  next: {next_step(t)}")
            return 0
    except GateFailure as e:
        print(f"BLOCKED: {e}", file=sys.stderr)
        return 2
    print(f"{t['key']}: {t['state']}  ->  next: {next_step(t)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

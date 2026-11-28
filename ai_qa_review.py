#!/usr/bin/env python3
"""Ask a low-cost LLM, via OpenRouter, to review the test suite as a senior QA engineer.

Advisory and proposal-only, the same rule heal_selector.py follows. It reads the test
files, sends them for review, and writes the suggestions to ai_qa_suggestions.md for a
human to read. It NEVER edits a repo file: an agent allowed to rewrite tests can make
the suite pass by asserting less, which is the failure this suite was built to catch.

It also never blocks. A missing key, a network error, a bad response: every one of them
prints a one-line reason and exits 0. The review is a nice-to-have, not a gate.

Configuration, from environment variables only:
    OPENROUTER_API_KEY   required to run; without it the script prints "skipped: no key"
    OPENROUTER_MODEL     optional; defaults to DEFAULT_MODEL below

The key is sent in the Authorization header and nowhere else. It is never printed,
logged or written to the output file, and any text this script prints is scrubbed of it.

Usage:
    ./venv/bin/python ai_qa_review.py [--output PATH]
"""

import argparse
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests

REPO = Path(__file__).resolve().parent
API_URL = "https://openrouter.ai/api/v1/chat/completions"

# Chosen from https://openrouter.ai/api/v1/models on 2026-11-27: $0.10 per million input
# tokens, $0.50 per million output. The suite is about 30k input tokens, so a review
# costs well under a cent. Pinned rather than a "~latest" alias so a run is repeatable.
DEFAULT_MODEL = "anthropic/claude-haiku-5.5"
TIMEOUT_SECONDS = 60
# Reasoning is switched off. On this ~30k-token prompt the model otherwise spent every
# output token thinking and returned no text: 4000 of 4000 on the first live run, and 8000
# of 8000 with a 2000-token reasoning budget, which the provider did not honour.
MAX_OUTPUT_TOKENS = 8000
DEFAULT_OUTPUT = REPO / "ai_qa_suggestions.md"

# Never send anything that might hold a credential, even if it matched the glob.
FORBIDDEN_NAME_PARTS = ("key", "token", "secret")

PROMPT = """You are a senior QA reviewer. Below is a Python Playwright + pytest suite that \
tests a live nonprofit website (thecmt.org, hosted on Squarespace) with no staging \
environment. The page objects live in test_page_classes.py and test_utility_basepage.py; \
shared fixtures are in conftest.py.

Return ONLY a markdown bullet list of specific, actionable suggestions, grouped under these \
headings:
- Missing negative tests
- Weak or missing assertions
- Flaky waits or timing dependencies
- Selectors likely to break
- Untested pages or flows

Every suggestion must name the file and the test function (or page-object method) it \
concerns, e.g. "`test_script_main.py::test_auditorium_images`". Be concrete; say what to \
check and why. Do not rewrite whole files. Do not suggest tests that would submit the \
live contact form or generate load on the site: there is no staging site, so those would \
reach a real inbox."""


def is_safe_to_send(path):
    name = path.name.lower()
    return not name.startswith(".env") and not any(p in name for p in FORBIDDEN_NAME_PARTS)


def collect_sources(repo=REPO):
    """The test modules (page classes included, they are test_*.py too) and conftest.py."""
    paths = sorted(repo.glob("test_*.py")) + [repo / "conftest.py"]
    return [p for p in paths if p.is_file() and is_safe_to_send(p)]


def build_messages(sources):
    body = "\n\n".join(
        f"### File: {p.name}\n```python\n{p.read_text(encoding='utf-8')}\n```" for p in sources
    )
    return [
        {"role": "system", "content": PROMPT},
        {"role": "user", "content": body},
    ]


def redact(text, key):
    return text.replace(key, "[redacted]") if key else text


def write_report(output, model, sources, body):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    files = ", ".join(p.name for p in sources) or "none"
    output.write_text(
        "# AI QA review (advisory)\n\n"
        f"- Model: `{model}`\n- Generated: {stamp}\n- Files reviewed: {files}\n\n"
        "These are proposals for a human to weigh. Nothing here was applied to the repo.\n\n"
        f"{body.strip()}\n",
        encoding="utf-8",
    )


def review(key, model, sources):
    """Return (markdown, None) on success or (None, reason) on any failure."""
    try:
        response = requests.post(
            API_URL,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json={
                "model": model,
                "messages": build_messages(sources),
                "max_tokens": MAX_OUTPUT_TOKENS,
                # OpenRouter's unified reasoning control; ignored by models that do not reason.
                "reasoning": {"enabled": False},
                "temperature": 0.2,
            },
            timeout=TIMEOUT_SECONDS,
        )
    except requests.RequestException as e:
        # The exception class is enough to diagnose; its message is not printed.
        return None, f"request failed ({type(e).__name__})"

    if response.status_code != 200:
        detail = ""
        try:
            detail = str(response.json().get("error", {}).get("message", ""))[:200]
        except (ValueError, AttributeError):
            pass
        return None, f"HTTP {response.status_code}" + (f": {detail}" if detail else "")

    try:
        content = response.json()["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        return None, "unexpected response shape"
    if not content or not content.strip():
        return None, "empty response"
    return content, None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)

    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not key:
        print("skipped: no key")
        return 0
    model = os.environ.get("OPENROUTER_MODEL", "").strip() or DEFAULT_MODEL

    sources = collect_sources()
    print(f"Reviewing {len(sources)} files with {model}")
    content, reason = review(key, model, sources)
    if reason:
        reason = redact(reason, key)
        print(f"skipped: {reason}")
        write_report(args.output, model, sources, f"_Review skipped: {reason}_")
        return 0

    write_report(args.output, model, sources, redact(content, key))
    print(f"Wrote {args.output.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Offline tests for ai_qa_review.py. The HTTP call is mocked; nothing leaves the machine.

They pin the promises that make the review safe to run unattended: no key means no call
and a clean exit, the key never reaches the console, and the only file it writes is its
own report.
"""

import hashlib
from pathlib import Path

import pytest
import requests

import ai_qa_review

pytestmark = pytest.mark.unit

# Assembled at runtime: this file is itself one of the sources sent for review, so a
# literal key here would appear in the request body and fail the header-only test.
FAKE_KEY = "-".join(["sk", "or", "v1", "fakekeyusedonlyintests", "0123456789"])
REPO = Path(__file__).resolve().parent
SKIP_DIRS = {".git", ".cache", "venv", ".venv", "__pycache__", ".pytest_cache", "videos", ".mcp_runs", ".idea"}


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def ok_response(text="- `test_api.py::test_site_title`: assert the full title"):
    return FakeResponse(200, {"choices": [{"message": {"content": text}}]})


@pytest.fixture
def calls(monkeypatch):
    """Record every requests.post call; respond with whatever the test queues."""
    recorded = {"args": [], "response": ok_response()}

    def fake_post(url, **kwargs):
        recorded["args"].append((url, kwargs))
        response = recorded["response"]
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(ai_qa_review.requests, "post", fake_post)
    return recorded


@pytest.fixture
def with_key(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", FAKE_KEY)
    monkeypatch.delenv("OPENROUTER_MODEL", raising=False)


def snapshot_repo():
    result = {}
    for path in REPO.rglob("*"):
        if path.is_file() and not SKIP_DIRS.intersection(path.relative_to(REPO).parts):
            result[path] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def test_missing_key_exits_zero_without_calling_the_api(monkeypatch, calls, capsys, tmp_path):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    out = tmp_path / "suggestions.md"
    assert ai_qa_review.main(["--output", str(out)]) == 0
    assert calls["args"] == []
    assert capsys.readouterr().out.strip() == "skipped: no key"
    assert not out.exists()


def test_blank_key_counts_as_missing(monkeypatch, calls, capsys, tmp_path):
    monkeypatch.setenv("OPENROUTER_API_KEY", "   ")
    assert ai_qa_review.main(["--output", str(tmp_path / "s.md")]) == 0
    assert calls["args"] == []
    assert "skipped: no key" in capsys.readouterr().out


@pytest.mark.parametrize("response", [
    ok_response(),
    FakeResponse(401, {"error": {"message": f"No auth credentials found for {FAKE_KEY}"}}),
    FakeResponse(500, "not a dict"),
    requests.ConnectionError(f"connection refused while sending {FAKE_KEY}"),
    requests.Timeout("read timed out"),
], ids=["success", "http_401_echoing_key", "http_500_bad_body", "connection_error", "timeout"])
def test_key_never_appears_in_output(with_key, calls, capsys, tmp_path, response):
    calls["response"] = response
    out = tmp_path / "suggestions.md"
    assert ai_qa_review.main(["--output", str(out)]) == 0
    printed = capsys.readouterr()
    assert FAKE_KEY not in printed.out
    assert FAKE_KEY not in printed.err
    if out.exists():
        assert FAKE_KEY not in out.read_text()


def test_key_is_sent_only_in_the_authorization_header(with_key, calls, tmp_path):
    ai_qa_review.main(["--output", str(tmp_path / "s.md")])
    (url, kwargs), = calls["args"]
    assert url == "https://openrouter.ai/api/v1/chat/completions"
    assert kwargs["headers"]["Authorization"] == f"Bearer {FAKE_KEY}"
    assert FAKE_KEY not in str(kwargs["json"])
    assert kwargs["timeout"] == 60


def test_output_file_is_written(with_key, calls, tmp_path):
    out = tmp_path / "suggestions.md"
    assert ai_qa_review.main(["--output", str(out)]) == 0
    text = out.read_text()
    assert "test_api.py::test_site_title" in text
    assert ai_qa_review.DEFAULT_MODEL in text


def test_reasoning_is_switched_off_so_tokens_go_to_the_answer(with_key, calls, tmp_path):
    ai_qa_review.main(["--output", str(tmp_path / "s.md")])
    assert calls["args"][0][1]["json"]["reasoning"] == {"enabled": False}


def test_model_is_overridable(monkeypatch, with_key, calls, tmp_path):
    monkeypatch.setenv("OPENROUTER_MODEL", "some/other-model")
    ai_qa_review.main(["--output", str(tmp_path / "s.md")])
    assert calls["args"][0][1]["json"]["model"] == "some/other-model"


def test_sends_the_test_files_conftest_and_page_classes(with_key, calls, tmp_path):
    ai_qa_review.main(["--output", str(tmp_path / "s.md")])
    sent = calls["args"][0][1]["json"]["messages"][1]["content"]
    for name in ("conftest.py", "test_page_classes.py", "test_utility_basepage.py", "test_script_main.py"):
        assert f"### File: {name}" in sent


def test_files_with_credential_like_names_are_never_sent(tmp_path):
    for name in ("test_api.py", "test_token_refresh.py", "test_apikey.py", "conftest.py"):
        (tmp_path / name).write_text("x = 1\n")
    names = [p.name for p in ai_qa_review.collect_sources(tmp_path)]
    assert names == ["test_api.py", "conftest.py"]


def test_no_repo_file_is_modified(with_key, calls, tmp_path):
    before = snapshot_repo()
    ai_qa_review.main(["--output", str(tmp_path / "suggestions.md")])
    calls["response"] = FakeResponse(503, {"error": {"message": "overloaded"}})
    ai_qa_review.main(["--output", str(tmp_path / "suggestions.md")])
    assert snapshot_repo() == before


def test_api_error_still_exits_zero_and_explains_itself(with_key, calls, capsys, tmp_path):
    calls["response"] = FakeResponse(429, {"error": {"message": "rate limited"}})
    out = tmp_path / "suggestions.md"
    assert ai_qa_review.main(["--output", str(out)]) == 0
    assert "skipped: HTTP 429: rate limited" in capsys.readouterr().out
    assert "Review skipped" in out.read_text()

"""Fixtures shared across test modules.

Only one Playwright instance may exist per process - a second
`sync_playwright()` in the same session fails with "Sync API inside the asyncio
loop". The browser fixtures and the API request context both need one, so it
lives here where both can reach it. It was previously defined inside
test_script_main.py, where a second module could not reuse it.
"""

import os

import pytest
from playwright.sync_api import sync_playwright

# The QA pipeline's own tests are not site tests. Run them with `pytest tools/qa_state`.
collect_ignore = ["tools"]

# Playwright's driver is a Node.js process, and Node rejects any response whose
# headers exceed 16 KB with "Parse Error: Header overflow". Since late November
# 2026 YouTube's embed page sends a 13.7 KB connection-allowlist-report-only
# header, about 17 KB in all, which broke test_video_host_is_reachable everywhere.
# The driver inherits this environment when sync_playwright() starts it. Raising
# a transport limit asserts nothing less: the test still demands HTTP 200.
NODE_HEADER_LIMIT = "--max-http-header-size=65536"
if NODE_HEADER_LIMIT not in os.environ.get("NODE_OPTIONS", ""):
    os.environ["NODE_OPTIONS"] = f"{os.environ.get('NODE_OPTIONS', '')} {NODE_HEADER_LIMIT}".strip()


def pytest_collection_modifyitems(config, items):
    """Make the passive security checks opt-in.

    They run only when the -m expression names security_passive. Otherwise any run that
    does not exclude them by name - a bare `pytest`, or the GitHub Actions workflow's
    `-m "not submits_real_form"` - would quietly add their requests to the site.
    """
    if "security_passive" in (config.option.markexpr or ""):
        return
    deselected = [i for i in items if i.get_closest_marker("security_passive")]
    if deselected:
        config.hook.pytest_deselected(items=deselected)
        items[:] = [i for i in items if not i.get_closest_marker("security_passive")]


@pytest.fixture(scope="session")
def playwright_instance():
    with sync_playwright() as playwright:
        yield playwright

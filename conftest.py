"""Fixtures shared across test modules.

Only one Playwright instance may exist per process - a second
`sync_playwright()` in the same session fails with "Sync API inside the asyncio
loop". The browser fixtures and the API request context both need one, so it
lives here where both can reach it. It was previously defined inside
test_script_main.py, where a second module could not reuse it.
"""

import pytest
from playwright.sync_api import sync_playwright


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

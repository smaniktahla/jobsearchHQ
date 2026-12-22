"""Author: Codex. Intercepted admin panel checks, no live accounts."""

from pathlib import Path

import pytest

pw = pytest.importorskip("playwright.sync_api")
STATIC = Path(__file__).parents[1] / "static"


@pytest.mark.parametrize("width", [390, 1280])
def test_admin_activity(width):
    account = {
        "registered": 12,
        "resume": 5,
        "setup": 4,
        "jobs": 50,
        "scored": 20,
        "applied": 9,
        "feedback": 2,
        "active7": 4,
        "active30": 5,
        "since": 1797800000,
        "scores": 4,
        "resumes": 2,
        "cover_letters": 1,
        "retention": {
            7: {"eligible": 3, "returned": 2},
            30: {"eligible": 0, "returned": 0},
        },
    }
    requests = []

    def intercept(route):
        path = route.request.url.removeprefix("https://app.invalid").split("?")[0]
        if path == "/":
            return route.fulfill(path=STATIC / "index.html", content_type="text/html")
        if path.startswith("/static/") and (STATIC / path[8:]).is_file():
            return route.fulfill(path=STATIC / path[8:])
        if path == "/api/admin/beta-insights":
            requests.append(path)
            return route.fulfill(
                json={
                    "accounts": account,
                    "requests": {"counts": {}, "median_seconds": 120},
                }
            )
        if path == "/api/admin/beta-requests":
            return route.fulfill(json={"enabled": True, "items": []})
        if path == "/api/auth/me":
            return route.fulfill(json={"is_admin": True, "name": "Demo"})
        if path in ("/api/admin/users", "/api/admin/invites"):
            return route.fulfill(json=[])
        return route.fulfill(json={"onboarding_completed": True})

    with pw.sync_playwright() as driver:
        if not Path(driver.chromium.executable_path).exists():
            pytest.skip("Playwright Chromium is not installed")
        browser = driver.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 900})
        page.set_default_timeout(4000)
        page.route("**/*", intercept)
        page.goto("https://app.invalid/#settings/admin")
        panel = page.locator("#beta-insights")
        panel.wait_for()
        assert not requests
        panel.locator("summary").click()
        panel.get_by_text("2 / 3", exact=True).wait_for()
        assert panel.get_by_text("2 min", exact=True).is_visible()
        assert panel.evaluate("e=>e.scrollWidth<=e.clientWidth")
        panel.get_by_text("Refresh activity").click()
        page.wait_for_function(
            "document.querySelector('#beta-metrics .stat-card') !== null"
        )
        assert len(requests) == 2
        browser.close()

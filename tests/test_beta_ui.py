"""Author: Codex. Intercepted admin panel checks, no live accounts."""

from pathlib import Path

import pytest

pw = pytest.importorskip("playwright.sync_api")
STATIC = Path(__file__).parents[1] / "static"


@pytest.mark.parametrize("width", [390, 1280])
def test_admin_activity(width):
    account = {
        "registered": 2,
        "members": [
            {
                "name": "Dana",
                "email": "dana@example.test",
                "stage": "scored",
                "scored": 3,
                "jobs": 10,
                "applied": 0,
                "model_scores": 4,
                "joined": 1794800000,
                "latest": 1797750000,
                "setup": 1,
                "resume": 1,
                "login": 1797795000,
                "units_scores": 4,
                "seen": 1797800000,
                "days7": 2,
                "days30": 6,
            },
            {
                "name": "<img src=x>",
                "email": "test@example.test",
                "stage": "setup",
                "scored": 0,
                "jobs": 0,
                "applied": 0,
            },
        ],
        "excluded": 3,
        "resume": 1,
        "setup": 1,
        "jobs": 10,
        "model_scores": 4,
        "scored": 3,
        "applied": 0,
        "feedback": 0,
        "active7": 1,
        "active30": 1,
        "since": 1790030000,
        "scores": 0,
        "units_scores": 4,
        "resumes": 0,
        "cover_letters": 0,
        "retention": {
            7: {"eligible": 1, "returned": 0},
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
        if path == "/api/admin/beta-insights/preview/scored":
            assert route.request.method == "GET"
            return route.fulfill(
                json={
                    "subject": "Did the job scores feel right?",
                    "html": "<p>Test email</p>",
                }
            )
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
        page.locator("#report-nav").wait_for()
        assert not requests
        page.locator("#report-nav").click()
        panel = page.locator("#sx-reporting")
        panel.get_by_text("Dana", exact=False).first.wait_for()
        assert not panel.locator("#report-members img").count()
        assert panel.evaluate("e=>e.scrollWidth<=e.clientWidth")
        panel.locator("#report-activity").select_option("7")
        assert panel.locator("#report-members details").count() == 1
        panel.locator("#report-activity").select_option("")
        panel.locator("#report-query").fill("Dana")
        assert panel.locator("#report-members details").count() == 1
        panel.locator("#report-query").fill("")
        panel.locator("#report-stage").select_option("scored")
        panel.locator("#report-members summary").click()
        panel.get_by_text("2 / 6", exact=True).wait_for()
        panel.locator("#report-preview").click()
        panel.get_by_text("Did the job scores feel right?").wait_for()
        panel.locator("#report-dialog button").click()
        panel.locator("#report-retention").locator("..").locator("summary").click()
        panel.get_by_text("0 / 1", exact=True).first.wait_for()
        assert panel.get_by_text("2 min", exact=True).is_visible()
        panel.get_by_text("Refresh report").click()
        page.wait_for_function("!document.querySelector('#report-data').hidden")
        assert len(requests) == 2
        page.reload()
        panel.get_by_text("Dana", exact=False).first.wait_for()
        assert len(requests) == 3
        browser.close()


def test_reporting_hidden_for_nonadmin():
    requested = []

    def intercept(route):
        path = route.request.url.removeprefix("https://app.invalid").split("?")[0]
        if path == "/":
            return route.fulfill(path=STATIC / "index.html", content_type="text/html")
        if path.startswith("/static/") and (STATIC / path[8:]).is_file():
            return route.fulfill(path=STATIC / path[8:])
        if path.startswith("/api/admin/"):
            requested.append(path)
            return route.fulfill(status=403)
        return route.fulfill(
            json={"is_admin": False, "name": "Member", "onboarding_completed": True}
        )

    with pw.sync_playwright() as driver:
        if not Path(driver.chromium.executable_path).exists():
            pytest.skip("Playwright Chromium is not installed")
        browser = driver.chromium.launch()
        page = browser.new_page()
        page.set_default_timeout(4000)
        page.route("**/*", intercept)
        page.goto("https://app.invalid/#settings/reporting")
        page.wait_for_function(
            "window._currentUser?.name==='Member' && location.hash==='#settings/profile'"
        )
        page.evaluate("showSettingsPage('reporting')")
        assert page.locator("#report-nav").is_hidden()
        assert page.locator("#sx-reporting").is_hidden()
        assert not requested
        browser.close()

"""Author: Codex. Exercise the real sidebar with intercepted, synthetic account usage."""

from pathlib import Path

import pytest

pw = pytest.importorskip("playwright.sync_api")
STATIC = Path(__file__).parents[1] / "static"


@pytest.mark.parametrize(("width", "theme"), [(1280, "light"), (390, "dark")])
def test_remaining_today(width, theme):
    usage = {
        "date": "2026-12-22",
        "has_any_limit": True,
        "scores": {"limit": 20, "used": 6},
        "resumes": {"limit": 5, "used": 2},
        "cover_letters": {"limit": 5, "used": 1},
    }

    def intercept(route):
        path = route.request.url.removeprefix("https://app.invalid").split("?")[0]
        if path == "/":
            return route.fulfill(path=STATIC / "index.html", content_type="text/html")
        if path.startswith("/static/") and (STATIC / path[8:]).is_file():
            return route.fulfill(path=STATIC / path[8:])
        if path.startswith("/api/job-inbox/"):
            return route.fulfill(status=404)
        data = {
            "/api/config/usage": usage,
            "/api/auth/me": {"name": "Demo", "is_admin": False},
            "/api/config": {"onboarding_completed": True},
            "/api/stats": {"by_status": {}, "score_distribution": {}, "total": 0},
            "/api/jobs": [],
        }
        return route.fulfill(json=data.get(path, {}))

    with pw.sync_playwright() as driver:
        if not Path(driver.chromium.executable_path).exists():
            pytest.skip("Install Playwright Chromium")
        browser = driver.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 820})
        page.set_default_timeout(4000)
        page.route("**/*", intercept)
        page.goto("https://app.invalid/")
        page.evaluate("theme=>document.documentElement.dataset.theme=theme", theme)
        if width < 600:
            page.get_by_label("Menu", exact=True).click()
        tier = page.locator("#tier-usage")
        tier.wait_for()
        assert tier.locator("span").inner_text() == "Free Tier"
        assert tier.evaluate(
            "e=>e.nextElementSibling.dataset.view==='dashboard'&&e.scrollWidth<=e.clientWidth"
        )
        assert tier.locator("b").all_text_contents() == ["14", "3", "4"]
        for key, action in [
            ("scores", "score"),
            ("resumes", "tailored-resume"),
            ("cover_letters", "cover-letters"),
        ]:
            usage[key]["used"] = usage[key]["limit"] + 1
            page.evaluate(
                "action=>api('/api/jobs/123/'+action,{method:'POST'})", action
            )
            tier.locator(f'[data-quota="{key}"].empty').wait_for()
        assert tier.locator("b").all_text_contents() == ["0", "0", "0"]
        for data, limit in zip(("scores", "resumes", "cover_letters"), (20, 3, 3)):
            usage[data] = {"limit": limit, "used": 0}
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        tier.get_by_text("20", exact=True).wait_for()
        assert tier.locator("b").all_text_contents() == ["20", "3", "3"]
        usage["resumes"]["limit"] = 0
        page.evaluate("loadAccountUsage()")
        assert tier.locator("b").all_text_contents() == ["20", "Unlimited", "3"]
        page.evaluate("window._currentUser.is_admin=true;loadAccountUsage()")
        assert tier.is_hidden()
        usage["has_any_limit"] = False
        page.evaluate("window._currentUser.is_admin=false;loadAccountUsage()")
        assert tier.is_hidden()
        browser.close()

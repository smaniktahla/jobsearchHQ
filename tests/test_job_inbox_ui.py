"""Author: Codex. Browser-only checks against synthetic mail with network fully intercepted."""
from pathlib import Path

import pytest

pw = pytest.importorskip("playwright.sync_api")
STATIC = Path(__file__).parents[1] / "static"


@pytest.mark.parametrize("width", [390, 1280])
def test_inbox_review(width):
    settings = dict(address="jobs-test@inbox.invalid", senders=["test@example.invalid"],
                    active=True, auto_import=False, limits=dict(messages=10,candidates=20,imports=50))
    message = dict(id="first", state="review", sender="<img src=x onerror=alert(1)>", created=10,
                   imported=0, duplicates=0, review=1, reason="review_required")
    candidate = dict(id="abc", state="review", title="Analyst", company="New Co",
                     description="<script>unsafe</script>", complete=False, url="https://example.invalid")
    writes = []

    def intercept(route):
        path = route.request.url.removeprefix("https://app.invalid").split("?")[0]
        if path == "/":
            return route.fulfill(path=STATIC/"index.html", content_type="text/html")
        if path.startswith("/static/") and (STATIC/path[8:]).is_file():
            return route.fulfill(path=STATIC/path[8:])
        if path.startswith("/api/job-inbox/"):
            if route.request.method == "POST":
                writes.append((path,route.request.headers.get("x-job-inbox"),route.request.post_data_json))
                return route.fulfill(json={})
            return route.fulfill(json={
                "/api/job-inbox/settings":settings,
                "/api/job-inbox/messages":dict(messages=[message],total=1),
                "/api/job-inbox/messages/first":dict(**message,candidates=[candidate])
            }[path])
        return route.fulfill(json={"onboarding_completed":True})

    with pw.sync_playwright() as driver:
        if not Path(driver.chromium.executable_path).exists():
            pytest.skip("Playwright Chromium is not installed")
        browser = driver.chromium.launch()
        page = browser.new_page(viewport=dict(width=width,height=900))
        page.set_default_timeout(4000)
        page.route("**/*", intercept)
        page.goto("https://app.invalid/")
        page.wait_for_function("window.jobInbox?.available")
        page.evaluate("showView('inbox')")
        view = page.locator("#view-inbox")
        view.get_by_text("Open message").click()
        view.get_by_text("Description needed.",exact=False).wait_for()
        assert view.locator("img,script,a").count()==0
        assert view.evaluate("e=>e.scrollWidth<=e.clientWidth")
        view.get_by_label("Select job").check()
        view.get_by_label("Job title").fill("Analyst II")
        with page.expect_response("**/first/import"):
            view.get_by_text("Import selected").click()
        assert writes==[("/api/job-inbox/messages/first/import","1",{
            "candidates":[dict(id="abc",title="Analyst II",company="New Co")]})]
        browser.close()

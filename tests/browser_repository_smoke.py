import json
from pathlib import Path

from playwright.sync_api import sync_playwright


def main():
    output = Path("artifacts/repository-ui-check")
    output.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 1100})
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def repository(route):
            from urllib.parse import parse_qs, urlparse
            query = parse_qs(urlparse(route.request.url).query)
            if query.get("category") == ["release"]:
                route.fulfill(json={"folders": [], "files": []})
            elif query.get("category") == ["custom_image"]:
                route.fulfill(status=502, json={"error": "Repository unavailable (test)"})
            elif query.get("path"):
                route.fulfill(json={"folders": [], "files": [{"name": "CC_test.ova", "path": "build/CC_test.ova"}]})
            else:
                route.fulfill(json={"folders": [{"name": "build", "path": "build"}], "files": []})

        page.route("**/api/repository?**", repository)
        page.route("**/api/datastores", lambda route: route.fulfill(json={"datastores": [{"id": "datastore-1", "name": "Test datastore", "free_bytes": 107374182400}]}))
        page.route("**/downloads", lambda route: route.fulfill(status=400, body="Submission blocked by UI test"))
        page.route("**/deploy", lambda route: route.fulfill(status=400, body="Submission blocked by UI test"))
        page.goto("http://127.0.0.1:5057/")
        page.get_by_role("radio", name="Repository", exact=True).check()
        page.get_by_role("button", name="build/", exact=True).click()
        page.get_by_role("button", name="CC_test.ova", exact=True).click()
        page.locator("#host").fill("esxi.test")
        page.locator("#password").fill("test-only")
        page.get_by_role("button", name="Load datastores").click()
        page.locator("#datastore").select_option("datastore-1")
        assert page.get_by_role("button", name="Download to datastore").is_enabled()
        assert page.locator("form").evaluate("form => form.checkValidity()")
        assert page.locator("#ova_path").is_disabled()
        assert page.locator("form").get_attribute("action") == "/downloads"
        page.screenshot(path=str(output / "desktop.png"), full_page=True)
        page.set_viewport_size({"width": 390, "height": 844})
        assert not page.evaluate("document.documentElement.scrollWidth > window.innerWidth")
        page.screenshot(path=str(output / "mobile.png"), full_page=True)
        page.locator("#host").fill("other.test")
        assert page.locator("#datastore").input_value() == ""
        assert page.get_by_role("button", name="Download to datastore").is_disabled()
        page.locator("#repository-up").click()
        page.get_by_role("button", name="build/", exact=True).wait_for()
        assert page.locator("#repository-path").input_value() == ""
        page.locator("#category").select_option("release")
        page.get_by_text("No folders or OVA files found.", exact=True).wait_for()
        page.locator("#category").select_option("custom_image")
        page.get_by_text("Repository unavailable (test)", exact=True).wait_for()
        page.get_by_role("radio", name="Local path", exact=True).check()
        assert page.locator("form").get_attribute("action") == "/deploy"
        assert page.locator("#category").is_disabled()
        page.locator("#deployment").select_option("generic")
        page.locator("#ova_path").fill("C:\\test\\image.ova")
        page.locator("#vm_name").fill("test-vm")
        assert page.locator("form").evaluate("form => form.checkValidity()")
        assert page.get_by_role("button", name="Start deployment").is_enabled()
        assert not errors, errors
        context.close()
        browser.close()
    print(json.dumps({"repository_selection": "passed", "local_source": "passed", "empty_and_error": "passed", "credential_invalidation": "passed", "mobile_overflow": False, "javascript_errors": errors, "screenshots": str(output)}))


if __name__ == "__main__":
    main()
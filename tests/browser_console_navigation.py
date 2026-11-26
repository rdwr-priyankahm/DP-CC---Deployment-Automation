import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from console_setup import VM_NAVIGATION_NAME


def main():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            for suffix in ("", " <span>14</span>", "<span>14</span>"):
                page.set_content(
                    '<a href="#inventory">Virtual Machines' + suffix + '</a>'
                    '<a href="#create">Create Virtual Machines</a>'
                )
                if suffix:
                    assert page.get_by_role("link", name="Virtual Machines", exact=True).count() == 0
                navigation = page.get_by_role("link", name=VM_NAVIGATION_NAME)
                assert navigation.count() == 1
                navigation.click(timeout=1000)
                assert page.url.endswith("#inventory")
            print("PASS: plain and count-badged inventory links; unrelated links excluded.")
        finally:
            browser.close()


if __name__ == "__main__":
    main()
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from console_setup import _console_structure


def main():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content('''<div class="actual-console-container" role="dialog">
                <input type="password" value="test-password-never-log">
                <p>test-console-text-never-log</p>
                <iframe srcdoc="&lt;div class='guest-surface'&gt;&lt;canvas width='800' height='600'&gt;&lt;/canvas&gt;&lt;/div&gt;"></iframe>
                </div>''')
            page.frame_locator("iframe").locator("canvas").wait_for()
            structure = _console_structure(page)
            assert len(structure) == 2
            rendered = str(structure)
            assert "actual-console-container" in rendered
            assert "guest-surface" in rendered
            assert "CANVAS" in rendered
            assert "test-password-never-log" not in rendered
            assert "test-console-text-never-log" not in rendered
            assert "srcdoc" not in rendered
            print("PASS: canvas and iframe ancestry captured without input values, page text, or frame URLs.")
        finally:
            browser.close()


if __name__ == "__main__":
    main()
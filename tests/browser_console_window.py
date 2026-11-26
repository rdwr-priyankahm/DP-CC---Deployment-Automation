import logging
import sys
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import console_setup


def main():
    log = logging.getLogger("console-window-test")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            for mode in ("inline", "esxi", "popup", "absent", "ambiguous"):
                context = browser.new_context()
                page = context.new_page()
                markup = '''<a href="#vm">test-vm</a><a href="#console">Console</a>
                    <button role="menuitem" id="open">Open browser console</button>
                    <canvas id="host-chart" width="80" height="40"></canvas>
                    <script>
                    document.querySelector('#open').onclick = () => {
                        if (MODE === 'popup') {
                            const popup = window.open('about:blank');
                            popup.document.write('<canvas id="guest" width="300" height="200"></canvas>');
                        } else if (MODE !== 'absent') {
                            setTimeout(() => {
                                                                if (MODE === 'esxi') document.body.insertAdjacentHTML('beforeend',
                                                                    '<div id="vm-console-187" class="vui-panel bottomSpace"><div class="vmConsole ui-draggable"><div class="panel-inner"><div class="panel-content wmks"><canvas id="mainCanvas" width="800" height="600"></canvas></div></div></div></div>');
                                                                else document.body.insertAdjacentHTML('beforeend',
                                                                    '<div class="k-window"><canvas id="guest" width="300" height="200"></canvas></div>');
                                if (MODE === 'ambiguous') document.body.insertAdjacentHTML('beforeend',
                                  '<div role="dialog"><canvas width="100" height="100"></canvas></div>');
                            }, 100);
                        }
                    };
                    </script>'''.replace("MODE", repr(mode))
                if mode == "esxi":
                    markup = markup.replace('<a href="#console">Console</a>',
                                            '<a href="#console" title="Open a console to this virtual machine" style="display:inline-block;width:24px;height:24px"></a>')
                page.set_content(markup)
                with patch.object(console_setup, "CONSOLE_STEP_TIMEOUT_MS", 1500):
                    if mode in ("absent", "ambiguous"):
                        try:
                            console_setup._open_console(page, "test-vm", log)
                        except (TimeoutError, RuntimeError) as error:
                            assert ("No console" if mode == "absent" else "Multiple console") in str(error)
                        else:
                            raise AssertionError(f"{mode} target was accepted")
                    else:
                        target = console_setup._open_console(page, "test-vm", log)
                        assert (target is page) == (mode in ("inline", "esxi"))
                        canvas = console_setup._focus_canvas(target, log, embedded=target is page)
                        assert canvas.get_attribute("id") == ("mainCanvas" if mode == "esxi" else "guest")
                        if mode in ("inline", "esxi"):
                            page.locator(".k-window, .vmConsole").evaluate("element => element.remove()")
                            try:
                                console_setup._focus_canvas(page, log, embedded=True)
                            except TimeoutError:
                                pass
                            else:
                                raise AssertionError("A background chart was accepted after console closure")
                context.close()
            print("PASS: observed ESXi WMKS structure and icon-only Console control, popup, delayed embedded console, chart exclusion, missing and ambiguous targets.")
        finally:
            browser.close()


if __name__ == "__main__":
    main()
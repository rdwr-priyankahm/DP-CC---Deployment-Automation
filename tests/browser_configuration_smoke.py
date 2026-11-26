import json
import os
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as web


@contextmanager
def local_server():
    server = make_server("127.0.0.1", 0, web.app)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server_thread.join()
        server.server_close()


def main():
    output = Path("artifacts/configuration-ui-check")
    output.mkdir(parents=True, exist_ok=True)
    errors = []
    mail_env = {"M365_TENANT_ID": "11111111-1111-1111-1111-111111111111",
                "M365_CLIENT_ID": "22222222-2222-2222-2222-222222222222",
                "M365_SENDER": "sender@example.com", "NOTIFY_ALLOWED_DOMAINS": "example.com"}
    with patch.dict(os.environ, mail_env), patch.object(web, "JOBS", {}), patch.object(web, "threading", wraps=threading) as job_threading, patch.object(web, "deploy") as deploy, local_server() as base_url, sync_playwright() as playwright:
        worker = job_threading.Thread
        worker.side_effect = AssertionError("Browser test must not start a worker")
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 1000})
        page.on("pageerror", lambda error: errors.append(str(error)))

        page.goto(base_url + "/")
        page.get_by_role("link", name="Configure existing VM", exact=True).click()
        page.screenshot(path=str(output / "entry-desktop.png"), full_page=True)
        for product in ("cyber_controller", "defensepro"):
            page.goto(base_url + "/configure")
            page.locator("#host").fill("esxi.test")
            page.locator("#vm_name").fill("existing-test-vm")
            page.locator("#deployment").select_option(product)
            page.locator("[name=notification_email]").fill("recipient@example.com")
            page.locator("[name=confirm_existing]").check()
            page.get_by_role("button", name="Continue to configuration").click()
            page.locator("#console_profile").wait_for()
            assert page.locator("#ova_path").count() == 0
            assert page.locator("#appliance_password").is_visible()
            assert page.locator("[name=notification_email]").input_value() == "recipient@example.com"
            assert page.locator("#appliance_username").input_value() == "radware"
            assert page.locator("#dns1").count() == (1 if product == "cyber_controller" else 0)
            assert not page.locator("[name=allow_power_on]").is_checked()
            for name, value in {"console_profile": "tests/fixtures/disabled-console.json",
                                "esxi_password": "test-host-secret", "appliance_password": "test-guest-secret",
                                "ip": "192.0.2.10", "prefix": "24", "gateway": "192.0.2.1"}.items():
                page.locator("#" + name).fill(value)
            if product == "cyber_controller":
                page.locator("#dns1").fill("192.0.2.2")
                page.locator("#dns2").fill("192.0.2.3")
            assert page.locator("#license").count() == 0
            page.get_by_role("button", name="Start configuration").click()
            page.get_by_role("alert").wait_for()
            assert page.locator("#ip").input_value() == "192.0.2.10"
            assert page.locator("#esxi_password").input_value() == ""
            for size, viewport in (("desktop", {"width": 1280, "height": 1000}),
                                   ("mobile", {"width": 390, "height": 844})):
                page.set_viewport_size(viewport)
                assert not page.evaluate("document.documentElement.scrollWidth > window.innerWidth")
                page.screenshot(path=str(output / f"{product}-{size}.png"), full_page=True)

            job = list(web.JOBS.values())[-1]
            job.status = "provision_failed"
            job.settings = {"settings": {"ip": "192.0.2.10", "prefix": 24}, "commands": []}
            page.goto(f"{base_url}/jobs/{job.id}")
            page.locator("#configure-link").click()
            page.get_by_role("button", name="Resume configuration", exact=True).wait_for()
            assert page.locator("[name=confirm_retry]").count() == 0
            assert page.locator("[name=start_step]").count() == 0
            assert page.locator("#ip").input_value() == "192.0.2.10"

        job.operation = "deployment"
        job.status = "failed"
        page.goto(f"{base_url}/jobs/{job.id}")
        page.locator("#configure-link").click()
        page.locator("#vm_name").wait_for()
        assert page.locator("#vm_name").input_value() == "existing-test-vm"
        assert not page.locator("[name=confirm_existing]").is_checked()
        assert not page.evaluate("document.documentElement.scrollWidth > window.innerWidth")
        page.screenshot(path=str(output / "entry-mobile.png"), full_page=True)
        worker.assert_not_called()
        deploy.assert_not_called()
        assert not errors, errors
        browser.close()
    print(json.dumps({"products": "passed", "profile_validation": "passed", "failure_recovery": "passed",
                      "desktop_mobile_overflow": False, "javascript_errors": errors, "screenshots": str(output)}))


if __name__ == "__main__":
    main()
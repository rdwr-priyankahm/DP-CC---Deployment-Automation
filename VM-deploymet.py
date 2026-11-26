#!/usr/bin/env python3
"""
Deploy an OVA through the ESXi Host Client UI using Playwright.

Configuration (environment variables override the defaults below):
    ESXI_HOST      IP / hostname of the ESXi host          (required)
    ESXI_USER      login user name                         (prompted if missing)
    ESXI_PASS      login password                          (prompted if missing)
    OVA_PATH       full path to the .ova file
    VM_NAME        name of the VM to create
    HEADLESS       "1" to run without a visible browser (default "0")
    UPLOAD_TIMEOUT max seconds to wait for the upload to finish (default 7200)

Usage:
    set ESXI_HOST=10.68.200.1        (Windows)   /   export ESXI_HOST=...  (Linux/macOS)
    python deploy_ova.py
"""

import getpass
import ipaddress
import logging
import os
import re
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from playwright.sync_api import (
    Error as PlaywrightError,
    Page,
    Playwright,
    TimeoutError as PlaywrightTimeoutError,
    expect,
    sync_playwright,
)

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
HOST = os.getenv("ESXI_HOST", "10.68.200.130").strip()
USERNAME = os.getenv("ESXI_USER", "root").strip()
PASSWORD = os.getenv("ESXI_PASS", "")
OVA_PATH = Path(os.getenv(
    "OVA_PATH",
    r"C:\Users\VinsS\Downloads\DefensePro_VA_10.14.0.0_build_103_release.ova",
))
VM_NAME = os.getenv("VM_NAME", "DP_Temp_deployment")
HEADLESS = os.getenv("HEADLESS", "0") == "1"
UPLOAD_TIMEOUT_S = int(os.getenv("UPLOAD_TIMEOUT", "7200"))

DEFAULT_TIMEOUT_MS = 120_000      # per-action timeout
LOGIN_FORM_TIMEOUT_MS = 120_000    # SPA login form can render slowly
LOGIN_TIMEOUT_MS = 60_000
UI_TIMEOUT_MS = 60_000            # explicit timeout for every expect() (its default is only 5s)
NEXT_ENABLED_TIMEOUT_MS = 300_000  # Next stays disabled while the OVA is read/validated
WIZARD_MAX_STEPS = 12             # safety cap for the Next/I-agree loop
POLL_INTERVAL_S = 10

ARTIFACT_DIR = Path("artifacts")
ARTIFACT_DIR.mkdir(exist_ok=True)
RUN_ID = datetime.now().strftime("%Y%m%d_%H%M%S")

# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #
log = logging.getLogger("ova-deploy")
log.setLevel(logging.DEBUG)
_fmt = logging.Formatter("%(asctime)s [%(levelname)-7s] %(message)s", "%H:%M:%S")
_console = logging.StreamHandler(sys.stdout)
_console.setFormatter(_fmt)
_file = logging.FileHandler(ARTIFACT_DIR / f"deploy_{RUN_ID}.log", encoding="utf-8")
_file.setFormatter(_fmt)
log.addHandler(_console)
log.addHandler(_file)


@contextmanager
def step(name: str):
    """Log the start, success, or failure of a named step."""
    log.info("STEP  > %s", name)
    started = time.monotonic()
    try:
        yield
    except Exception:
        log.error("STEP  x %s FAILED after %.1fs", name, time.monotonic() - started)
        raise
    else:
        log.info("STEP  v %s done (%.1fs)", name, time.monotonic() - started)


def screenshot(page: Page, label: str) -> None:
    """Best-effort screenshot; never raises."""
    try:
        path = ARTIFACT_DIR / f"{RUN_ID}_{label}.png"
        page.screenshot(path=str(path), full_page=True)
        log.info("Screenshot saved: %s", path)
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not take screenshot '%s': %s", label, exc)


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
def validate_config() -> None:
    global USERNAME, PASSWORD

    if not HOST:
        raise ValueError("ESXI_HOST is not set. Set it to the ESXi IP or hostname.")

    # Catch typos such as 10.68878.200.1 (octet out of range)
    if re.fullmatch(r"[\d.]+", HOST):
        try:
            ipaddress.ip_address(HOST)
        except ValueError as exc:
            raise ValueError(f"ESXI_HOST '{HOST}' is not a valid IP address: {exc}") from exc

    if not OVA_PATH.is_file():
        raise FileNotFoundError(f"OVA file not found: {OVA_PATH}")
    if OVA_PATH.suffix.lower() not in (".ova", ".ovf"):
        log.warning("File extension is '%s' (expected .ova)", OVA_PATH.suffix)

    if not USERNAME:
        USERNAME = input("ESXi user name: ").strip()
    if not PASSWORD:
        PASSWORD = getpass.getpass("ESXi password: ")
    if not USERNAME or not PASSWORD:
        raise ValueError("User name and password are required.")

    log.info("Config OK | host=%s user=%s vm=%s ova=%s (%.2f GB)",
             HOST, USERNAME, VM_NAME, OVA_PATH.name, OVA_PATH.stat().st_size / 1024 ** 3)


# --------------------------------------------------------------------------- #
# UI helpers
# --------------------------------------------------------------------------- #
def click_next(page: Page) -> None:
    """Wait until Next is visible AND enabled, then click it."""
    btn = page.get_by_role("button", name="Next", exact=True)
    expect(btn).to_be_visible(timeout=UI_TIMEOUT_MS)
    expect(btn).to_be_enabled(timeout=NEXT_ENABLED_TIMEOUT_MS)  # disabled while OVA is processed
    btn.click()


def login(page: Page) -> None:
    url = f"https://{HOST}/ui/#/login"
    log.info("Opening %s", url)
    response = page.goto(url, wait_until="domcontentloaded")
    if response is not None:
        log.info("HTTP status: %s", response.status)
    log.info("Page title: %r | url: %s", page.title(), page.url)

    # The Host Client is an Angular SPA: the form is rendered by JavaScript after
    # 'domcontentloaded', so wait for it explicitly (with fallback locators).
    user = page.get_by_role("textbox", name="User name").or_(
        page.locator("#username, input[name='username']")).first
    pwd = page.get_by_role("textbox", name="Password").or_(
        page.locator("#password, input[type='password']")).first

    try:
        user.wait_for(state="visible", timeout=LOGIN_FORM_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        screenshot(page, "login_form_missing")
        try:
            snippet = " ".join(page.inner_text("body").split())[:300]
        except PlaywrightError:
            snippet = "<unreadable>"
        log.error("Login form not found. Title=%r URL=%s Body starts: %s",
                  page.title(), page.url, snippet)
        raise RuntimeError(
            f"Login form did not appear within {LOGIN_FORM_TIMEOUT_MS // 1000}s. "
            "Check that the host is reachable, that this is an ESXi Host Client "
            "(not vCenter), and look at the saved screenshot."
        ) from None

    user.fill(USERNAME)
    pwd.fill(PASSWORD)
    page.get_by_role("button", name="Log in").click()

    try:
        expect(page.get_by_role("link", name="Virtual Machines")).to_be_visible(
            timeout=LOGIN_TIMEOUT_MS)
    except (PlaywrightTimeoutError, AssertionError):
        body = page.inner_text("body").lower()
        if any(w in body for w in ("invalid", "incorrect", "failed to log", "cannot complete login")):
            raise RuntimeError("Login failed: credentials were rejected.") from None
        raise RuntimeError("Login did not complete: 'Virtual Machines' link never appeared.") from None


def select_ova(page: Page) -> None:
    """Attach the OVA. Uses the file chooser, falls back to the hidden <input>."""
    try:
        with page.expect_file_chooser(timeout=15_000) as fc_info:
            page.get_by_text("Click to select files or drag").click()
        fc_info.value.set_files(str(OVA_PATH))
        log.info("OVA attached via file chooser")
    except PlaywrightTimeoutError:
        log.warning("File chooser did not open; falling back to input[type=file]")
        page.locator("input[type='file']").first.set_input_files(str(OVA_PATH))
        log.info("OVA attached via hidden file input")
    try:
        expect(page.get_by_text(OVA_PATH.name).first).to_be_visible(timeout=15_000)
        log.info("File name is shown in the wizard")
    except (PlaywrightTimeoutError, AssertionError):
        log.warning("File name not found on page (UI may not display it); continuing")


def run_wizard_to_end(page: Page) -> None:
    """
    Press Next / I agree until the 'Ready to complete' page shows.
    Handles the license page and any variation in the number of steps.
    """
    ready = page.get_by_role("heading", name="Ready to complete")
    for i in range(1, WIZARD_MAX_STEPS + 1):
        if ready.is_visible():
            log.info("Reached 'Ready to complete'")
            return

        agree = page.get_by_role("button", name="I agree")
        if agree.is_visible():
            log.info("Wizard step %d: license page, clicking 'I agree'", i)
            agree.click()
            page.wait_for_timeout(500)

        log.info("Wizard step %d: clicking Next", i)
        click_next(page)
        page.wait_for_timeout(800)   # let the next page render

    expect(ready).to_be_visible(timeout=UI_TIMEOUT_MS)   # raises with a clear error if not reached


def wait_for_upload(page: Page) -> None:
    """
    The Host Client uploads the disk *through the browser*, so the browser must
    stay open until the 'Upload disk' task completes.
    """
    log.info("Waiting for upload to finish (timeout %ds)...", UPLOAD_TIMEOUT_S)
    deadline = time.monotonic() + UPLOAD_TIMEOUT_S
    rows = page.get_by_role("row").filter(has_text="Upload disk")
    last = None
    seen_row = False

    while time.monotonic() < deadline:
        try:
            if rows.count() > 0:
                seen_row = True
                text = " ".join(rows.first.inner_text().split())
                if text != last:
                    log.info("Task: %s", text)
                    last = text
                low = text.lower()
                if "fail" in low or "error" in low or "cancel" in low:
                    raise RuntimeError(f"Upload task failed: {text}")
                if "completed successfully" in low or "success" in low:
                    log.info("Upload completed successfully")
                    return
            elif not seen_row:
                log.debug("Upload task row not visible yet")
        except PlaywrightTimeoutError:
            log.debug("Transient timeout while polling task grid")
        page.wait_for_timeout(POLL_INTERVAL_S * 1000)

    raise TimeoutError(f"Upload did not finish within {UPLOAD_TIMEOUT_S}s (last status: {last})")


# --------------------------------------------------------------------------- #
# Main flow
# --------------------------------------------------------------------------- #
def run(playwright: Playwright) -> None:
    browser = playwright.chromium.launch(headless=HEADLESS)
    context = browser.new_context(ignore_https_errors=os.environ.get("ESXI_INSECURE_TLS") == "1")
    page = context.new_page()
    page.set_default_timeout(DEFAULT_TIMEOUT_MS)

    # Log anything noteworthy from the browser
    page.on("dialog", lambda d: (log.warning("Dialog (%s): %s -> accepting", d.type, d.message),
                                 d.accept()))
    page.on("pageerror", lambda e: log.debug("Page JS error: %s", e))
    page.on("crash", lambda _: log.error("Browser page crashed!"))

    try:
        with step("Login"):
            login(page)

        with step("Open Virtual Machines"):
            page.get_by_role("link", name="Virtual Machines").click()

        with step("Open Create / Register VM"):
            page.get_by_role("link", name="Create / Register VM").click()

        with step("Choose 'Deploy from OVF/OVA'"):
            page.get_by_label("Create a new virtual").select_option("deploy")
            click_next(page)

        with step("Enter VM name"):
            name_box = page.get_by_role("textbox", name="Name")
            name_box.click()
            name_box.fill(VM_NAME)
            expect(name_box).to_have_value(VM_NAME, timeout=UI_TIMEOUT_MS)

        with step("Select OVA file"):
            select_ova(page)

        with step("Proceed through wizard (Next / I agree)"):
            run_wizard_to_end(page)

        with step("Finish"):
            screenshot(page, "before_finish")
            page.get_by_role("button", name="Finish").click()

        with step("Wait for upload/deploy to complete"):
            wait_for_upload(page)

        screenshot(page, "success")
        log.info("DEPLOYMENT SUCCEEDED")

    except Exception:
        screenshot(page, "failure")
        raise
    finally:
        for closer, label in ((context.close, "context"), (browser.close, "browser")):
            try:
                closer()
            except PlaywrightError as exc:
                log.warning("Error closing %s: %s", label, exc)


def main() -> int:
    try:
        validate_config()
        with sync_playwright() as pw:
            run(pw)
        return 0
    except KeyboardInterrupt:
        log.error("Interrupted by user")
        return 130
    except (ValueError, FileNotFoundError) as exc:
        log.error("Configuration error: %s", exc)
        return 2
    except PlaywrightTimeoutError as exc:
        log.error("Timed out waiting for a UI element: %s", str(exc).splitlines()[0])
        log.debug("Details", exc_info=True)
        return 3
    except Exception as exc:  # noqa: BLE001
        log.error("Deployment failed: %s", exc)
        log.debug("Traceback", exc_info=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
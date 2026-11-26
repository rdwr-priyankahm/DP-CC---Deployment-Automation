#!/usr/bin/env python3
"""
Deploy an OVA through the ESXi Host Client UI using Playwright.

This is the original deploy_ova.py reworked as a library: instead of reading
environment variables at import time, it takes a DeployConfig and a logger, so
the Flask app (or any other caller) can drive it.

Standalone use is still possible:

    python deployer.py --host 10.68.200.130 --user root \
        --ova "C:/ova/DefensePro_VA_10.14.0.0.ova" --vm-name DP_Temp --type defensepro
"""

from __future__ import annotations

import argparse
import getpass
import ipaddress
import logging
import os
import re
import sys
import tarfile
import time
import uuid
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from vm_control import assert_vm_absent, configure_hardware, ensure_adapter_mac, verify_deployed_vm

from playwright.sync_api import (
    Error as PlaywrightError,
    Page,
    Playwright,
    TimeoutError as PlaywrightTimeoutError,
    expect,
    sync_playwright,
)

# --------------------------------------------------------------------------- #
# Timeouts (milliseconds unless noted)
# --------------------------------------------------------------------------- #
DEFAULT_TIMEOUT_MS = 120_000       # per-action timeout
LOGIN_FORM_TIMEOUT_MS = 120_000    # SPA login form can render slowly
LOGIN_TIMEOUT_MS = 60_000
UI_TIMEOUT_MS = 60_000             # explicit timeout for every expect()
NEXT_ENABLED_TIMEOUT_MS = 300_000  # Next stays disabled while the OVA is read
READY_VALIDATION_TIMEOUT_MS = 120_000
READY_SETTLE_MS = 5_000
WIZARD_MAX_STEPS = 12              # safety cap for the Next / I-agree loop
POLL_INTERVAL_S = 10

# The wizard page that carries the network mappings. Detected by heading, with a
# count of comboboxes as the fallback, so a renamed page does not break the run.
NETWORK_PAGE_HEADINGS = ("Deployment options", "Deployment Options")
EXTRA_CHECKBOX_INDEX = 5           # get_by_label("").nth(5) on that page

ARTIFACT_ROOT = Path("artifacts")

# --------------------------------------------------------------------------- #
# Appliance catalogue
#
# Each entry describes one deployable product. `post_fields` drives the second
# form in the web app, so adding a product here is enough to make it appear in
# the dropdown with the right follow-up questions.
# --------------------------------------------------------------------------- #
DEPLOYMENT_TYPES: dict[str, dict] = {
    "defensepro": {
        "label": "DefensePro VA",
        "vm_prefix": "DP",
        "ova_hint": "DefensePro_VA_<version>.ova",
        "post_fields": ["license", "vcpu_license", "ip", "prefix", "gateway", "add_to_cc"],
        # Shown as a second dropdown on the form. Empty dict = no mode question.
        "modes": {
            "transparent": "Transparent DefensePro",
            "mitigator": "Mitigator DefensePro",
        },
        # One entry per network adapter, in adapter order. `combobox` is the index
        # passed to get_by_role("combobox").nth(...) on the OVA wizard's options
        # page. combobox=None means the OVA wizard does not offer that adapter: it
        # is added to the powered-off VM through the ESXi API after the upload
        # (see "hardware" below), using the network chosen on the first form.
        "adapters": [
            {"name": "adapter1", "combobox": 1,
             "label": "Network adapter 1", "placeholder": "MNG"},
            {"name": "adapter2", "combobox": 2,
             "label": "Network adapter 2", "placeholder": "DP_MNG2"},
            {"name": "adapter3", "combobox": None,
             "label": "Network adapter 3 (added after deploy)",
             "placeholder": "Peer-To-DP_Detector"},
            {"name": "adapter4", "combobox": None,
             "label": "Network adapter 4 (added after deploy)",
             "placeholder": "DP_Detector-To_Pe"},
        ],
        # Fixed VM sizing applied through the ESXi API while the VM is powered
        # off, right after the OVA upload is verified. CPU is left as the OVA set
        # it (5 vCPU). Disks can only grow; a disk already at/over target is left
        # alone and logged.
        "hardware": {"memory_gb": 30, "disks_gb": [20, 20]},
        # Uncheck get_by_label("").nth(EXTRA_CHECKBOX_INDEX) on the options page.
        # Applies to both modes; set to False to skip it.
        "uncheck_extra": True,
        # Drives console_setup.py. The profile ships with verified=false; set it to
        # true yourself after the first supervised live run.
        "console": {
            "enabled": True,
            "login_user": "radware",
            "default_password": "radware1",
            "default_profile": "console_profiles/defensepro.profile.json",
        },
    },
    "cyber_controller": {
        "label": "Cyber Controller",
        "vm_prefix": "CC",
        "ova_hint": "CyberController_<version>.ova",
        "post_fields": ["ip", "prefix", "gateway", "dns1", "dns2", "interface"],
        "modes": {},
        "adapters": [
            {"name": "adapter1", "combobox": 1,
             "label": "Network adapter 1", "placeholder": "management network"},
            {"name": "adapter2", "combobox": 2,
             "label": "Network adapter 2", "placeholder": "data network"},
        ],
        "uncheck_extra": False,
        # Drives console_setup.py's first-boot network wizard automation.
        # Set "enabled": False to fall back to the manual transcript in
        # postconfig.render_commands() instead.
        "console": {
            "enabled": True,
            "login_user": "admin",
            "boot_wait_s": 210,          # ~3.5 min after Finish before the console is usable
            "default_interface": "G1",
            "success_text": "Cyber Controller Login",
        },
    },
    "generic": {
        "label": "Other / generic OVA",
        "vm_prefix": "VM",
        "ova_hint": "any .ova",
        "post_fields": ["ip", "prefix", "gateway"],
        "modes": {},
        "adapters": [],
        "uncheck_extra": False,
    },
}


def product(key: str) -> dict:
    """Catalogue entry with the optional keys filled in."""
    entry = DEPLOYMENT_TYPES[key]
    return {
        "modes": {}, "adapters": [], "uncheck_extra": False,
        "console": {"enabled": False},
        **entry,
    }


@dataclass
class DeployConfig:
    host: str
    username: str
    password: str = field(repr=False)
    ova_path: Path
    vm_name: str
    deployment: str = "generic"
    mode: str = ""                                   # transparent | mitigator | ""
    adapters: list[str] = field(default_factory=list)  # one value per catalogue adapter
    headless: bool = True
    upload_timeout_s: int = 7200
    appliance_username: str = ""
    appliance_password: str = field(default="", repr=False)
    console_start_step: str = ""
    allow_power_on: bool = False
    run_id: str = field(default_factory=lambda: datetime.now().strftime("%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:12])
    verify_tls: bool = field(default_factory=lambda: os.environ.get("ESXI_INSECURE_TLS") != "1")
    console_profile: str = ""

    def __post_init__(self) -> None:
        if not self.appliance_username:
            self.appliance_username = "radware" if self.deployment in ("cyber_controller", "defensepro") else "admin"
        self.host = self.host.strip()
        self.username = self.username.strip()
        self.vm_name = self.vm_name.strip()
        self.ova_path = Path(str(self.ova_path).strip().strip('"'))
        self.mode = (self.mode or "").strip()
        self.adapters = [str(a).strip() for a in self.adapters]
        if not self.console_profile:
            self.console_profile = os.environ.get(f"{self.deployment.upper()}_CONSOLE_PROFILE", "")
        if not self.console_profile:
            default = (self.product.get("console") or {}).get("default_profile", "")
            if default:
                self.console_profile = str(Path(__file__).resolve().parent / default)

    @property
    def product(self) -> dict:
        return product(self.deployment)

    @property
    def mode_label(self) -> str:
        return self.product["modes"].get(self.mode, "")

    @property
    def artifact_dir(self) -> Path:
        d = ARTIFACT_ROOT / self.run_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def redacted(self) -> dict:
        return {
            "host": self.host,
            "username": self.username,
            "password": "***",
            "ova_path": str(self.ova_path),
            "vm_name": self.vm_name,
            "deployment": self.deployment,
            "mode": self.mode,
            "adapters": list(self.adapters),
            "headless": self.headless,
            "upload_timeout_s": self.upload_timeout_s,
            "run_id": self.run_id,
        }


class ConfigError(ValueError):
    """Bad input from the form — reported back to the user, not a bug."""


def validate_config(cfg: DeployConfig, log: logging.Logger | None = None) -> None:
    """Check everything we can check before opening a browser."""
    log = log or logging.getLogger("ova-deploy")

    if not cfg.host:
        raise ConfigError("Host is required. Enter the ESXi IP address or hostname.")
    if not re.fullmatch(r"[A-Za-z0-9.-]+", cfg.host):
        raise ConfigError("Enter an IPv4 address or hostname, without a URL, port, or path.")
    if not 60 <= cfg.upload_timeout_s <= 86_400:
        raise ConfigError("Upload timeout must be between 60 and 86400 seconds.")

    # Catch typos such as 10.68878.200.1 (octet out of range)
    if re.fullmatch(r"[\d.]+", cfg.host):
        try:
            ipaddress.ip_address(cfg.host)
        except ValueError as exc:
            raise ConfigError(f"'{cfg.host}' is not a valid IP address: {exc}") from exc

    if not cfg.username or not cfg.password:
        raise ConfigError("User name and password are required.")

    if not cfg.vm_name:
        raise ConfigError("VM name is required.")
    if not re.fullmatch(r"[A-Za-z0-9._\- ]{1,80}", cfg.vm_name):
        raise ConfigError(
            "VM name can only contain letters, numbers, spaces, dots, hyphens and underscores."
        )

    if cfg.deployment not in DEPLOYMENT_TYPES:
        raise ConfigError(f"Unknown deployment type '{cfg.deployment}'.")

    spec = cfg.product

    if spec["modes"]:
        if not cfg.mode:
            raise ConfigError(
                f"Choose a mode for {spec['label']}: "
                + " or ".join(spec["modes"].values()) + "."
            )
        if cfg.mode not in spec["modes"]:
            raise ConfigError(f"Unknown mode '{cfg.mode}' for {spec['label']}.")
    elif cfg.mode:
        raise ConfigError(f"{spec['label']} has no mode setting.")

    wanted = len(spec["adapters"])
    if len(cfg.adapters) != wanted:
        raise ConfigError(
            f"{spec['label']} needs {wanted} network adapter name(s); "
            f"got {len(cfg.adapters)}."
        )
    for adapter, value in zip(spec["adapters"], cfg.adapters):
        if not value:
            raise ConfigError(f"{adapter['label']} is required.")
        if value.removeprefix("string:").strip() == "":
            raise ConfigError(f"{adapter['label']} is just a prefix, not a network name.")

    if not cfg.ova_path.is_file():
        raise ConfigError(
            f"No file at {cfg.ova_path}. The path must be readable by the machine "
            "running this app, not by your laptop."
        )
    if cfg.ova_path.suffix.lower() != ".ova":
        raise ConfigError("Use a self-contained .ova archive; loose OVF and companion disk uploads are not supported.")

    log.info(
        "Config OK | host=%s user=%s type=%s%s vm=%s ova=%s (%.2f GB)",
        cfg.host, cfg.username, cfg.deployment,
        f"/{cfg.mode}" if cfg.mode else "", cfg.vm_name,
        cfg.ova_path.name, cfg.ova_path.stat().st_size / 1024 ** 3,
    )
    for adapter, value in zip(spec["adapters"], cfg.adapters):
        log.info("  %s -> %s", adapter["label"], value)


# --------------------------------------------------------------------------- #
# Deployer
# --------------------------------------------------------------------------- #
class Deployer:
    def __init__(self, cfg: DeployConfig, log: logging.Logger | None = None):
        self.cfg = cfg
        self.log = log or logging.getLogger("ova-deploy")
        self.screenshots: list[str] = []
        self.network_done = False
        self.expected_uploads = 0
        self.expected_disks = 0
        self.previous_upload_rows: set[str] = set()
        self.hardware: dict | None = None

    def inspect_ova(self) -> None:
        namespace = "{http://schemas.dmtf.org/ovf/envelope/1}"
        with tarfile.open(self.cfg.ova_path, "r:*") as archive:
            descriptors = [member for member in archive.getmembers() if member.name.lower().endswith(".ovf") and member.isfile()]
            if len(descriptors) != 1 or descriptors[0].size > 8 * 1024 * 1024:
                raise ConfigError("OVA must contain one OVF descriptor smaller than 8 MiB.")
            stream = archive.extractfile(descriptors[0])
            if stream is None:
                raise ConfigError("Cannot read OVA descriptor.")
            with stream:
                root = ET.fromstring(stream.read())
            if len(root.findall(f".//{namespace}VirtualSystem")) != 1:
                raise ConfigError("Only single-VM OVA archives are supported.")
            disks = root.findall(f".//{namespace}DiskSection/{namespace}Disk")
            self.expected_disks = len(disks)
            self.expected_uploads = sum(bool(disk.get(f"{namespace}fileRef")) for disk in disks)
            if not self.expected_disks or not self.expected_uploads:
                raise ConfigError("OVA has no file-backed disks to upload.")

    # -- helpers ----------------------------------------------------------- #
    @contextmanager
    def step(self, name: str):
        self.log.info("STEP  > %s", name)
        started = time.monotonic()
        try:
            yield
        except Exception:
            self.log.error("STEP  x %s FAILED after %.1fs", name, time.monotonic() - started)
            raise
        else:
            self.log.info("STEP  v %s done (%.1fs)", name, time.monotonic() - started)

    def screenshot(self, page: Page, label: str) -> None:
        """Best-effort screenshot; never raises."""
        try:
            path = self.cfg.artifact_dir / f"{label}.png"
            page.screenshot(path=str(path), full_page=True)
            self.screenshots.append(str(path))
            self.log.info("Screenshot saved: %s", path)
        except Exception as exc:  # noqa: BLE001
            self.log.warning("Could not take screenshot '%s': %s", label, exc)

    def click_next(self, page: Page) -> None:
        """Wait until Next is visible AND enabled, then click it."""
        btn = page.get_by_role("button", name="Next", exact=True)
        expect(btn).to_be_visible(timeout=UI_TIMEOUT_MS)
        expect(btn).to_be_enabled(timeout=NEXT_ENABLED_TIMEOUT_MS)
        btn.click()

    # -- deployment options page ------------------------------------------- #
    @staticmethod
    def _option_values(combo) -> list[str]:
        """Every value/label pair in a <select>, for error messages."""
        out = []
        for opt in combo.locator("option").all():
            value = opt.get_attribute("value") or ""
            text = (opt.text_content() or "").strip()
            out.append(f"{value}  ({text})" if text and text != value else value)
        return out

    def _select_network(self, page: Page, index: int, wanted: str, label: str) -> None:
        """
        Pick a network in the nth combobox. The Host Client prefixes its option
        values with 'string:', so accept the name with or without it, and fall
        back to matching the visible label.
        """
        combo = page.get_by_role("combobox").nth(index)
        expect(combo).to_be_visible(timeout=UI_TIMEOUT_MS)

        bare = wanted[len("string:"):] if wanted.startswith("string:") else wanted
        for attempt in (f"string:{bare}", bare):
            try:
                combo.select_option(attempt, timeout=10_000)
                self.log.info("%s: selected %s", label, attempt)
                return
            except PlaywrightError:
                continue
        try:
            combo.select_option(label=bare, timeout=10_000)
            self.log.info("%s: selected by label %r", label, bare)
            return
        except PlaywrightError:
            pass

        available = self._option_values(combo)
        self.screenshot(page, f"network_{index}_no_match")
        self.log.error("%s: no option matches %r", label, bare)
        for value in available:
            self.log.error("    available: %s", value)
        raise RuntimeError(
            f"{label}: the host has no network called '{bare}'. "
            f"Available: {', '.join(available) or '(none found)'}"
        )

    _DESCRIBE_JS = """el => ({
        tag: el.tagName.toLowerCase(),
        type: (el.type || '').toLowerCase(),
        id: el.id || '',
        name: el.name || '',
        label: (el.labels && el.labels[0] ? el.labels[0].innerText : el.getAttribute('aria-label') || '').trim()
    })"""

    def _checkbox_inventory(self, page: Page) -> list[str]:
        """Every checkbox on the page with its label, for error messages."""
        out = []
        boxes = page.locator("input[type='checkbox']")
        for i in range(boxes.count()):
            info = boxes.nth(i).evaluate(self._DESCRIBE_JS)
            out.append(f"[{i}] {info['label'] or info['name'] or info['id'] or '(no label)'}")
        return out

    def _uncheck_extra(self, page: Page) -> None:
        """
        Uncheck the extra option on the deployment options page.

        `get_by_label("")` matches every labelled control, selects included, so
        the index is only meaningful on a page laid out exactly as expected. The
        element is checked for being a checkbox before anything is clicked, and
        the result is verified afterwards — a wrong index fails the run rather
        than quietly deploying with the box still ticked. Set "uncheck_label" on
        the product in DEPLOYMENT_TYPES to target it by name instead.
        """
        spec = self.cfg.product
        by_label = spec.get("uncheck_label") or ""
        if by_label:
            box = page.get_by_label(by_label).first
            where = f"the option labelled {by_label!r}"
        else:
            box = page.get_by_label("").nth(EXTRA_CHECKBOX_INDEX)
            where = f"the option at position {EXTRA_CHECKBOX_INDEX}"

        try:
            expect(box).to_be_visible(timeout=UI_TIMEOUT_MS)
            info = box.evaluate(self._DESCRIBE_JS)
        except (PlaywrightError, AssertionError):
            self.screenshot(page, "uncheck_failed")
            raise RuntimeError(
                f"Could not find {where} on the deployment options page. "
                "Check artifacts/uncheck_failed.png. Checkboxes found: "
                + "; ".join(self._checkbox_inventory(page))
            ) from None

        self.log.info("%s is: <%s type=%s> %r", where.capitalize(),
                      info["tag"], info["type"] or "-", info["label"] or info["id"])

        if info["type"] != "checkbox":
            self.screenshot(page, "uncheck_wrong_element")
            for line in self._checkbox_inventory(page):
                self.log.error("    checkbox %s", line)
            raise RuntimeError(
                f"{where} is a <{info['tag']}>, not a checkbox, so nothing was clicked. "
                "Set 'uncheck_label' for this product in DEPLOYMENT_TYPES, or fix "
                "EXTRA_CHECKBOX_INDEX — the log lists every checkbox on the page."
            )

        if not box.is_checked():
            self.log.info("Already unchecked; left alone")
            return

        box.uncheck()
        if box.is_checked():
            self.screenshot(page, "uncheck_failed")
            raise RuntimeError(f"{where} is still checked after clicking it.")
        self.log.info("Unchecked it")

    def _on_network_page(self, page: Page) -> bool:
        for heading in NETWORK_PAGE_HEADINGS:
            if page.get_by_role("heading", name=heading).first.is_visible():
                return True
        # Fallback: the options page is the only one with this many dropdowns.
        needed = max(a["combobox"] for a in self.cfg.product["adapters"] if a.get("combobox") is not None) + 1
        return page.get_by_role("combobox").count() >= needed

    def configure_network(self, page: Page) -> None:
        spec = self.cfg.product
        for adapter, value in zip(spec["adapters"], self.cfg.adapters):
            if adapter.get("combobox") is None:
                continue   # added after deployment through the ESXi API
            self._select_network(page, adapter["combobox"], value, adapter["label"])
        if spec["uncheck_extra"]:
            self._uncheck_extra(page)
        if self.cfg.deployment == "defensepro":
            page.wait_for_timeout(2_000)
        self.screenshot(page, "deployment_options")
        self.network_done = True

    # -- flow -------------------------------------------------------------- #
    def login(self, page: Page) -> None:
        url = f"https://{self.cfg.host}/ui/#/login"
        self.log.info("Opening %s", url)
        response = page.goto(url, wait_until="domcontentloaded")
        if response is not None:
            self.log.info("HTTP status: %s", response.status)
        self.log.info("Page title: %r | url: %s", page.title(), page.url)

        # The Host Client is an Angular SPA: the form is rendered by JavaScript
        # after 'domcontentloaded', so wait for it explicitly.
        user = page.get_by_role("textbox", name="User name").or_(
            page.locator("#username, input[name='username']")).first
        pwd = page.get_by_role("textbox", name="Password").or_(
            page.locator("#password, input[type='password']")).first

        try:
            user.wait_for(state="visible", timeout=LOGIN_FORM_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            self.screenshot(page, "login_form_missing")
            try:
                snippet = " ".join(page.inner_text("body").split())[:300]
            except PlaywrightError:
                snippet = "<unreadable>"
            self.log.error("Login form not found. Title=%r URL=%s Body starts: %s",
                           page.title(), page.url, snippet)
            raise RuntimeError(
                f"The login form did not appear within {LOGIN_FORM_TIMEOUT_MS // 1000}s. "
                "Check the host is reachable and that it is an ESXi Host Client, not vCenter."
            ) from None

        user.fill(self.cfg.username)
        pwd.fill(self.cfg.password)

        # Most builds show a "Log in" button; some submit on Enter instead.
        # Try the button first, fall back to Enter rather than assuming either.
        login_btn = page.get_by_role("button", name="Log in")
        try:
            expect(login_btn).to_be_visible(timeout=5_000)
            login_btn.click()
        except (PlaywrightTimeoutError, AssertionError):
            self.log.info("No 'Log in' button found; submitting with Enter")
            pwd.press("Enter")

        try:
            expect(page.get_by_role("link", name="Virtual Machines")).to_be_visible(
                timeout=LOGIN_TIMEOUT_MS)
        except (PlaywrightTimeoutError, AssertionError):
            body = page.inner_text("body").lower()
            if any(w in body for w in
                   ("invalid", "incorrect", "failed to log", "cannot complete login")):
                raise RuntimeError("Login failed: the host rejected these credentials.") from None
            raise RuntimeError(
                "Login did not complete: the 'Virtual Machines' link never appeared."
            ) from None

    def select_ova(self, page: Page) -> None:
        """
        Attach the OVA.

        The drop zone has shown up two ways in the wild: a text prompt
        ("Click to select files or drag") and a plain ".dropArea" div with no
        matching text, so the trigger click tries both. If neither opens a
        native file chooser, falls back to writing straight to whichever
        <input type=file> is on the page — Chromium exposes that element with
        an accessible role of "button" named "Choose File", which is what a
        recorded session shows even though it's the same element.
        """
        trigger = page.get_by_text("Click to select files or drag").or_(
            page.locator(".dropArea")).first
        try:
            with page.expect_file_chooser(timeout=15_000) as fc_info:
                trigger.click()
            fc_info.value.set_files(str(self.cfg.ova_path))
            self.log.info("OVA attached via file chooser")
        except PlaywrightTimeoutError:
            self.log.warning("File chooser did not open; falling back to input[type=file]")
            file_input = page.locator("input[type='file']").or_(
                page.get_by_role("button", name="Choose File")).first
            file_input.set_input_files(str(self.cfg.ova_path))
            self.log.info("OVA attached via hidden file input")

        try:
            expect(page.get_by_text(self.cfg.ova_path.name).first).to_be_visible(timeout=15_000)
            self.log.info("File name is shown in the wizard")
        except (PlaywrightTimeoutError, AssertionError):
            self.log.warning("File name not found on page (UI may not display it); continuing")

    def run_wizard_to_end(self, page: Page) -> None:
        """Press Next / I agree until the 'Ready to complete' page shows."""
        ready = page.get_by_role("heading", name="Ready to complete")
        for i in range(1, WIZARD_MAX_STEPS + 1):
            if ready.is_visible():
                self.log.info("Reached 'Ready to complete'")
                validation = page.get_by_text("Validating VM configuration", exact=False)
                validation.wait_for(state="hidden", timeout=READY_VALIDATION_TIMEOUT_MS)
                self.log.info("ESXi validation finished; waiting %ds before Finish", READY_SETTLE_MS // 1000)
                page.wait_for_timeout(READY_SETTLE_MS)
                return

            agree = page.get_by_role("button", name="I agree")
            if agree.is_visible():
                self.log.info("Wizard step %d: license page, clicking 'I agree'", i)
                agree.click()
                page.wait_for_timeout(800)   # the options page renders after this

            # Network mappings live on the deployment options page, which shows
            # up right after the license. Do them once, before moving on.
            if (self.cfg.product["adapters"] and not self.network_done
                    and self._on_network_page(page)):
                with self.step(f"Wizard step {i}: set network mappings"):
                    self.configure_network(page)

            self.log.info("Wizard step %d: clicking Next", i)
            self.click_next(page)
            page.wait_for_timeout(800)   # let the next page render

        expect(ready).to_be_visible(timeout=UI_TIMEOUT_MS)

    def wait_for_upload(self, page: Page) -> None:
        """
        The Host Client uploads the disk *through the browser*, so the browser
        must stay open until the 'Upload disk' task completes.
        """
        timeout_s = self.cfg.upload_timeout_s
        self.log.info("Waiting for the upload to finish (timeout %ds)...", timeout_s)
        deadline = time.monotonic() + timeout_s
        if not self.expected_uploads:
            self.inspect_ova()
        rows = page.get_by_role("row").filter(has_text="Upload disk")
        vm_pattern = re.compile(r"(?<![\w.-])" + re.escape(self.cfg.vm_name) + r"(?![\w.-])")
        last = None

        while time.monotonic() < deadline:
            try:
                texts = [" ".join(text.split()) for text in rows.all_inner_texts()]
                current = [text for text in texts if vm_pattern.search(text) and text not in self.previous_upload_rows]
                if current != last:
                    self.log.info("VM upload tasks: %s", current or "not yet identifiable")
                    last = current
                if any(re.search(r"\b(failed|error|cancelled|canceled)\b", text, re.I) for text in current):
                    raise RuntimeError("An upload task for this VM failed or was cancelled.")
                completed = sum(bool(re.search(r"\b(completed successfully|success)\b", text, re.I)) for text in current)
                if len(current) == self.expected_uploads and completed == self.expected_uploads:
                    identity = verify_deployed_vm(self.cfg, self.expected_disks)
                    self.log.info("All %d uploads and VM disk inventory verified: %s", completed, identity)
                    return
            except PlaywrightTimeoutError:
                self.log.debug("Transient timeout while polling the task grid")
            page.wait_for_timeout(POLL_INTERVAL_S * 1000)

        raise TimeoutError(
            f"Could not verify all {self.expected_uploads} uploads for {self.cfg.vm_name} within {timeout_s}s. "
            "Inspect the host tasks and VM before retrying; it may already exist. "
            f"Last status: {last}"
        )

    # -- orchestration ----------------------------------------------------- #
    def run(self, playwright: Playwright) -> None:
        self.inspect_ova()
        assert_vm_absent(self.cfg)
        browser = playwright.chromium.launch(headless=self.cfg.headless)
        context = browser.new_context(ignore_https_errors=not self.cfg.verify_tls)
        page = context.new_page()
        page.set_default_timeout(DEFAULT_TIMEOUT_MS)

        page.on("dialog", lambda d: (
            self.log.warning("Dialog (%s): %s -> accepting", d.type, d.message), d.accept()))
        page.on("pageerror", lambda e: self.log.debug("Page JS error: %s", e))
        page.on("crash", lambda _: self.log.error("Browser page crashed!"))

        try:
            with self.step("Log in to the host"):
                self.login(page)

            with self.step("Open Virtual Machines"):
                page.get_by_role("link", name="Virtual Machines").click()

            with self.step("Open Create / Register VM"):
                page.get_by_role("link", name="Create / Register VM").click()

            with self.step("Choose 'Deploy from OVF/OVA'"):
                page.get_by_label("Create a new virtual").select_option("deploy")
                self.click_next(page)

            with self.step("Enter the VM name"):
                name_box = page.get_by_role("textbox", name="Name")
                name_box.click()
                name_box.fill(self.cfg.vm_name)
                expect(name_box).to_have_value(self.cfg.vm_name, timeout=UI_TIMEOUT_MS)

            with self.step("Select the OVA file"):
                self.select_ova(page)

            with self.step("Work through the wizard"):
                self.run_wizard_to_end(page)

            if self.cfg.product["adapters"] and not self.network_done:
                self.screenshot(page, "network_page_missed")
                raise RuntimeError(
                    "Reached 'Ready to complete' without finding the deployment options "
                    "page, so the network adapters were never mapped. Nothing was "
                    "created — check artifacts/network_page_missed.png."
                )

            with self.step("Finish"):
                self.screenshot(page, "before_finish")
                self.previous_upload_rows = {
                    " ".join(text.split()) for text in page.get_by_role("row").filter(has_text="Upload disk").all_inner_texts()
                }
                page.get_by_role("button", name="Finish").click()

            with self.step("Upload and deploy"):
                self.wait_for_upload(page)

            self.screenshot(page, "success")
            self.log.info("DEPLOYMENT SUCCEEDED")

        except Exception:
            self.screenshot(page, "failure")
            raise
        finally:
            for closer, label in ((context.close, "context"), (browser.close, "browser")):
                try:
                    closer()
                except PlaywrightError as exc:
                    self.log.warning("Error closing %s: %s", label, exc)


def deploy(cfg: DeployConfig, log: logging.Logger | None = None) -> Deployer:
    """Validate, then run the whole deployment. Raises on failure."""
    log = log or logging.getLogger("ova-deploy")
    validate_config(cfg, log)
    dep = Deployer(cfg, log)
    with sync_playwright() as pw:
        dep.run(pw)
    hardware = cfg.product.get("hardware")
    if hardware:
        log.info("STEP  > Configure VM hardware through the ESXi API (VM stays powered off)")
        dep.hardware = configure_hardware(cfg, hardware, log)
        row = dep.hardware["adapters"][1]          # adapter 2: the MAC the license is generated from
        if not row["mac"]:
            row["mac"] = ensure_adapter_mac(cfg, 2, log)
            row["mac_plain"] = row["mac"].replace(":", "")
        log.info("Adapter 2 MAC for the license: %s (%s without separators)", row["mac"], row["mac_plain"])
        log.info("STEP  v Configure VM hardware done")
    return dep


# --------------------------------------------------------------------------- #
# CLI (kept so the script still works without Flask)
# --------------------------------------------------------------------------- #
def _cli() -> int:
    ap = argparse.ArgumentParser(description="Deploy an OVA to an ESXi host.")
    ap.add_argument("--host", required=True)
    ap.add_argument("--user", default="root")
    ap.add_argument("--password")
    ap.add_argument("--ova", required=True)
    ap.add_argument("--vm-name", required=True)
    ap.add_argument("--type", default="generic", choices=sorted(DEPLOYMENT_TYPES))
    ap.add_argument("--mode", default="", choices=["", "transparent", "mitigator"],
                    help="DefensePro only")
    ap.add_argument("--adapter", action="append", default=[], metavar="NETWORK",
                    help="network for each adapter, in wizard order; repeat once per adapter")
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--upload-timeout", type=int, default=7200)
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.INFO, stream=sys.stdout,
        format="%(asctime)s [%(levelname)-7s] %(message)s", datefmt="%H:%M:%S",
    )
    log = logging.getLogger("ova-deploy")

    cfg = DeployConfig(
        host=args.host,
        username=args.user,
        password=args.password or getpass.getpass("ESXi password: "),
        ova_path=Path(args.ova),
        vm_name=args.vm_name,
        deployment=args.type,
        mode=args.mode,
        adapters=args.adapter,
        headless=args.headless,
        upload_timeout_s=args.upload_timeout,
    )

    try:
        deploy(cfg, log)
        return 0
    except KeyboardInterrupt:
        log.error("Interrupted")
        return 130
    except ConfigError as exc:
        log.error("Configuration error: %s", exc)
        return 2
    except PlaywrightTimeoutError as exc:
        log.error("Timed out waiting for a UI element: %s", str(exc).splitlines()[0])
        return 3
    except Exception as exc:  # noqa: BLE001
        log.error("Deployment failed: %s", exc)
        log.debug("Traceback", exc_info=True)
        return 1


if __name__ == "__main__":
    sys.exit(_cli())

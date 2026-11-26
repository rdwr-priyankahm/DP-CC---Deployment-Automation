"""Prompt-verified VM console configuration using operator-verified profiles."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import re
import ssl
import sys
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path

from playwright.sync_api import Page, expect, sync_playwright

from deployer import DEFAULT_TIMEOUT_MS, DeployConfig, Deployer
from postconfig import ApplianceSettings, SettingsError, parse_settings
from console_profile import CanvasReader, load_profile, run_configuration
from vm_control import ensure_powered_on, verify_identity

CONSOLE_STEP_TIMEOUT_MS = 30_000
VM_NAVIGATION_NAME = re.compile(r"^Virtual Machines(?:\s*\d+)?$")
INLINE_CONSOLE_CANVAS = "[role='dialog'] canvas, .ui-dialog canvas, .k-window canvas, .vmConsole .wmks canvas"


@dataclass
class ConsoleResult:
    ok: bool
    detail: str
    screenshots: list[str] = field(default_factory=list)


def _console_structure(page: Page) -> list[dict]:
    structure = []
    for index, frame in enumerate(page.frames[:20]):
        try:
            nodes = frame.locator("canvas, iframe").evaluate_all("""elements => elements.slice(0, 30).map(element => {
                const ancestors = [];
                let current = element;
                for (let depth = 0; current && depth < 8; depth++, current = current.parentElement) {
                    ancestors.push({tag: current.tagName, classes: Array.from(current.classList).slice(0, 12),
                                    role: current.getAttribute('role')});
                }
                const bounds = element.getBoundingClientRect();
                return {width: Math.round(bounds.width), height: Math.round(bounds.height), ancestors};
            })""")
            structure.append({"frame_index": index, "nodes": nodes})
        except Exception:
            structure.append({"frame_index": index, "unavailable": True})
    return structure


def _open_console(page: Page, vm_name: str, log: logging.Logger) -> Page:
    """Open a popup or an embedded console window for the selected VM."""
    page.get_by_role("link", name=vm_name, exact=True).click()
    log.info("Opened the detail page for %s", vm_name)

    popups = []

    def capture_popup(popup):
        popups.append(popup)

    page.on("popup", capture_popup)
    try:
        page.get_by_role("link", name="Console", exact=True).or_(
            page.locator("a[title='Open a console to this virtual machine']")
        ).first.click(timeout=CONSOLE_STEP_TIMEOUT_MS)
        page.get_by_role("menuitem", name="Open browser console", exact=True).click(timeout=CONSOLE_STEP_TIMEOUT_MS)
        deadline = time.monotonic() + CONSOLE_STEP_TIMEOUT_MS / 1000
        while time.monotonic() < deadline:
            inline = [canvas for canvas in page.locator(INLINE_CONSOLE_CANVAS).all() if canvas.is_visible()]
            active_popups = [popup for popup in popups if not popup.is_closed()]
            if len(inline) + len(active_popups) > 1:
                raise RuntimeError("Multiple console targets found; refusing an ambiguous target.")
            if active_popups:
                console_page = active_popups[0]
                console_page.wait_for_load_state("domcontentloaded", timeout=CONSOLE_STEP_TIMEOUT_MS)
                console_page.set_default_timeout(CONSOLE_STEP_TIMEOUT_MS)
                log.info("Console tab opened")
                return console_page
            if inline:
                log.info("Console opened in an embedded window")
                return page
            page.wait_for_timeout(100)
        log.warning("Console DOM structure (tags/classes only): %s", json.dumps(_console_structure(page)))
        raise TimeoutError("No console tab or recognized embedded canvas appeared. Check console.log for the console DOM structure; no guest input was sent.")
    finally:
        page.remove_listener("popup", capture_popup)


def _focus_canvas(console_page: Page, log: logging.Logger, *, embedded: bool = False):
    deadline = time.monotonic() + CONSOLE_STEP_TIMEOUT_MS / 1000
    while time.monotonic() < deadline:
        canvases = [canvas for canvas in console_page.locator(INLINE_CONSOLE_CANVAS).all() if canvas.is_visible()]
        if not canvases and not embedded:
            for frame in console_page.frames:
                for candidate in frame.locator("canvas").all():
                    if candidate.is_visible():
                        canvases.append(candidate)
        if len(canvases) > 1:
            raise RuntimeError("Multiple visible console canvases found; refusing an ambiguous target.")
        if canvases:
            canvases[0].click()
            log.info("Console canvas focused")
            return canvases[0]
        console_page.wait_for_timeout(250)
    raise TimeoutError("No visible canvas found in the console page or its frames.")


def run_cc_console_setup(cfg: DeployConfig, settings: ApplianceSettings,
                         log: logging.Logger, boot_wait_s: int | None = None) -> ConsoleResult:
    return run_console_setup(cfg, settings, log, boot_wait_s)


def run_console_setup(cfg: DeployConfig, settings: ApplianceSettings,
                      log: logging.Logger, boot_wait_s: int | None = None) -> ConsoleResult:
    if cfg.deployment not in ("cyber_controller", "defensepro"):
        raise NotImplementedError(f"No console transport for {cfg.deployment}.")
    if not cfg.password or not cfg.appliance_password:
        return ConsoleResult(False, "Fresh ESXi and appliance credentials are required.")
    attempt = replace(cfg, run_id=f"{cfg.run_id}/console_{uuid.uuid4().hex[:12]}")
    dep = Deployer(attempt, log)
    screenshots = []
    try:
        profile = load_profile(cfg.console_profile, cfg.deployment)
        if (cfg.console_start_step and not any(step["id"] == cfg.console_start_step for step in profile["steps"])
            and not (cfg.console_start_step == "verify_network" and profile.get("readback_commands"))
            and not (cfg.console_start_step == "restart_configuration" and profile.get("restart_wizard"))):
            raise ValueError("Starting step does not exist in the console profile.")
        reader = CanvasReader()
        log.info("ESXi API preflight: checking VM identity and power state; TLS certificate verification %s.",
                 "enabled" if cfg.verify_tls else "disabled (explicit lab setting)")
        try:
            identity = ensure_powered_on(cfg)
        except ssl.SSLCertVerificationError:
            raise RuntimeError("ESXi API preflight failed: TLS certificate verification failed. "
                               "Check the host name and trusted certificate chain. Console automation has not started; "
                               "no guest input was sent.") from None
        except ssl.SSLError:
            raise RuntimeError("ESXi API preflight failed: the TLS connection closed unexpectedly or could not be established. "
                               "Check the direct ESXi host on HTTPS port 443, VPN/firewall/proxy path, and ESXi management service. "
                               "ESXI_INSECURE_TLS only bypasses certificate verification; it does not fix TLS disconnects. "
                               "Console automation has not started; no guest input was sent. No automatic retry was attempted.") from None
        log.info("Verified powered-on VM identity: %s", identity)
        if boot_wait_s is not None:
            log.info("--boot-wait is obsolete; profile prompt deadlines control readiness.")
        values = {"ip": settings.ip, "prefix": str(settings.prefix), "netmask": settings.netmask,
                  "gateway": settings.gateway, "dns1": settings.dns1, "dns2": settings.dns2,
                  "interface": settings.interface, "username": cfg.appliance_username,
                  "password": cfg.appliance_password, "license": settings.license_key,
                  "vcpu_license": settings.vcpu_license}
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=cfg.headless)
            try:
                context = browser.new_context(ignore_https_errors=not cfg.verify_tls,
                                              viewport={"width": 1400, "height": 1000})
                page = context.new_page()
                page.set_default_timeout(DEFAULT_TIMEOUT_MS)
                console_page = None
                try:
                    dep.login(page)
                    log.info("ESXi browser login completed. Opening Virtual Machines inventory.")
                    page.get_by_role("link", name=VM_NAVIGATION_NAME).click(timeout=CONSOLE_STEP_TIMEOUT_MS)
                    log.info("Virtual Machines inventory opened. Selecting VM %s.", cfg.vm_name)
                    console_page = _open_console(page, cfg.vm_name, log)
                    canvas = _focus_canvas(console_page, log, embedded=console_page is page)
                    run_configuration(console_page, canvas, reader, profile, values, attempt.artifact_dir,
                              log, cfg.console_start_step)
                    verify_identity(cfg, identity)
                    if profile.get("web_check", False):
                        _verify_web(context, settings, profile)
                    command = (profile.get("readback_commands") or [{"command": "net ip get"}])[0]["command"]
                    others = ("Netmask, gateway and DNS were checked at the Apply review only."
                              if cfg.deployment == "cyber_controller"
                              else "Netmask and gateway were typed from the form and are not read back.")
                    return ConsoleResult(True, f"Management IP was confirmed from a fresh '{command}' on the console of the verified VM. {others} Licensing and reboot persistence are not verified.", screenshots)
                except Exception:
                    target = console_page if console_page is not None and not console_page.is_closed() else page
                    path = attempt.artifact_dir / "console_failure.png"
                    try:
                        target.screenshot(path=str(path), full_page=True)
                        screenshots.append(str(path))
                    except Exception:
                        log.warning("Console failure screenshot could not be captured.")
                    last_ocr = getattr(reader, "last_text", "")
                    if last_ocr:
                        # What OCR saw at the failure, for tuning profile patterns. It can contain
                        # whatever is on screen (a typed license echoes), so it stays in artifacts/.
                        (attempt.artifact_dir / "console_failure_ocr.txt").write_text(last_ocr, encoding="utf-8")
                        log.info("Last OCR text saved to console_failure_ocr.txt for profile tuning.")
                    raise
                finally:
                    context.close()
            finally:
                browser.close()
    except Exception as exc:
        detail = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
        for secret in (cfg.password, cfg.appliance_password, settings.license_key, settings.vcpu_license):
            if secret:
                detail = detail.replace(secret, "[redacted]")
        log.error("Console setup stopped: %s", detail)
        return ConsoleResult(False, detail, screenshots)


def _verify_web(context, settings, profile):
    page = context.new_page()
    deadline = time.monotonic() + 180
    try:
        while time.monotonic() < deadline:
            try:
                page.goto(f"https://{settings.ip}", wait_until="domcontentloaded", timeout=15_000)
                expect(page.get_by_text(profile.get("success_text", "Cyber Controller Login"), exact=False).first).to_be_visible(timeout=5000)
                return
            except Exception:
                page.wait_for_timeout(1000)
        raise TimeoutError("Console readback passed, but the appliance web login was not reachable within 180 seconds.")
    finally:
        page.close()


# --------------------------------------------------------------------------- #
# CLI — run console setup on its own, against a VM that's already deployed
# --------------------------------------------------------------------------- #
def _cli() -> int:
    ap = argparse.ArgumentParser(
        description="Run the Cyber Controller console setup on an already-deployed VM, "
                    "without redeploying the OVA."
    )
    ap.add_argument("--host", required=True, help="ESXi host the VM is running on")
    ap.add_argument("--user", default="root")
    ap.add_argument("--password")
    ap.add_argument("--type", choices=["cyber_controller", "defensepro"], default="cyber_controller")
    ap.add_argument("--profile", required=True)
    ap.add_argument("--appliance-user", default="")
    ap.add_argument("--start-step", default="")
    ap.add_argument("--allow-power-on", action="store_true")
    ap.add_argument("--vm-name", required=True, help="exact VM name shown in the host client")
    ap.add_argument("--ip", required=True)
    ap.add_argument("--prefix", required=True, help="e.g. 24, or a mask like 255.255.255.0")
    ap.add_argument("--gateway", required=True)
    ap.add_argument("--dns1", default="")
    ap.add_argument("--dns2", default="")
    ap.add_argument("--interface", default="G1")
    ap.add_argument("--ask-licenses", action="store_true",
                    help="DefensePro: prompt for the DefensePro and 5-vCPU licenses (kept out of argv)")
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--boot-wait", type=int, default=None,
                    help="Deprecated; profile prompt deadlines control readiness")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.INFO, stream=sys.stdout,
        format="%(asctime)s [%(levelname)-7s] %(message)s", datefmt="%H:%M:%S",
    )
    log = logging.getLogger("console-setup")

    try:
        form = {"ip": args.ip, "prefix": args.prefix, "gateway": args.gateway,
                "dns1": args.dns1, "dns2": args.dns2, "interface": args.interface}
        if args.type == "defensepro" and args.ask_licenses:
            form["license"] = getpass.getpass("DefensePro license: ")
            form["vcpu_license"] = getpass.getpass("5-vCPU license: ")
        settings = parse_settings(
            form,
            fields=["ip", "prefix", "gateway", "dns1", "dns2", "interface"] if args.type == "cyber_controller" else ["license", "vcpu_license", "ip", "prefix", "gateway"],
            licenses_optional=args.type == "defensepro",
        )
        load_profile(args.profile, args.type)
    except (SettingsError, ValueError, OSError) as exc:
        log.error("Bad settings: %s", exc)
        return 2

    cfg = DeployConfig(
        host=args.host,
        username=args.user,
        password=args.password or getpass.getpass("ESXi password: "),
        ova_path=Path(""),      # unused here — no OVA is uploaded in this mode
        vm_name=args.vm_name,
        deployment=args.type,
        headless=args.headless,
        console_profile=args.profile,
        appliance_username=args.appliance_user,
        appliance_password=getpass.getpass("Appliance password: "),
        console_start_step=args.start_step,
        allow_power_on=args.allow_power_on,
    )

    try:
        result = run_console_setup(cfg, settings, log, boot_wait_s=args.boot_wait)
    except KeyboardInterrupt:
        log.error("Interrupted")
        return 130
    finally:
        cfg.password = cfg.appliance_password = ""

    if result.ok:
        log.info("Done: %s", result.detail)
        return 0
    log.error("Failed: %s", result.detail)
    for shot in result.screenshots:
        log.info("  screenshot: %s", shot)
    return 1


if __name__ == "__main__":
    sys.exit(_cli())
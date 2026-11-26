"""
Post-deployment settings.

After the VM is up, the second form collects the values every appliance needs
before it can be reached on the network: a license key, a management address,
and — for products with console automation — DNS servers and the management
interface. This module validates those values, writes them next to the run's
artifacts, and renders a fallback transcript for the appliance type.

For Cyber Controller, console_setup.py drives these values into the VM
console directly, so `apply()` there is not "not yet implemented" the way it
is for other products — see app.py's settings_submit route, which chooses
between console automation and this module's manual fallback based on
`product["console"]["enabled"]`.
"""

from __future__ import annotations

import ipaddress
import json
import re
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path


class SettingsError(ValueError):
    """Bad input from the settings form."""


@dataclass
class ApplianceSettings:
    ip: str
    prefix: int
    gateway: str
    license_key: str = field(default="", repr=False)
    dns1: str = ""
    dns2: str = ""
    interface: str = ""
    vcpu_license: str = field(default="", repr=False)
    add_to_cc: bool = False
    cc_ip: str = ""
    cc_name: str = ""

    @property
    def network(self) -> ipaddress.IPv4Network:
        return ipaddress.ip_network(f"{self.ip}/{self.prefix}", strict=False)

    @property
    def netmask(self) -> str:
        return str(self.network.netmask)

    @property
    def cidr(self) -> str:
        return f"{self.ip}/{self.prefix}"


# The console types licenses key by key. Letters, digits and these unshifted symbols
# are the only characters the keyboard sender is known to produce correctly.
LICENSE_PATTERN = re.compile(r"[A-Za-z0-9._\-=/]{4,200}")


def _clean_license(raw: str, label: str) -> str:
    value = (raw or "").strip()
    if not value:
        raise SettingsError(f"Enter the {label}.")
    if not LICENSE_PATTERN.fullmatch(value):
        raise SettingsError(
            f"The {label} must be one line of letters, digits and . _ - = / only "
            "(no spaces or other symbols) so it can be typed into the console exactly.")
    return value


def parse_settings(form: dict, fields: list[str], *, licenses_optional: bool = False) -> ApplianceSettings:
    """
    Turn raw form values into validated settings, or raise SettingsError.

    `fields` is the product's post_fields list from DEPLOYMENT_TYPES — it
    decides which of the optional values (license, dns1, dns2, interface) are
    required. IP, prefix and gateway are required for every product.
    """
    license_key = (form.get("license") or "").strip()
    ip_raw = (form.get("ip") or "").strip()
    prefix_raw = (form.get("prefix") or "").strip()
    gw_raw = (form.get("gateway") or "").strip()
    dns1_raw = (form.get("dns1") or "").strip()
    dns2_raw = (form.get("dns2") or "").strip()
    interface = (form.get("interface") or "").strip()

    vcpu_license = (form.get("vcpu_license") or "").strip()
    # For an existing VM the console may already be past the license prompts, so the
    # licenses are optional there; a console step that needs one stops if it is empty.
    if "license" in fields and (license_key or not licenses_optional):
        license_key = _clean_license(license_key, "DefensePro license key")
    elif any(ord(character) < 32 or ord(character) == 127 for character in license_key):
        raise SettingsError("The license must be a single line without control characters.")
    if "vcpu_license" in fields and (vcpu_license or not licenses_optional):
        vcpu_license = _clean_license(vcpu_license, "5-vCPU license key")
    add_to_cc = False
    cc_ip = cc_name = ""
    if "add_to_cc" in fields and (form.get("add_to_cc") or "").strip().lower() in ("on", "yes", "true", "1"):
        add_to_cc = True
        cc_ip_raw = (form.get("cc_ip") or "").strip()
        try:
            cc_ip = str(ipaddress.IPv4Address(cc_ip_raw))
        except ValueError:
            raise SettingsError(f"'{cc_ip_raw or '(empty)'}' is not a valid Cyber Controller IP address.") from None
        cc_name = (form.get("cc_name") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9._\- ]{1,80}", cc_name):
            raise SettingsError("Enter the name this DP will have in the Cyber Controller "
                                "(letters, numbers, spaces, dots, hyphens and underscores).")

    try:
        ip = ipaddress.ip_address(ip_raw)
    except ValueError:
        raise SettingsError(f"'{ip_raw or '(empty)'}' is not a valid IP address.") from None
    if ip.version != 4:
        raise SettingsError("Enter an IPv4 management address.")
    if ip.is_unspecified or ip.is_loopback or ip.is_multicast or ip.is_reserved or ip.is_link_local:
        raise SettingsError("Enter a routable unicast management address (private addresses are allowed).")

    # Accept either a prefix length (24) or a dotted mask (255.255.255.0).
    if "." in prefix_raw:
        try:
            prefix = ipaddress.ip_network(f"0.0.0.0/{prefix_raw}").prefixlen
        except ValueError:
            raise SettingsError(f"'{prefix_raw}' is not a valid subnet mask.") from None
    else:
        try:
            prefix = int(prefix_raw)
        except ValueError:
            raise SettingsError(
                f"'{prefix_raw or '(empty)'}' is not a prefix length. Use a number like 24."
            ) from None
    if not 1 <= prefix <= 31:
        raise SettingsError("Prefix length must be between 1 and 31 when a gateway is required.")

    try:
        gateway = ipaddress.IPv4Address(gw_raw)
    except ValueError:
        raise SettingsError(f"'{gw_raw or '(empty)'}' is not a valid gateway address.") from None

    dns1 = dns2 = ""
    if "dns1" in fields:
        try:
            dns1 = str(ipaddress.IPv4Address(dns1_raw))
        except ValueError:
            raise SettingsError(
                f"'{dns1_raw or '(empty)'}' is not a valid primary DNS address."
            ) from None
    if "dns2" in fields:
        try:
            dns2 = str(ipaddress.IPv4Address(dns2_raw))
        except ValueError:
            raise SettingsError(
                f"'{dns2_raw or '(empty)'}' is not a valid secondary DNS address."
            ) from None

    if "interface" in fields:
        if not interface:
            raise SettingsError("Enter the management interface (e.g. G1).")
        if not interface.isascii() or not interface.replace("_", "").replace("-", "").isalnum():
            raise SettingsError(
                f"'{interface}' doesn't look like an interface name (e.g. G1)."
            )

    settings = ApplianceSettings(
        ip=str(ip), prefix=prefix, gateway=str(gateway), license_key=license_key,
        dns1=dns1, dns2=dns2, interface=interface, vcpu_license=vcpu_license,
        add_to_cc=add_to_cc, cc_ip=cc_ip, cc_name=cc_name,
    )

    net = settings.network
    if gateway not in net:
        raise SettingsError(
            f"Gateway {gateway} is outside {net}. Check the prefix length or the gateway."
        )
    if gateway == ip:
        raise SettingsError("The gateway cannot be the same address as the appliance.")
    if prefix <= 30 and ip in (net.network_address, net.broadcast_address):
        raise SettingsError(f"{ip} is the network or broadcast address of {net}.")
    if prefix <= 30 and gateway in (net.network_address, net.broadcast_address):
        raise SettingsError(f"Gateway {gateway} is the network or broadcast address of {net}.")
    for address in (gateway, *(ipaddress.IPv4Address(value) for value in (dns1, dns2) if value)):
        if address.is_unspecified or address.is_loopback or address.is_multicast or address.is_reserved or address.is_link_local:
            raise SettingsError(f"{address} is not a usable gateway or DNS address.")

    return settings


# --------------------------------------------------------------------------- #
# Command rendering
# --------------------------------------------------------------------------- #
def render_commands(deployment: str, s: ApplianceSettings) -> list[str]:
    """
    The manual fallback for applying these settings, per appliance family.

    For Cyber Controller this is not a CLI — it's the exact console keystroke
    sequence console_setup.py automates, written out so a person can redo it
    by hand if the automation fails partway through.
    """
    if deployment == "defensepro":
        return [
            "# On the VM: Console > Open browser console, click into it, then:",
            "1.  At 'License key:' enter the DefensePro license; the VM reboots",
            f"2.  Startup Configuration: IP address {s.ip}",
            f"3.  IP prefix (netmask) {s.netmask}",
            "4.  Physical Port: Enter (MNG-1)",
            f"5.  Default Gateway IP address {s.gateway}",
            "6.  Default Syslog IP address: 0.0.0.0",
            "7.  User Name / User Password: the appliance credentials from the form",
            "8.  Enable Secure Web Access: y;  Enable SSH Access: y",
            "9.  SNMP Configuration: Enter, then Enter on every SNMP prompt (defaults)",
            "10. Continue with the new configuration (y/n)[y]: y   (wait about 5 minutes)",
            "11. At the 5-vCPU license prompt enter the 5-vCPU license",
            "12. After about 3 minutes press Enter, type login, sign in",
            "13. Run: net ip-interface   and confirm it lists " + s.ip,
        ] + ([f"14. Add this DP to Cyber Controller {s.cc_ip} as '{s.cc_name}'"] if s.add_to_cc else [])
    if deployment == "alteon":
        return [
            f"net ip-interface set 1 {s.ip} {s.netmask} 1",
            f"net route table create 0.0.0.0 0.0.0.0 {s.gateway}",
            f"system license set {s.license_key}",
            "manage config save",
        ]
    if deployment == "cyber_controller":
        return [
            "# On the VM: Console > Open browser console, click into it, then:",
            "1.  Press Enter",
            "2.  Username: admin",
            "3.  Password: <appliance password>",
            f"4.  IP address: {s.ip}",
            f"5.  Netmask: {s.netmask}",
            f"6.  Gateway: {s.gateway}",
            f"7.  Primary DNS: {s.dns1}",
            f"8.  Secondary DNS: {s.dns2}",
            f"9.  Management interface: {s.interface}",
            "10. Confirm: Y",
            "11. Confirm: Y",
            "12. Password: <appliance password>",
            "13. Password: <appliance password>",
            "14. Decline further changes: n",
            f"15. Open https://{s.ip} and confirm the login page loads",
        ]
    if deployment == "appwall":
        return [
            f"set management interface ip {s.ip} netmask {s.netmask}",
            f"set management gateway {s.gateway}",
            f"set license {s.license_key}",
            "commit",
        ]
    return [
        f"# address  {s.cidr}  (netmask {s.netmask})",
        f"# gateway  {s.gateway}",
        f"# license  {s.license_key}",
    ]


def save(artifact_dir: Path, vm_name: str, deployment: str,
         s: ApplianceSettings) -> dict:
    """Write the settings and the rendered commands beside the run's artifacts."""
    artifact_dir.mkdir(parents=True, exist_ok=True)
    redacted = replace(s, license_key="<license supplied separately>" if s.license_key else "",
                       vcpu_license="<license supplied separately>" if s.vcpu_license else "")
    commands = render_commands(deployment, redacted)
    record = {
        "saved_at": datetime.now().isoformat(timespec="seconds"),
        "vm_name": vm_name,
        "deployment": deployment,
        "settings": asdict(redacted) | {"netmask": s.netmask, "cidr": s.cidr},
        "license_status": "manual_required" if s.license_key else "not_applied",
        "cc_registration": ({"cc_ip": s.cc_ip, "dp_name_in_cc": s.cc_name, "status": "recorded_only"}
                            if s.add_to_cc else None),
        "commands": commands,
    }
    (artifact_dir / "appliance_settings.json").write_text(
        json.dumps(record, indent=2), encoding="utf-8")
    (artifact_dir / "appliance_settings.cli").write_text(
        "\n".join(commands) + "\n", encoding="utf-8")
    return record


def apply(deployment: str, s: ApplianceSettings, log) -> bool:
    """
    Log the manual fallback for products with no console automation.

    Cyber Controller is driven automatically by console_setup.py instead —
    app.py calls that, not this, when the product's console is enabled. This
    stays in place for products (DefensePro, generic) that don't have that yet.
    """
    log.info("Settings validated and saved. Apply them on the appliance:")
    for line in render_commands(deployment, replace(s, license_key="<license supplied separately>")):
        log.info("    %s", line)
    return False

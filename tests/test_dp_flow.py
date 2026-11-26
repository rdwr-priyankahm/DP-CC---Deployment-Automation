"""DefensePro flow: hardware sizing, form fields, MAC display, scripted console run."""
import json
import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from pyVmomi import vim

import app as web
import console_profile as cp
import postconfig
import vm_control
from deployer import DEPLOYMENT_TYPES, ConfigError, DeployConfig, Deployer, validate_config

ROOT = Path(__file__).resolve().parent.parent
PROFILE = ROOT / "console_profiles" / "defensepro.profile.json"
LOG = logging.getLogger("test-dp")
GIB = 1024 ** 3


# --------------------------------------------------------------------------- #
# Catalogue, validation, wizard mapping
# --------------------------------------------------------------------------- #
class CatalogueTests(unittest.TestCase):
    def test_dp_has_four_adapters_and_only_two_in_the_wizard(self):
        adapters = DEPLOYMENT_TYPES["defensepro"]["adapters"]
        self.assertEqual([a["combobox"] for a in adapters], [1, 2, None, None])
        self.assertEqual(DEPLOYMENT_TYPES["defensepro"]["hardware"], {"memory_gb": 30, "disks_gb": [20, 20]})

    def test_cc_unchanged(self):
        self.assertEqual(len(DEPLOYMENT_TYPES["cyber_controller"]["adapters"]), 2)
        self.assertNotIn("hardware", DEPLOYMENT_TYPES["cyber_controller"])

    def test_four_networks_required(self):
        with tempfile.TemporaryDirectory() as directory:
            ova = Path(directory) / "x.ova"
            ova.touch()
            cfg = DeployConfig("host.test", "u", "p", ova, "vm", deployment="defensepro",
                               mode="transparent", adapters=["a", "b"])
            with self.assertRaisesRegex(ConfigError, "needs 4"):
                validate_config(cfg, LOG)

    def test_defaults_are_radware_and_profile_path(self):
        cfg = DeployConfig("h", "u", "p", Path(""), "vm", deployment="defensepro")
        self.assertEqual(cfg.appliance_username, "radware")
        self.assertTrue(cfg.console_profile.endswith("defensepro.profile.json"))

    def test_wizard_only_maps_adapters_that_have_a_combobox(self):
        cfg = DeployConfig("h", "u", "p", Path(""), "vm", deployment="defensepro", mode="transparent",
                           adapters=["MNG", "DP_MNG2", "Peer", "Det"])
        dep = Deployer(cfg, LOG)
        page = MagicMock()
        with patch.object(Deployer, "_select_network") as select, patch.object(Deployer, "_uncheck_extra"), \
                patch.object(Deployer, "screenshot"):
            dep.configure_network(page)
        self.assertEqual([c.args[1:3] for c in select.call_args_list], [(1, "MNG"), (2, "DP_MNG2")])
        page.wait_for_timeout.assert_called_once_with(2_000)

    def test_ready_page_waits_for_validation_and_settle_before_finish(self):
        cfg = DeployConfig("host.test", "u", "p", Path(""), "vm", deployment="defensepro")
        dep = Deployer(cfg, LOG)
        page = MagicMock()
        page.get_by_role.return_value.is_visible.return_value = True

        dep.run_wizard_to_end(page)

        page.get_by_text.assert_called_once_with("Validating VM configuration", exact=False)
        page.get_by_text.return_value.wait_for.assert_called_once_with(
            state="hidden", timeout=120_000)
        page.wait_for_timeout.assert_called_once_with(5_000)


# --------------------------------------------------------------------------- #
# Hardware (fake ESXi objects built from real pyVmomi types)
# --------------------------------------------------------------------------- #
def make_disk(key, unit, gb):
    disk = vim.vm.device.VirtualDisk()
    disk.key, disk.controllerKey, disk.unitNumber = key, 1000, unit
    disk.capacityInBytes = gb * GIB
    disk.capacityInKB = gb * GIB // 1024
    return disk


def make_nic(key, network, mac, label):
    nic = vim.vm.device.VirtualVmxnet3()
    nic.key = key
    nic.macAddress = mac
    nic.backing = vim.vm.device.VirtualEthernetCard.NetworkBackingInfo(deviceName=network)
    nic.deviceInfo = vim.Description(label=label, summary=network)
    return nic


class FakeMachine:
    def __init__(self, memory_mb=16384, disks=(10, 10), power=vim.VirtualMachinePowerState.poweredOff):
        devices = [make_disk(2000, 0, disks[0]), make_disk(2001, 1, disks[1]),
                   make_nic(4000, "MNG", "00:0c:29:aa:00:01", "Network adapter 1"),
                   make_nic(4001, "DP_MNG2", "00:0c:29:aa:00:02", "Network adapter 2")]
        self.config = SimpleNamespace(hardware=SimpleNamespace(device=devices, memoryMB=memory_mb, numCPU=5))
        networks = [SimpleNamespace(name=n) for n in ("MNG", "DP_MNG2", "Peer", "Det")]
        self.runtime = SimpleNamespace(powerState=power, host=SimpleNamespace(network=networks))
        self.reconfigs = []

    def ReconfigVM_Task(self, spec):
        self.reconfigs.append(spec)
        if spec.memoryMB:
            self.config.hardware.memoryMB = spec.memoryMB
        added = 0
        for change in spec.deviceChange or []:
            if change.operation == "add":
                change.device.macAddress = f"00:0c:29:bb:00:{0x10 + added:02x}"
                change.device.deviceInfo = vim.Description(
                    label=f"Network adapter {len([d for d in self.config.hardware.device if isinstance(d, vim.vm.device.VirtualEthernetCard)]) + 1}",
                    summary="")
                change.device.key = 4002 + added
                self.config.hardware.device.append(change.device)
                added += 1
        return SimpleNamespace(info=SimpleNamespace(state=vim.TaskInfo.State.success))


class HardwareTests(unittest.TestCase):
    def run_hw(self, machine, adapters=("MNG", "DP_MNG2", "Peer", "Det")):
        cfg = DeployConfig("h", "u", "p", Path(""), "vm", deployment="defensepro", adapters=list(adapters))
        from contextlib import contextmanager

        @contextmanager
        def fake(_cfg):
            yield machine

        with patch.object(vm_control, "connected_vm", fake):
            return vm_control.configure_hardware(cfg, DEPLOYMENT_TYPES["defensepro"]["hardware"], LOG)

    def test_sizes_memory_disks_and_adds_two_adapters_in_one_task(self):
        machine = FakeMachine()
        result = self.run_hw(machine)
        self.assertEqual(len(machine.reconfigs), 1)
        self.assertEqual(result["memory_gb"], 30)
        self.assertEqual(result["disks_gb"], [20, 20])
        self.assertEqual(result["vcpu"], 5)
        self.assertEqual([a["network"] for a in result["adapters"]], ["MNG", "DP_MNG2", "Peer", "Det"])
        self.assertEqual(result["adapters"][1]["mac"], "00:0c:29:aa:00:02")
        self.assertEqual(result["adapters"][1]["mac_plain"], "000c29aa0002")
        added = [c.device for c in machine.reconfigs[0].deviceChange if c.operation == "add"]
        self.assertEqual(len(added), 2)
        self.assertTrue(all(d.connectable.startConnected for d in added))
        self.assertTrue(all(isinstance(d, vim.vm.device.VirtualVmxnet3) for d in added))
        self.assertIsNone(machine.reconfigs[0].numCPUs)   # CPU untouched

    def test_idempotent_second_run_changes_nothing(self):
        machine = FakeMachine()
        self.run_hw(machine)
        self.run_hw(machine)
        self.assertEqual(len(machine.reconfigs), 1)
        self.assertEqual(len([d for d in machine.config.hardware.device
                              if isinstance(d, vim.vm.device.VirtualEthernetCard)]), 4)

    def test_disk_already_at_target_or_larger_is_left_alone(self):
        machine = FakeMachine(memory_mb=30720, disks=(20, 40))
        result = self.run_hw(machine)
        edits = [c for c in machine.reconfigs[0].deviceChange if c.operation == "edit"] if machine.reconfigs else []
        self.assertEqual(edits, [])
        self.assertEqual(result["disks_gb"], [20.0, 40.0])

    def test_refuses_when_powered_on(self):
        machine = FakeMachine(power=vim.VirtualMachinePowerState.poweredOn)
        with self.assertRaisesRegex(RuntimeError, "powered off"):
            self.run_hw(machine)
        self.assertEqual(machine.reconfigs, [])

    def test_unknown_network_changes_nothing(self):
        machine = FakeMachine()
        with self.assertRaisesRegex(RuntimeError, "no network called"):
            self.run_hw(machine, adapters=("MNG", "DP_MNG2", "Nope", "Det"))
        self.assertEqual(machine.reconfigs, [])


class DeployWiringTests(unittest.TestCase):
    def test_deploy_fills_blank_adapter2_mac_before_returning(self):
        import deployer
        cfg = DeployConfig("h", "u", "p", Path("x.ova"), "vm", deployment="defensepro", mode="transparent",
                           adapters=["a", "b", "c", "d"])
        hardware = {"memory_gb": 30, "disks_gb": [20.0, 20.0], "vcpu": 5, "adapters": [
            {"index": 1, "label": "n1", "network": "a", "mac": "00:0c:29:00:00:01", "mac_plain": "x"},
            {"index": 2, "label": "n2", "network": "b", "mac": "", "mac_plain": ""}]}
        with patch.object(deployer, "validate_config"), patch.object(deployer, "sync_playwright"), \
                patch.object(deployer.Deployer, "run"), patch.object(deployer, "configure_hardware", return_value=hardware), \
                patch.object(deployer, "ensure_adapter_mac", return_value="00:0c:29:dd:00:02") as ensure:
            dep = deployer.deploy(cfg, LOG)
        ensure.assert_called_once()
        self.assertEqual(dep.hardware["adapters"][1]["mac_plain"], "000c29dd0002")


class MacFallbackTests(unittest.TestCase):
    def machine_without_mac(self, assigns_on_power_on=True):
        machine = FakeMachine()
        nic2 = [d for d in machine.config.hardware.device if isinstance(d, vim.vm.device.VirtualEthernetCard)][1]
        nic2.macAddress = ""
        done = SimpleNamespace(info=SimpleNamespace(state=vim.TaskInfo.State.success))

        def power_on():
            machine.runtime.powerState = vim.VirtualMachinePowerState.poweredOn
            if assigns_on_power_on:
                nic2.macAddress = "00:0c:29:cc:00:02"
            return done

        def power_off():
            machine.runtime.powerState = vim.VirtualMachinePowerState.poweredOff
            return done
        machine.PowerOnVM_Task, machine.PowerOffVM_Task = power_on, power_off
        return machine

    def run_ensure(self, machine):
        from contextlib import contextmanager

        @contextmanager
        def fake(_cfg):
            yield machine
        cfg = DeployConfig("h", "u", "p", Path(""), "vm", deployment="defensepro")
        with patch.object(vm_control, "connected_vm", fake), patch.object(vm_control.time, "sleep"):
            return vm_control.ensure_adapter_mac(cfg, 2, LOG, poll_s=10)

    def test_existing_mac_returned_without_power_cycle(self):
        machine = FakeMachine()
        machine.PowerOnVM_Task = MagicMock()
        self.assertEqual(self.run_ensure(machine), "00:0c:29:aa:00:02")
        machine.PowerOnVM_Task.assert_not_called()

    def test_blank_mac_triggers_power_on_then_off(self):
        machine = self.machine_without_mac()
        self.assertEqual(self.run_ensure(machine), "00:0c:29:cc:00:02")
        self.assertEqual(machine.runtime.powerState, vim.VirtualMachinePowerState.poweredOff)

    def test_never_assigned_raises_and_leaves_vm_off(self):
        machine = self.machine_without_mac(assigns_on_power_on=False)
        with patch.object(vm_control.time, "monotonic", side_effect=[0, 0, 1000, 1000]):
            with self.assertRaisesRegex(RuntimeError, "never reported a MAC"):
                self.run_ensure(machine)
        self.assertEqual(machine.runtime.powerState, vim.VirtualMachinePowerState.poweredOff)


# --------------------------------------------------------------------------- #
# Settings parsing
# --------------------------------------------------------------------------- #
class SettingsTests(unittest.TestCase):
    FIELDS = DEPLOYMENT_TYPES["defensepro"]["post_fields"]
    FORM = dict(license="DefensePro-ESSENTIAL-8h2pNZlf", vcpu_license="VCPU5-abc123", ip="192.168.1.35",
                prefix="24", gateway="192.168.1.132")

    def test_both_licenses_required_and_cc_optional(self):
        settings = postconfig.parse_settings(self.FORM, self.FIELDS)
        self.assertFalse(settings.add_to_cc)
        for missing in ("license", "vcpu_license"):
            with self.assertRaises(postconfig.SettingsError):
                postconfig.parse_settings({**self.FORM, missing: ""}, self.FIELDS)

    def test_untypeable_license_characters_rejected(self):
        for bad in ("has space", "semi;colon", "bang!", "tab\tkey"):
            with self.assertRaises(postconfig.SettingsError):
                postconfig.parse_settings({**self.FORM, "license": bad}, self.FIELDS)

    def test_cc_fields_validated_only_when_ticked(self):
        postconfig.parse_settings({**self.FORM, "cc_ip": "garbage"}, self.FIELDS)
        with self.assertRaises(postconfig.SettingsError):
            postconfig.parse_settings({**self.FORM, "add_to_cc": "on", "cc_ip": "garbage", "cc_name": "DP1"}, self.FIELDS)
        with self.assertRaises(postconfig.SettingsError):
            postconfig.parse_settings({**self.FORM, "add_to_cc": "on", "cc_ip": "10.0.0.5", "cc_name": ""}, self.FIELDS)
        ok = postconfig.parse_settings({**self.FORM, "add_to_cc": "on", "cc_ip": "10.0.0.5", "cc_name": "DP_1"}, self.FIELDS)
        self.assertEqual((ok.cc_ip, ok.cc_name), ("10.0.0.5", "DP_1"))

    def test_licenses_optional_for_existing_vm_but_still_validated_if_given(self):
        form = {k: v for k, v in self.FORM.items() if "license" not in k}
        postconfig.parse_settings(form, self.FIELDS, licenses_optional=True)
        with self.assertRaises(postconfig.SettingsError):
            postconfig.parse_settings({**form, "license": "bad key"}, self.FIELDS, licenses_optional=True)

    def test_saved_record_never_contains_either_license(self):
        settings = postconfig.parse_settings({**self.FORM, "add_to_cc": "on", "cc_ip": "10.0.0.5", "cc_name": "DP_1"}, self.FIELDS)
        with tempfile.TemporaryDirectory() as directory:
            record = postconfig.save(Path(directory), "vm", "defensepro", settings)
            blob = json.dumps(record) + "".join(p.read_text() for p in Path(directory).iterdir())
        for secret in (self.FORM["license"], self.FORM["vcpu_license"]):
            self.assertNotIn(secret, blob)
        self.assertEqual(record["cc_registration"]["dp_name_in_cc"], "DP_1")


# --------------------------------------------------------------------------- #
# Web forms
# --------------------------------------------------------------------------- #
class FormTests(unittest.TestCase):
    def setUp(self):
        jobs = patch.object(web, "JOBS", {})
        jobs.start()
        self.addCleanup(jobs.stop)
        self.client = web.app.test_client()
        self.client.get("/")

    def dp_job(self, hardware=True):
        cfg = DeployConfig("h", "root", "", Path("x.ova"), "DP_temp", deployment="defensepro",
                           mode="transparent", adapters=["MNG", "DP_MNG2", "Peer", "Det"])
        job = web.Job(cfg)
        job.status = "succeeded"
        if hardware:
            job.hardware = {"memory_gb": 30, "disks_gb": [20.0, 20.0], "vcpu": 5, "adapters": [
                {"index": 1, "label": "Network adapter 1", "network": "MNG", "mac": "00:0c:29:aa:00:01", "mac_plain": "000c29aa0001"},
                {"index": 2, "label": "Network adapter 2", "network": "DP_MNG2", "mac": "00:0c:29:aa:00:02", "mac_plain": "000c29aa0002"}]}
        web.JOBS[job.id] = job
        return job

    def test_first_form_has_four_adapter_dropdowns(self):
        html = self.client.get("/").get_data(as_text=True)
        for number in (1, 2, 3, 4):
            self.assertIn(f'<select id="adapter{number}"', html)

    def test_settings_form_shows_adapter2_mac_licenses_defaults_and_cc(self):
        job = self.dp_job()
        html = self.client.get(f"/jobs/{job.id}/settings").get_data(as_text=True)
        self.assertIn("000c29aa0002", html)
        self.assertIn("00:0c:29:aa:00:02", html)
        self.assertNotIn("000c29aa0001", html)            # adapter 1 is not the license MAC
        for name in ("license", "vcpu_license", "add_to_cc", "cc_ip", "cc_name"):
            self.assertIn(f'name="{name}"', html)
        self.assertIn('value="radware"', html)
        self.assertIn('value="radware1"', html)
        self.assertRegex(html, r'name="allow_power_on"[^>]*checked')

    def test_settings_form_without_mac_says_so(self):
        job = self.dp_job(hardware=False)
        html = self.client.get(f"/jobs/{job.id}/settings").get_data(as_text=True)
        self.assertIn("has not assigned a MAC", html)

    def test_submit_starts_console_worker_with_both_licenses_and_cc(self):
        job = self.dp_job()
        with self.client.session_transaction() as state:
            token = state["csrf_token"]
        data = dict(csrf_token=token, license="DefensePro-ESSENTIAL-8h2pNZlf", vcpu_license="VCPU5-abc123",
                    ip="192.168.1.35", prefix="24", gateway="192.168.1.132", add_to_cc="on", cc_ip="192.168.1.229",
                    cc_name="DP_1", esxi_password="e", appliance_username="radware", appliance_password="radware1",
                    console_profile=str(PROFILE), allow_power_on="on", headless="on")
        with patch.object(web, "load_profile", return_value={"steps": [{"id": "license_key"}], "restart_wizard": {}}), \
                patch.object(web.threading, "Thread") as thread:
            response = self.client.post(f"/jobs/{job.id}/settings", data=data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(thread.call_args.kwargs["target"], web._run_console_job)
        settings = thread.call_args.kwargs["args"][1]
        self.assertEqual((settings.license_key, settings.vcpu_license, settings.cc_name),
                         ("DefensePro-ESSENTIAL-8h2pNZlf", "VCPU5-abc123", "DP_1"))
        self.assertTrue(job.cfg.allow_power_on)


# --------------------------------------------------------------------------- #
# Console profile: shipped as unverified; scripted run against a fake console
# --------------------------------------------------------------------------- #
class FakeConsole:
    """Shows a fixed sequence of screens; every Enter moves to the next one."""

    def __init__(self, screens, start=0):
        self.screens, self.index, self.typed, self.buffer, self.clock = screens, start, [], "", 0.0
        self.keyboard = SimpleNamespace(press=self.press, type=self.type)
        self.page = self
        self.click = lambda *a, **k: None

    def wait_for_timeout(self, ms):
        self.clock += ms / 1000

    def type(self, text, delay=0):
        self.buffer += text

    def press(self, key, delay=0):
        if key == "Enter":
            self.typed.append(self.buffer)
            self.buffer = ""
            self.index = min(self.index + 1, len(self.screens) - 1)
        elif key.startswith("Shift+Key"):
            self.buffer += key[-1]

    @property
    def text(self):
        return self.screens[self.index]


DP_SCREENS = [
    "Unable to detect a valid license for the device.\nLicense key:",                      # 0 license_key
    # Real appliance draws a full-screen form with no trailing colon (confirmed live 2026-10-13).
    "Startup Configuration\n0. IP address",                                                 # 1
    "1. IP prefix", "2. Physical Port [MNG-1]", "ifIndex is set to default\n3. Default Gateway IP address",
    "4. Default Syslog IP address [0.0.0.0]",
    "Syslog Address set to default\n5. User Name [radware]", "6. User Password", "7. Enable Secure Web Access (y/n) [y]",
    "Secure web access set to default\n8. Enable SSH Access (y/n) [n]", "SSH access set to default\n9. SNMP Configuration",
    "SNMP Startup Configuration\nSupported SNMP versions [1 2 3]", "Snmp Versions set to default\nCommunity [public]",
    "Community set to default\nSNMP root user", "SNMP root user set to default\nPrivacy Protocol (NONE/DES/AES/AES256) [DES]",
    "Privacy Protocol set to default\nPrivacy Password", "Privacy Password set to default\nAuthentication Protocol (NONE/SHA/MD5/SHA256) [MD5]",
    "Authentication Protocol set to default\nAuthentication Password", "Authentication Password set to default\nConfiguration file name",
    "Continue with the new configuration (y/n)[y]",                                         # 19 continue_config
    # Confirmed live text; no trailing colon, ends in a period.
    "The current license allows a maximum of 2 vCPUs. However, the DefensePro VA instance "
    "is configured to use 5 vCPUs.\nPlease enter a license that allows at least 5 vCPUs.",   # 20 vcpu_license
    "Booting DefensePro ...",                                                              # 21 (after license) -> wake
    "DefensePro>",                                                                         # 22 (after Enter) -> login
    "User:", "Password:",                                                                  # 23, 24 (confirmed live text)
    "DefensePro#",                                                                         # 25 CLI
    "DefensePro# net ip-interface\nIf  IP Address   Mask\n1   192.168.1.35  255.255.255.0\nDefensePro#",
]
VALUES = {"ip": "192.168.1.35", "prefix": "24", "netmask": "255.255.255.0", "gateway": "192.168.1.132",
          "dns1": "", "dns2": "", "interface": "", "username": "radware", "password": "radware1",
          "license": "DefensePro-ESSENTIAL-8h2pNZlf", "vcpu_license": "VCPU5-abc123"}


def verified_profile(directory):
    data = json.loads(PROFILE.read_text(encoding="utf-8"))
    data["verified"] = True
    path = Path(directory) / "dp.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return cp.load_profile(str(path), "defensepro")


def load_verified_dp_profile():
    with tempfile.TemporaryDirectory() as directory:
        return verified_profile(directory)


class ProfileTests(unittest.TestCase):
    def test_ships_unverified_and_refuses_to_run(self):
        data = json.loads(PROFILE.read_text(encoding="utf-8"))
        self.assertIs(data["verified"], False)
        with self.assertRaisesRegex(ValueError, "verified"):
            cp.load_profile(str(PROFILE), "defensepro")

    def run_script(self, console, **kwargs):
        reader = SimpleNamespace(read=lambda canvas: console.text)
        with tempfile.TemporaryDirectory() as directory, patch.object(cp.time, "monotonic", lambda: console.clock):
            profile = verified_profile(directory)
            cp.run_steps(console, console, reader, profile, dict(VALUES), Path(directory), LOG, **kwargs)
            return profile

    def test_full_scripted_run_types_exactly_the_expected_values(self):
        console = FakeConsole(DP_SCREENS)
        self.run_script(console)
        self.assertEqual(console.typed, [
            "DefensePro-ESSENTIAL-8h2pNZlf",     # license_key
            "192.168.1.35", "255.255.255.0",     # IP, netmask
            "",                                  # Physical Port
            "192.168.1.132",                     # gateway
            "",                                  # Syslog default
            "radware", "radware1",               # startup user / password
            "", "",                             # Secure Web and SSH defaults
            "", "", "", "", "", "", "", "", "",  # SNMP Configuration + 8 SNMP prompts
            "y",                                 # continue
            "VCPU5-abc123",                      # 5-vCPU license
            "",                                  # wake console (Enter)
            "login", "radware", "radware1",      # login command, username, password
            "net ip-interface",                  # readback
        ])
        self.assertGreaterEqual(console.clock, 180)   # the 3-minute wait really happened

    def test_wrong_ip_in_readback_fails(self):
        screens = list(DP_SCREENS)
        screens[-1] = screens[-1].replace("192.168.1.35", "192.168.1.99")
        with self.assertRaisesRegex(Exception, "match ip"):
            self.run_script(FakeConsole(screens))

    def test_rejected_license_stops_without_typing_more(self):
        screens = list(DP_SCREENS)
        screens[1] = "Invalid license key\nLicense key:"
        console = FakeConsole(screens)
        with self.assertRaisesRegex(RuntimeError, "rejection"):
            self.run_script(console)
        self.assertEqual(len(console.typed), 1)

    def test_unrecognised_prompt_stops_without_typing(self):
        screens = list(DP_SCREENS)
        screens[2] = "Something completely different:"
        console = FakeConsole(screens)
        with self.assertRaises(TimeoutError):
            self.run_script(console)
        self.assertEqual(len(console.typed), 2)     # license and IP only

    def test_resume_at_5vcpu_prompt_skips_earlier_steps(self):
        console = FakeConsole(DP_SCREENS, start=20)
        self.run_script(console, start_step="restart_configuration")
        self.assertEqual(console.typed[0], "VCPU5-abc123")
        self.assertNotIn("DefensePro-ESSENTIAL-8h2pNZlf", console.typed)
        self.assertEqual(console.typed[-1], "net ip-interface")

    def test_live_vcpu_license_prompt_matches_profile(self):
        profile = load_verified_dp_profile()
        step = next(step for step in profile["steps"] if step["id"] == "vcpu_license")
        live_text = (
            "The current license allows a maximum of 2 vCPUs. However, the DefensePro VA instance "
            "is configured to use 5 vCPUs.\n"
            "Please enter a license that allows at least 5 vCPUs."
        )
        canvas, reader = MagicMock(), SimpleNamespace(read=lambda _canvas: live_text)
        recognized = cp.wait_for_prompt(canvas, reader, step["expect"], 10, profile["tail_lines"])
        self.assertEqual(recognized, live_text)

    def test_numbered_startup_menu_is_not_mistaken_for_active_snmp_prompt(self):
        profile = load_verified_dp_profile()
        menu = (
            "Startup Configuration\n"
            "@. IP address\n"
            "1. IP prefix\n"
            "2. Physical Port\n"
            "3. Default Gateway IP address\n"
            "4. Default Syslog IP address\n"
            "5. User Name\n"
            "6. User Password\n"
            "7. Enable Secure Web Access (y/n) [y]\n"
            "8. Enable SSH Access (y/n) [n]\n"
            "9. SNMP Configuration"
        )
        canvas, reader = MagicMock(), MagicMock()
        reader.read.return_value = menu
        steps = cp.restart_configuration_steps(canvas, reader, profile, LOG)
        self.assertEqual(steps[0]["id"], "startup_ip")
        canvas.click.assert_not_called()

        result = cp.wait_for_prompt(canvas, reader, profile["steps"][1]["expect"], 10,
                                    startup_menu_is_prompt=True)
        self.assertEqual(result, menu)
        with self.assertRaisesRegex(RuntimeError, "selection menu detected"):
            cp.wait_for_prompt(canvas, reader, profile["steps"][2]["expect"], 10)
        canvas.click.assert_not_called()

    def test_license_transition_accepts_menu_and_enters_management_ip(self):
        profile = load_verified_dp_profile()
        profile["steps"] = profile["steps"][:2]
        menu = (
            "Startup Configuration\n"
            "@. IP address\n"
            "1. IP prefix\n"
            "2. Physical Port\n"
            "3. Default Gateway IP address\n"
            "4. Default Syslog IP address\n"
            "5. User Name\n"
            "6. User Password\n"
            "7. Enable Secure Web Access (y/n) [y]\n"
            "8. Enable SSH Access (y/n) [n]\n"
            "9. SNMP Configuration"
        )
        console = FakeConsole(["License key:", menu, "IP prefix:"])
        reader = SimpleNamespace(read=lambda _canvas: console.text)
        with tempfile.TemporaryDirectory() as directory, patch.object(cp, "verify_network"):
            cp.run_steps(console, console, reader, profile, dict(VALUES), Path(directory), LOG)
        self.assertEqual(console.typed, [VALUES["license"], VALUES["ip"]])

    def test_snmp_menu_requires_recorded_progress_and_matches_current_sequence(self):
        profile = load_verified_dp_profile()
        menu = (
            "SNMP Startup Configuration\n"
            "0. Supported SNMP versions [1 2 3]\n"
            "1. Community [public]\n"
            "2. SNMP root user\n"
            "3. Privacy Protocol (NONE/DES/AES/AES256) [DES]\n"
            "4. Privacy Password\n"
            "5. Authentication Protocol (NONE/SHA/MD5/SHA256) [MD5]\n"
            "6. Authentication Password\n"
            "7. Configuration file name"
        )
        canvas, reader = MagicMock(), MagicMock()
        reader.read.return_value = menu
        with self.assertRaisesRegex(cp.ConfigurationVerificationError, "without a recorded active field"):
            cp.restart_configuration_steps(canvas, reader, profile, LOG)
        canvas.click.assert_not_called()

        index = next(i for i, step in enumerate(profile["steps"]) if step["id"] == "snmp_versions")
        steps = cp.restart_configuration_steps(canvas, reader, profile, LOG, minimum_step=index)
        self.assertEqual(steps[0]["id"], "snmp_versions")
        versions = next(step for step in steps if step["id"] == "snmp_versions")
        self.assertEqual(cp.wait_for_prompt(canvas, reader, versions["expect"], 10,
                                            snmp_menu_is_prompt=True), menu)
        canvas.click.assert_not_called()

    def test_resume_mid_startup_form_continues_remaining_fields(self):
        console = FakeConsole(DP_SCREENS, start=4)      # at the gateway prompt
        self.run_script(console, start_step="restart_configuration")
        self.assertEqual(console.typed[0], "192.168.1.132")
        self.assertNotIn("192.168.1.35", console.typed[:-1][:3])

    def test_empty_license_is_never_typed(self):
        console = FakeConsole(DP_SCREENS, start=20)
        values = {**VALUES, "vcpu_license": ""}
        reader = SimpleNamespace(read=lambda canvas: console.text)
        with tempfile.TemporaryDirectory() as directory, patch.object(cp.time, "monotonic", lambda: console.clock):
            profile = verified_profile(directory)
            with self.assertRaisesRegex(ValueError, "needs a value for 'vcpu_license'"):
                cp.run_steps(console, console, reader, profile, values, Path(directory), LOG, "restart_configuration")
        self.assertEqual(console.typed, [])

    def test_cc_profile_still_loads(self):
        cp.load_profile(str(ROOT / "console_profiles" / "profile.example.json"), "cyber_controller")


if __name__ == "__main__":
    unittest.main()

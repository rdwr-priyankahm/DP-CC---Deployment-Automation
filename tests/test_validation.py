import json
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

from deployer import ConfigError, DeployConfig, validate_config
from postconfig import SettingsError, parse_settings, save
from resource_check import fetch_host_resources


class ValidationTests(unittest.TestCase):
    def test_bad_addresses(self):
        base = dict(ip="192.0.2.10", prefix="24", gateway="192.0.2.1", dns1="192.0.2.2")
        for changes in ({"gateway": "192.0.2.0"}, {"gateway": "192.0.2.255"}, {"dns1": "2001:db8::53"}, {"prefix": "32"}, {"ip": "127.0.0.1"}, {"license": "key\ncommand"}):
            with self.subTest(changes=changes), self.assertRaises(SettingsError):
                parse_settings(base | changes, ["ip", "prefix", "gateway", "dns1"])

    def test_dotted_mask_and_private_addresses(self):
        settings = parse_settings(dict(ip="10.0.0.2", prefix="255.255.255.0", gateway="10.0.0.1"), [])
        self.assertEqual(settings.prefix, 24)

    def test_license_not_persisted(self):
        settings = parse_settings(dict(ip="192.0.2.10", prefix="24", gateway="192.0.2.1", license="sensitive-test-license"), ["license"])
        with tempfile.TemporaryDirectory() as directory:
            record = save(Path(directory), "test-vm", "defensepro", settings)
            self.assertNotIn("sensitive-test-license", json.dumps(record))
            for path in Path(directory).iterdir():
                self.assertNotIn("sensitive-test-license", path.read_text())

    def test_network_name_not_stripped_as_character_set(self):
        with tempfile.TemporaryDirectory() as directory:
            ova = Path(directory) / "test.ova"
            ova.touch()
            cfg = DeployConfig("host.test", "test", "test", ova, "vm", deployment="defensepro", mode="transparent", adapters=["string", "ring", "net3", "net4"])
            validate_config(cfg, logging.getLogger("test"))
            cfg.adapters[0] = "string:"
            with self.assertRaises(ConfigError):
                validate_config(cfg)

    def test_run_ids_are_unique(self):
        configs = [DeployConfig("host", "user", "test", Path("unused"), "vm") for index in range(100)]
        self.assertEqual(len({cfg.run_id for cfg in configs}), 100)

    def test_cpu_uses_cores(self):
        host = MagicMock()
        host.hardware.cpuInfo.numCpuCores = 4
        host.hardware.cpuInfo.numCpuThreads = 8
        host.hardware.cpuInfo.hz = 3_000_000_000
        host.summary.quickStats.overallCpuUsage = 6000
        host.hardware.memorySize = 16 * 1024 ** 3
        host.summary.quickStats.overallMemoryUsage = 1024
        host.datastore = []
        with patch("resource_check.SmartConnect") as connect, patch("resource_check.Disconnect"):
            connect.return_value.RetrieveContent.return_value.viewManager.CreateContainerView.return_value.view = [host]
            self.assertEqual(fetch_host_resources("host", "test", "test").cpu_percent, 50)


if __name__ == "__main__":
    unittest.main()
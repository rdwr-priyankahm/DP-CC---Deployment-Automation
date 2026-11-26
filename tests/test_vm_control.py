import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from deployer import DeployConfig
from vm_control import ensure_powered_on, verify_identity


class VMControlTests(unittest.TestCase):
    def setUp(self):
        self.cfg = DeployConfig("host", "test", "test", Path("unused"), "vm")
        self.machine = MagicMock()
        self.machine.config.uuid = "test-uuid"

    def test_power_on_requires_permission(self):
        self.machine.runtime.powerState = "poweredOff"
        with patch("vm_control.connected_vm") as connected:
            connected.return_value.__enter__.return_value = self.machine
            with self.assertRaisesRegex(RuntimeError, "Authorize"):
                ensure_powered_on(self.cfg)
        self.machine.PowerOnVM_Task.assert_not_called()

    def test_already_powered_on_is_not_restarted(self):
        self.machine.runtime.powerState = "poweredOn"
        with patch("vm_control.connected_vm") as connected:
            connected.return_value.__enter__.return_value = self.machine
            self.assertEqual(ensure_powered_on(self.cfg), "test-uuid")
        self.machine.PowerOnVM_Task.assert_not_called()

    def test_changed_identity_rejected(self):
        with patch("vm_control.connected_vm") as connected:
            connected.return_value.__enter__.return_value = self.machine
            with self.assertRaisesRegex(RuntimeError, "identity changed"):
                verify_identity(self.cfg, "different-uuid")


if __name__ == "__main__":
    unittest.main()
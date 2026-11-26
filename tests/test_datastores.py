import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from deployer import DeployConfig
from vm_control import fetch_host_datastores


class DatastoreInventoryTests(unittest.TestCase):
    def test_only_writable_mounted_accessible_datastores(self):
        cfg = DeployConfig("esxi.test", "root", "test", Path(""), "lookup")
        host = SimpleNamespace(datastore=[])
        for name, mounted, access in (("writable", True, "readWrite"), ("readonly", True, "readOnly"), ("unmounted", False, "readWrite")):
            host.datastore.append(SimpleNamespace(_moId=name, summary=SimpleNamespace(name=name, accessible=True, maintenanceMode="normal", freeSpace=123), info=SimpleNamespace(url="/vmfs/volumes/abc"), host=[SimpleNamespace(key=host, mountInfo=SimpleNamespace(mounted=mounted, accessible=True, accessMode=access))]))
        with patch("vm_control.SmartConnect") as connect, patch("vm_control.Disconnect") as disconnect:
            view = connect.return_value.RetrieveContent.return_value.viewManager.CreateContainerView.return_value
            view.view = [host]
            result = fetch_host_datastores(cfg)
            self.assertEqual([store["name"] for store in result], ["writable"])
            view.Destroy.assert_called_once()
            disconnect.assert_called_once()

    def test_vcenter_rejected_and_connection_closed(self):
        cfg = DeployConfig("esxi.test", "root", "test", Path(""), "lookup")
        with patch("vm_control.SmartConnect") as connect, patch("vm_control.Disconnect") as disconnect:
            view = connect.return_value.RetrieveContent.return_value.viewManager.CreateContainerView.return_value
            view.view = [object(), object()]
            with self.assertRaises(ValueError):
                fetch_host_datastores(cfg)
            view.Destroy.assert_called_once()
            disconnect.assert_called_once()
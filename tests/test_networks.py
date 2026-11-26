import os
import ssl
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import app as web
from deployer import DeployConfig
from vm_control import fetch_host_networks


class NetworkInventoryTests(unittest.TestCase):
    def test_accessible_host_networks_sorted_and_deduplicated(self):
        cfg = DeployConfig("host.test", "test", "secret", Path("unused"), "test")
        networks = [SimpleNamespace(name=name, summary=SimpleNamespace(accessible=accessible))
                    for name, accessible in [("VM Network", True), ("DP-Data", True),
                                             ("VM Network", True), ("offline", False)]]
        with patch("vm_control.SmartConnect") as connect, patch("vm_control.Disconnect") as disconnect:
            view = connect.return_value.RetrieveContent.return_value.viewManager.CreateContainerView.return_value
            view.view = [SimpleNamespace(network=networks)]
            self.assertEqual(fetch_host_networks(cfg), ["DP-Data", "VM Network"])
            view.Destroy.assert_called_once()
            disconnect.assert_called_once_with(connect.return_value)
            self.assertEqual(connect.call_args.kwargs["sslContext"].verify_mode, ssl.CERT_REQUIRED)

    def test_inventory_failure_cleans_up(self):
        cfg = DeployConfig("host.test", "test", "secret", Path("unused"), "test", verify_tls=False)
        with patch("vm_control.SmartConnect") as connect, patch("vm_control.Disconnect") as disconnect:
            view = connect.return_value.RetrieveContent.return_value.viewManager.CreateContainerView.return_value
            view.view = []
            with self.assertRaises(ValueError):
                fetch_host_networks(cfg)
            view.Destroy.assert_called_once()
            disconnect.assert_called_once()
            self.assertEqual(connect.call_args.kwargs["sslContext"].verify_mode, ssl.CERT_NONE)


class NetworkRouteTests(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ, {"APP_USERNAME": "", "APP_PASSWORD": "", "ESXI_INSECURE_TLS": "0"})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.client = web.app.test_client()
        self.client.get("/")
        with self.client.session_transaction() as state:
            self.token = state["csrf_token"]
        self.data = dict(host="esxi.test", username="root", password="test-secret", csrf_token=self.token)

    def test_lookup_returns_names_and_clears_password(self):
        with patch("app.fetch_host_networks", return_value=["Management Network", "DP-Data"]) as fetch:
            response = self.client.post("/api/networks", data=self.data)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["networks"], ["Management Network", "DP-Data"])
        self.assertEqual(fetch.call_args.args[0].password, "")
        self.assertNotIn("test-secret", response.get_data(as_text=True))
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_invalid_input_never_contacts_esxi(self):
        for override in ({"host": "https://esxi.test"}, {"host": "999.1.2.3"}, {"password": ""}, {"username": ""}):
            with self.subTest(override=override), patch("app.fetch_host_networks") as fetch:
                self.assertEqual(self.client.post("/api/networks", data=self.data | override).status_code, 400)
                fetch.assert_not_called()

    def test_csrf_required(self):
        with patch("app.fetch_host_networks") as fetch:
            self.assertEqual(self.client.post("/api/networks", data=self.data | {"csrf_token": ""}).status_code, 400)
            fetch.assert_not_called()

    def test_error_does_not_expose_credentials(self):
        with patch("app.fetch_host_networks", side_effect=RuntimeError("test-secret")) as fetch:
            response = self.client.post("/api/networks", data=self.data)
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("test-secret", response.get_data(as_text=True))
        self.assertEqual(fetch.call_args.args[0].password, "")

    def test_certificate_guidance(self):
        with patch("app.fetch_host_networks", side_effect=ssl.SSLCertVerificationError("untrusted")):
            response = self.client.post("/api/networks", data=self.data)
        self.assertEqual(response.status_code, 502)
        self.assertIn("ESXI_INSECURE_TLS=1", response.json["error"])

    def test_empty_inventory(self):
        with patch("app.fetch_host_networks", return_value=[]):
            self.assertEqual(self.client.post("/api/networks", data=self.data).json, {"networks": []})

    def test_form_has_dropdowns_and_lookup_action(self):
        response = self.client.get("/")
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        for number in (1, 2):
            self.assertIn(f'<select id="adapter{number}"', html)
            self.assertNotIn(f'<input id="adapter{number}"', html)
        self.assertIn('id="load-networks" type="button"', html)
        self.assertIn('/api/networks', html)


if __name__ == "__main__":
    unittest.main()
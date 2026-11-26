import logging
import ssl
import unittest
from unittest.mock import MagicMock, patch
from pathlib import Path
from pyVmomi import vim

from console_setup import _check_host_session, _open_console, _run_with_session_recovery, run_console_setup
from console_profile import ConsoleSessionExpired, ConfigurationVerificationError
from deployer import DeployConfig
from postconfig import ApplianceSettings


class ConsolePageTests(unittest.TestCase):
    def test_host_logout_is_not_a_guest_prompt(self):
        page = MagicMock()
        page.get_by_text.return_value.is_visible.return_value = True
        with self.assertRaisesRegex(ConsoleSessionExpired, "Host Client session expired"):
            _check_host_session(page)
        page.keyboard.press.assert_not_called()
        page.get_by_text.return_value.is_visible.return_value = False
        _check_host_session(page)

    def test_host_reconnect_preserves_progress_and_uses_new_console(self):
        page, canvas, reader, log = MagicMock(), MagicMock(), MagicMock(), MagicMock()
        new_page, new_canvas = MagicMock(), MagicMock()
        reconnect = MagicMock(return_value=(new_page, new_canvas))
        progress_seen = []

        def configure(*args, progress):
            progress_seen.append(progress)
            if len(progress_seen) == 1:
                progress["minimum_step"] = 13
                raise ConsoleSessionExpired("expired")
            self.assertIs(args[0], new_page)
            self.assertIs(args[1], new_canvas)
            self.assertEqual(args[7], "restart_configuration")
            self.assertEqual(progress["minimum_step"], 13)

        with patch("console_setup.run_configuration", side_effect=configure):
            _run_with_session_recovery(page, canvas, reader, {"restart_wizard": {"first_step": "management_ip"}}, {}, Path("unused"), log, "", reconnect)
        reconnect.assert_called_once_with()
        self.assertIs(progress_seen[0], progress_seen[1])

    def test_host_reconnect_is_bounded_and_verify_only_stays_read_only(self):
        reconnect = MagicMock(return_value=(MagicMock(), MagicMock()))
        with patch("console_setup.run_configuration", side_effect=ConsoleSessionExpired("expired")) as configure:
            with self.assertRaisesRegex(ConsoleSessionExpired, "already used"):
                _run_with_session_recovery(MagicMock(), MagicMock(), MagicMock(), {}, {}, Path("unused"), MagicMock(), "verify_network", reconnect)
        self.assertEqual(configure.call_count, 2)
        self.assertTrue(all(call.args[7] == "verify_network" for call in configure.call_args_list))
        reconnect.assert_called_once_with()

    def test_verification_failure_never_reconnects(self):
        reconnect = MagicMock()
        with patch("console_setup.run_configuration", side_effect=ConfigurationVerificationError("uncertain save")):
            with self.assertRaisesRegex(ConfigurationVerificationError, "uncertain save"):
                _run_with_session_recovery(MagicMock(), MagicMock(), MagicMock(), {}, {}, Path("unused"), MagicMock(), "", reconnect)
        reconnect.assert_not_called()

    def test_returns_popup_page_instead_of_event(self):
        page = MagicMock()
        popup = MagicMock()
        popup.is_closed.return_value = False
        page.on.side_effect = lambda event, callback: callback(popup)
        page.locator.return_value.all.return_value = []

        actual = _open_console(page, "test-vm", logging.getLogger("test"))

        self.assertIs(actual, popup)
        popup.wait_for_load_state.assert_called_once_with("domcontentloaded", timeout=30000)
        page.remove_listener.assert_called_once()

    def test_unverified_profile_never_contacts_host(self):
        cfg = DeployConfig("host", "test", "test", Path("unused"), "vm", deployment="cyber_controller", appliance_password="test", console_profile="tests/fixtures/disabled-console.json")
        with patch("console_setup.ensure_powered_on") as power:
            result = run_console_setup(cfg, ApplianceSettings("192.0.2.10", 24, "192.0.2.1"), logging.getLogger("test"))
        self.assertFalse(result.ok)
        power.assert_not_called()

    def test_tls_eof_stops_before_browser_without_retry_or_secret_leak(self):
        for verify_tls in (True, False):
            with self.subTest(verify_tls=verify_tls):
                cfg = DeployConfig("host", "operator", "host-secret", Path("unused"), "vm",
                                   deployment="cyber_controller", appliance_password="guest-secret", verify_tls=verify_tls)
                with patch("console_setup.load_profile", return_value={"steps": []}), patch("console_setup.CanvasReader"), patch("vm_control.SmartConnect", side_effect=ssl.SSLEOFError(8, "host-secret guest-secret")) as connect, patch("console_setup.sync_playwright") as browser:
                    result = run_console_setup(cfg, ApplianceSettings("192.0.2.10", 24, "192.0.2.1"), logging.getLogger("test"))
                self.assertFalse(result.ok)
                self.assertIn("ESXi API preflight failed", result.detail)
                self.assertIn("does not fix TLS disconnects", result.detail)
                self.assertIn("no guest input was sent", result.detail)
                self.assertNotIn("host-secret", result.detail)
                self.assertNotIn("guest-secret", result.detail)
                connect.assert_called_once()
                browser.assert_not_called()

    def test_certificate_rejection_has_distinct_preflight_error(self):
        cfg = DeployConfig("host", "operator", "host-secret", Path("unused"), "vm",
                           deployment="cyber_controller", appliance_password="guest-secret")
        with patch("console_setup.load_profile", return_value={"steps": []}), patch("console_setup.CanvasReader"), patch("vm_control.SmartConnect", side_effect=ssl.SSLCertVerificationError(1, "certificate rejected")), patch("console_setup.sync_playwright") as browser:
            result = run_console_setup(cfg, ApplianceSettings("192.0.2.10", 24, "192.0.2.1"), logging.getLogger("test"))
        self.assertFalse(result.ok)
        self.assertIn("TLS certificate verification failed", result.detail)
        self.assertNotIn("TLS disconnects", result.detail)
        browser.assert_not_called()

    def test_invalid_esxi_login_explains_failure_without_console_input(self):
        cfg = DeployConfig("host", "operator", "host-secret", Path("unused"), "vm",
                           deployment="cyber_controller", appliance_password="guest-secret")
        with patch("console_setup.load_profile", return_value={"steps": []}), patch("console_setup.CanvasReader"), patch("vm_control.SmartConnect", side_effect=vim.fault.InvalidLogin(msg="host-secret")) as connect, patch("console_setup.sync_playwright") as browser, patch("console_setup.run_configuration") as steps:
            result = run_console_setup(cfg, ApplianceSettings("192.0.2.10", 24, "192.0.2.1"), logging.getLogger("test"))
        self.assertFalse(result.ok)
        self.assertIn("ESXi rejected the host login", result.detail)
        self.assertIn("not the appliance password", result.detail)
        self.assertNotIn("host-secret", result.detail)
        self.assertNotIn("guest-secret", result.detail)
        self.assertEqual(result.screenshots, [])
        connect.assert_called_once()
        browser.assert_not_called()
        steps.assert_not_called()


if __name__ == "__main__":
    unittest.main()
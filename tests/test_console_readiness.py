import unittest
from unittest.mock import MagicMock, patch

from console_profile import ConsoleSessionExpired, ConfigurationVerificationError, load_profile, wait_for_final_cli


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.profile = load_profile("console_profiles/profile.example.json", "cyber_controller")
        self.page, self.canvas, self.reader, self.log = MagicMock(), MagicMock(), MagicMock(), MagicMock()
        self.values = {"username": "radware", "password": "private-password"}
        self.progress = {}
        self.clock = 0
        self.canvas.page.wait_for_timeout.side_effect = self.advance
        self.timer = patch("console_profile.time.monotonic", side_effect=lambda: self.clock)
        self.timer.start()
        self.addCleanup(self.timer.stop)

    def advance(self, milliseconds):
        self.clock += milliseconds / 1000

    def wait(self, timeout=900):
        return wait_for_final_cli(self.page, self.canvas, self.reader, self.profile,
                                  self.values, self.progress, self.log, timeout)

    def test_checks_every_five_seconds_and_exits_immediately_at_cli(self):
        self.reader.read.side_effect = ["Starting services", "Still starting", "[CYBER-CONTROLLER]$"]
        self.assertEqual(self.wait(), "[CYBER-CONTROLLER]$")
        self.assertEqual(self.clock, 10)
        self.assertEqual([call.args[0] for call in self.canvas.page.wait_for_timeout.call_args_list], [5000, 5000])
        self.page.keyboard.press.assert_not_called()

    def test_login_only_then_cli_without_config_answers_or_secret_logs(self):
        self.reader.read.side_effect = ["cyber-controller-server login:", "cyber-controller-server login:",
                                      "Password:", "Password:", "[CYBER-CONTROLLER]$"]
        self.wait()
        self.assertEqual([call.args[0] for call in self.page.keyboard.type.call_args_list], ["radware", "private-password"])
        self.assertEqual(self.page.keyboard.press.call_count, 2)
        self.assertNotIn("private-password", str(self.log.mock_calls))

    def test_login_rejection_never_retries_credentials(self):
        self.reader.read.side_effect = ["cyber-controller-server login:", "Password:", "cyber-controller-server login:"]
        with self.assertRaisesRegex(ConfigurationVerificationError, "credentials will not be retried"):
            self.wait()
        self.assertEqual(self.page.keyboard.press.call_count, 2)

    def test_deadline_is_preserved_and_ntp_never_replayed(self):
        self.progress["final_cli_deadline"] = 10
        self.reader.read.return_value = "Enable and configure the NTP service? (Y/n)"
        with self.assertRaisesRegex(ConfigurationVerificationError, "deadline expired"):
            self.wait()
        self.assertEqual(self.clock, 10)
        self.assertEqual(self.progress["final_cli_deadline"], 10)
        self.page.keyboard.press.assert_not_called()

    def test_stale_cli_and_unexpected_password_or_wizard_do_not_trigger_input(self):
        for screen in ("[CYBER-CONTROLLER]$\nStarting services", "Password:", "Apply these settings? [y/N]"):
            with self.subTest(screen=screen):
                self.clock = 0
                self.progress = {}
                self.reader.read.return_value = screen
                with self.assertRaises(ConfigurationVerificationError):
                    self.wait(timeout=5)
                self.page.keyboard.press.assert_not_called()

    def test_slow_ocr_counts_toward_deadline_and_cannot_authorize_late_input(self):
        def read(canvas):
            self.clock += 6
            return "cyber-controller-server login:"
        self.reader.read.side_effect = read
        with self.assertRaisesRegex(ConfigurationVerificationError, "deadline expired"):
            self.wait(timeout=5)
        self.page.keyboard.press.assert_not_called()

    def test_ocr_time_is_subtracted_from_five_second_poll_interval(self):
        screens = iter(["Starting services", "[CYBER-CONTROLLER]$"])
        def read(canvas):
            self.clock += 2
            return next(screens)
        self.reader.read.side_effect = read
        self.wait()
        self.canvas.page.wait_for_timeout.assert_called_once_with(3000)
        self.assertEqual(self.clock, 7)

    def test_host_reconnect_does_not_reset_deadline_or_resend_username(self):
        self.reader.read.side_effect = ["cyber-controller-server login:", ConsoleSessionExpired("expired")]
        with self.assertRaises(ConsoleSessionExpired):
            self.wait(timeout=20)
        self.assertEqual(self.progress["final_cli_deadline"], 20)
        self.clock = 17
        self.reader.read.side_effect = None
        self.reader.read.return_value = "cyber-controller-server login:"
        with self.assertRaisesRegex(ConfigurationVerificationError, "deadline expired"):
            self.wait(timeout=900)
        self.assertEqual(self.clock, 20)
        self.page.keyboard.type.assert_called_once_with("radware", delay=90)

    def test_late_cli_after_deadline_does_not_report_ready(self):
        self.reader.read.return_value = "[CYBER-CONTROLLER]$"
        self.progress["final_cli_deadline"] = 0
        with self.assertRaisesRegex(ConfigurationVerificationError, "deadline expired"):
            self.wait()
        self.reader.read.assert_not_called()
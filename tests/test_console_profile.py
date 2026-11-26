import json
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from console_profile import CanvasReader, load_profile, restart_configuration_steps, run_configuration, run_steps, wait_for_prompt


class ProfileTests(unittest.TestCase):
    interrupted_login = (
        "Ubuntu 22.04.5 LTS cyber-controller-server tty1\n\n"
        "cyber-controller-server login: [ 203.289362] cloud-init[1743]: Cloud-init v. 25.3-0ubuntu1~22.04.1\n"
        "running 'modules:final' at Wed, 07 Oct 2026 04:56:27 +0000. Up 203.20 seconds.\n"
        "[ 203.437523] cloud-init[1743]: Cloud-init v. 25.3-0ubuntu1~22.04.1 finished at Wed, 07 Oct 2026 04\n"
        ":56:27 +0000. Datasource DataSourceNone. Up 203.42 seconds\n_\n"
    )

    def test_interrupted_login_refreshes_once_then_waits_for_clean_prompt(self):
        step = json.loads(Path("console_profiles/profile.example.json").read_text())["steps"][0]
        canvas, reader, refresh = MagicMock(), MagicMock(), MagicMock()
        ocr_text = self.interrupted_login.replace("cloud-init[", "cloud-init [")
        reader.read.side_effect = [ocr_text, ocr_text, "cyber-controller-server login:"]
        result = wait_for_prompt(canvas, reader, step["expect"], 5, 3,
                                 refresh_pattern=step["refresh_login_if"], refresh_login=refresh)
        self.assertEqual(result, "cyber-controller-server login:")
        refresh.assert_called_once_with()

    def test_clean_login_needs_no_refresh(self):
        step = json.loads(Path("console_profiles/profile.example.json").read_text())["steps"][0]
        canvas, reader, refresh = MagicMock(), MagicMock(), MagicMock()
        reader.read.return_value = "cyber-controller-server login:"
        wait_for_prompt(canvas, reader, step["expect"], 5, 3,
                        refresh_pattern=step["refresh_login_if"], refresh_login=refresh)
        refresh.assert_not_called()

    def test_no_credentials_if_refresh_does_not_restore_login(self):
        step = json.loads(Path("console_profiles/profile.example.json").read_text())["steps"][0]
        page, canvas, reader, log = MagicMock(), MagicMock(), MagicMock(), MagicMock()
        reader.read.return_value = self.interrupted_login
        with patch("console_profile.time.monotonic", side_effect=[0, 0, 0, 301]), self.assertRaises(TimeoutError):
            run_steps(page, canvas, reader, {"steps": [step]}, {"username": "private-user"}, Path("unused"), log)
        page.keyboard.type.assert_not_called()
        page.keyboard.press.assert_called_once_with("Enter")

    def test_refresh_rejects_incomplete_boot_and_later_prompts(self):
        step = json.loads(Path("console_profiles/profile.example.json").read_text())["steps"][0]
        for text in ("Booting...", self.interrupted_login.split("finished at")[0],
                     self.interrupted_login + "Password:\n", self.interrupted_login + "[CYBER-CONTROLLER]$\n",
                     self.interrupted_login + "Apply these settings? [y/N]\n"):
            with self.subTest(text=text):
                canvas, reader, refresh = MagicMock(), MagicMock(), MagicMock()
                reader.read.return_value = text
                with patch("console_profile.time.monotonic", side_effect=[0, 0, 2]), self.assertRaises(TimeoutError):
                    wait_for_prompt(canvas, reader, step["expect"], 1, 3,
                                    refresh_pattern=step["refresh_login_if"], refresh_login=refresh)
                refresh.assert_not_called()

    def test_unverified_profile_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "verified"):
            load_profile("tests/fixtures/disabled-console.json", "cyber_controller")

    def test_netmask_transition_accepts_observed_ocr_spacing(self):
        profile = load_profile("console_profiles/profile.example.json", "cyber_controller")
        steps = {step["id"]: step for step in profile["steps"]}
        self.assertEqual(steps["management_ip"]["next"], steps["netmask"]["expect"])
        for prompt in ("Netmask/Prefix:", "Netmask/Pref ix:"):
            with self.subTest(prompt=prompt):
                canvas, reader = MagicMock(), MagicMock()
                reader.read.return_value = "IP Address: 192.168.1.229\n" + prompt
                result = wait_for_prompt(canvas, reader, steps["management_ip"]["next"], 1, 3,
                                         previous_text="IP Address:")
                self.assertTrue(result.endswith(prompt))

    def test_netmask_pattern_rejects_completed_input_and_review_rows(self):
        profile = load_profile("console_profiles/profile.example.json", "cyber_controller")
        pattern = next(step["expect"] for step in profile["steps"] if step["id"] == "netmask")
        for text in ("Netmask/Pref ix: 255.255.255.0", "Netmask/Prefix 255.255.255.0",
                     "Invalid Netmask/Prefix:", "Gateway:"):
            with self.subTest(text=text):
                canvas, reader = MagicMock(), MagicMock()
                reader.read.return_value = text
                with patch("console_profile.time.monotonic", side_effect=[0, 0, 2]), self.assertRaises(TimeoutError):
                    wait_for_prompt(canvas, reader, pattern, 1, 3)

    def test_prompt_timeout(self):
        canvas = MagicMock()
        reader = MagicMock()
        reader.read.return_value = "unexpected screen"
        with patch("console_profile.time.monotonic", side_effect=[0, 0, 2]):
            with self.assertRaises(TimeoutError):
                wait_for_prompt(canvas, reader, "login:", 1)

    def test_recovery_preserves_partial_wizard_and_reaches_apply_once(self):
        profile = load_profile("console_profiles/profile.example.json", "cyber_controller")
        canvas, reader, log = MagicMock(), MagicMock(), MagicMock()
        reader.read.return_value = "IP Address: 192.168.1.229\nNetmask/Pref ix:"
        steps = restart_configuration_steps(canvas, reader, profile, log)
        identifiers = [step["id"] for step in steps]
        self.assertNotIn("discard_partial_settings", identifiers)
        self.assertEqual(identifiers[0], "netmask")
        self.assertNotIn("management_ip", identifiers)
        apply = next(step for step in steps if step["id"] == "apply_settings")
        self.assertEqual(apply["send"], "y")
        self.assertEqual(identifiers.count("apply_settings"), 1)
        canvas.click.assert_not_called()

    def test_resume_from_two_port_management_interface_prompt(self):
        profile = load_profile("console_profiles/profile.example.json", "cyber_controller")
        canvas, reader, log = MagicMock(), MagicMock(), MagicMock()
        reader.read.return_value = (
            "IP Address: 192.168.1.202\n"
            "Netmask/Prefix: 255.255.255.0\n"
            "Gateway: 192.168.1.132\n"
            "Primary DNS Server: 10.220.20.7\n"
            "Secondary DNS Server: 10.220.20.8\n"
            "Physical Management Interface [G1 G2] (Active links on: G1 G2): _"
        )

        steps = restart_configuration_steps(canvas, reader, profile, log)

        self.assertEqual(steps[0]["id"], "management_interface")
        self.assertEqual(steps[0]["send"], "{interface}")
        canvas.click.assert_not_called()

    def test_resume_recognizes_password_and_all_postsave_prompts_without_reset(self):
        profile = load_profile("console_profiles/profile.example.json", "cyber_controller")
        prompts = {"password": "Password:",
                   "keep_root_password": "Do you want to change the root user password? [y/N]:",
                   "keep_root_ssh": "Do you want to disable ssh login for root user account (recommended)? [Y/n]:",
                   "decline_ntp": "Enable and configure the NTP service? (Y/n)"}
        for identifier, prompt in prompts.items():
            canvas, reader, log = MagicMock(), MagicMock(), MagicMock()
            reader.read.return_value = prompt
            with self.subTest(prompt=prompt):
                steps = restart_configuration_steps(canvas, reader, profile, log)
                index = next(index for index, step in enumerate(profile["steps"]) if step["id"] == identifier)
                self.assertEqual(steps, profile["steps"][index:])
            canvas.click.assert_not_called()

    def test_resume_at_cli_selects_readback_only(self):
        profile = load_profile("console_profiles/profile.example.json", "cyber_controller")
        canvas, reader, log = MagicMock(), MagicMock(), MagicMock()
        reader.read.return_value = "[CYBER-CONTROLLER]$"
        self.assertEqual(restart_configuration_steps(canvas, reader, profile, log), [])
        canvas.click.assert_not_called()

    def test_final_wait_recovery_names_detected_prompt_without_replaying(self):
        profile = load_profile("console_profiles/profile.example.json", "cyber_controller")
        for identifier, prompt in (("username", "cyber-controller-server login:"),
                                   ("decline_ntp", "Enable and configure the NTP service? (Y/n)")):
            with self.subTest(identifier=identifier):
                canvas, reader = MagicMock(), MagicMock()
                reader.read.return_value = prompt
                with self.assertRaisesRegex(RuntimeError, f"detected '{identifier}' while awaiting 'verify_network'"):
                    restart_configuration_steps(canvas, reader, profile, MagicMock(), len(profile["steps"]))
                canvas.click.assert_not_called()

    def test_grayscale_prompt_fallback_recognizes_ssh_for_resume_and_transition(self):
        profile = load_profile("console_profiles/profile.example.json", "cyber_controller")
        canvas, reader, log = MagicMock(), MagicMock(spec=CanvasReader), MagicMock()
        prompt = "Do you want to disable ssh login for root user account (recommended)? [Y/n]:"
        reader.read.return_value = "Do you want to disable ssh login for root user acc0unt (recommended)? [Y/n]:"
        reader.read_grayscale.return_value = prompt
        steps = restart_configuration_steps(canvas, reader, profile, log)
        self.assertEqual(steps[0]["id"], "keep_root_ssh")
        self.assertEqual(wait_for_prompt(canvas, reader, steps[0]["expect"], 1), prompt)
        canvas.click.assert_not_called()

    def test_grayscale_prompt_fallback_rejects_stale_or_answered_prompts(self):
        profile = load_profile("console_profiles/profile.example.json", "cyber_controller")
        step = next(step for step in profile["steps"] if step["id"] == "keep_root_ssh")
        prompt = "Do you want to disable ssh login for root user account (recommended)? [Y/n]:"
        for text in (prompt + "n", prompt + "\nWorking...", "Do you want to disable ssh?"):
            canvas, reader = MagicMock(), MagicMock(spec=CanvasReader)
            reader.read.return_value = "unknown"
            reader.read_grayscale.return_value = text
            with self.subTest(text=text), patch("console_profile.time.monotonic", side_effect=[0, 0, 2]), self.assertRaises(TimeoutError):
                wait_for_prompt(canvas, reader, step["expect"], 1)

    def test_ambiguous_prompt_stops_without_input(self):
        profile = load_profile("console_profiles/profile.example.json", "cyber_controller")
        profile["steps"][2]["expect"] = profile["steps"][1]["expect"]
        canvas, reader = MagicMock(), MagicMock()
        reader.read.return_value = "Password:"
        with self.assertRaisesRegex(RuntimeError, "ambiguous"):
            restart_configuration_steps(canvas, reader, profile, MagicMock())
        canvas.click.assert_not_called()

    def test_restart_at_login_runs_full_profile(self):
        profile = load_profile("console_profiles/profile.example.json", "cyber_controller")
        canvas, reader, log = MagicMock(), MagicMock(), MagicMock()
        reader.read.return_value = "cyber-controller-server login:"
        self.assertEqual(restart_configuration_steps(canvas, reader, profile, log), profile["steps"])

    def test_automatic_recovery_is_bounded_to_one_attempt(self):
        profile = load_profile("console_profiles/profile.example.json", "cyber_controller")
        with patch("console_profile.run_steps", side_effect=TimeoutError("test")) as steps:
            with self.assertRaises(TimeoutError):
                run_configuration(MagicMock(), MagicMock(), MagicMock(), profile, {}, Path("unused"), MagicMock())
        self.assertEqual(steps.call_count, 2)
        self.assertEqual(steps.call_args.args[-1], "restart_configuration")

    def test_readback_only_never_restarts_configuration(self):
        profile = load_profile("console_profiles/profile.example.json", "cyber_controller")
        with patch("console_profile.run_steps", side_effect=RuntimeError("test")) as steps:
            with self.assertRaises(RuntimeError):
                run_configuration(MagicMock(), MagicMock(), MagicMock(), profile, {}, Path("unused"), MagicMock(), "verify_network")
        steps.assert_called_once()

    def test_username_retry_at_netmask_fails_immediately_without_input(self):
        profile = load_profile("console_profiles/profile.example.json", "cyber_controller")
        page, canvas, reader, log = MagicMock(), MagicMock(), MagicMock(), MagicMock()
        reader.read.return_value = "IP Address: 192.168.1.229\nNetmask/Pref ix:"
        with self.assertRaisesRegex(RuntimeError, "Step 'username'.*at profile step 'netmask'"):
            run_steps(page, canvas, reader, profile, {}, Path("unused"), log)
        reader.read.assert_called_once_with(canvas)
        page.keyboard.type.assert_not_called()
        page.keyboard.press.assert_not_called()
        canvas.click.assert_not_called()

    def test_old_prompt_in_scrollback_does_not_classify_active_screen(self):
        canvas, reader = MagicMock(), MagicMock()
        reader.read.return_value = "Netmask/Pref ix:\nBooting..."
        with patch("console_profile.time.monotonic", side_effect=[0, 0, 2]), self.assertRaises(TimeoutError):
            wait_for_prompt(canvas, reader, "login:", 1, other_prompts={"netmask": r"Netmask/Pref[ \t]*ix:"})

    def test_stale_expected_prompt_cannot_override_active_netmask(self):
        profile = load_profile("console_profiles/profile.example.json", "cyber_controller")
        page, canvas, reader, log = MagicMock(), MagicMock(), MagicMock(), MagicMock()
        reader.read.return_value = "cyber-controller-server login:\nNetmask/Pref ix:\n_"
        with self.assertRaisesRegex(RuntimeError, "at profile step 'netmask'"):
            run_steps(page, canvas, reader, profile, {}, Path("unused"), log)
        page.keyboard.press.assert_not_called()

    def test_stale_expected_prompt_does_not_match_unknown_active_output(self):
        canvas, reader = MagicMock(), MagicMock()
        reader.read.return_value = "Password:\nLogin incorrect"
        with patch("console_profile.time.monotonic", side_effect=[0, 0, 2]), self.assertRaises(TimeoutError):
            wait_for_prompt(canvas, reader, r"(?m)^Password:$", 1)

    def test_transition_timeout_identifies_sent_step_and_next_prompt(self):
        profile = load_profile("console_profiles/profile.example.json", "cyber_controller")
        page, canvas, reader, log = MagicMock(), MagicMock(), MagicMock(), MagicMock()
        with patch("console_profile.wait_for_prompt", side_effect=["IP Address:", TimeoutError("unrecognized")]):
            with self.assertRaisesRegex(TimeoutError, "'management_ip' response was sent, but 'netmask'"):
                run_steps(page, canvas, reader, profile, {"ip": "192.168.1.229"}, Path("unused"), log, "management_ip")
        page.keyboard.type.assert_called_once_with("192.168.1.229", delay=90)
        page.keyboard.press.assert_called_once_with("Enter")

    def test_step_and_readback(self):
        profile = {"version": "test", "deployment": "cyber_controller", "steps": [
            {"id": "address", "expect": "Address:", "send": "{ip}", "next": "Ready"}
        ], "readback": {"ip": "IP {ip}", "netmask": "Mask {netmask}", "gateway": "Gateway {gateway}"}}
        values = dict(ip="192.0.2.10", netmask="255.255.255.0", gateway="192.0.2.1")
        page, canvas, reader = MagicMock(), MagicMock(), MagicMock()
        reader.read.side_effect = ["Address:", "Ready", "IP 192.0.2.10 Mask 255.255.255.0 Gateway 192.0.2.1"]
        with tempfile.TemporaryDirectory() as directory:
            run_steps(page, canvas, reader, profile, values, Path(directory), logging.getLogger("test"))
            checkpoint = json.loads((Path(directory) / "checkpoint.json").read_text())
            self.assertEqual(checkpoint["last_completed_step"], "address")
        page.keyboard.type.assert_called_once_with("192.0.2.10", delay=90)
        page.keyboard.press.assert_called_once_with("Enter")

    def test_unrecognized_username_prompt_sends_nothing(self):
        profile = {"steps": [{"id": "username", "expect": "login:", "send": "{username}",
                               "next": "Password:", "timeout_s": 1}]}
        page, canvas, reader, log = MagicMock(), MagicMock(), MagicMock(), MagicMock()
        reader.read.return_value = "Boot messages without an active login prompt"
        with patch("console_profile.time.monotonic", side_effect=[0, 0, 2]):
            with self.assertRaises(TimeoutError):
                run_steps(page, canvas, reader, profile, {"username": "private-user"}, Path("unused"), log)
        page.keyboard.type.assert_not_called()
        page.keyboard.press.assert_not_called()
        canvas.click.assert_not_called()
        log.info.assert_called_once_with(
            "Console step: %s - waiting for expected prompt; no input sent for this step yet", "username")


if __name__ == "__main__":
    unittest.main()
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from console_profile import CanvasReader, load_profile, run_configuration, run_steps, verify_network, verify_values


PROMPT = "[CYBER-CONTROLLER]$"
VALUES = dict(ip="192.168.1.229", netmask="255.255.255.0", gateway="192.168.1.132",
              interface="G1", dns1="10.220.20.7", dns2="10.220.20.8")
IP_OUTPUT = PROMPT + " net ip get\nName Mgmt IP Address Netmask/Prefix Gateway\nG1 * 192.168.1.229 255.255.255.0 192.168.1.132\n" + PROMPT
DNS_OUTPUT = PROMPT + " net dns get\nDNS Server IP Address\nPrimary 10.220.20.7\nSecondary 10.220.20.8\n" + PROMPT


class ReadbackTests(unittest.TestCase):
    def setUp(self):
        self.profile = load_profile("console_profiles/profile.example.json", "cyber_controller")
        self.page, self.canvas, self.reader = MagicMock(), MagicMock(), MagicMock()

    def test_observed_active_network_tables_pass(self):
        self.reader.read.side_effect = [PROMPT, IP_OUTPUT]
        verify_network(self.page, self.canvas, self.reader, self.profile, VALUES, logging.getLogger("test"))
        self.assertEqual(self.page.keyboard.press.call_count, 1)

    def test_review_interface_matches_observed_label_and_exact_value(self):
        apply = next(step for step in self.profile["steps"] if step["id"] == "apply_settings")
        checks = {"interface": apply["verify_before"]["interface"]}
        verify_values("Management Interface       G1", checks, VALUES)
        for text in ("Management Interface G2", "Management Interface G10",
                     "Physical Management Interface [G1 G2 G3] (Active links on: G1 G2): G1"):
            with self.subTest(text=text), self.assertRaisesRegex(RuntimeError, "match interface"):
                verify_values(text, checks, VALUES)

    def test_full_profile_sequence_and_confirmed_transition_log_order(self):
        self.exercise_full_sequence()

    def test_same_frame_interface_fallback_requires_exact_values_before_yes(self):
        apply = next(step for step in self.profile["steps"] if step["id"] == "apply_settings")
        review = "\n".join(["IP Address 192.168.1.229", "Netmask/Prefix 255.255.255.0",
                            "Gateway 192.168.1.132", "Primary DNS Server 10.220.20.7",
                            "Secondary DNS Server 10.220.20.8", "Management Interface Gl",
                            "Apply these settings? [y/N]"])
        acknowledgement = "\n".join(name + " ok" for name in
                                    ("IP", "Routes", "Primary DNS", "Secondary DNS", "Management", "Docker subnet"))
        after = acknowledgement + "\nDo you want to change the root user password? [y/N]:"
        for row in ("Management Interface G1", "Management Interface G2", "Management Interface Gl", "", RuntimeError("OCR timeout")):
            with self.subTest(row=row), tempfile.TemporaryDirectory() as directory:
                reader = MagicMock(spec=CanvasReader)
                reader.read.side_effect = [review, after]
                if isinstance(row, RuntimeError):
                    reader.read_review_interface.side_effect = row
                else:
                    reader.read_review_interface.return_value = row
                self.page.reset_mock()
                with patch("console_profile.verify_network") as readback:
                    if row == "Management Interface G1":
                        run_configuration(self.page, self.canvas, reader, {**self.profile, "steps": [apply]}, VALUES,
                                          Path(directory), logging.getLogger("test"), "apply_settings")
                        self.page.keyboard.type.assert_called_once_with("y", delay=90)
                        self.page.keyboard.press.assert_called_once_with("Enter")
                        readback.assert_called_once()
                    else:
                        with self.assertRaisesRegex(RuntimeError, "review failed"):
                            run_configuration(self.page, self.canvas, reader, {**self.profile, "steps": [apply]}, VALUES,
                                              Path(directory), logging.getLogger("test"), "apply_settings")
                        self.page.keyboard.press.assert_not_called()
                        self.page.keyboard.type.assert_not_called()
                        readback.assert_not_called()
                        self.assertEqual(reader.read.call_count, 1)
                reader.read_review_interface.assert_called_once_with()

    def test_interface_fallback_cannot_override_wrong_ip(self):
        apply = next(step for step in self.profile["steps"] if step["id"] == "apply_settings")
        reader = MagicMock(spec=CanvasReader)
        reader.read.return_value = "IP Address 192.168.1.230\nManagement Interface Gl\nApply these settings? [y/N]"
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(RuntimeError, "match ip"):
            run_configuration(self.page, self.canvas, reader, self.profile, VALUES,
                              Path(directory), logging.getLogger("test"), "apply_settings")
        reader.read_review_interface.assert_not_called()
        self.page.keyboard.press.assert_not_called()

    def test_interface_ocr_failure_reports_observed_value_without_accepting_it(self):
        apply = next(step for step in self.profile["steps"] if step["id"] == "apply_settings")
        checks = {"interface": apply["verify_before"]["interface"]}
        with self.assertRaisesRegex(RuntimeError, "Expected interface 'G1'; OCR review value: 'Gl'"):
            verify_values("Management Interface Gl", checks, VALUES)
        with self.assertRaisesRegex(RuntimeError, "no recognizable review row") as failure:
            verify_values("Password: test-secret", checks, VALUES)
        self.assertNotIn("test-secret", str(failure.exception))

    def test_recovery_from_netmask_saves_without_discard_or_reentry(self):
        self.exercise_full_sequence(restart=True)

    def test_resume_from_every_profile_step_completes_only_remaining_steps(self):
        for start_index, step in enumerate(self.profile["steps"]):
            with self.subTest(step=step["id"]):
                self.page.reset_mock()
                self.exercise_full_sequence(start_index=start_index)
                sent = [call.args[0] for call in self.page.keyboard.type.call_args_list]
                self.assertEqual(sent.count("y"), 1 if start_index <= 9 else 0)

    def exercise_full_sequence(self, restart=False, start_index=None):
        review = "\n".join(["IP Address 192.168.1.229", "Netmask/Prefix 255.255.255.0",
                            "Gateway 192.168.1.132", "Primary DNS Server 10.220.20.7",
                            "Secondary DNS Server 10.220.20.8", "Management Interface G1",
                            "Apply these settings? [y/N]"])
        acknowledgement = "\n".join(name + " [ok]" for name in
                                    ("IP", "Routes", "Primary DNS", "Secondary DNS", "Management", "Docker subnet"))
        screens = [
            "cyber-controller-server login:", "Password:",
            "IP Address (detected 192.168.1.10), press ENTER to use it:",
            "IP Address: 192.168.1.229\nNetmask/Pref ix:", "Gateway:",
            "Primary DNS Server:", "Secondary DNS Server:",
            "Physical Management Interface [G1 G2 G3] (Active links on: G1 G2):",
            "Docker Subnet (default is 172.17.0.0, ENTER to use it):", review,
            acknowledgement + "\nDo you want to change the root user password? [y/N]:",
            "Do you want to disable ssh login for root user account (recommended)? [Y/n]:",
            "Enable and configure the NTP service? (Y/n)", PROMPT,
        ]
        self.assertEqual(len(screens), len(self.profile["steps"]) + 1)
        reads = []
        for index in range(len(self.profile["steps"])):
            reads.extend(screens[index:index + 2])
        expected_steps = len(self.profile["steps"])
        if restart:
            reads = [screens[3]]
            for index in range(3, len(self.profile["steps"])):
                reads.extend(screens[index:index + 2])
            expected_steps = len(self.profile["steps"]) - 3
        if start_index is not None:
            reads = [screens[start_index]]
            for index in range(start_index, len(self.profile["steps"])):
                reads.extend(screens[index:index + 2])
            expected_steps = len(self.profile["steps"]) - start_index
        self.reader.read.side_effect = reads + [PROMPT, IP_OUTPUT]
        log = MagicMock()
        events = MagicMock()
        events.attach_mock(log, "log")
        events.attach_mock(self.page.keyboard, "keyboard")
        with tempfile.TemporaryDirectory() as directory:
            run_steps(self.page, self.canvas, self.reader, self.profile,
                      {**VALUES, "username": "test-user", "password": "test-secret"}, Path(directory), log,
                      "restart_configuration" if restart or start_index is not None else "")
        calls = events.mock_calls
        enter_positions = [index for index, event in enumerate(calls) if event[0] == "keyboard.press" and event.args[0] == "Enter"]
        confirmations = [index for index, event in enumerate(calls) if event[0] == "log.info" and event.args[0] == "Console transition confirmed: %s -> %s"]
        self.assertEqual(len(confirmations), expected_steps)
        for index, confirmed in enumerate(confirmations):
            self.assertLess(enter_positions[index], confirmed)
            self.assertLess(confirmed, enter_positions[index + 1])
        self.assertNotIn("test-secret", str(log.mock_calls))
        if restart:
            sent = [call.args[0] for call in self.page.keyboard.type.call_args_list]
            self.assertEqual(sent.count("y"), 1)
            self.assertLess(sent.index("y"), sent.index("n"))
            self.assertNotIn(VALUES["ip"], sent)
            self.assertEqual(sent.count(VALUES["netmask"]), 1)

    # --- Regression: real OCR output of the live console (artifacts/cc-readback-observed.png) ---
    OCR_PROMPT = "[CYBER-CONTROLLER] $"          # OCR puts a space before the $
    OCR_IP_OUTPUT = ("[(CYBER-CONTROLLER] $ net ip get\nName Memt IP Address Netmask/\nMAC Address\n"
                     "G1 *K 192.168.1.229 255.255.\n00:0c:29:af:ad:b3\nG2\n00:0c:29:af:ad:bd\nG3\n00:0c:29:af:adic?\n"
                     "[CYBER-CONTROLLER] $")

    def test_decline_ntp_accepts_ocr_rendered_cli_prompt(self):
        step = next(step for step in self.profile["steps"] if step["id"] == "decline_ntp")
        import re
        for text in ("[CYBER-CONTROLLER]$", "[CYBER-CONTROLLER] $", "(CYBER-CONTROLLER] $", "[(CYBER-CONTROLLER] $",
                     "[CYBER-CONTROLLER]"):
            with self.subTest(text=text):
                self.assertTrue(re.search(step["next"], text), text)
                self.assertTrue(re.fullmatch(self.profile["final_prompt"], text), text)
        for text in ("[CYBER-CONTROLLER] $ net ip get", "Starting Cyber-Controller Services...",
                     "Enable and configure the NTP service? (Y/n)"):
            with self.subTest(text=text):
                self.assertFalse(re.search(step["next"], text), text)

    def test_ip_readback_passes_on_ocr_damaged_table_with_clipped_netmask(self):
        self.reader.read.side_effect = [self.OCR_PROMPT, self.OCR_IP_OUTPUT]
        verify_network(self.page, self.canvas, self.reader, self.profile, VALUES, logging.getLogger("test"))
        self.page.keyboard.type.assert_called_once_with("net ip get", delay=90)

    def test_ip_readback_tolerates_ocr_spaces_inside_ip_but_not_wrong_digits(self):
        spaced = self.OCR_IP_OUTPUT.replace("192.168.1.229", "192. 168.1.229")
        self.reader.read.side_effect = [self.OCR_PROMPT, spaced]
        verify_network(self.page, self.canvas, self.reader, self.profile, VALUES, logging.getLogger("test"))
        for wrong in ("192.168.1.230", "192.168.1.22", "192.168.1.2290", "1192.168.1.229"):
            with self.subTest(wrong=wrong):
                self.page.reset_mock()
                self.reader.read.side_effect = [self.OCR_PROMPT, self.OCR_IP_OUTPUT.replace("192.168.1.229", wrong)]
                with self.assertRaisesRegex(RuntimeError, "match ip"):
                    verify_network(self.page, self.canvas, self.reader, self.profile, VALUES, logging.getLogger("test"))

    def test_cc_profile_needs_only_ip_readback_but_other_products_keep_full_set(self):
        import json
        base = json.loads(Path("console_profiles/profile.example.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as directory:
            ok = Path(directory) / "cc.json"
            ok.write_text(json.dumps(base), encoding="utf-8")
            load_profile(str(ok), "cyber_controller")
            no_ip = {**base, "readback_commands": [{"command": "net ip get", "checks": {"gateway": "{gateway}"}}]}
            bad = Path(directory) / "bad.json"
            bad.write_text(json.dumps(no_ip), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "required network settings"):
                load_profile(str(bad), "cyber_controller")
            dp = {k: v for k, v in base.items() if k != "restart_wizard"}
            dp.update(deployment="defensepro",
                      readback_commands=[{"command": "show", "checks": {"ip": "{ip}"}}])
            dp_path = Path(directory) / "dp.json"
            dp_path.write_text(json.dumps(dp), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "required network settings"):
                load_profile(str(dp_path), "defensepro")

    def test_stale_correct_table_cannot_hide_wrong_active_values(self):
        current = IP_OUTPUT.replace("192.168.1.229", "192.168.1.230")
        self.reader.read.side_effect = [PROMPT, IP_OUTPUT + "\n" + current]
        with self.assertRaisesRegex(RuntimeError, "match ip"):
            verify_network(self.page, self.canvas, self.reader, self.profile, VALUES, logging.getLogger("test"))

    def test_preapply_table_and_prompt_do_not_count_as_readback(self):
        self.reader.read.side_effect = [PROMPT, "IP Address 192.168.1.229\n" + PROMPT]
        with self.assertRaisesRegex(RuntimeError, "command echo"):
            verify_network(self.page, self.canvas, self.reader, self.profile, VALUES, logging.getLogger("test"))

    def test_apply_checks_values_before_sending_yes(self):
        apply = next(step for step in self.profile["steps"] if step["id"] == "apply_settings")
        self.reader.read.return_value = "IP Address 192.168.1.230\nApply these settings? [y/N]"
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(RuntimeError, "match ip"):
            run_steps(self.page, self.canvas, self.reader, {**self.profile, "steps": [apply]}, VALUES, Path(directory), logging.getLogger("test"))
        self.page.keyboard.press.assert_not_called()

    def test_review_failure_does_not_discard_or_restart(self):
        self.reader.read.return_value = "IP Address 192.168.1.230\nApply these settings? [y/N]"
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(RuntimeError, "review failed.*match ip.*preserved"):
            run_configuration(self.page, self.canvas, self.reader, self.profile, VALUES, Path(directory),
                              logging.getLogger("test"), "restart_configuration")
        self.page.keyboard.type.assert_not_called()
        self.page.keyboard.press.assert_not_called()
        self.assertEqual(self.reader.read.call_count, 2)

    def test_timeout_after_yes_never_replays_apply(self):
        review = "\n".join(["IP Address 192.168.1.229", "Netmask/Prefix 255.255.255.0",
                            "Gateway 192.168.1.132", "Primary DNS Server 10.220.20.7",
                            "Secondary DNS Server 10.220.20.8", "Management Interface G1",
                            "Apply these settings? [y/N]"])
        with patch("console_profile.wait_for_prompt", side_effect=[review, TimeoutError("test")]) as wait:
            with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(RuntimeError, "y was sent once.*replay is disabled"):
                run_configuration(self.page, self.canvas, self.reader, self.profile, VALUES,
                                  Path(directory), logging.getLogger("test"), "apply_settings")
        self.assertEqual(wait.call_count, 2)
        self.page.keyboard.type.assert_called_once_with("y", delay=90)
        self.page.keyboard.press.assert_called_once_with("Enter")

    def test_retry_at_review_saves_without_discard(self):
        review = "\n".join(["IP Address 192.168.1.229", "Netmask/Pref ix 255.255.255.0",
                            "Gateway 192.168.1.132", "Primary DNS Server 10.220.20.7",
                            "Secondary DNS Server 10.220.20.8", "Management Interface G1",
                            "Apply these settings? [y/N]"])
        acknowledgement = "\n".join(name + " ok" for name in
                                    ("IP", "Routes", "Primary DNS", "Secondary DNS", "Management", "Docker subnet"))
        root_password = "Do you want to change the root user password? [y/N]:"
        root_ssh = "Do you want to disable ssh login for root user account (recommended)? [Y/n]:"
        ntp = "Enable and configure the NTP service? (Y/n)"
        self.reader.read.side_effect = [review, review, acknowledgement + "\n" + root_password,
                                     root_password, root_ssh, root_ssh, ntp, ntp, PROMPT,
                                     PROMPT, IP_OUTPUT]
        with tempfile.TemporaryDirectory() as directory:
            run_configuration(self.page, self.canvas, self.reader, self.profile, VALUES,
                              Path(directory), logging.getLogger("test"), "restart_configuration")
        sent = [call.args[0] for call in self.page.keyboard.type.call_args_list]
        self.assertEqual(sent, ["y", "n", "n", "n", "net ip get"])

    def test_verify_only_does_not_run_setup(self):
        self.reader.read.side_effect = [PROMPT, IP_OUTPUT]
        run_steps(self.page, self.canvas, self.reader, self.profile, VALUES, Path("unused"), logging.getLogger("test"), "verify_network")
        self.assertEqual([call.args[0] for call in self.page.keyboard.type.call_args_list], ["net ip get"])

    def test_automatic_resume_at_ssh_sends_only_remaining_answers_and_readbacks(self):
        ssh = "Do you want to disable ssh login for root user account (recommended)? [Y/n]:"
        ntp = "Enable and configure the NTP service? (Y/n)"
        self.reader.read.side_effect = [ssh, ssh, ntp, ntp, PROMPT, PROMPT, IP_OUTPUT]
        with tempfile.TemporaryDirectory() as directory:
            run_configuration(self.page, self.canvas, self.reader, self.profile, VALUES,
                              Path(directory), logging.getLogger("test"))
        self.assertEqual([call.args[0] for call in self.page.keyboard.type.call_args_list],
                         ["n", "n", "net ip get"])

    def test_automatic_resume_at_cli_only_reads_active_values(self):
        self.reader.read.side_effect = [PROMPT, PROMPT, IP_OUTPUT]
        with tempfile.TemporaryDirectory() as directory:
            run_configuration(self.page, self.canvas, self.reader, self.profile, VALUES,
                              Path(directory), logging.getLogger("test"))
        self.assertEqual([call.args[0] for call in self.page.keyboard.type.call_args_list], ["net ip get"])

    def test_postsave_timeout_recovers_forward_without_repeating_password_answer(self):
        password = "Do you want to change the root user password? [y/N]:"
        ssh = "Do you want to disable ssh login for root user account (recommended)? [Y/n]:"
        ntp = "Enable and configure the NTP service? (Y/n)"
        self.reader.read.return_value = ssh
        with patch("console_profile.wait_for_prompt", side_effect=[password, TimeoutError("OCR"), ssh, ntp, ntp, PROMPT]), patch("console_profile.verify_network") as readback:
            with tempfile.TemporaryDirectory() as directory:
                run_configuration(self.page, self.canvas, self.reader, self.profile, VALUES,
                                  Path(directory), logging.getLogger("test"), "keep_root_password")
        self.assertEqual([call.args[0] for call in self.page.keyboard.type.call_args_list], ["n", "n", "n"])
        readback.assert_called_once()

    def test_postsave_recovery_never_returns_to_apply_or_repeats_answer(self):
        password = "Do you want to change the root user password? [y/N]:"
        for active in (password, "Apply these settings? [y/N]", "cyber-controller-server login:"):
            with self.subTest(active=active):
                self.page.reset_mock()
                self.reader.read.return_value = active
                with patch("console_profile.wait_for_prompt", side_effect=[password, TimeoutError("OCR")]):
                    with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(RuntimeError, "repeat an earlier response"):
                        run_configuration(self.page, self.canvas, self.reader, self.profile, VALUES,
                                          Path(directory), logging.getLogger("test"), "keep_root_password")
                self.page.keyboard.type.assert_called_once_with("n", delay=90)
                self.page.keyboard.press.assert_called_once_with("Enter")

    def test_apply_sends_yes_once_then_requires_save_acknowledgements(self):
        apply = next(step for step in self.profile["steps"] if step["id"] == "apply_settings")
        review = "\n".join(["IP Address 192.168.1.229", "Netmask/Prefix 255.255.255.0",
                            "Gateway 192.168.1.132", "Primary DNS Server 10.220.20.7",
                            "Secondary DNS Server 10.220.20.8", "Management Interface G1",
                            "Apply these settings? [y/N]"])
        question = "Do you want to change the root user password? [y/N]:"
        for saved in (False, True):
            with self.subTest(saved=saved), tempfile.TemporaryDirectory() as directory:
                self.page.reset_mock()
                acknowledgement = "\n".join(name + " ok" for name in ("IP", "Routes", "Primary DNS", "Secondary DNS", "Management", "Docker subnet")) if saved else "Settings not saved"
                self.reader.read.side_effect = [review, acknowledgement + "\n" + question, PROMPT, IP_OUTPUT]
                profile = {**self.profile, "steps": [apply]}
                if saved:
                    run_steps(self.page, self.canvas, self.reader, profile, VALUES, Path(directory), logging.getLogger("test"))
                else:
                    with self.assertRaisesRegex(RuntimeError, "save acknowledgement"):
                        run_steps(self.page, self.canvas, self.reader, profile, VALUES, Path(directory), logging.getLogger("test"))
                sent = [call.args[0] for call in self.page.keyboard.type.call_args_list]
                self.assertEqual(sent.count("y"), 1)
                if not saved:
                    self.assertEqual(sent, ["y"])
import unittest
from unittest.mock import MagicMock, call

from console_profile import type_console_response


class ConsoleKeyboardTests(unittest.TestCase):
    def test_uppercase_interface_uses_shift(self):
        keyboard = MagicMock()
        wait = MagicMock()
        type_console_response(keyboard, "G1", wait)
        self.assertEqual(keyboard.mock_calls, [call.press("Shift+KeyG", delay=90),
                                               call.type("1", delay=90)])
        wait.assert_called_once_with(120)

    def test_mixed_case_order_is_preserved(self):
        keyboard = MagicMock()
        wait = MagicMock()
        type_console_response(keyboard, "abCD12", wait)
        self.assertEqual(keyboard.mock_calls, [call.type("a", delay=90),
                                               call.type("b", delay=90),
                                               call.press("Shift+KeyC", delay=90),
                                               call.press("Shift+KeyD", delay=90),
                                               call.type("1", delay=90),
                                               call.type("2", delay=90)])
        self.assertEqual(wait.call_args_list, [call(120)] * 5)

    def test_defensepro_license_is_sent_in_order_with_inter_key_pauses(self):
        keyboard, wait = MagicMock(), MagicMock()
        license_key = "DefensePro-ESSENTIAL-rrWilxTr"
        type_console_response(keyboard, license_key, wait)

        sent = []
        for call_args in keyboard.mock_calls:
            if call_args[0] == "press":
                sent.append(call_args.args[0][-1])
            else:
                sent.append(call_args.args[0])
        self.assertEqual("".join(sent), license_key)
        self.assertEqual(wait.call_count, len(license_key) - 1)

    def test_ipv4_typing_is_unchanged(self):
        keyboard = MagicMock()
        wait = MagicMock()
        type_console_response(keyboard, "192.0.2.10", wait)
        self.assertEqual([item.args[0] for item in keyboard.type.call_args_list], list("192.0.2.10"))
        keyboard.press.assert_not_called()
        self.assertEqual(wait.call_count, len("192.0.2.10") - 1)

    def test_empty_response_sends_no_text(self):
        keyboard = MagicMock()
        type_console_response(keyboard, "")
        self.assertEqual(keyboard.mock_calls, [])


if __name__ == "__main__":
    unittest.main()
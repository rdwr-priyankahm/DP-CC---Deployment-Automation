import os
import unittest
from unittest.mock import patch

import notifications


SMTP_ENV = {"NOTIFY_BACKEND": "smtp_local", "SMTP_SENDER": "VinsS@radware.com",
            "SMTP_PORT": "25", "NOTIFY_ALLOWED_DOMAINS": "radware.com"}
PAYLOAD = {"message": {"subject": "Configuration verified",
                       "body": {"content": "VM: test-vm\nManagement IP: 192.0.2.10"},
                       "toRecipients": [{"emailAddress": {"address": "ignored@outside.test"}}]}}


class LocalSmtpTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, SMTP_ENV, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def test_sends_with_context_manager_without_graph_credentials(self):
        with patch.object(notifications, "SMTP") as factory, patch.object(notifications, "mail_account") as graph:
            connection = factory.return_value.__enter__.return_value
            connection.send_message.return_value = {}
            notifications.send_notification("recipient@radware.com", PAYLOAD)
            factory.assert_called_once_with(host="127.0.0.1", port=25, local_hostname="localhost", timeout=10)
            message = connection.send_message.call_args.args[0]
            self.assertEqual(message["From"], "VinsS@radware.com")
            self.assertEqual(message["To"], "recipient@radware.com")
            self.assertEqual(message.get_content_type(), "text/plain")
            self.assertIn("test-vm", message.get_content())
            self.assertNotIn("outside.test", str(message))
            self.assertEqual(connection.send_message.call_args.kwargs["to_addrs"], ["recipient@radware.com"])
            factory.return_value.__exit__.assert_called_once()
            graph.assert_not_called()

    def test_blank_recipient_does_not_connect_or_require_config(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(notifications, "SMTP") as factory:
            notifications.send_notification("", {})
            factory.assert_not_called()

    def test_rejects_external_multiple_and_header_injection_before_connect(self):
        with patch.object(notifications, "SMTP") as factory:
            for recipient in ("user@outside.test", "user@sub.radware.com", "a@radware.com,b@radware.com", "a@radware.com\r\nBcc:b@radware.com"):
                with self.subTest(recipient=recipient), self.assertRaises(notifications.NotificationError):
                    notifications.send_notification(recipient, PAYLOAD)
            factory.assert_not_called()

    def test_refused_connection_is_actionable_without_retry(self):
        with patch.object(notifications, "SMTP", side_effect=ConnectionRefusedError("private-response")) as factory:
            with self.assertRaisesRegex(notifications.NotificationError, "No relay is accepting") as error:
                notifications.send_notification("user@radware.com", PAYLOAD)
            self.assertNotIn("private-response", str(error.exception))
            factory.assert_called_once()

    def test_refused_recipient_and_uncertain_send_are_not_retried(self):
        for failure in ({"user@radware.com": (550, b"private-response")}, OSError("private-response")):
            with self.subTest(failure=type(failure).__name__), patch.object(notifications, "SMTP") as factory:
                connection = factory.return_value.__enter__.return_value
                if isinstance(failure, Exception):
                    connection.send_message.side_effect = failure
                else:
                    connection.send_message.return_value = failure
                with self.assertRaises(notifications.NotificationError) as error:
                    notifications.send_notification("user@radware.com", PAYLOAD)
                self.assertNotIn("private-response", str(error.exception))
                connection.send_message.assert_called_once()

    def test_invalid_configuration_stops_before_connect(self):
        for override in ({"SMTP_PORT": "0"}, {"SMTP_PORT": "invalid"}, {"SMTP_SENDER": ""},
                         {"NOTIFY_ALLOWED_DOMAINS": ""}, {"NOTIFY_BACKEND": "unknown"}):
            with patch.dict(os.environ, override), patch.object(notifications, "SMTP") as factory:
                with self.assertRaises(notifications.NotificationError):
                    notifications.send_notification("user@radware.com", PAYLOAD)
                factory.assert_not_called()
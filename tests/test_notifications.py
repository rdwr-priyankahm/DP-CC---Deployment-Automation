import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import notifications


MAIL_ENV = {"NOTIFY_BACKEND": "o365", "M365_TENANT_ID": "11111111-1111-1111-1111-111111111111",
            "M365_CLIENT_ID": "22222222-2222-2222-2222-222222222222",
            "M365_SENDER": "automation@example.com",
            "NOTIFY_ALLOWED_DOMAINS": "example.com"}


class NotificationTests(unittest.TestCase):
    def test_blank_recipient_needs_no_configuration(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(notifications.validate_recipient(" "), "")
            with self.assertRaises(notifications.NotificationError):
                notifications.validate_recipient("user@example.com")

    def test_rejects_multiple_external_and_header_injection(self):
        with patch.dict(os.environ, MAIL_ENV):
            self.assertEqual(notifications.validate_recipient("user@example.com"), "user@example.com")
            for value in ("a@example.com,b@example.com", "a@outside.test", "a@example.com\r\nBcc:b@example.com", "A <a@example.com>"):
                with self.subTest(value=value), self.assertRaises(notifications.NotificationError):
                    notifications.validate_recipient(value)

    def test_payload_omits_secrets_logs_and_raw_errors(self):
        job = SimpleNamespace(status="provision_failed", id="test-job", finished_at=datetime.now(),
                              notification_email="user@example.com", product={"label": "Cyber Controller"},
                              cfg=SimpleNamespace(vm_name="test-vm", host="esxi.test", password="password-secret"),
                              error="error-secret", lines=["log-secret"],
                              settings={"settings": {"ip": "192.0.2.10", "license_key": "license-secret"}})
        payload = notifications.notification_payload(job)
        self.assertIn("not confirmed applied", str(payload))
        for secret in ("password-secret", "error-secret", "log-secret", "license-secret"):
            self.assertNotIn(secret, str(payload))

    def test_graph_acceptance_uses_tls_timeouts_and_no_redirects(self):
        with patch.dict(os.environ, {**MAIL_ENV, "LOCALAPPDATA": "unused"}), patch.object(notifications, "Account") as factory, patch.object(notifications, "ProtectedTokenBackend"):
            account = factory.return_value
            account.con.post.return_value = MagicMock(status_code=202)
            notifications.send_notification("user@example.com", {"message": {"subject": "test", "body": {"contentType": "Text", "content": "test"}}})
            self.assertEqual(factory.call_args.args, (MAIL_ENV["M365_CLIENT_ID"],))
            self.assertEqual(factory.call_args.kwargs["auth_flow_type"], "public")
            self.assertEqual(factory.call_args.kwargs["username"], MAIL_ENV["M365_SENDER"])
            self.assertEqual(factory.call_args.kwargs["timeout"], (5, 20))
            self.assertTrue(factory.call_args.kwargs["verify_ssl"])
            self.assertEqual(factory.call_args.kwargs["request_retries"], 0)
            account.con.post.assert_called_once()
            self.assertEqual(account.con.post.call_args.args[0], "https://graph.microsoft.com/v1.0/me/sendMail")
            self.assertFalse(account.con.post.call_args.kwargs["allow_redirects"])
            account.authenticate.assert_not_called()

    def test_graph_error_does_not_expose_response_or_retry(self):
        with patch.dict(os.environ, MAIL_ENV), patch.object(notifications, "mail_account") as factory:
            account = factory.return_value
            account.con.post.side_effect = RuntimeError("private-token")
            with self.assertRaises(notifications.NotificationError) as error:
                notifications.send_notification("user@example.com", {"message": {"subject": "test", "body": {}}})
            self.assertNotIn("private-token", str(error.exception))
            account.con.post.assert_called_once()

    def test_blank_send_never_loads_account(self):
        with patch.object(notifications, "mail_account") as factory:
            notifications.send_notification("", {})
            factory.assert_not_called()

    def test_missing_authorization_never_prompts_or_sends(self):
        with patch.dict(os.environ, MAIL_ENV), patch.object(notifications, "mail_account") as factory:
            factory.return_value.is_authenticated = False
            with self.assertRaisesRegex(notifications.NotificationError, "not authorized"):
                notifications.send_notification("user@example.com", {})
            factory.return_value.authenticate.assert_not_called()
            factory.return_value.con.post.assert_not_called()

    def test_authorization_rejects_wrong_account_before_save(self):
        with patch.dict(os.environ, MAIL_ENV), patch.object(notifications, "mail_account") as factory:
            account = factory.return_value
            account.get_authorization_url.return_value = ("https://example.test", {})
            account.username = "wrong@example.com"
            with self.assertRaisesRegex(notifications.NotificationError, "does not match"):
                notifications.authorize_mail(lambda url: "local-response")
            account.request_token.assert_called_once_with("local-response", flow={}, store_token=False)
            account.con.token_backend.save_token.assert_not_called()

    def test_authorization_saves_without_sending(self):
        with patch.dict(os.environ, MAIL_ENV), patch.object(notifications, "mail_account") as factory:
            account = factory.return_value
            account.get_authorization_url.return_value = ("https://example.test", {})
            account.username = MAIL_ENV["M365_SENDER"]
            notifications.authorize_mail(lambda url: "local-response")
            account.con.token_backend.save_token.assert_called_once_with(force=True)
            account.con.post.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI cache")
    def test_protected_cache_roundtrip_and_missing_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mail" / "token.bin"
            backend = notifications.ProtectedTokenBackend(path)
            self.assertFalse(backend.load_token())
            backend._cache = {"test": "dummy-token-not-a-credential"}
            self.assertTrue(backend.save_token(force=True))
            self.assertNotIn(b"dummy-token-not-a-credential", path.read_bytes())
            restored = notifications.ProtectedTokenBackend(path)
            self.assertTrue(restored.load_token())
            self.assertEqual(restored._cache, backend._cache)


if __name__ == "__main__":
    unittest.main()
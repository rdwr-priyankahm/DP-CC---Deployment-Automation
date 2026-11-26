import logging
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import app as web
from console_setup import ConsoleResult
from deployer import DeployConfig
from postconfig import ApplianceSettings
from test_notifications import MAIL_ENV


class NotificationJobTests(unittest.TestCase):
    def setUp(self):
        self.job = web.Job(DeployConfig("esxi.test", "root", "test-secret", Path("unused"), "vm", deployment="cyber_controller"))
        self.job.notification_email = "user@example.com"

    def test_only_verified_success_and_failure_generate_events(self):
        for status in ("pending", "running", "succeeded", "awaiting_settings", "provisioning", "stored"):
            self.job.status = status
            self.assertIsNone(web._prepare_notification(self.job))
        for status in ("failed", "provision_failed", "provisioned", "cancelled"):
            self.job.status = status
            self.job.finished_at = datetime.now()
            self.assertIsNotNone(web._prepare_notification(self.job))
            self.assertIsNone(web._prepare_notification(self.job))

    def test_blank_email_never_sends(self):
        self.job.notification_email = ""
        self.job.status = "failed"
        with patch.object(web.notifications, "send_notification") as send:
            web._deliver_notification(self.job, web._prepare_notification(self.job))
            send.assert_not_called()

    def test_mail_failure_does_not_change_success_or_expose_error(self):
        self.job.status = "provisioned"
        self.job.finished_at = datetime.now()
        with patch.object(web.notifications, "send_notification", side_effect=RuntimeError("secret-token")):
            web._deliver_notification(self.job, web._prepare_notification(self.job))
        self.assertEqual(self.job.status, "provisioned")
        self.assertEqual(self.job.notification_status, "failed")
        self.assertNotIn("secret-token", str(self.job.lines))

    def test_payload_failure_preserves_job_outcome_and_does_not_retry(self):
        self.job.status = "provisioned"
        self.job.finished_at = datetime.now()
        with patch.object(web.notifications, "notification_payload", side_effect=ValueError("private-value")) as build:
            self.assertIsNone(web._prepare_notification(self.job))
            self.assertIsNone(web._prepare_notification(self.job))
            build.assert_called_once()
        self.assertEqual(self.job.status, "provisioned")
        self.assertEqual(self.job.notification_status, "failed")
        self.assertNotIn("private-value", str(self.job.lines))

    def test_local_relay_refusal_is_visible_without_changing_job_outcome(self):
        self.job.status = "provisioned"
        self.job.finished_at = datetime.now()
        self.job.notification_email = "user@radware.com"
        environment = {"NOTIFY_BACKEND": "smtp_local", "SMTP_SENDER": "VinsS@radware.com",
                       "SMTP_PORT": "25", "NOTIFY_ALLOWED_DOMAINS": "radware.com"}
        with patch.dict(os.environ, environment, clear=True), patch.object(web.notifications, "SMTP", side_effect=ConnectionRefusedError("private-response")) as factory:
            web._deliver_notification(self.job, web._prepare_notification(self.job))
            factory.assert_called_once()
        self.assertEqual(self.job.status, "provisioned")
        self.assertEqual(self.job.notification_status, "failed")
        self.assertIn("No relay is accepting connections", str(self.job.lines))
        self.assertNotIn("private-response", str(self.job.lines))

    def test_deployment_success_is_silent_failure_sends(self):
        for failure in (False, True):
            with self.subTest(failure=failure), patch.object(web, "_logger_for", return_value=logging.getLogger("mail-test")), patch.object(web, "_check_resources_or_wait"), patch.object(web, "deploy", side_effect=RuntimeError("test") if failure else None), patch.object(web.notifications, "send_notification") as send:
                web._run_job(self.job)
                self.assertEqual(send.call_count, int(failure))

    def test_console_success_and_failure_notify(self):
        for ok in (True, False):
            with self.subTest(ok=ok), tempfile.TemporaryDirectory() as directory, patch("deployer.ARTIFACT_ROOT", Path(directory)), patch("console_setup.run_console_setup", return_value=ConsoleResult(ok, "test")), patch.object(web.notifications, "send_notification") as send:
                web._run_console_job(self.job, ApplianceSettings("192.0.2.10", 24, "192.0.2.1"))
                send.assert_called_once()
                self.assertEqual(self.job.notification_status, "accepted")

    def test_optional_form_validation_and_preservation(self):
        with patch.dict(os.environ, MAIL_ENV), patch.object(web, "JOBS", {}):
            client = web.app.test_client()
            self.assertIn(b'Notification email (optional)', client.get('/').data)
            with client.session_transaction() as state:
                token = state['csrf_token']
            form = dict(csrf_token=token, host="esxi.test", username="root", vm_name="existing",
                        deployment="cyber_controller", confirm_existing="on", notification_email="user@example.com")
            response = client.post('/configure', data=form)
            self.assertEqual(response.status_code, 302)
            self.assertIn(b'user@example.com', client.get(response.location).data)
            response = client.post('/configure', data={**form, 'notification_email': 'user@outside.test'})
            self.assertEqual(response.status_code, 400)


if __name__ == '__main__':
    unittest.main()
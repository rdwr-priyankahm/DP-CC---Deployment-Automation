import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app as web
from deployer import DeployConfig
from postconfig import ApplianceSettings
from console_setup import ConsoleResult


class JobTests(unittest.TestCase):
    def setUp(self):
        self.job = web.Job(DeployConfig("example.invalid", "test", "test-only", Path("unused.ova"), "test-vm", deployment="cyber_controller"))
        self.client = web.app.test_client()
        web.JOBS[self.job.id] = self.job

    def tearDown(self):
        web.JOBS.pop(self.job.id, None)

    def test_deployment_clears_credentials(self):
        with patch.object(web, "_logger_for", return_value=logging.getLogger("test")), patch.object(web, "_check_resources_or_wait"), patch.object(web, "deploy"):
            web._run_job(self.job)
        self.assertEqual(self.job.status, "succeeded")
        self.assertEqual(self.job.cfg.password, "")

    def test_log_cursor_survives_eviction(self):
        with patch.object(web, "MAX_LOG_LINES", 2):
            for message in ("one", "two", "three"):
                self.job.append("INFO", message)
        self.assertEqual(self.job.log_index, 3)
        self.assertEqual([line["msg"] for line in self.job.lines_after(2)], ["three"])

    def test_csrf_required(self):
        response = self.client.post(f"/jobs/{self.job.id}/settings")
        self.assertEqual(response.status_code, 400)

    def test_fresh_credentials_and_retry(self):
        self.job.status = "provision_failed"
        self.job.cfg.password = ""
        self.client.get("/")
        with self.client.session_transaction() as state:
            token = state["csrf_token"]
        data = dict(csrf_token=token, ip="192.0.2.10", prefix="24", gateway="192.0.2.1", dns1="192.0.2.2", dns2="192.0.2.3", interface="G1", license="test-license", esxi_password="fresh-test", appliance_password="guest-test", confirm_retry="on")
        self.job.cfg.console_profile = "reviewed-test.json"
        with patch.object(web, "load_profile", return_value={"steps": [{"id": "netmask"}], "restart_wizard": {"first_step": "management_ip"}}), patch.object(web.postconfig, "save", return_value={}), patch.object(web.threading, "Thread") as thread:
            response = self.client.post(f"/jobs/{self.job.id}/settings", data=data)
            self.assertEqual(response.status_code, 302)
            self.assertEqual(self.job.cfg.password, "fresh-test")
            self.assertEqual(self.job.status, "provisioning")
            self.assertEqual(self.job.cfg.console_start_step, "restart_configuration")
            self.assertIn("Automatic configuration resume selected", self.job.lines[-1]["msg"])
            self.assertIsNone(self.job.finished_at)
            thread.return_value.start.assert_called_once()
            self.client.post(f"/jobs/{self.job.id}/settings", data=data)
            thread.return_value.start.assert_called_once()

    def test_remote_access_denied_without_auth(self):
        with patch.dict(os.environ, {"APP_USERNAME": "", "APP_PASSWORD": ""}):
            response = self.client.get("/", environ_overrides={"REMOTE_ADDR": "192.0.2.50"})
        self.assertEqual(response.status_code, 403)

    def test_basic_auth_when_configured(self):
        with patch.dict(os.environ, {"APP_USERNAME": "operator", "APP_PASSWORD": "test-only"}):
            self.assertEqual(self.client.get("/").status_code, 401)
            self.assertEqual(self.client.get("/", auth=("operator", "test-only")).status_code, 200)

    def test_console_credentials_cleared_on_both_outcomes(self):
        for ok in (True, False):
            with self.subTest(ok=ok), tempfile.TemporaryDirectory() as directory:
                self.job.cfg.password = "test-host-secret"
                self.job.cfg.appliance_password = "test-guest-secret"
                settings = ApplianceSettings("192.0.2.10", 24, "192.0.2.1", license_key="test-license")
                with patch("deployer.ARTIFACT_ROOT", Path(directory)), patch("console_setup.run_console_setup", return_value=ConsoleResult(ok, "test result")):
                    web._run_console_job(self.job, settings)
                self.assertEqual(self.job.cfg.password, "")
                self.assertEqual(self.job.cfg.appliance_password, "")
                self.assertEqual(settings.license_key, "")
                self.assertEqual(self.job.status, "provisioned" if ok else "provision_failed")


if __name__ == "__main__":
    unittest.main()
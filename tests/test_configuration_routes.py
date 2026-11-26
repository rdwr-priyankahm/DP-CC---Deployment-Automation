import unittest
from unittest.mock import patch

import app as web


class ConfigurationRoutesTests(unittest.TestCase):
    def setUp(self):
        self.jobs = patch.object(web, "JOBS", {})
        self.jobs.start()
        self.addCleanup(self.jobs.stop)
        self.client = web.app.test_client()
        self.client.get("/")
        with self.client.session_transaction() as state:
            self.token = state["csrf_token"]
        self.form = dict(csrf_token=self.token, host="example.invalid", username="root",
                         vm_name="existing-vm", deployment="cyber_controller", confirm_existing="on")

    def test_both_products_skip_deployment_and_collect_settings(self):
        for deployment in ("cyber_controller", "defensepro"):
            with self.subTest(deployment=deployment), patch.object(web.threading, "Thread") as thread, patch.object(web, "deploy") as deploy:
                response = self.client.post("/configure", data={**self.form, "deployment": deployment})
                self.assertEqual(response.status_code, 302)
                job = list(web.JOBS.values())[-1]
                self.assertEqual(job.operation, "configuration")
                self.assertEqual(job.status, "awaiting_settings")
                self.assertEqual(job.cfg.password, "")
                page = self.client.get(response.location)
                self.assertEqual(page.status_code, 200)
                self.assertIn(b'name="appliance_password"', page.data)
                if deployment == "cyber_controller":
                    self.assertNotIn(b'name="license"', page.data)
                else:   # DefensePro types licenses at the console, optional for an existing VM
                    self.assertIn(b'name="license"', page.data)
                    self.assertIn(b'name="vcpu_license"', page.data)
                thread.assert_not_called()
                deploy.assert_not_called()

    def test_invalid_input_does_not_create_job(self):
        for override in ({"host": "https://host"}, {"host": "999.1.1.1"}, {"vm_name": ""},
                         {"username": ""}, {"deployment": "generic"}, {"confirm_existing": ""}):
            with self.subTest(override=override):
                response = self.client.post("/configure", data={**self.form, **override})
                self.assertEqual(response.status_code, 400)
                self.assertFalse(web.JOBS)

    def test_csrf_required(self):
        self.assertEqual(self.client.post("/configure", data={}).status_code, 400)

    def configuration_job(self, deployment="cyber_controller"):
        self.client.post("/configure", data={**self.form, "deployment": deployment})
        return list(web.JOBS.values())[-1]

    def settings_data(self):
        return dict(csrf_token=self.token, ip="192.0.2.10", prefix="24", gateway="192.0.2.1",
                    dns1="192.0.2.2", dns2="192.0.2.3", interface="G1", license="test-license",
                    esxi_password="test-host-secret", appliance_password="test-guest-secret",
                    appliance_username="operator", console_profile="reviewed-test.json", headless="on")

    def test_settings_start_only_console_worker_once(self):
        for deployment in ("cyber_controller", "defensepro"):
            with self.subTest(deployment=deployment):
                job = self.configuration_job(deployment)
                with patch.object(web, "load_profile", return_value={"steps": [{"id": "username"}]}), patch.object(web.postconfig, "save", return_value={}), patch.object(web.threading, "Thread") as thread, patch.object(web, "deploy") as deploy:
                    response = self.client.post(f"/jobs/{job.id}/settings", data=self.settings_data())
                    self.assertEqual(response.status_code, 302)
                    self.assertEqual(job.status, "provisioning")
                    self.assertEqual(thread.call_args.kwargs["target"], web._run_console_job)
                    self.assertEqual(job.cfg.console_profile, "reviewed-test.json")
                    self.assertFalse(job.cfg.allow_power_on)
                    self.client.post(f"/jobs/{job.id}/settings", data=self.settings_data())
                    thread.return_value.start.assert_called_once()
                    deploy.assert_not_called()

    def test_missing_or_disabled_profile_stops_before_saving(self):
        job = self.configuration_job()
        for profile in ("", "tests/fixtures/disabled-console.json", "nonexistent-profile.json"):
            with self.subTest(profile=profile), patch.object(web.postconfig, "save") as save, patch.object(web.threading, "Thread") as thread:
                response = self.client.post(f"/jobs/{job.id}/settings", data={**self.settings_data(), "console_profile": profile})
                self.assertEqual(response.status_code, 400)
                self.assertIn(b"192.0.2.10", response.data)
                self.assertNotIn(b"test-host-secret", response.data)
                self.assertNotIn(b"test-guest-secret", response.data)
                self.assertEqual(job.status, "awaiting_settings")
                self.assertEqual(job.cfg.password, "")
                save.assert_not_called()
                thread.assert_not_called()

    def test_invalid_start_step_blocks_worker(self):
        job = self.configuration_job()
        with patch.object(web, "load_profile", return_value={"steps": [{"id": "login"}]}), patch.object(web.threading, "Thread") as thread:
            response = self.client.post(f"/jobs/{job.id}/settings", data={**self.settings_data(), "start_step": "unknown"})
            self.assertEqual(response.status_code, 400)
            thread.assert_not_called()

    def test_failed_configuration_restarts_without_manual_step(self):
        job = self.configuration_job()
        job.status = "provision_failed"
        job.settings = {"settings": {"ip": "192.0.2.10", "prefix": 24}}
        response = self.client.get(f"/jobs/{job.id}/settings")
        self.assertIn(b"192.0.2.10", response.data)
        self.assertNotIn(b'name="confirm_retry"', response.data)
        self.assertNotIn(b'name="start_step"', response.data)
        with patch.object(web, "load_profile", return_value={"steps": [{"id": "username"}], "restart_wizard": {"first_step": "management_ip"}}), patch.object(web.postconfig, "save", return_value={}), patch.object(web.threading, "Thread") as thread:
            response = self.client.post(f"/jobs/{job.id}/settings", data=self.settings_data())
            self.assertEqual(response.status_code, 302)
            self.assertEqual(job.cfg.console_start_step, "restart_configuration")
            thread.return_value.start.assert_called_once()

    def test_worker_start_failure_allows_retry_and_clears_passwords(self):
        job = self.configuration_job()
        with patch.object(web, "load_profile", return_value={"steps": [{"id": "username"}]}), patch.object(web.postconfig, "save", return_value={}), patch.object(web.threading, "Thread") as thread:
            thread.return_value.start.side_effect = RuntimeError("test failure")
            response = self.client.post(f"/jobs/{job.id}/settings", data=self.settings_data())
            self.assertEqual(response.status_code, 302)
            self.assertEqual(job.status, "provision_failed")
            self.assertEqual(job.cfg.password, "")
            self.assertEqual(job.cfg.appliance_password, "")
            self.assertIn("Could not start", job.error)

    def test_failed_deployment_prefills_existing_vm_form(self):
        job = self.configuration_job()
        job.operation = "deployment"
        job.status = "failed"
        job.cfg.password = "not-for-html"
        response = self.client.get(f"/configure?source={job.id}")
        self.assertIn(b"existing-vm", response.data)
        self.assertIn(b"example.invalid", response.data)
        self.assertNotIn(b"not-for-html", response.data)

    def test_workflow_and_failure_links(self):
        self.assertIn(b"Configure existing VM", self.client.get("/").data)
        job = self.configuration_job()
        job.status = "provision_failed"
        job.settings = {"settings": {"ip": "192.0.2.10"}, "commands": []}
        for path in (f"/jobs/{job.id}", f"/jobs/{job.id}/summary"):
            self.assertIn(b"Configure existing VM", self.client.get(path).data)


if __name__ == "__main__":
    unittest.main()
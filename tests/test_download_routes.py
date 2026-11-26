import unittest
from pathlib import Path
from unittest.mock import patch

import app as web
from deployer import DeployConfig
from datastore_download import TransferError


class DownloadRoutesTests(unittest.TestCase):
    def setUp(self):
        self.client = web.app.test_client()
        with self.client.session_transaction() as session:
            session["csrf_token"] = "test-token"
        self.form = {"csrf_token": "test-token", "host": "esxi.test", "username": "root", "password": "test-secret",
                     "category": "release", "repository_path": "build/image.ova", "datastore": "datastore-1", "ova_source": "repository"}

    def test_repository_submission_cannot_deploy(self):
        with patch("app.deploy") as deploy:
            response = self.client.post("/deploy", data=self.form)
            self.assertEqual(response.status_code, 400)
            deploy.assert_not_called()

    def test_download_starts_only_transfer_worker(self):
        with patch("app.threading.Thread") as thread, patch("app.deploy") as deploy:
            response = self.client.post("/downloads", data=self.form)
            self.assertEqual(response.status_code, 302)
            self.assertIs(thread.call_args.kwargs["target"], web._run_download_job)
            job = thread.call_args.kwargs["args"][0]
            self.assertEqual(job.operation, "download")
            job.cfg.password = ""
            deploy.assert_not_called()
            self.assertEqual(self.client.get(response.location).status_code, 200)
            web.JOBS.pop(job.id)

    def test_worker_clears_password_on_failure(self):
        job = web.Job(DeployConfig("esxi.test", "root", "secret", Path(""), "image.ova"))
        with patch("app._logger_for"), patch("app.download_to_datastore", side_effect=TransferError("failed secret")):
            web._run_download_job(job, "release", "image.ova", "datastore-1")
        self.assertEqual(job.cfg.password, "")
        self.assertEqual(job.status, "download_failed")
        self.assertNotIn("secret", job.error)

    def test_csrf_required_and_datastore_paths_not_exposed(self):
        self.assertEqual(self.client.post("/downloads").status_code, 400)
        with patch("app.fetch_host_datastores", return_value=[{"id": "ds1", "name": "DS", "free_bytes": 123, "path": "/vmfs/volumes/internal"}]):
            response = self.client.post("/api/datastores", data=self.form)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("path", response.json["datastores"][0])


if __name__ == "__main__":
    unittest.main()
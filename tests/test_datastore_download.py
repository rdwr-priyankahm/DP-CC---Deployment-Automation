import logging
import unittest
from pathlib import Path
from unittest.mock import patch

import paramiko

from artifact_repository import Artifact
from datastore_download import TransferError, download_to_datastore, transfer_script
from deployer import DeployConfig


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.cfg = DeployConfig("esxi.test", "root", "test-only", Path(""), "download")
        self.artifact = Artifact("test image.ova", "http://10.229.10.191:8082/artifactory/repo/OVA/release/test%20image.ova", 1024, "a" * 64, "sha256")
        self.store = {"id": "datastore-1", "name": "DS1", "path": "/vmfs/volumes/abc-123", "free_bytes": 1024 ** 3}

    def test_script_uses_partial_checksum_timeout_and_unique_target(self):
        script = transfer_script(self.artifact, "/vmfs/volumes/abc/ova-images", "unique.ova", "wget", 7200)
        for text in ("timeout 7200 wget", "unique.ova.part", "sha256sum", "exit 24", "exit 25", "trap", "mv ", "OVA_TRANSFER_VERIFIED"):
            self.assertIn(text, script)

    def test_no_download_when_connectivity_fails(self):
        with patch("datastore_download.selected_artifact", return_value=self.artifact), patch("datastore_download.fetch_host_datastores", return_value=[self.store]), patch("paramiko.SSHClient") as client, patch("datastore_download.remote_command", side_effect=[(0, "OVA_TOOL_WGET\n"), (0, ""), (1, "unreachable")]) as remote:
            with self.assertRaisesRegex(TransferError, "cannot access"):
                download_to_datastore(self.cfg, "release", "image.ova", "datastore-1", logging.getLogger("test"))
            self.assertEqual(remote.call_count, 3)
            self.assertIn("--spider", remote.call_args.args[1])
            client.return_value.close.assert_called_once()

    def test_verified_transfer_returns_receipt(self):
        with patch("datastore_download.selected_artifact", return_value=self.artifact), patch("datastore_download.fetch_host_datastores", return_value=[self.store]), patch("paramiko.SSHClient"), patch("datastore_download.remote_command", side_effect=[(0, "OVA_TOOL_CURL\n"), (0, ""), (0, ""), (0, "OVA_TRANSFER_VERIFIED\n")]):
            result = download_to_datastore(self.cfg, "release", "image.ova", "datastore-1", logging.getLogger("test"))
        self.assertTrue(result["path"].startswith("/vmfs/volumes/abc-123/ova-images/test_image_"))
        self.assertEqual(result["checksum"], "a" * 64)

    def test_capacity_failure_precedes_ssh(self):
        with patch("datastore_download.selected_artifact", return_value=self.artifact), patch("datastore_download.fetch_host_datastores", return_value=[self.store | {"free_bytes": 0}]), patch("paramiko.SSHClient") as client:
            with self.assertRaisesRegex(TransferError, "free space"):
                download_to_datastore(self.cfg, "release", "image.ova", "datastore-1", logging.getLogger("test"))
            client.assert_not_called()

    def test_stale_datastore_rejected(self):
        with patch("datastore_download.selected_artifact", return_value=self.artifact), patch("datastore_download.fetch_host_datastores", return_value=[]), patch("paramiko.SSHClient") as client:
            with self.assertRaisesRegex(TransferError, "no longer accessible"):
                download_to_datastore(self.cfg, "release", "image.ova", "datastore-1", logging.getLogger("test"))
            client.assert_not_called()

    def test_unknown_host_key_is_rejected_before_commands(self):
        with patch("datastore_download.selected_artifact", return_value=self.artifact), patch("datastore_download.fetch_host_datastores", return_value=[self.store]), patch("paramiko.SSHClient") as client, patch("datastore_download.remote_command") as remote:
            client.return_value.connect.side_effect = paramiko.SSHException("not found in known_hosts")
            with self.assertRaisesRegex(TransferError, "known_hosts"):
                download_to_datastore(self.cfg, "release", "image.ova", "datastore-1", logging.getLogger("test"))
            self.assertIsInstance(client.return_value.set_missing_host_key_policy.call_args.args[0], paramiko.RejectPolicy)
            remote.assert_not_called()

    def test_checksum_mismatch_cannot_return_receipt(self):
        with patch("datastore_download.selected_artifact", return_value=self.artifact), patch("datastore_download.fetch_host_datastores", return_value=[self.store]), patch("paramiko.SSHClient"), patch("datastore_download.remote_command", side_effect=[(0, "OVA_TOOL_CURL\n"), (0, ""), (0, ""), (25, "")]):
            with self.assertRaisesRegex(TransferError, "checksum mismatch"):
                download_to_datastore(self.cfg, "release", "image.ova", "datastore-1", logging.getLogger("test"))


if __name__ == "__main__":
    unittest.main()
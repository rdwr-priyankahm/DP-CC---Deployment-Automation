import io
import logging
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from deployer import DeployConfig, Deployer


class UploadTests(unittest.TestCase):
    def deployer(self):
        instance = Deployer(DeployConfig("host", "test", "test", Path("unused.ova"), "target-vm"), logging.getLogger("test"))
        instance.expected_uploads = 2
        instance.expected_disks = 2
        return instance

    def test_waits_for_all_target_disks(self):
        instance = self.deployer()
        page = MagicMock()
        rows = page.get_by_role.return_value.filter.return_value
        rows.all_inner_texts.side_effect = [
            ["Upload disk other-vm Completed successfully"],
            ["Upload disk target-vm disk1 Completed successfully", "Upload disk target-vm disk2 Running"],
            ["Upload disk target-vm disk1 Completed successfully", "Upload disk target-vm disk2 Completed successfully"],
        ]
        with patch("deployer.verify_deployed_vm", return_value="test-uuid") as verify:
            instance.wait_for_upload(page)
        self.assertEqual(page.wait_for_timeout.call_count, 2)
        verify.assert_called_once_with(instance.cfg, 2)

    def test_old_rows_do_not_complete_upload(self):
        instance = self.deployer()
        instance.expected_uploads = 1
        old = "Upload disk target-vm Completed successfully"
        instance.previous_upload_rows = {old}
        page = MagicMock()
        page.get_by_role.return_value.filter.return_value.all_inner_texts.return_value = [old]
        with patch("deployer.time.monotonic", side_effect=[0, 0, 9999]), patch("deployer.verify_deployed_vm") as verify:
            with self.assertRaises(TimeoutError):
                instance.wait_for_upload(page)
            verify.assert_not_called()

    def test_inspects_descriptor_without_extraction(self):
        descriptor = b'<Envelope xmlns="http://schemas.dmtf.org/ovf/envelope/1" xmlns:ovf="http://schemas.dmtf.org/ovf/envelope/1"><DiskSection><Disk ovf:fileRef="disk1"/><Disk ovf:fileRef="disk2"/></DiskSection><VirtualSystem/></Envelope>'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "test.ova"
            with tarfile.open(path, "w") as archive:
                member = tarfile.TarInfo("test.ovf")
                member.size = len(descriptor)
                archive.addfile(member, io.BytesIO(descriptor))
            instance = self.deployer()
            instance.cfg.ova_path = path
            instance.inspect_ova()
            self.assertEqual(instance.expected_uploads, 2)
            self.assertEqual(instance.expected_disks, 2)


if __name__ == "__main__":
    unittest.main()
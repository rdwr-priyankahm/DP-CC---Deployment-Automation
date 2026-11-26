import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sample import download


class DownloadTests(unittest.TestCase):
    def test_partial_file_removed_on_failure(self):
        with tempfile.TemporaryDirectory() as directory, patch("sample.requests.get") as request:
            destination = Path(directory) / "appliance.ova"
            response = request.return_value.__enter__.return_value
            response.headers = {"content-length": "10"}
            response.iter_content.return_value = [b"short"]
            with self.assertRaises(ValueError):
                download("https://example.invalid/test.ova", destination)
            self.assertFalse(destination.exists())
            self.assertFalse(destination.with_name(destination.name + ".part").exists())

    def test_download_finalized_after_validation(self):
        with tempfile.TemporaryDirectory() as directory, patch("sample.requests.get") as request:
            destination = Path(directory) / "appliance.ova"
            response = request.return_value.__enter__.return_value
            response.headers = {"content-length": "3"}
            response.iter_content.return_value = [b"ova"]
            self.assertEqual(download("https://example.invalid/test.ova", destination).read_bytes(), b"ova")
            self.assertEqual(request.call_args.kwargs["timeout"], (15, 120))


if __name__ == "__main__":
    unittest.main()
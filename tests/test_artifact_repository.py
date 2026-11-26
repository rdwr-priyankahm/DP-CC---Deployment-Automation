import unittest
from unittest.mock import patch

from artifact_repository import RepositoryError, browse, repository_path, selected_artifact


class RepositoryTests(unittest.TestCase):
    def test_paths_are_confined(self):
        self.assertEqual(repository_path("custom_image", "3560"), "kvision-images-snapshot-local/OVA/custom_imgs/3560")
        for path in ("../secret", "/absolute", "a//b", "a/..", "a\\b", "%2e%2e", "a?url=x", "a\nfile"):
            with self.subTest(path=path), self.assertRaises(RepositoryError):
                repository_path("release", path)
        with self.assertRaises(RepositoryError):
            repository_path("unknown")

    def test_browse_filters_and_preserves_child_paths(self):
        with patch("artifact_repository.storage_info", return_value={"children": [
            {"uri": "/build2", "folder": True}, {"uri": "/CC build.ova", "folder": False},
            {"uri": "/notes.txt", "folder": False}]}):
            result = browse("dev", "10.15")
        self.assertEqual(result["folders"], [{"name": "build2", "path": "10.15/build2"}])
        self.assertEqual(result["files"], [{"name": "CC build.ova", "path": "10.15/CC build.ova"}])

    def test_download_url_is_built_not_trusted_from_metadata(self):
        with patch("artifact_repository.storage_info", return_value={"size": "123", "checksums": {"sha256": "a" * 64}, "downloadUri": "http://untrusted/secret"}):
            artifact = selected_artifact("release", "build/CC image.ova")
        self.assertIn("/OVA/release/build/CC%20image.ova", artifact.url)
        self.assertEqual(artifact.size, 123)
        self.assertEqual(artifact.algorithm, "sha256")

    def test_missing_checksum_rejected(self):
        with patch("artifact_repository.storage_info", return_value={"size": "123"}), self.assertRaises(RepositoryError):
            selected_artifact("release", "image.ova")

    def test_malformed_children_rejected(self):
        for child in (None, {"uri": "/../file", "folder": False}, {"uri": "/..", "folder": True}):
            with self.subTest(child=child), patch("artifact_repository.storage_info", return_value={"children": [child]}), self.assertRaises(RepositoryError):
                browse("dev")

    def test_anonymous_http_redirects_rejected(self):
        from artifact_repository import storage_info
        with patch("artifact_repository.requests.Session") as session:
            client = session.return_value.__enter__.return_value
            client.get.return_value.__enter__.return_value.status_code = 302
            with self.assertRaisesRegex(RepositoryError, "302"):
                storage_info("release")
            self.assertFalse(client.trust_env)
            self.assertFalse(client.get.call_args.kwargs["allow_redirects"])


if __name__ == "__main__":
    unittest.main()
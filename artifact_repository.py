import json
import re
from dataclasses import dataclass
from urllib.parse import quote

import requests


ARTIFACTORY_BASE = "http://10.229.10.191:8082/artifactory"
REPOSITORY = "kvision-images-snapshot-local"
CATEGORIES = {"dev": "dev", "release": "release", "custom_image": "custom_imgs"}


class RepositoryError(ValueError):
    pass


def repository_path(category, path=""):
    if category not in CATEGORIES:
        raise RepositoryError("Choose Dev, Release, or Custom_image.")
    if not isinstance(path, str) or len(path) > 2048:
        raise RepositoryError("Invalid repository path.")
    if path and any(not part or part in (".", "..") or any(ord(char) < 32 or ord(char) == 127 or char in "\\%?#" for char in part)
                    for part in path.split("/")):
        raise RepositoryError("Invalid repository path.")
    return f"{REPOSITORY}/OVA/{CATEGORIES[category]}" + (f"/{path}" if path else "")


def storage_info(category, path=""):
    url = f"{ARTIFACTORY_BASE}/api/storage/{quote(repository_path(category, path), safe='/')}"
    try:
        with requests.Session() as client:
            client.trust_env = False
            with client.get(url, timeout=(10, 30), allow_redirects=False, stream=True) as response:
                if response.status_code != 200:
                    raise RepositoryError(f"Artifactory storage API returned HTTP {response.status_code}.")
                chunks = bytearray()
                for chunk in response.iter_content(65536):
                    chunks.extend(chunk)
                    if len(chunks) > 4 * 1024 * 1024:
                        raise RepositoryError("Folder listing is too large. Choose a more specific folder.")
                data = json.loads(chunks)
        if not isinstance(data, dict):
            raise RepositoryError("Artifactory returned invalid metadata.")
        return data
    except (requests.RequestException, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise RepositoryError("Cannot read Artifactory metadata. Check connectivity and anonymous read access.") from exc


def browse(category, path=""):
    data = storage_info(category, path)
    if not isinstance(data.get("children"), list):
        raise RepositoryError("The selected repository path is not a folder.")
    folders, files = [], []
    for child in data["children"]:
        if not isinstance(child, dict):
            raise RepositoryError("Artifactory returned an invalid child entry.")
        uri = child.get("uri", "")
        if not isinstance(uri, str) or not uri.startswith("/"):
            raise RepositoryError("Artifactory returned an invalid child path.")
        name = uri[1:]
        if "/" in name or not name:
            raise RepositoryError("Artifactory returned a non-child path.")
        child_path = f"{path}/{name}" if path else name
        repository_path(category, child_path)
        if child.get("folder") is True:
            folders.append({"name": name, "path": child_path})
        elif child.get("folder") is False and name.lower().endswith(".ova"):
            files.append({"name": name, "path": child_path})
    return {"path": path, "folders": sorted(folders, key=lambda entry: entry["name"].casefold()),
            "files": sorted(files, key=lambda entry: entry["name"].casefold())}


@dataclass(frozen=True)
class Artifact:
    name: str
    url: str
    size: int
    checksum: str
    algorithm: str


def selected_artifact(category, path):
    resolved = repository_path(category, path)
    if not path.lower().endswith(".ova"):
        raise RepositoryError("Select an OVA file.")
    data = storage_info(category, path)
    if "children" in data:
        raise RepositoryError("Select a file, not a folder.")
    try:
        size = int(data["size"])
        if size <= 0:
            raise ValueError()
    except (KeyError, TypeError, ValueError) as exc:
        raise RepositoryError("OVA size is missing or invalid.") from exc
    checksums = data.get("checksums") or {}
    if not isinstance(checksums, dict):
        raise RepositoryError("Artifactory returned invalid checksums.")
    for algorithm, length in (("sha256", 64), ("sha1", 40)):
        digest = checksums.get(algorithm, "")
        if isinstance(digest, str) and re.fullmatch(f"[0-9a-fA-F]{{{length}}}", digest):
            return Artifact(path.rsplit("/", 1)[-1], f"{ARTIFACTORY_BASE}/{quote(resolved, safe='/')}", size, digest.lower(), algorithm)
    raise RepositoryError("Artifactory must supply a SHA-256 or SHA-1 checksum before transfer.")
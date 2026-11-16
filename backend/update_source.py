"""Pinned Gitea release source and Ed25519-authenticated release manifests."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import sys
import time
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
import httpx

from backend.tls import system_ssl_context
from backend.update_state import UpdateError, read_json, version_tuple

MAX_ARCHIVE = 512 * 1024 * 1024


def safe_name(value):
    return (isinstance(value, str) and bool(value) and "\\" not in value
            and not value.startswith("/") and all(p not in {"", ".", ".."} for p in value.split("/"))
            and str(PurePosixPath(value)) == value)


def verify_manifest(raw, signature, public_key):
    try:
        Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key, validate=True)).verify(
            base64.b64decode(signature, validate=True), raw)
        doc = json.loads(raw)
        version_tuple(doc["version"])
        valid = (
            doc["format"] == 1 and doc["updater_protocol"] == 1
            and re.fullmatch(r"[0-9a-f]{40}", doc["commit"])
            and re.fullmatch(r"[0-9a-f]{64}", doc["archive_sha256"])
            and type(doc["archive_size"]) is int and 0 < doc["archive_size"] <= MAX_ARCHIVE
            and doc["archive"] == f"auto-llm-{doc['version']}.tar.gz"
            and isinstance(doc["notes"], str) and len(doc["notes"]) <= 16000
            and isinstance(doc["files"], dict) and 0 < len(doc["files"]) <= 10000
            and all(safe_name(path) and re.fullmatch(r"[0-9a-f]{64}", digest)
                    and (path == "requirements.lock" or path.split("/")[0] in {"backend", "evals", "web", "wheels"})
                    for path, digest in doc["files"].items())
            and {"backend/main.py", "backend/version.py", "backend/migrations.py",
                 "web/dist/index.html", "requirements.lock"} <= doc["files"].keys()
            and isinstance(doc["schema_targets"], dict)
            and doc["python"] == f"{sys.version_info.major}.{sys.version_info.minor}"
            and doc["platform"] == sys.platform and doc["machine"] == platform.machine()
        )
        if not valid:
            raise ValueError
        return doc
    except Exception:
        raise UpdateError("manifest_invalid") from None


class ReleaseSource:
    def __init__(self, root: Path):
        config = read_json(root / ".deploy/update-config.json", {})
        try:
            repository = config["repository"].rstrip("/").removesuffix(".git")
            parts = urlsplit(repository)
            if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
                    or parts.query or parts.fragment
                    or not re.fullmatch(r"/[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", parts.path)):
                raise ValueError
            self.origin = f"https://{parts.netloc}"
            self.api = f"{self.origin}/api/v1/repos{parts.path}"
            self.public_key = config["public_key"]
            if len(base64.b64decode(self.public_key, validate=True)) != 32:
                raise ValueError
            self.headers = {"Accept": "application/json"}
            # Optional dedicated read-only release credential. Never business keys.
            if config.get("token_file"):
                path = Path(config["token_file"])
                if (not path.is_absolute() or path.is_symlink()
                        or path.stat().st_mode & 0o077 or path.stat().st_size >= 4096):
                    raise ValueError
                token = path.read_text().strip()
                if not token or "\n" in token or "\r" in token:
                    raise ValueError
                self.headers["Authorization"] = f"token {token}"
        except Exception:
            raise UpdateError("updater_not_configured") from None

    def _url(self, url):
        parts = urlsplit(url)
        if (f"{parts.scheme}://{parts.netloc}" != self.origin or parts.username or parts.password
                or parts.fragment or parts.query):
            raise UpdateError("release_origin")
        return url

    def download(self, url, *, limit, target=None):
        """No redirects: credentials cannot follow an attachment to another origin."""
        digest = hashlib.sha256()
        size = 0
        data = bytearray()
        deadline = time.monotonic() + 300
        try:
            with httpx.Client(verify=system_ssl_context(), trust_env=False, follow_redirects=False,
                              timeout=httpx.Timeout(60, connect=15)) as client:
                with client.stream("GET", self._url(url), headers=self.headers) as response:
                    if response.status_code != 200:
                        raise UpdateError("release_download")
                    with open(target, "xb") if target else _NullFile() as out:
                        for chunk in response.iter_bytes():
                            if time.monotonic() > deadline:
                                raise UpdateError("release_timeout")
                            size += len(chunk)
                            if size > limit:
                                raise UpdateError("release_too_large")
                            digest.update(chunk)
                            if target:
                                out.write(chunk)
                            else:
                                data.extend(chunk)
                        if target:
                            out.flush()
                            os.fsync(out.fileno())
            return (size, digest.hexdigest()) if target else bytes(data)
        except UpdateError:
            raise
        except Exception:
            raise UpdateError("release_download") from None

    def release(self, version=None):
        if version is not None:
            version_tuple(version)
        endpoint = "/releases/latest" if version is None else f"/releases/tags/v{version}"
        try:
            release = json.loads(self.download(self.api + endpoint, limit=512 * 1024))
            if release.get("draft") or release.get("prerelease"):
                raise ValueError
            assets = release["assets"]
            def asset(name):
                matches = [a["browser_download_url"] for a in assets if a["name"] == name]
                if len(matches) != 1:
                    raise ValueError
                return self._url(matches[0])
            raw = self.download(asset("manifest.json"), limit=1024 * 1024)
            signature = self.download(asset("manifest.sig"), limit=1024)
            manifest = verify_manifest(raw, signature, self.public_key)
            if release["tag_name"] != "v" + manifest["version"] or (version and manifest["version"] != version):
                raise ValueError
            return manifest, asset(manifest["archive"]), raw, signature
        except UpdateError:
            raise
        except Exception:
            raise UpdateError("release_invalid") from None


class _NullFile:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

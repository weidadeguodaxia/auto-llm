"""Private classifier connections; no business credentials or public serialization.

Absent storage leaves the caller's environment settings untouched. Each saved
connection owns its credential and destination together; public APIs must only
return the adapters' sanitized status, never this module's snapshots.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import fcntl
import json
import logging
import math
import os
from pathlib import Path
import stat
import tempfile
from threading import RLock

import httpx

from backend.classification import ClassificationError
from backend.jev import JevSettings
from backend.luna import LunaSettings, _origin
from backend.key_vault import KeyVault, KeyVaultError, metadata_read_lock


class ClassifierStoreError(Exception):
    MESSAGES = {
        "conflict": "分类连接已被其他请求修改，请重新读取后保存",
        "key_required": "修改连接地址时必须重新提供 API Key，或明确清空原 Key",
        "invalid_configuration": "分类连接配置无效",
        "storage_error": "无法安全保存或读取分类连接",
        "corrupt": "分类连接存储损坏或格式不受支持",
    }

    def __init__(self, code: str):
        self.code = code if code in self.MESSAGES else "storage_error"
        self.message = self.MESSAGES[self.code]
        super().__init__(self.message)


@dataclass(frozen=True)
class ConnectionSnapshot:
    jev: JevSettings
    luna: LunaSettings
    revision: int
    overrides: tuple[str, ...]


_COMMON_FIELDS = {"base_url", "model", "timeout_seconds", "api_key"}
_SAVE_FIELDS = _COMMON_FIELDS | {"json_mode", "clear_api_key"}
_MAX_FILE_BYTES = 64 * 1024


def _reject() -> None:
    raise ClassifierStoreError("invalid_configuration")


def _valid_key(value: object) -> bool:
    return (isinstance(value, str) and len(value) <= 4096
            and all(33 <= ord(char) <= 126 for char in value))


def _valid_model(value: object) -> bool:
    if (not isinstance(value, str) or not value.strip() or len(value) > 120
            or value != value.strip() or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        return False
    try:
        value.encode("utf-8")
        return True
    except UnicodeError:
        return False


def _valid_timeout(value: object) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value) and 0 < value <= 120
    except (OverflowError, ValueError):
        return False


def _validate(settings: JevSettings | LunaSettings, *, prohibited_models: tuple[str, ...] = (),
              prohibited_origins: tuple[str, ...] = ()) -> None:
    if (not _valid_key(settings.api_key) or not _valid_model(settings.model)
            or not isinstance(settings.base_url, str) or len(settings.base_url) > 2048
            or not _valid_timeout(settings.timeout_seconds)):
        _reject()
    if settings.api_key and (settings.api_key in settings.base_url or settings.api_key in settings.model):
        _reject()
    if settings.base_url:
        try:
            if _origin(settings.base_url, endpoint=True)[0] != "https":
                _reject()
            endpoint = settings.endpoint
            forbidden = {_origin(value, endpoint=True) for value in prohibited_origins}
            if _origin(endpoint, endpoint=True) in forbidden:
                _reject()
        except (ClassificationError, ValueError, TypeError, AttributeError, httpx.InvalidURL):
            _reject()
    elif settings.api_key:
        _reject()
    if isinstance(settings, LunaSettings):
        # An explicitly cleared Key is a valid disabled connection. Validate its
        # other settings with a placeholder; it is never used for a request.
        candidate = replace(settings, api_key=settings.api_key or "validation-only-placeholder",
                            base_url=settings.base_url or "https://configuration.invalid")
        try:
            candidate.validate(prohibited_models=prohibited_models, prohibited_origins=prohibited_origins)
        except (ClassificationError, ValueError, TypeError, AttributeError):
            _reject()


def _endpoint_identity(settings: JevSettings | LunaSettings):
    """Compare actual credential targets, including the complete request path."""
    try:
        endpoint = settings.endpoint
        url = httpx.URL(endpoint)
        return (*_origin(endpoint, endpoint=True), url.raw_path)
    except (ClassificationError, ValueError, TypeError, AttributeError, httpx.InvalidURL):
        return None


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate property")
        result[key] = value
    return result


def _invalid_constant(_):
    raise ValueError("non-finite JSON value")


class ClassifierConnectionStore:
    def __init__(self, path: Path | str, vault: KeyVault | None = None, *, allow_legacy: bool = False):
        self.path = Path(path).absolute()
        self.vault = vault if vault is not None else KeyVault.beside(self.path)
        self.allow_legacy = allow_legacy
        self._lock = RLock()

    def _read(self) -> tuple[int, dict]:
        try:
            with metadata_read_lock(self.path):
                return self._read_unlocked()
        except KeyVaultError:
            raise ClassifierStoreError("storage_error") from None

    def _read_unlocked(self) -> tuple[int, dict]:
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return 0, {}
        except OSError:
            raise ClassifierStoreError("storage_error") from None
        try:
            with os.fdopen(fd, "rb") as file:
                info = os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > _MAX_FILE_BYTES:
                    raise ClassifierStoreError("corrupt")
                raw = file.read(_MAX_FILE_BYTES + 1)
            if len(raw) > _MAX_FILE_BYTES:
                raise ValueError
            value = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
            if (not isinstance(value, dict) or set(value) != {"version", "revision", "connections"}
                    or type(value["version"]) is not int or value["version"] not in (1, 2)
                    or type(value["revision"]) is not int or value["revision"] < 1
                    or not isinstance(value["connections"], dict) or not value["connections"]
                    or not set(value["connections"]) <= {"jev", "luna"}):
                raise ValueError
            if value["version"] == 2:
                value["connections"] = self.vault.open_entries("classifiers", value["connections"])
            for source, entry in value["connections"].items():
                expected = _COMMON_FIELDS | ({"json_mode"} if source == "luna" else set())
                if not isinstance(entry, dict) or set(entry) != expected:
                    raise ValueError
            if value["version"] == 1 and not self.allow_legacy and any(item["api_key"] for item in value["connections"].values()):
                raise ClassifierStoreError("storage_error")
            return value["revision"], value["connections"]
        except ClassifierStoreError:
            raise
        except KeyVaultError:
            raise ClassifierStoreError("storage_error") from None
        except (ValueError, TypeError, UnicodeError, RecursionError):
            raise ClassifierStoreError("corrupt") from None
        except OSError:
            raise ClassifierStoreError("storage_error") from None

    @staticmethod
    def _settings(source: str, entry: dict, luna_default: LunaSettings):
        if source == "jev":
            return JevSettings(**entry)
        return LunaSettings(**entry, prohibited_models=luna_default.prohibited_models,
                            prohibited_origins=luna_default.prohibited_origins)

    def _snapshot(self, revision: int, connections: dict, jev_default: JevSettings,
                  luna_default: LunaSettings) -> ConnectionSnapshot:
        current = {"jev": jev_default, "luna": luna_default}
        try:
            for source, entry in connections.items():
                settings = self._settings(source, entry, luna_default)
                _validate(settings, prohibited_origins=luna_default.prohibited_origins)
                current[source] = settings
        except (ClassifierStoreError, ValueError, TypeError, AttributeError):
            raise ClassifierStoreError("corrupt") from None
        return ConnectionSnapshot(current["jev"], current["luna"], revision, tuple(sorted(connections)))

    def snapshot(self, jev_default: JevSettings, luna_default: LunaSettings) -> ConnectionSnapshot:
        with self._lock:
            revision, connections = self._read()
            return self._snapshot(revision, connections, jev_default, luna_default)

    def _private_parent(self):
        missing = []
        current = self.path.parent
        while not current.exists():
            missing.append(current)
            current = current.parent
        for directory in reversed(missing):
            try:
                directory.mkdir(mode=0o700)
            except FileExistsError:
                pass
        info = self.path.parent.stat()
        if self.path.parent.is_symlink() or not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077:
            raise ClassifierStoreError("storage_error")

    def save(self, source: str, values: dict, jev_default: JevSettings, luna_default: LunaSettings, *,
             expected_revision: int, prohibited_models: tuple[str, ...] = (),
             prohibited_origins: tuple[str, ...] = ()) -> ConnectionSnapshot:
        if (not isinstance(source, str) or source not in {"jev", "luna"}
                or not isinstance(values, dict) or not set(values) <= _SAVE_FIELDS
                or source == "jev" and "json_mode" in values
                or type(expected_revision) is not int or expected_revision < 0):
            _reject()
        clear = values.get("clear_api_key", False)
        provided_key = values.get("api_key")
        if type(clear) is not bool or provided_key is not None and not _valid_key(provided_key):
            _reject()
        if clear and provided_key:
            _reject()
        with self._lock:
            lock_fd = None
            directory_fd = None
            temporary = None
            try:
                self._private_parent()
                lock_fd = os.open(str(self.path) + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                info = os.fstat(lock_fd)
                if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                    raise ClassifierStoreError("storage_error")
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                revision, connections = self._read_unlocked()
                previous = self._snapshot(revision, connections, jev_default, luna_default)
                if expected_revision != revision:
                    raise ClassifierStoreError("conflict")
                old = previous.jev if source == "jev" else previous.luna
                changed = {name: values[name] for name in _COMMON_FIELDS - {"api_key"} if name in values}
                if source == "luna" and "json_mode" in values:
                    changed["json_mode"] = values["json_mode"]
                changed["api_key"] = "" if clear else provided_key or old.api_key
                candidate = replace(old, **changed)
                _validate(candidate, prohibited_models=prohibited_models, prohibited_origins=prohibited_origins)
                known_keys = (previous.jev.api_key, previous.luna.api_key, candidate.api_key)
                if any(key and (key in candidate.base_url or key in candidate.model) for key in known_keys):
                    _reject()
                if (old.api_key and _endpoint_identity(old) != _endpoint_identity(candidate)
                        and not provided_key and not clear):
                    raise ClassifierStoreError("key_required")
                entry = {name: getattr(candidate, name) for name in _COMMON_FIELDS}
                if source == "luna":
                    entry["json_mode"] = candidate.json_mode
                updated = {**connections, source: entry}
                result = self._snapshot(revision + 1, updated, jev_default, luna_default)
                sealed = self.vault.seal_entries("classifiers", updated)
                document = {"version": 2, "revision": revision + 1, "connections": sealed}
                encoded = json.dumps(document, ensure_ascii=False, allow_nan=False, sort_keys=True).encode("utf-8")
                directory_fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
                fd, temporary = tempfile.mkstemp(prefix=".classifier-", dir=self.path.parent)
                with os.fdopen(fd, "wb") as file:
                    file.write(encoded)
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(temporary, self.path)
                temporary = None
                # The atomic replacement has committed. A filesystem that does
                # not support directory fsync must not turn that into a false
                # failed-save response followed by a stale-revision retry.
                try:
                    os.fsync(directory_fd)
                except OSError:
                    pass
                try:
                    self.vault.prune("classifiers", {item["api_key_ref"] for item in sealed.values() if item["api_key_ref"]})
                except KeyVaultError:
                    logging.getLogger(__name__).warning("api_key_ciphertext_cleanup_pending")
                return result
            except ClassifierStoreError:
                raise
            except (OSError, KeyVaultError, ValueError, TypeError, OverflowError, RecursionError):
                raise ClassifierStoreError("storage_error") from None
            finally:
                if temporary is not None:
                    try:
                        os.unlink(temporary)
                    except OSError:
                        pass
                if lock_fd is not None:
                    try:
                        os.close(lock_fd)
                    except OSError:
                        pass
                if directory_fd is not None:
                    try:
                        os.close(directory_fd)
                    except OSError:
                        pass

"""Private provider connections and virtual API keys.

The ordinary configuration/revision store must never contain this document.
Public serializers return only configured flags and short virtual-key prefixes.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import fcntl
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
from threading import RLock
from typing import Callable

from backend.proxy import ProxyError, _api_base
from backend.key_vault import KeyVault, KeyVaultError, metadata_read_lock


class AccessStoreError(Exception):
    MESSAGES = {
        "conflict": "服务商或虚拟 Key 配置已更新，请重新读取后保存",
        "key_required": "修改服务商地址时必须重新提供 API Key，或明确清空原 Key",
        "invalid_configuration": "服务商或虚拟 Key 配置无效",
        "not_found": "服务商或虚拟 Key 不存在",
        "invalid_key": "虚拟 API Key 无效或已停用",
        "key_unavailable": "此旧 Key 仅保存摘要，无法查看完整值；原 Key 仍可使用",
        "in_use": "该服务商仍被虚拟 Key 引用",
        "storage_error": "无法安全保存或读取服务商与虚拟 Key 配置",
        "corrupt": "服务商与虚拟 Key 存储损坏或格式不受支持",
    }

    def __init__(self, code: str):
        self.code = code if code in self.MESSAGES else "storage_error"
        self.message = self.MESSAGES[self.code]
        super().__init__(self.message)


_ID = re.compile(r"^[a-z][a-z0-9_-]{0,59}$")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_PROVIDER_FIELDS = {"id", "name", "type", "base_url", "api_key", "model_whitelist", "enabled"}
_KEY_FIELDS = {"id", "name", "key_digest", "key_prefix", "provider_ids", "model_ids",
               "auto_enabled", "policy_id", "enabled", "created_at"}
_KEY_INPUT = {"model_bindings", "name", "provider_ids", "model_ids", "auto_enabled", "policy_id", "enabled"}
_MAX_FILE_BYTES = 4 * 1024 * 1024
Validator = Callable[[dict], None]


def _reject() -> None:
    raise AccessStoreError("invalid_configuration")


def _valid_text(value, maximum: int = 120) -> bool:
    if (not isinstance(value, str) or not value or value != value.strip() or len(value) > maximum
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        return False
    try:
        value.encode("utf-8")
        return True
    except UnicodeError:
        return False


def _valid_key(value) -> bool:
    return (isinstance(value, str) and len(value) <= 4096
            and all(33 <= ord(char) <= 126 for char in value))


def _string_list(value, *, ids=False) -> bool:
    return (isinstance(value, list) and all(_ID.fullmatch(item) if ids and isinstance(item, str)
                                          else _valid_text(item) if not ids else False for item in value)
            and len(set(value)) == len(value))


def _unique_object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("duplicate property")
        result[name] = value
    return result


def _invalid_constant(_):
    raise ValueError("non-finite JSON number")


def _public_provider(provider: dict) -> dict:
    return {**{key: deepcopy(value) for key, value in provider.items() if key != "api_key"},
            "api_key_configured": bool(provider["api_key"])}


def _public_key(key: dict) -> dict:
    return {**{name: deepcopy(value) for name, value in key.items()
               if name not in {"key_digest", "key_secret_ref"}},
            "key_revealable": bool(key.get("key_secret_ref"))}


def _validate_snapshot(document: dict) -> None:
    if (not isinstance(document, dict) or set(document) != {"revision", "providers", "virtual_keys"}
            or type(document["revision"]) is not int or document["revision"] < 0
            or not isinstance(document["providers"], list) or not isinstance(document["virtual_keys"], list)):
        _reject()
    providers, keys = document["providers"], document["virtual_keys"]
    provider_ids, provider_names, key_ids, digests = set(), set(), set(), set()
    for provider in providers:
        if (not isinstance(provider, dict) or set(provider) != _PROVIDER_FIELDS
                or not isinstance(provider["id"], str) or not _ID.fullmatch(provider["id"])
                or not _valid_text(provider["name"]) or provider["type"] != "openai"
                or not isinstance(provider["base_url"], str) or len(provider["base_url"]) > 2048
                or not _valid_key(provider["api_key"]) or type(provider["enabled"]) is not bool
                or not _string_list(provider["model_whitelist"])):
            _reject()
        try:
            _api_base(provider["base_url"])
        except ProxyError:
            _reject()
        if provider["id"] in provider_ids or provider["name"].casefold() in provider_names:
            _reject()
        provider_ids.add(provider["id"])
        provider_names.add(provider["name"].casefold())
    for key in keys:
        if (not isinstance(key, dict) or set(key) - {"key_secret_ref", "model_bindings"} != _KEY_FIELDS
                or not isinstance(key["id"], str) or not _ID.fullmatch(key["id"])
                or not _valid_text(key["name"]) or not isinstance(key["key_digest"], str)
                or not _DIGEST.fullmatch(key["key_digest"])
                or not isinstance(key["key_prefix"], str) or not re.fullmatch(r"sk-auto-[A-Za-z0-9_-]{4}", key["key_prefix"])
                or not _string_list(key["provider_ids"], ids=True) or not key["provider_ids"]
                or not set(key["provider_ids"]) <= provider_ids
                or not _string_list(key["model_ids"], ids=True)
                or type(key["auto_enabled"]) is not bool or type(key["enabled"]) is not bool
                or not _valid_text(key["created_at"], 60)):
            _reject()
        bindings = key.get("model_bindings", {})
        if not isinstance(bindings, dict) or any(
                not isinstance(model, str) or not _ID.fullmatch(model) or not _string_list(ids, ids=True) or not ids
                or not set(ids) <= set(key["provider_ids"]) for model, ids in bindings.items()):
            _reject()
        if "key_secret_ref" in key:
            if not isinstance(key["key_secret_ref"], str) or not re.fullmatch(r"[0-9a-f]{48}", key["key_secret_ref"]):
                _reject()
        if key["auto_enabled"]:
            if not isinstance(key["policy_id"], str) or not _ID.fullmatch(key["policy_id"]):
                _reject()
        elif key["policy_id"] is not None:
            _reject()
        if key["id"] in key_ids or key["key_digest"] in digests:
            _reject()
        key_ids.add(key["id"])
        digests.add(key["key_digest"])
    # Prevent credentials accidentally entered into any public field from being
    # returned through a metadata response, including another provider's fields.
    public = json.dumps({"providers": [_public_provider(item) for item in providers],
                         "virtual_keys": [_public_key(item) for item in keys]}, ensure_ascii=False)
    if any(provider["api_key"] and provider["api_key"] in public for provider in providers):
        _reject()
    if any(hashlib.sha256(token.encode("ascii")).hexdigest() in digests
           for token in re.findall(r"sk-auto-[A-Za-z0-9_-]{43}", public)):
        _reject()


class AccessStore:
    def __init__(self, path: Path | str, vault: KeyVault | None = None, *, allow_legacy: bool = False):
        self.path = Path(path).absolute()
        self.vault = vault if vault is not None else KeyVault.beside(self.path)
        self.allow_legacy = allow_legacy
        self._lock = RLock()

    def _read(self) -> dict:
        try:
            with metadata_read_lock(self.path):
                return self._read_unlocked()
        except KeyVaultError:
            raise AccessStoreError("storage_error") from None

    def _read_unlocked(self) -> dict:
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return {"revision": 0, "providers": [], "virtual_keys": []}
        except OSError:
            raise AccessStoreError("storage_error") from None
        try:
            with os.fdopen(fd, "rb") as file:
                info = os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > _MAX_FILE_BYTES:
                    raise AccessStoreError("corrupt")
                raw = file.read(_MAX_FILE_BYTES + 1)
            if len(raw) > _MAX_FILE_BYTES:
                raise ValueError
            document = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
            if not isinstance(document, dict) or type(document.get("version")) is not int or document["version"] not in (1, 2):
                raise ValueError
            version = document.pop("version")
            if version == 2:
                providers = document["providers"]
                if not isinstance(providers, list) or any(not isinstance(item, dict) or not isinstance(item.get("id"), str) for item in providers):
                    raise ValueError
                if len({item["id"] for item in providers}) != len(providers):
                    raise ValueError
                document["providers"] = list(self.vault.open_entries("providers", {item["id"]: item for item in providers}).values())
            elif not self.allow_legacy and any(item.get("api_key") for item in document.get("providers", []) if isinstance(item, dict)):
                raise KeyVaultError()
            _validate_snapshot(document)
            if document["revision"] < 1:
                raise ValueError
            return document
        except (AccessStoreError, ValueError, TypeError, KeyError, UnicodeError, RecursionError):
            raise AccessStoreError("corrupt") from None
        except KeyVaultError:
            raise AccessStoreError("storage_error") from None
        except OSError:
            raise AccessStoreError("storage_error") from None

    def snapshot(self) -> dict:
        with self._lock:
            return deepcopy(self._read())

    @property
    def revision(self) -> int:
        return self.snapshot()["revision"]

    def public_snapshot(self) -> dict:
        try:
            with self._lock, metadata_read_lock(self.path):
                snapshot = self._read_unlocked()
                keys = [{**_public_key(item), "key_suffix": self._reveal_value(item)[-4:] if item.get("key_secret_ref") else None}
                        for item in snapshot["virtual_keys"]]
                return {"revision": snapshot["revision"],
                        "providers": [_public_provider(item) for item in snapshot["providers"]],
                        "virtual_keys": keys}
        except KeyVaultError:
            raise AccessStoreError("storage_error") from None

    def _private_parent(self) -> None:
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
            raise AccessStoreError("storage_error")

    def _write(self, snapshot: dict) -> None:
        temporary = None
        directory_fd = None
        try:
            sealed = self.vault.seal_entries("providers", {item["id"]: item for item in snapshot["providers"]})
            document = {"version": 2, **snapshot, "providers": list(sealed.values())}
            encoded = json.dumps(document, ensure_ascii=False, allow_nan=False,
                                 sort_keys=True).encode("utf-8")
            if len(encoded) > _MAX_FILE_BYTES:
                raise AccessStoreError("invalid_configuration")
            directory_fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            fd, temporary = tempfile.mkstemp(prefix=".access-", dir=self.path.parent)
            with os.fdopen(fd, "wb") as file:
                file.write(encoded)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self.path)
            temporary = None
            try:
                os.fsync(directory_fd)
            except OSError:
                pass
            try:
                self.vault.prune("providers", {item["api_key_ref"] for item in sealed.values() if item["api_key_ref"]})
                self.vault.prune("virtual_keys", {item["key_secret_ref"] for item in snapshot["virtual_keys"] if item.get("key_secret_ref")})
            except KeyVaultError:
                # The grant commit already succeeded. Residual ciphertext grants
                # no access; the next successful metadata write retries cleanup.
                logging.getLogger(__name__).warning("api_key_ciphertext_cleanup_pending")
        except KeyVaultError:
            raise AccessStoreError("storage_error") from None
        except (OSError, ValueError, TypeError, OverflowError, UnicodeError, RecursionError):
            raise AccessStoreError("storage_error") from None
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
            if directory_fd is not None:
                os.close(directory_fd)

    def _mutate(self, expected_revision: int, operation: Callable[[dict], object], validate: Validator | None,
                before_write: Callable[[dict], None] | None = None):
        if type(expected_revision) is not int or expected_revision < 0:
            _reject()
        with self._lock:
            lock_fd = None
            try:
                self._private_parent()
                lock_fd = os.open(str(self.path) + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                info = os.fstat(lock_fd)
                if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                    raise AccessStoreError("storage_error")
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                snapshot = self._read_unlocked()
                if snapshot["revision"] != expected_revision:
                    raise AccessStoreError("conflict")
                result = operation(snapshot)
                snapshot["revision"] += 1
                _validate_snapshot(snapshot)
                if validate is not None:
                    validate(deepcopy(snapshot))
                if before_write is not None:
                    before_write(snapshot)
                self._write(snapshot)
                return result
            except (OSError, KeyVaultError):
                raise AccessStoreError("storage_error") from None
            finally:
                if lock_fd is not None:
                    os.close(lock_fd)

    @staticmethod
    def _provider_values(data: dict, previous: dict | None = None) -> dict:
        fields = _PROVIDER_FIELDS | {"clear_api_key"}
        if (not isinstance(data, dict) or not set(data) <= fields
                or previous is not None and "id" in data):
            _reject()
        clear, supplied = data.get("clear_api_key", False), data.get("api_key")
        if type(clear) is not bool or supplied is not None and not _valid_key(supplied) or clear and supplied:
            _reject()
        current = dict(previous or {"id": "", "name": "", "type": "openai", "base_url": "",
                                    "api_key": "", "model_whitelist": [], "enabled": True})
        current.update({name: value for name, value in data.items() if name not in {"api_key", "clear_api_key"}})
        current["api_key"] = "" if clear else supplied or current["api_key"]
        if not previous and not current["id"]:
            name = current["name"] if isinstance(current["name"], str) else ""
            slug = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-_")[:40]
            current["id"] = (slug if slug and slug[0].isalpha() else "provider") + "-" + secrets.token_hex(4)
        if not isinstance(current["base_url"], str):
            _reject()
        try:
            target = _api_base(current["base_url"])
        except ProxyError:
            _reject()
        if previous and previous["api_key"] and target != previous["base_url"] and not supplied and not clear:
            raise AccessStoreError("key_required")
        current["base_url"] = target
        if isinstance(current["model_whitelist"], list) and all(isinstance(item, str) for item in current["model_whitelist"]):
            current["model_whitelist"] = list(dict.fromkeys(current["model_whitelist"]))
        return current

    def create_provider(self, data: dict, expected_revision: int, validate: Validator | None = None) -> dict:
        def operation(snapshot):
            provider = self._provider_values(data)
            snapshot["providers"].append(provider)
            return _public_provider(provider)
        return self._mutate(expected_revision, operation, validate)

    def update_provider(self, provider_id: str, data: dict, expected_revision: int,
                        validate: Validator | None = None) -> dict:
        def operation(snapshot):
            for index, previous in enumerate(snapshot["providers"]):
                if previous["id"] == provider_id:
                    provider = self._provider_values(data, previous)
                    snapshot["providers"][index] = provider
                    return _public_provider(provider)
            raise AccessStoreError("not_found")
        return self._mutate(expected_revision, operation, validate)

    def delete_provider(self, provider_id: str, expected_revision: int, validate: Validator | None = None) -> None:
        def operation(snapshot):
            if not any(item["id"] == provider_id for item in snapshot["providers"]):
                raise AccessStoreError("not_found")
            if any(provider_id in item["provider_ids"] for item in snapshot["virtual_keys"]):
                raise AccessStoreError("in_use")
            snapshot["providers"] = [item for item in snapshot["providers"] if item["id"] != provider_id]
        return self._mutate(expected_revision, operation, validate)

    @staticmethod
    def _key_values(data: dict, previous: dict) -> dict:
        if not isinstance(data, dict) or not set(data) <= _KEY_INPUT:
            _reject()
        current = {**deepcopy(previous), **deepcopy(data)}
        if current["auto_enabled"] is True:
            current["model_ids"] = []
        elif current["auto_enabled"] is False:
            current["policy_id"] = None
        return current

    def create_key(self, data: dict, expected_revision: int, validate: Validator | None = None) -> tuple[dict, str]:
        raw = "sk-auto-" + secrets.token_urlsafe(32)
        ref = self.vault.new_ref()
        def operation(snapshot):
            key = self._key_values(data, {"id": "key-" + secrets.token_hex(8), "name": "",
                       "key_digest": hashlib.sha256(raw.encode("ascii")).hexdigest(), "key_prefix": raw[:12],
                       "key_secret_ref": ref,
                       "provider_ids": [], "model_ids": [], "auto_enabled": False, "policy_id": None,
                       "enabled": True, "created_at": datetime.now(timezone.utc).isoformat()})
            snapshot["virtual_keys"].append(key)
            return _public_key(key), raw
        def persist(snapshot):
            key = snapshot["virtual_keys"][-1]
            self.vault.put("virtual_keys", ref, self._key_binding(key), raw)
        return self._mutate(expected_revision, operation, validate, before_write=persist)

    @staticmethod
    def _key_binding(key: dict) -> dict:
        return {name: key[name] for name in ("id", "key_digest", "key_prefix")}

    def reveal_key(self, key_id: str) -> str:
        key = next((item for item in self.snapshot()["virtual_keys"] if item["id"] == key_id), None)
        if key is None:
            raise AccessStoreError("not_found")
        if not key.get("key_secret_ref"):
            raise AccessStoreError("key_unavailable")
        return self._reveal_value(key)

    def _reveal_value(self, key: dict) -> str:
        try:
            raw = self.vault.get("virtual_keys", key["key_secret_ref"], self._key_binding(key))
            if (not re.fullmatch(r"sk-auto-[A-Za-z0-9_-]{43}", raw)
                    or not hmac.compare_digest(hashlib.sha256(raw.encode("ascii")).hexdigest(), key["key_digest"])):
                raise KeyVaultError()
            return raw
        except KeyVaultError:
            raise AccessStoreError("storage_error") from None

    def migrate_credentials(self, expected_revision: int) -> None:
        """Explicit offline migration; never called by startup or a read."""
        self._mutate(expected_revision, lambda snapshot: None, validate=None)

    def update_key(self, key_id: str, data: dict, expected_revision: int, validate: Validator | None = None) -> dict:
        def operation(snapshot):
            for index, previous in enumerate(snapshot["virtual_keys"]):
                if previous["id"] == key_id:
                    key = self._key_values(data, previous)
                    snapshot["virtual_keys"][index] = key
                    return _public_key(key)
            raise AccessStoreError("not_found")
        return self._mutate(expected_revision, operation, validate)

    def delete_key(self, key_id: str, expected_revision: int, validate: Validator | None = None) -> None:
        def operation(snapshot):
            if not any(item["id"] == key_id for item in snapshot["virtual_keys"]):
                raise AccessStoreError("not_found")
            snapshot["virtual_keys"] = [item for item in snapshot["virtual_keys"] if item["id"] != key_id]
        return self._mutate(expected_revision, operation, validate)

    def find_key(self, token: str, snapshot: dict | None = None) -> dict | None:
        if not _valid_key(token) or not token.startswith("sk-auto-") or len(token) < 40:
            return None
        digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        current = self.snapshot() if snapshot is None else snapshot
        return next((deepcopy(key) for key in current["virtual_keys"]
                     if hmac.compare_digest(key["key_digest"], digest)), None)

    def authenticate(self, token: str, snapshot: dict | None = None) -> dict:
        found = self.find_key(token, snapshot)
        if found is None or not found["enabled"]:
            raise AccessStoreError("invalid_key")
        return found

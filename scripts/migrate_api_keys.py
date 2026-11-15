"""Prepare an offline, encrypted API-key migration without touching source files.

The staging directory contains encrypted SQLite, an independent private master
key, sanitized metadata/environment files, and encrypted original-file archives.
The caller must stop the old service before switching files and never point old
code at migrated metadata. This tool makes no network requests.
"""
from __future__ import annotations

import argparse
import base64
from dataclasses import replace
import hashlib
import io
import json
import os
from pathlib import Path
import re
from unittest.mock import patch

from dotenv import dotenv_values
from dotenv.parser import parse_stream

from backend.access_store import AccessStore
from backend.classifier_store import ClassifierConnectionStore
from backend.jev import load_settings as load_jev
from backend.luna import load_settings as load_luna
from backend.key_vault import KeyVault


def _write_private(path: Path, content: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as target:
        target.write(content)
        target.flush()
        os.fsync(target.fileno())


def _sanitize_env(path: Path) -> bytes:
    if not path.exists():
        return b""
    original = path.read_text(encoding="utf-8")
    output = []
    for item in parse_stream(io.StringIO(original)):
        if item.error:
            raise RuntimeError("环境文件无法安全解析")
        if item.key and re.search(r"(?i)api_?key", item.key):
            if item.key not in {"typeai_api_key", "AUTO_LLM_LUNA_API_KEY"} and item.value:
                raise RuntimeError("发现尚不支持迁移的 API Key 环境变量")
            continue
        output.append(item.original.string)
    return "".join(output).encode("utf-8")


def _entry(settings, source):
    names = ("base_url", "model", "timeout_seconds", "api_key")
    value = {name: getattr(settings, name) for name in names}
    if source == "luna":
        value["json_mode"] = settings.json_mode
    return value


def prepare(*, access_path: Path, classifier_path: Path, env_path: Path, managed_env_path: Path,
            output: Path, live_vault: KeyVault | None = None, archive_backup_dir: Path | None = None) -> dict:
    paths = {"access": access_path.absolute(), "classifier": classifier_path.absolute(),
             "env": env_path.absolute(), "managed_env": managed_env_path.absolute()}
    output = output.absolute()
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    vault = KeyVault.beside(output / "connections-access.json")
    metadata = {"version": 1, "sources": {}, "historical_backups": [], "access_present": paths["access"].exists(),
                "classifier_present": paths["classifier"].exists()}
    # Archive originals encrypted before writing any staged metadata. Values are
    # base64-encoded only inside AES-GCM; the manifest contains references/hashes.
    for name, path in paths.items():
        if path.is_symlink():
            raise RuntimeError("源文件不能是符号链接")
        if not path.exists():
            metadata["sources"][name] = {"path": str(path), "exists": False}
            continue
        data = path.read_bytes()
        ref = vault.new_ref()
        context = {"path": str(path), "kind": name}
        vault.put("migration_archive", ref, context, base64.b64encode(data).decode("ascii"))
        if base64.b64decode(vault.get("migration_archive", ref, context)) != data:
            raise RuntimeError("加密备份校验失败")
        metadata["sources"][name] = {"path": str(path), "exists": True, "ref": ref,
                                      "sha256": hashlib.sha256(data).hexdigest(), "mode": path.stat().st_mode & 0o777}
    if archive_backup_dir is not None and archive_backup_dir.exists():
        # Only known credential backup formats, not arbitrary workspace files.
        names = {"access_connections.private", "classifier_connections.private", "jev_environment.private", "managed_environment.private"}
        for path in sorted(archive_backup_dir.rglob("*.private")):
            if path.name not in names or path.is_symlink() or path.stat().st_size > 4 * 1024 * 1024:
                continue
            data = path.read_bytes()
            if path.name in {"jev_environment.private", "managed_environment.private"}:
                entries = dotenv_values(stream=io.StringIO(data.decode("utf-8")), interpolate=False)
                contains_key = any(value and re.search(r"(?i)api_?key", name) for name, value in entries.items())
            else:
                document = json.loads(data)
                def has_key(value):
                    if isinstance(value, dict):
                        return any(name in {"api_key", "key_secret"} and isinstance(item, str) and item
                                   or has_key(item) for name, item in value.items())
                    return isinstance(value, list) and any(has_key(item) for item in value)
                contains_key = has_key(document)
            if not contains_key:
                continue
            ref = vault.new_ref()
            context = {"path": str(path.absolute()), "kind": "historical_backup"}
            vault.put("migration_archive", ref, context, base64.b64encode(data).decode("ascii"))
            if base64.b64decode(vault.get("migration_archive", ref, context)) != data:
                raise RuntimeError("历史备份加密校验失败")
            metadata["historical_backups"].append({"path": str(path.absolute()), "ref": ref,
                                                  "sha256": hashlib.sha256(data).hexdigest()})
    for name in ("env", "managed_env"):
        _write_private(output / (".env" if name == "env" else ".env.managed"), _sanitize_env(paths[name]))
    managed = {key: value for key, value in dotenv_values(paths["managed_env"], interpolate=False).items()
               if value is not None} if paths["managed_env"].exists() else {}
    with patch.dict(os.environ, managed, clear=True):
        jev, luna = load_jev(paths["env"]), load_luna()
    live_vault = live_vault or KeyVault.beside(paths["access"])
    access = AccessStore(paths["access"], vault=live_vault, allow_legacy=True)
    access_snapshot = access.snapshot()
    if paths["access"].exists():
        for key in access_snapshot["virtual_keys"]:
            if key.get("key_secret_ref"):
                value = access.reveal_key(key["id"])
                new_ref = vault.new_ref()
                vault.put("virtual_keys", new_ref, AccessStore._key_binding(key), value)
                key["key_secret_ref"] = new_ref
        target = AccessStore(output / "connections-access.json", vault=vault)
        target._write(access_snapshot)
        if target.snapshot() != access_snapshot:
            raise RuntimeError("迁移后的服务商和虚拟 Key 校验失败")
    source = ClassifierConnectionStore(paths["classifier"], vault=live_vault, allow_legacy=True)
    revision, entries = source._read()
    original = source.snapshot(jev, luna)
    # A key from a legacy environment becomes an explicit encrypted override.
    for name, default in (("jev", jev), ("luna", luna)):
        if name not in entries and default.api_key:
            entries[name] = _entry(default, name)
    if entries:
        sealed = vault.seal_entries("classifiers", entries)
        document = {"version": 2, "revision": max(1, revision), "connections": sealed}
        _write_private(output / "classifier-connections.json", json.dumps(document, ensure_ascii=False,
                       allow_nan=False, sort_keys=True).encode("utf-8"))
        target = ClassifierConnectionStore(output / "classifier-connections.json", vault=vault)
        restored = target.snapshot(replace(jev, api_key=""), replace(luna, api_key=""))
        if restored.jev != original.jev or restored.luna != original.luna:
            raise RuntimeError("迁移后的分类连接校验失败")
    metadata["access_revision"] = access_snapshot["revision"]
    metadata["classifier_revision_before"] = revision
    metadata["classifier_revision_after"] = max(1, revision) if entries else 0
    _write_private(output / "migration-manifest.json", json.dumps(metadata, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    return {"sources_archived": sum(item["exists"] for item in metadata["sources"].values()),
            "historical_backups_archived": len(metadata["historical_backups"]),
            "providers": len(access_snapshot["providers"]), "virtual_keys": len(access_snapshot["virtual_keys"]),
            "classifier_connections": len(entries), "access_revision": access_snapshot["revision"]}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--access", type=Path, required=True)
    parser.add_argument("--classifier", type=Path, required=True)
    parser.add_argument("--env", type=Path, required=True)
    parser.add_argument("--managed-env", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--archive-backups", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(prepare(access_path=args.access, classifier_path=args.classifier, env_path=args.env,
                                 managed_env_path=args.managed_env, output=args.output,
                                 archive_backup_dir=args.archive_backups), ensure_ascii=False))
    except Exception as error:
        # Never print exceptions that may contain file paths, SQL or secrets.
        print(json.dumps({"status": "failed", "error_type": type(error).__name__}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()

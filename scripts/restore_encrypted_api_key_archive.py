"""Explicitly restore original files from an independent encrypted credential archive.

This command creates local plaintext files and therefore refuses to run without
--i-understand-this-creates-plaintext-files. The default output directory must
not exist, and restored files keep their original names below that directory.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import sys

from backend.key_vault import KeyVault


def restore(manifest_path: Path, output: Path) -> int:
    if output.exists() or output.is_symlink():
        raise ValueError("restore_output_must_be_new")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("version") != 1 or not isinstance(manifest.get("entries"), list):
        raise ValueError("unsupported_archive_manifest")
    vault_path = manifest_path.parent / "archive.sqlite3"
    master_path = manifest_path.parent / ".keys/archive.master"
    vault = KeyVault(vault_path, master_path)
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    restored = 0
    for item in manifest["entries"]:
        source = Path(item["path"])
        if (not source.is_absolute() or ".." in source.parts
                or not isinstance(item.get("sha256"), str)):
            raise ValueError("invalid_archive_entry")
        context = item["context"]
        if not isinstance(context, dict) or context.get("path") != str(source):
            raise ValueError("archive_path_binding_mismatch")
        value = vault.get("migration_archive", item["ref"], context)
        data = base64.b64decode(value, validate=True)
        if hashlib.sha256(data).hexdigest() != item["sha256"]:
            raise ValueError("archive_integrity_failure")
        relative = Path(*source.parts[1:])
        destination = output / relative
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as target:
            target.write(data)
            target.flush()
            os.fsync(target.fileno())
        restored += 1
    return restored


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--i-understand-this-creates-plaintext-files", action="store_true")
    args = parser.parse_args()
    if not args.i_understand_this_creates_plaintext_files:
        parser.error("恢复会写出明文文件；请显式指定 --i-understand-this-creates-plaintext-files")
    try:
        print(json.dumps({"restored_files": restore(args.manifest, args.output)}))
    except Exception as error:
        print(json.dumps({"status": "failed", "error_type": type(error).__name__}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()

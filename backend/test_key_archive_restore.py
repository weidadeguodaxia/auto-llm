"""Restore archives only inside a disposable directory using synthetic text."""
import base64
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from backend.key_vault import KeyVault
from scripts.restore_encrypted_api_key_archive import restore


class EncryptedArchiveRestoreTests(unittest.TestCase):
    def test_restore_requires_new_private_directory_and_verifies_hash(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            archive = root / "archive"
            archive.mkdir(mode=0o700)
            source = root / "source" / "legacy.private"
            source.parent.mkdir()
            original = b"synthetic-credential=not-a-real-api-key\n"
            vault = KeyVault(archive / "archive.sqlite3", archive / ".keys/archive.master")
            ref = vault.new_ref()
            context = {"path": str(source), "kind": "historical_backup"}
            vault.put("migration_archive", ref, context, base64.b64encode(original).decode())
            manifest = archive / "manifest.json"
            manifest.write_text(json.dumps({"version": 1, "entries": [{"path": str(source), "ref": ref,
                                   "context": context, "sha256": hashlib.sha256(original).hexdigest()}]}))
            output = root / "restore"
            self.assertEqual(restore(manifest, output), 1)
            target = output / Path(*source.parts[1:])
            self.assertEqual(target.read_bytes(), original)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(ValueError):
                restore(manifest, output)

    def test_corrupt_archive_hash_never_writes_plaintext(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            archive = root / "archive"
            archive.mkdir(mode=0o700)
            source = root / "source" / "legacy.private"
            content = b"synthetic-secret"
            vault = KeyVault(archive / "archive.sqlite3", archive / ".keys/archive.master")
            ref = vault.new_ref()
            context = {"path": str(source), "kind": "historical_backup"}
            vault.put("migration_archive", ref, context, base64.b64encode(content).decode())
            manifest = archive / "manifest.json"
            manifest.write_text(json.dumps({"version": 1, "entries": [{"path": str(source), "ref": ref,
                                   "context": context, "sha256": "0" * 64}]}))
            with self.assertRaises(ValueError):
                restore(manifest, root / "restore")
            self.assertFalse((root / "restore/source/legacy.private").exists())


if __name__ == "__main__":
    unittest.main()

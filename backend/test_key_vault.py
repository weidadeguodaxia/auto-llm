"""Synthetic credentials only; verify ciphertext, binding, loss and concurrency."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os
import sqlite3
import tempfile
import unittest

from backend.key_vault import KeyVault, KeyVaultError


class KeyVaultTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.vault = KeyVault.beside(self.root / "access.json")
        self.context = {"identity": "alpha", "base_url": "https://alpha.example.test/v1"}
        self.secret = "synthetic-credential-that-must-never-be-persisted-as-plaintext"

    def put(self, scope="providers", context=None):
        ref = self.vault.new_ref()
        self.vault.put(scope, ref, context or self.context, self.secret)
        return ref

    def test_ciphertext_survives_reopen_without_any_plaintext_file(self):
        ref = self.put()
        reopened = KeyVault(self.vault.path, self.vault.master_key_path)
        self.assertEqual(reopened.get("providers", ref, self.context), self.secret)
        for path in self.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(self.secret.encode(), path.read_bytes())
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.vault.master_key_path.parent.stat().st_mode & 0o777, 0o700)
        self.assertNotIn(self.vault.master_key_path.read_bytes(), self.vault.path.read_bytes())

    def test_scope_owner_destination_and_ciphertext_tampering_are_rejected(self):
        ref = self.put()
        for scope, context in (("classifiers", self.context), ("providers", {**self.context, "identity": "beta"}),
                               ("providers", {**self.context, "base_url": "https://other.example.test/v1"})):
            with self.assertRaises(KeyVaultError):
                self.vault.get(scope, ref, context)
        with sqlite3.connect(self.vault.path) as db:
            original = db.execute("SELECT ciphertext FROM secrets WHERE id=?", (ref,)).fetchone()[0]
            changed = original[:-1] + bytes([original[-1] ^ 1])
            db.execute("UPDATE secrets SET ciphertext=? WHERE id=?", (changed, ref))
        with self.assertRaises(KeyVaultError) as caught:
            self.vault.get("providers", ref, self.context)
        self.assertNotIn(self.secret, str(caught.exception))
        self.assertNotIn(str(self.root), str(caught.exception))

    def test_missing_or_wrong_master_fails_without_replacement_or_db_changes(self):
        ref = self.put()
        original_db = self.vault.path.read_bytes()
        original_master = self.vault.master_key_path.read_bytes()
        self.vault.master_key_path.unlink()
        with self.assertRaises(KeyVaultError):
            self.put()
        self.assertFalse(self.vault.master_key_path.exists())
        self.vault.master_key_path.write_bytes(os.urandom(32))
        self.vault.master_key_path.chmod(0o600)
        with self.assertRaises(KeyVaultError):
            self.put()
        with self.assertRaises(KeyVaultError):
            self.vault.get("providers", ref, self.context)
        self.assertEqual(self.vault.path.read_bytes(), original_db)
        self.vault.master_key_path.write_bytes(original_master)
        self.assertEqual(self.vault.get("providers", ref, self.context), self.secret)

    def test_permissions_and_symlinks_are_rejected(self):
        ref = self.put()
        for path in (self.vault.path, self.vault.master_key_path):
            path.chmod(0o644)
            with self.assertRaises(KeyVaultError):
                self.vault.get("providers", ref, self.context)
            path.chmod(0o600)
        target = self.root / "master-target"
        self.vault.master_key_path.rename(target)
        self.vault.master_key_path.symlink_to(target)
        with self.assertRaises(KeyVaultError):
            self.vault.get("providers", ref, self.context)

    def test_concurrent_first_writes_share_one_master_and_pruning_is_scope_local(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            refs = list(pool.map(lambda i: self.put("providers" if i % 2 else "classifiers"), range(12)))
        for i, ref in enumerate(refs):
            scope = "providers" if i % 2 else "classifiers"
            self.assertEqual(self.vault.get(scope, ref, self.context), self.secret)
        self.vault.prune("providers", {refs[1]})
        for i in range(0, 12, 2):
            self.assertEqual(self.vault.get("classifiers", refs[i], self.context), self.secret)
        self.assertEqual(self.vault.get("providers", refs[1], self.context), self.secret)
        with self.assertRaises(KeyVaultError):
            self.vault.get("providers", refs[3], self.context)


if __name__ == "__main__":
    unittest.main()

"""Offline migration uses only synthetic API keys and temporary files."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from backend.access_store import AccessStore, AccessStoreError
from backend.classifier_store import ClassifierConnectionStore, ClassifierStoreError
from backend.jev import JevSettings
from backend.luna import LunaSettings
from scripts.migrate_api_keys import prepare


class KeyMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.access = self.root / "connections-access.json"
        self.classifier = self.root / "classifier-connections.json"
        self.env = self.root / ".env"
        self.managed = self.root / ".env.managed"
        self.output = self.root / "stage"
        self.virtual = "sk-auto-" + "X" * 43
        self.provider = "synthetic-provider-secret-long-enough"
        self.jev = "synthetic-jev-secret-long-enough"
        self.luna = "synthetic-luna-secret-long-enough"
        doc = {"version": 1, "revision": 7, "providers": [{"id": "alpha", "name": "Alpha", "type": "openai",
               "base_url": "https://alpha.example.test/v1", "api_key": self.provider, "model_whitelist": [], "enabled": True}],
               "virtual_keys": [{"id": "key-old", "name": "Legacy", "key_digest": hashlib.sha256(self.virtual.encode()).hexdigest(),
               "key_prefix": self.virtual[:12], "provider_ids": ["alpha"], "model_ids": ["sol"], "auto_enabled": False,
               "policy_id": None, "enabled": True, "created_at": "2026-11-14T00:00:00+00:00"}]}
        self.access.write_text(json.dumps(doc))
        self.classifier.write_text(json.dumps({"version": 1, "revision": 3, "connections": {"luna": {
            "api_key": self.luna, "base_url": "https://luna.example.test/v1", "model": "luna",
            "timeout_seconds": 12, "json_mode": True}}}))
        self.env.write_text(f'typeai_api_key="{self.jev}"\ntypeai_base_url=https://jev.example.test\n')
        self.managed.write_text("AUTO_LLM_MODE=managed\nAUTO_LLM_COOKIE_SECURE=true\n")
        for path in (self.access, self.classifier, self.env, self.managed):
            path.chmod(0o600)

    def migrate(self):
        return prepare(access_path=self.access, classifier_path=self.classifier, env_path=self.env,
                       managed_env_path=self.managed, output=self.output)

    def test_migration_preserves_active_values_and_never_writes_plaintext_to_stage(self):
        originals = {p: p.read_bytes() for p in (self.access, self.classifier, self.env, self.managed)}
        with self.assertRaises(AccessStoreError):
            AccessStore(self.access).snapshot()
        with self.assertRaises(ClassifierStoreError):
            ClassifierConnectionStore(self.classifier).snapshot(JevSettings(), LunaSettings())
        report = self.migrate()
        self.assertEqual((report["providers"], report["virtual_keys"], report["classifier_connections"]), (1, 1, 2))
        for path, before in originals.items():
            self.assertEqual(path.read_bytes(), before)
        for path in self.output.rglob("*"):
            if path.is_file():
                for secret in (self.virtual, self.provider, self.jev, self.luna):
                    self.assertNotIn(secret.encode(), path.read_bytes())
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        access = AccessStore(self.output / "connections-access.json")
        self.assertEqual(access.snapshot()["providers"][0]["api_key"], self.provider)
        self.assertEqual(access.authenticate(self.virtual)["id"], "key-old")
        self.assertFalse(access.public_snapshot()["virtual_keys"][0]["key_revealable"])
        classified = ClassifierConnectionStore(self.output / "classifier-connections.json").snapshot(
            JevSettings(base_url="https://jev.example.test"), LunaSettings())
        self.assertEqual(classified.jev.api_key, self.jev)
        self.assertEqual(classified.luna.api_key, self.luna)
        self.assertEqual(access.revision, 7)
        self.assertEqual(classified.revision, 3)

    def test_unknown_api_key_environment_name_fails_closed_without_altering_source(self):
        self.env.write_text(self.env.read_text() + "OTHER_API_KEY=synthetic-unmapped-secret\n")
        before = self.env.read_bytes()
        with self.assertRaises(RuntimeError):
            self.migrate()
        self.assertEqual(self.env.read_bytes(), before)
        for path in self.output.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"synthetic-unmapped-secret", path.read_bytes())

    def test_historical_backup_preparation_is_encrypted_and_does_not_replace_originals(self):
        backups = self.root / "backups" / "previous"
        backups.mkdir(parents=True)
        paths = [backups / "jev_environment.private", backups / "classifier_connections.private"]
        paths[0].write_bytes(self.env.read_bytes())
        paths[1].write_bytes(self.classifier.read_bytes())
        before = {p: p.read_bytes() for p in paths}
        result = prepare(access_path=self.access, classifier_path=self.classifier, env_path=self.env,
                         managed_env_path=self.managed, output=self.output, archive_backup_dir=backups.parent)
        self.assertEqual(result["historical_backups_archived"], 2)
        for path, content in before.items():
            self.assertEqual(path.read_bytes(), content)
        manifest = json.loads((self.output / "migration-manifest.json").read_text())
        self.assertEqual(len(manifest["historical_backups"]), 2)
        for path in self.output.rglob("*"):
            if path.is_file():
                self.assertNotIn(self.jev.encode(), path.read_bytes())
                self.assertNotIn(self.luna.encode(), path.read_bytes())


if __name__ == "__main__":
    unittest.main()

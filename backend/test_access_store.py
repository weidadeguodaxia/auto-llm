"""Private access-store checks with synthetic credentials and isolated files."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
import sqlite3
from unittest.mock import patch

from backend.access_store import AccessStore, AccessStoreError


class AccessStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "private" / "access.json"
        self.store = AccessStore(self.path)
        self.provider = {"id": "provider-a", "name": "Synthetic A", "type": "openai",
                         "base_url": "https://upstream.example.test/v1",
                         "api_key": "synthetic-provider-credential", "model_whitelist": [], "enabled": True}

    def assert_code(self, code, operation, *args, **kwargs):
        with self.assertRaises(AccessStoreError) as raised:
            operation(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)
        self.assertNotIn(str(self.path), str(raised.exception))
        self.assertNotIn(self.provider["api_key"], str(raised.exception))

    def add_provider(self):
        return self.store.create_provider(self.provider, self.store.revision)

    def add_key(self, **updates):
        return self.store.create_key({"name": "Synthetic client", "provider_ids": ["provider-a"],
                                     "model_ids": ["sol"], **updates}, self.store.revision)

    def test_absent_file_is_read_only_and_empty(self):
        self.assertEqual(self.store.snapshot(), {"revision": 0, "providers": [], "virtual_keys": []})
        self.assertEqual(self.store.public_snapshot(), self.store.snapshot())
        self.assertFalse(self.path.parent.exists())

    def test_provider_persistence_permissions_and_redaction(self):
        result = self.add_provider()
        self.assertEqual(result["id"], "provider-a")
        self.assertTrue(result["api_key_configured"])
        self.assertNotIn("api_key", result)
        self.assertNotIn(self.provider["api_key"], json.dumps(self.store.public_snapshot()))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(Path(str(self.path) + ".lock").stat().st_mode & 0o777, 0o600)
        reopened = AccessStore(self.path)
        self.assertEqual(reopened.snapshot(), self.store.snapshot())
        snapshot = self.store.snapshot()
        snapshot["providers"][0]["api_key"] = "modified-local-copy"
        self.assertEqual(reopened.snapshot()["providers"][0]["api_key"], self.provider["api_key"])

    def test_generated_virtual_key_can_be_revealed_but_metadata_is_redacted(self):
        self.add_provider()
        record, raw = self.add_key()
        self.assertTrue(raw.startswith("sk-auto-"))
        self.assertEqual(record["key_prefix"], raw[:12])
        self.assertEqual(len(record["key_prefix"]), 12)
        self.assertNotIn("key_digest", record)
        self.assertTrue(record["key_revealable"])
        self.assertNotIn("key_secret", record)
        self.assertNotIn("key_secret_ref", record)
        self.assertNotIn(raw, self.path.read_text())
        self.assertNotIn(raw.encode(), self.store.vault.path.read_bytes())
        self.assertNotIn(self.provider["api_key"], self.path.read_text())
        self.assertNotIn(self.provider["api_key"].encode(), self.store.vault.path.read_bytes())
        self.assertEqual(AccessStore(self.path).reveal_key(record["id"]), raw)
        public_key = self.store.public_snapshot()["virtual_keys"][0]
        self.assertEqual(public_key["key_suffix"], raw[-4:])
        self.assertNotIn(raw, json.dumps(public_key))
        private = self.store.authenticate(raw)
        self.assertEqual(private["id"], record["id"])
        self.assertEqual(private["key_digest"], hashlib.sha256(raw.encode()).hexdigest())
        self.assertNotIn(private["key_digest"], json.dumps(self.store.public_snapshot()))
        self.assertEqual(AccessStore(self.path).authenticate(raw)["id"], record["id"])
        second, other = self.add_key(name="Other client")
        self.assertNotEqual(raw, other)
        self.assertNotEqual(second["id"], record["id"])

    def test_legacy_digest_only_key_remains_usable_without_rewriting_or_rotation(self):
        self.add_provider()
        record, raw = self.add_key()
        document = json.loads(self.path.read_text())
        del document["virtual_keys"][0]["key_secret_ref"]
        self.path.write_text(json.dumps(document))
        before = self.path.read_bytes()
        public_key = self.store.public_snapshot()["virtual_keys"][0]
        self.assertFalse(public_key["key_revealable"])
        self.assertIsNone(public_key["key_suffix"])
        self.assertEqual(self.store.authenticate(raw)["id"], record["id"])
        self.assert_code("key_unavailable", self.store.reveal_key, record["id"])
        self.assert_code("not_found", self.store.reveal_key, "missing")
        self.assertEqual(self.path.read_bytes(), before)
        self.store.update_key(record["id"], {"name": "Renamed"}, self.store.revision)
        self.assert_code("key_unavailable", self.store.reveal_key, record["id"])
        self.assertEqual(self.store.authenticate(raw)["id"], record["id"])

    def test_reveal_retains_identity_across_edits_and_rejects_deleted_keys(self):
        self.add_provider()
        record, raw = self.add_key()
        self.store.update_key(record["id"], {"name": "Renamed", "enabled": False}, self.store.revision)
        self.assertEqual(self.store.reveal_key(record["id"]), raw)
        self.store.delete_key(record["id"], self.store.revision)
        self.assert_code("not_found", self.store.reveal_key, record["id"])

    def test_saved_secret_must_match_digest_and_cannot_leak_into_metadata(self):
        self.add_provider()
        record, raw = self.add_key()
        document = json.loads(self.path.read_text())
        for field, value in (("key_secret", raw), ("key_secret_ref", None), ("name", raw)):
            changed = json.loads(json.dumps(document))
            changed["virtual_keys"][0][field] = value
            self.path.write_text(json.dumps(changed))
            self.assert_code("corrupt", self.store.snapshot)

    def test_swapped_key_ciphertext_reference_cannot_reveal_another_key(self):
        self.add_provider()
        first, _ = self.add_key()
        self.add_key(name="Second")
        document = json.loads(self.path.read_text())
        document["virtual_keys"][0]["key_secret_ref"] = document["virtual_keys"][1]["key_secret_ref"]
        self.path.write_text(json.dumps(document))
        self.assert_code("storage_error", self.store.reveal_key, first["id"])

    def test_failed_grant_write_cannot_authorize_or_reveal_orphan_ciphertext(self):
        self.add_provider()
        before = self.path.read_bytes()
        with patch.object(self.store, "_write", side_effect=AccessStoreError("storage_error")):
            self.assert_code("storage_error", self.add_key)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.store.public_snapshot()["virtual_keys"], [])
        # A later successful save removes the unreachable encrypted residue.
        self.store.update_provider("provider-a", {"name": "Updated"}, self.store.revision)
        with sqlite3.connect(self.store.vault.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM secrets WHERE scope='virtual_keys'").fetchone()[0], 0)

    def test_explicit_legacy_migration_preserves_credentials_and_grants(self):
        self.add_provider()
        record, raw = self.add_key()
        legacy = self.store.snapshot()
        del legacy["virtual_keys"][0]["key_secret_ref"]
        self.path.write_text(json.dumps({"version": 1, **legacy}))
        self.assert_code("storage_error", self.store.snapshot)
        self.store = AccessStore(self.path, allow_legacy=True)
        before = self.store.snapshot()
        self.store.migrate_credentials(self.store.revision)
        migrated = self.store.snapshot()
        self.assertEqual(migrated["providers"], before["providers"])
        self.assertEqual(migrated["virtual_keys"], before["virtual_keys"])
        self.assertNotIn(self.provider["api_key"], self.path.read_text())
        self.assertEqual(self.store.authenticate(raw)["id"], record["id"])

    def test_authentication_rejects_unknown_disabled_and_deleted_keys(self):
        self.add_provider()
        record, raw = self.add_key()
        for invalid in ("", "synthetic-upstream-key", "sk-auto-" + "x" * 43, raw + "\n", None):
            self.assert_code("invalid_key", self.store.authenticate, invalid)
        self.store.update_key(record["id"], {"enabled": False}, self.store.revision)
        self.assert_code("invalid_key", self.store.authenticate, raw)
        self.store.update_key(record["id"], {"enabled": True}, self.store.revision)
        self.assertEqual(self.store.authenticate(raw)["id"], record["id"])
        self.store.delete_key(record["id"], self.store.revision)
        self.assert_code("invalid_key", self.store.authenticate, raw)

    def test_stale_revision_cannot_overwrite(self):
        self.add_provider()
        before = self.path.read_bytes()
        self.assert_code("conflict", self.store.update_provider, "provider-a", {"name": "Other"}, 0)
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual(self.store.revision, 1)

    def test_concurrent_instances_have_one_winner(self):
        self.add_provider()
        def update(number):
            try:
                AccessStore(self.path).update_provider("provider-a", {"name": f"Client {number}"}, 1)
                return "saved"
            except AccessStoreError as error:
                return error.code
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(update, (1, 2)))
        self.assertCountEqual(results, ["saved", "conflict"])
        self.assertEqual(self.store.revision, 2)

    def test_target_change_requires_replacement_key_or_explicit_clear(self):
        self.add_provider()
        before = self.path.read_bytes()
        for api_key in (None, ""):
            self.assert_code("key_required", self.store.update_provider, "provider-a",
                             {"base_url": "https://another.example.test/v1", "api_key": api_key}, 1)
            self.assertEqual(self.path.read_bytes(), before)
        updated = self.store.update_provider("provider-a", {"base_url": "https://another.example.test/v1",
                                             "api_key": "synthetic-replacement-credential"}, 1)
        self.assertTrue(updated["api_key_configured"])
        self.assertEqual(self.store.snapshot()["providers"][0]["api_key"], "synthetic-replacement-credential")
        updated = self.store.update_provider("provider-a", {"base_url": "https://third.example.test",
                                                            "clear_api_key": True}, 2)
        self.assertFalse(updated["api_key_configured"])
        self.assertEqual(self.store.snapshot()["providers"][0]["api_key"], "")
        self.assertEqual(updated["base_url"], "https://third.example.test/v1")

    def test_empty_key_preserves_same_connection(self):
        self.add_provider()
        self.store.update_provider("provider-a", {"name": "Updated", "api_key": ""}, 1)
        self.assertEqual(self.store.snapshot()["providers"][0]["api_key"], self.provider["api_key"])
        self.assert_code("invalid_configuration", self.store.update_provider, "provider-a",
                         {"clear_api_key": True, "api_key": "synthetic-replacement"}, 2)

    def test_whitelist_is_deduplicated_and_provider_names_are_unique(self):
        self.add_provider()
        result = self.store.update_provider("provider-a", {"model_whitelist": ["gpt-sol", "gpt-sol", "gpt-luna"]}, 1)
        self.assertEqual(result["model_whitelist"], ["gpt-sol", "gpt-luna"])
        self.assert_code("invalid_configuration", self.store.create_provider,
                         {**self.provider, "id": "other", "name": "synthetic a"}, 2)
        result = self.store.create_provider({**self.provider, "id": "provider-b", "name": "Synthetic B"}, 2)
        self.assertEqual(result["id"], "provider-b")

    def test_unsupported_provider_type_and_invalid_urls_are_rejected(self):
        invalid = ["http://upstream.example.test", "https://user:pass@upstream.example.test",
                   "https://upstream.example.test/v1?key=anything", "https://upstream.example.test/#",
                   "https://upstream.example.test/other", "https://upstream.example.test:0",
                   "https://upstream.example.test/../v1", "https://upstream.example.test\\other"]
        for url in invalid:
            self.assert_code("invalid_configuration", self.store.create_provider, {**self.provider, "base_url": url}, 0)
        self.assert_code("invalid_configuration", self.store.create_provider, {**self.provider, "type": "other"}, 0)
        self.assertFalse(self.path.exists())
        local = self.store.create_provider({**self.provider, "base_url": "http://127.0.0.1:54321"}, 0)
        self.assertEqual(local["base_url"], "http://127.0.0.1:54321/v1")

    def test_unknown_fields_and_immutable_identifiers_are_rejected(self):
        self.add_provider()
        for values in ({"api_key_configured": True}, {"id": "provider-new"}, {"enabled": 1}):
            self.assert_code("invalid_configuration", self.store.update_provider, "provider-a", values, 1)
        self.assert_code("invalid_configuration", self.store.create_key,
                         {"name": "Client", "provider_ids": ["provider-a"], "model_ids": ["sol"], "key_digest": "x"}, 1)

    def test_provider_references_exist_and_catalog_selection_may_be_empty(self):
        self.add_provider()
        for values in ({"provider_ids": []}, {"provider_ids": ["missing"]},
                       {"auto_enabled": True, "policy_id": None}):
            self.assert_code("invalid_configuration", self.add_key, **values)
        record, raw = self.add_key(model_ids=[])
        self.assertEqual(record["model_ids"], [])
        self.assertTrue(self.store.authenticate(raw)["enabled"])
        record, raw = self.add_key(auto_enabled=True, policy_id="dev-auto")
        self.assertEqual(record["model_ids"], [])
        self.assertEqual(self.store.authenticate(raw)["policy_id"], "dev-auto")

    def test_referenced_provider_cannot_be_deleted(self):
        self.add_provider()
        record, _ = self.add_key()
        self.assert_code("in_use", self.store.delete_provider, "provider-a", 2)
        self.store.delete_key(record["id"], 2)
        self.store.delete_provider("provider-a", 3)
        self.assertEqual(self.store.snapshot()["providers"], [])

    def test_validator_observes_proposed_private_snapshot_and_failure_never_commits(self):
        self.add_provider()
        before = self.path.read_bytes()
        def reject(snapshot):
            self.assertEqual(snapshot["revision"], 2)
            self.assertEqual(snapshot["providers"][0]["api_key"], self.provider["api_key"])
            self.assertEqual(snapshot["providers"][0]["name"], "Proposed")
            raise RuntimeError("synthetic external relation failure")
        with self.assertRaisesRegex(RuntimeError, "synthetic external relation failure"):
            self.store.update_provider("provider-a", {"name": "Proposed"}, 1, validate=reject)
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual(self.store.revision, 1)

    def test_corrupt_document_is_not_replaced(self):
        self.add_provider()
        invalid = ["{", '{"version":1,"version":1}',
                   json.dumps({**json.loads(self.path.read_text()), "revision": 0}),
                   json.dumps({**json.loads(self.path.read_text()), "unknown": "value"})]
        for raw in invalid:
            self.path.write_text(raw)
            before = self.path.read_bytes()
            self.assert_code("corrupt", self.store.snapshot)
            self.assert_code("corrupt", self.store.create_provider, self.provider, 1)
            self.assertEqual(before, self.path.read_bytes())

    def test_public_permissions_and_symlink_are_refused(self):
        self.add_provider()
        self.path.chmod(0o644)
        self.assert_code("corrupt", self.store.snapshot)
        self.path.chmod(0o600)
        self.path.parent.chmod(0o755)
        self.assert_code("storage_error", self.store.update_provider, "provider-a", {"name": "Other"}, 1)
        self.path.parent.chmod(0o700)
        target = self.path.with_name("target.json")
        self.path.rename(target)
        self.path.symlink_to(target)
        self.assert_code("storage_error", self.store.snapshot)

    def test_known_provider_secret_cannot_be_embedded_in_public_metadata(self):
        self.add_provider()
        self.assert_code("invalid_configuration", self.store.update_provider, "provider-a",
                         {"name": self.provider["api_key"]}, 1)


if __name__ == "__main__":
    unittest.main()

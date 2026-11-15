"""Private classifier storage tests using synthetic credentials only."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
import stat
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend.classifier_store import ClassifierConnectionStore, ClassifierStoreError
from backend.jev import JevSettings
from backend.luna import LunaSettings


class ClassifierConnectionStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "private" / "classifiers.json"
        self.store = ClassifierConnectionStore(self.path)
        self.jev = JevSettings(api_key="synthetic-environment-jev-key", base_url="https://jev.example.test",
                               model="jev-latest", timeout_seconds=6)
        self.luna = LunaSettings(api_key="synthetic-environment-luna-key", base_url="https://luna.example.test/v1")

    def snapshot(self):
        return self.store.snapshot(self.jev, self.luna)

    def save(self, source, values, revision=0, **kwargs):
        return self.store.save(source, values, self.jev, self.luna, expected_revision=revision, **kwargs)

    def assert_code(self, code, operation, *args, **kwargs):
        with self.assertRaises(ClassifierStoreError) as raised:
            operation(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)
        for forbidden in (str(self.path), self.jev.api_key, self.luna.api_key):
            self.assertNotIn(forbidden, str(raised.exception))

    def private_write(self, text):
        self.path.parent.mkdir(mode=0o700, exist_ok=True)
        self.path.write_text(text)
        self.path.chmod(0o600)

    def test_absent_file_keeps_dynamic_defaults_without_any_writes(self):
        snapshot = self.snapshot()
        self.assertIs(snapshot.jev, self.jev)
        self.assertIs(snapshot.luna, self.luna)
        self.assertEqual((snapshot.revision, snapshot.overrides), (0, ()))
        self.assertFalse(self.path.parent.exists())
        newer = replace(self.jev, model="new-environment-model")
        self.assertIs(self.store.snapshot(newer, self.luna).jev, newer)
        self.assertNotIn(self.jev.api_key, repr(snapshot))
        self.assertNotIn(self.luna.api_key, repr(snapshot))

    def test_save_is_private_and_only_copies_edited_connection(self):
        result = self.save("luna", {"api_key": "synthetic-new-luna-key", "json_mode": False})
        self.assertEqual(result.revision, 1)
        self.assertEqual(result.overrides, ("luna",))
        self.assertEqual(result.luna.api_key, "synthetic-new-luna-key")
        self.assertFalse(result.luna.json_mode)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(Path(str(self.path) + ".lock").stat().st_mode & 0o777, 0o600)
        raw = self.path.read_text()
        self.assertNotIn(self.jev.api_key, raw)
        self.assertNotIn(self.luna.api_key, raw)
        self.assertNotIn("synthetic-new-luna-key", raw)
        self.assertNotIn(b"synthetic-new-luna-key", self.store.vault.path.read_bytes())
        self.assertEqual(set(json.loads(raw)["connections"]), {"luna"})
        reopened = ClassifierConnectionStore(self.path).snapshot(self.jev, self.luna)
        self.assertEqual(reopened, result)

    def test_same_endpoint_retains_key_for_model_and_timeout_edit(self):
        result = self.save("jev", {"base_url": "https://JEV.example.test:443/v1/systemone",
                                    "model": "jev-next", "timeout_seconds": 9, "api_key": ""})
        self.assertEqual(result.jev.api_key, self.jev.api_key)
        self.assertEqual(result.jev.model, "jev-next")
        self.assertEqual(result.jev.timeout_seconds, 9)
        result = self.save("jev", {"timeout_seconds": 10, "api_key": None}, revision=1)
        self.assertEqual(result.jev.api_key, self.jev.api_key)
        self.assertEqual(result.revision, 2)

    def test_cleared_key_does_not_reappear_from_environment_on_reload(self):
        result = self.save("luna", {"clear_api_key": True})
        self.assertEqual(result.luna.api_key, "")
        self.assertFalse(result.luna.configured)
        reopened = self.snapshot()
        self.assertEqual(reopened.luna.api_key, "")
        self.assertEqual(reopened.jev, self.jev)
        self.assertNotIn(self.luna.api_key, self.path.read_text())

    def test_target_change_requires_a_fresh_key_and_failure_is_unchanged(self):
        self.save("luna", {"model": "luna-next"})
        before = self.path.read_bytes()
        for target in ("https://another.example.test/v1", "https://luna.example.test/other/v1"):
            self.assert_code("key_required", self.save, "luna", {"base_url": target}, revision=1)
            self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.snapshot().revision, 1)

    def test_new_target_with_replacement_key_commits_as_one_connection(self):
        new_key = "synthetic-bound-replacement-key"
        result = self.save("luna", {"base_url": "https://new.example.test/v1", "api_key": new_key})
        self.assertEqual(result.luna.base_url, "https://new.example.test/v1")
        self.assertEqual(result.luna.api_key, new_key)
        self.assertNotIn(self.luna.api_key, self.path.read_text())

    def test_changed_target_can_explicitly_clear_instead_of_forwarding_old_key(self):
        result = self.save("jev", {"base_url": "https://new.example.test/v1/systemone", "clear_api_key": True})
        self.assertEqual(result.jev.api_key, "")
        self.assertFalse(result.jev.configured)

    def test_clear_and_replace_are_mutually_exclusive(self):
        self.assert_code("invalid_configuration", self.save, "jev",
                         {"clear_api_key": True, "api_key": "synthetic-replacement-key"})
        self.assertFalse(self.path.exists())

    def test_invalid_urls_cannot_become_credential_destinations(self):
        invalid = ["http://plain.example.test", "https://user:secret@example.test", "https://example.test/?x=1",
                   "https://example.test/?", "https://example.test/#", "https://example.test/#part",
                   "https://example.test/space path", "https://example.test\\evil", "https://example.test:0",
                   "https://example.test\n", "https://example.test:invalid"]
        for target in invalid:
            with self.subTest(target=repr(target)):
                self.assert_code("invalid_configuration", self.save, "jev",
                                 {"base_url": target, "api_key": "synthetic-new-key"})
        self.assertFalse(self.path.exists())

    def test_service_origin_rejects_case_root_dot_and_default_port_aliases(self):
        for source in ("jev", "luna"):
            self.assert_code("invalid_configuration", self.save, source,
                {"base_url": "https://AUTO-LLM.EXAMPLE.TEST.:443/v1", "api_key": "synthetic-new-key"},
                prohibited_origins=("https://auto-llm.example.test",))
        self.assertFalse(self.path.exists())

    def test_luna_rejects_recursive_models_even_when_key_is_cleared(self):
        for model in ("auto", "dev-auto", "custom-policy"):
            self.assert_code("invalid_configuration", self.save, "luna",
                             {"model": model, "clear_api_key": True}, prohibited_models=("custom-policy",))

    def test_invalid_fields_numbers_and_header_keys_are_rejected(self):
        bad = [{"timeout_seconds": True}, {"timeout_seconds": float("nan")}, {"timeout_seconds": float("inf")},
               {"timeout_seconds": 10 ** 400}, {"timeout_seconds": 0}, {"timeout_seconds": 121},
               {"api_key": "bad key"}, {"api_key": "bad\nheader"}, {"api_key": "x" * 4097},
               {"api_key": 123}, {"clear_api_key": "true"}, {"model": ""}, {"model": "\ud800"},
               {"model": "bad\x7f"}, {"business_api_key": "synthetic-key"}, {"json_mode": False}]
        for values in bad:
            with self.subTest(fields=list(values)):
                self.assert_code("invalid_configuration", self.save, "jev", values)
        self.assert_code("invalid_configuration", self.save, "luna", {"json_mode": None})
        self.assert_code("invalid_configuration", self.save, [], {})
        self.assertFalse(self.path.exists())

    def test_old_or_new_key_cannot_be_reflected_in_public_fields(self):
        for values in ({"model": self.jev.api_key}, {"base_url": "https://example.test/" + self.jev.api_key},
                       {"model": self.jev.api_key, "clear_api_key": True},
                       {"model": self.luna.api_key},
                       {"model": "synthetic-new-key", "api_key": "synthetic-new-key"}):
            self.assert_code("invalid_configuration", self.save, "jev", values)

    def test_revision_conflict_across_store_instances_preserves_both_sources(self):
        other = ClassifierConnectionStore(self.path)
        self.save("jev", {"model": "jev-next"})
        self.assert_code("conflict", other.save, "luna", {"model": "luna-next"}, self.jev, self.luna,
                         expected_revision=0)
        result = other.save("luna", {"model": "luna-next"}, self.jev, self.luna, expected_revision=1)
        self.assertEqual(result.revision, 2)
        self.assertEqual(result.jev.model, "jev-next")
        self.assertEqual(result.luna.model, "luna-next")

    def test_concurrent_same_revision_has_exactly_one_winner(self):
        self.path.parent.mkdir(mode=0o700)

        def save(index):
            try:
                return ClassifierConnectionStore(self.path).save("jev", {"model": f"jev-{index}"},
                    self.jev, self.luna, expected_revision=0).revision
            except ClassifierStoreError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(save, range(4)))
        self.assertEqual(results.count(1), 1)
        self.assertEqual(results.count("conflict"), 3)
        self.assertEqual(self.snapshot().revision, 1)

    def test_corrupt_private_document_does_not_fall_back_to_environment(self):
        for document in ("not-json", '{"version":1,"version":1,"revision":1,"connections":{}}',
                         '{"version":true,"revision":1,"connections":{}}',
                         '{"version":1,"revision":1,"connections":{"jev":{"api_key":"synthetic-secret"}}}',
                         '{"version":1,"revision":1,"connections":{},"secret":"synthetic-secret"}'):
            self.private_write(document)
            self.assert_code("corrupt", self.snapshot)

    def test_unsafe_existing_file_or_parent_is_not_silently_chmodded(self):
        self.save("jev", {"model": "jev-next"})
        self.path.chmod(0o644)
        self.assert_code("corrupt", self.snapshot)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o644)
        self.path.chmod(0o600)
        self.path.parent.chmod(0o755)
        self.assert_code("storage_error", self.save, "jev", {"model": "jev-after"}, revision=1)
        self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o755)

    def test_atomic_replace_or_file_fsync_failure_leaves_original_untouched(self):
        self.save("jev", {"model": "jev-before"})
        before = self.path.read_bytes()
        for operation in ("os.replace", "os.fsync"):
            with patch("backend.classifier_store." + operation, side_effect=OSError("synthetic-sensitive-error")):
                self.assert_code("storage_error", self.save, "jev", {"model": "jev-after"}, revision=1)
            self.assertEqual(self.path.read_bytes(), before)
            self.assertFalse(list(self.path.parent.glob(".classifier-*")))

    def test_symlink_file_is_not_followed(self):
        target = Path(self.temp.name) / "external.json"
        target.write_text("synthetic secret")
        self.path.parent.mkdir(mode=0o700)
        self.path.symlink_to(target)
        self.assert_code("storage_error", self.snapshot)
        self.assertEqual(target.read_text(), "synthetic secret")

    def test_new_service_origin_protection_is_rechecked_for_saved_jev(self):
        self.save("jev", {"model": "jev-next"})
        changed = replace(self.luna, prohibited_origins=("https://jev.example.test",))
        self.assert_code("corrupt", self.store.snapshot, self.jev, changed)

    def test_directory_fsync_after_commit_does_not_report_a_false_failure(self):
        real_fsync = os.fsync
        def fsync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError("synthetic unsupported directory fsync")
            real_fsync(fd)

        with patch("backend.classifier_store.os.fsync", side_effect=fsync):
            result = self.save("jev", {"model": "jev-next"})
        self.assertEqual(result.revision, 1)
        self.assertEqual(self.snapshot().jev.model, "jev-next")


if __name__ == "__main__":
    unittest.main()

import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from backend.config_store import ConfigStore, ConfigStoreError


def config(version="v1", reasoning="处理疑难任务"):
    return {
        "models": [{"id": "auto"}, {"id": "sol", "upstream": "model-sol"}],
        "policies": [{"id": "default", "name": "开发", "tier_models": {"REASONING": "sol"}}],
        "default_policy": "default",
        "fallback": {"jev_base_url": "", "llm_base_url": "https://example.test/v1", "classifier": "luna"},
        "rubric": {"version": version, "tiers": {"REASONING": reasoning}},
    }


class ConfigStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "new-dir" / "config.db"
        self.store = ConfigStore(self.path)
        self.addCleanup(self.store.close)

    def assert_code(self, code, callable_, *args, **kwargs):
        with self.assertRaises(ConfigStoreError) as raised:
            callable_(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)
        self.assertNotIn(str(self.path), str(raised.exception))
        return raised.exception

    def test_new_storage_has_private_permissions_and_is_empty(self):
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.store.revision, 0)
        self.assertIsNone(self.store.load())
        self.assertEqual(self.store.history(), [])
        self.assertEqual(self.store.known_rubrics(), {})

    def test_existing_parent_permissions_are_untouched(self):
        parent = Path(self.temp.name) / "existing"
        parent.mkdir(mode=0o755)
        parent.chmod(0o755)
        other = ConfigStore(parent / "config.db")
        self.addCleanup(other.close)
        self.assertEqual(parent.stat().st_mode & 0o777, 0o755)
        self.assertEqual((parent / "config.db").stat().st_mode & 0o777, 0o600)

    def test_save_reopen_and_metadata_only_history(self):
        original = config()
        self.assertEqual(self.store.save(original, expected_revision=0), 1)
        original["policies"][0]["name"] = "after saving"
        self.assertEqual(self.store.load()["policies"][0]["name"], "开发")
        updated = config("v2", "新职责")
        self.assertEqual(self.store.save(updated, expected_revision=1), 2)
        self.store.close()
        reopened = ConfigStore(self.path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.load(), updated)
        self.assertEqual(reopened.revision, 2)
        self.assertEqual(reopened.get_revision(1)["rubric"]["version"], "v1")
        self.assertEqual(reopened.known_rubrics(), {"v1": {"REASONING": "处理疑难任务"}, "v2": {"REASONING": "新职责"}})
        history = reopened.history()
        self.assertEqual([row["revision"] for row in history], [2, 1])
        self.assertEqual([row["active"] for row in history], [True, False])
        self.assertEqual(set(history[0]), {"revision", "created_at", "active"})
        self.assertNotIn("新职责", json.dumps(history, ensure_ascii=False))

    def test_conflict_and_validation_fail_without_changing_active_record(self):
        original = config()
        self.store.save(original, expected_revision=0)
        self.assert_code("conflict", self.store.save, config("v2"), expected_revision=0)
        self.assert_code("conflict", self.store.save, config("v2"), expected_revision=True)
        self.assert_code("rubric_conflict", self.store.save, config("v1", "不一致职责"), expected_revision=1)
        self.assertEqual(self.store.revision, 1)
        self.assertEqual(self.store.load(), original)
        self.assertEqual(len(self.store.history()), 1)

    def test_database_write_failure_rolls_back_and_does_not_expose_error(self):
        original = config()
        self.store.save(original)
        with sqlite3.connect(self.path) as connection:
            connection.execute("CREATE TRIGGER deny_revision BEFORE INSERT ON revisions "
                               "BEGIN SELECT RAISE(ABORT, 'test-marker-do-not-return'); END")
        error = self.assert_code("storage_error", self.store.save, config("v2"), expected_revision=1)
        self.assertNotIn("test-marker-do-not-return", str(error))
        self.assertEqual(self.store.revision, 1)
        self.assertEqual(self.store.load(), original)
        self.assertEqual(len(self.store.history()), 1)

    def test_rejects_nested_credential_fields_and_url_userinfo_query_fragment(self):
        for key in ["api_key", "apiKey", "password", "Authorization", "access_token", "credential_ref", "clientSecret"]:
            with self.subTest(key=key):
                value = config()
                value["fallback"][key] = "test-marker-never-store"
                self.assert_code("invalid_config", self.store.save, value)
        for url in ["https://user:pass@example.test", "https://example.test/?token=test-marker-never-store", "https://example.test/#secret"]:
            with self.subTest(url=url):
                value = config()
                value["fallback"]["llm_base_url"] = url
                self.assert_code("invalid_config", self.store.save, value)
        value = config()
        value["extra"] = "test-marker-never-store"
        self.assert_code("invalid_config", self.store.save, value)
        value = config()
        value["fallback"]["example"] = float("nan")
        self.assert_code("invalid_config", self.store.save, value)
        self.assertNotIn(b"test-marker-never-store", self.path.read_bytes())
        self.assertIsNone(self.store.load())

    def test_model_ids_and_labels_may_include_token_without_being_secret_fields(self):
        value = config()
        value["models"].extend([
            {"id": "tokenizer", "upstream": "model-tokenizer", "description": "token 分类模型"},
            {"id": "my-token-model", "upstream": "upstream-token-model"},
        ])
        value["policies"][0]["name"] = "token 项目"
        value["policies"][0]["tier_models"]["REASONING"] = "tokenizer"
        value["policies"][0]["upstream_overrides"] = {"tokenizer": "tokenizer-v2", "my-token-model": "model-token-v3"}
        value["policies"][0]["rules"] = [{"id": "token-rule", "label": "token 排查", "keywords": ["token"], "target": "tokenizer", "priority": 1}]
        self.assertEqual(self.store.save(value), 1)
        self.assertEqual(self.store.load(), value)
        self.store.close()
        reopened = ConfigStore(self.path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.load(), value)

    def test_unknown_secret_fields_are_rejected_at_every_structural_level(self):
        for location in ["model", "policy", "rule", "rubric", "tier", "undeclared_override"]:
            with self.subTest(location=location):
                value = config()
                if location == "model":
                    value["models"][1]["api_key"] = "marker-not-stored"
                elif location == "policy":
                    value["policies"][0]["api_key"] = "marker-not-stored"
                elif location == "rule":
                    value["policies"][0]["rules"] = [{"label": "label", "api_key": "marker-not-stored"}]
                elif location == "rubric":
                    value["rubric"]["api_key"] = "marker-not-stored"
                elif location == "tier":
                    value["rubric"]["tiers"]["api_key"] = "marker-not-stored"
                else:
                    value["policies"][0]["upstream_overrides"] = {"api_key": "marker-not-stored"}
                self.assert_code("invalid_config", self.store.save, value)
        self.assertIsNone(self.store.load())
        self.assertNotIn(b"marker-not-stored", self.path.read_bytes())

    def test_restore_creates_new_revision_and_respects_expected_revision(self):
        first = config()
        second = config("v2", "新职责")
        self.store.save(first)
        self.store.save(second)
        self.assert_code("conflict", self.store.restore, 1, expected_revision=1)
        self.assert_code("not_found", self.store.restore, 999, expected_revision=2)
        self.assertEqual(self.store.revision, 2)
        self.assertEqual(self.store.restore(1, expected_revision=2), first)
        self.assertEqual(self.store.revision, 3)
        self.assertEqual(self.store.load(), first)
        self.assertEqual(self.store.get_revision(2), second)
        self.assertEqual([item["revision"] for item in self.store.history()], [3, 2, 1])

    def test_get_revision_and_closed_store_return_safe_errors(self):
        for revision in [1, -1, 0, True, "1"]:
            self.assert_code("not_found", self.store.get_revision, revision)
        self.store.close()
        self.assert_code("storage_error", self.store.load)

    def test_wrong_database_schema_and_bad_database_never_fall_back_to_empty(self):
        for name, content in [("bad.db", b"not a sqlite db"), ("empty.db", b"")]:
            path = Path(self.temp.name) / name
            path.write_bytes(content)
            self.assert_code("corrupt", ConfigStore, path)
            self.assertEqual(path.read_bytes(), content)
        path = Path(self.temp.name) / "other.db"
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE unrelated (text TEXT)")
        before = path.read_bytes()
        self.assert_code("corrupt", ConfigStore, path)
        self.assertEqual(path.read_bytes(), before)

    def test_corrupt_active_or_historical_json_does_not_return_defaults(self):
        self.store.save(config())
        self.store.save(config("v2", "新职责"))
        with sqlite3.connect(self.path) as connection:
            connection.execute("UPDATE revisions SET config_json = ? WHERE revision = 2", ("invalid json",))
        self.assert_code("corrupt", self.store.load)
        self.assert_code("corrupt", self.store.known_rubrics)
        self.store.close()
        reopened = ConfigStore(self.path)
        self.addCleanup(reopened.close)
        self.assert_code("corrupt", reopened.load)
        self.assert_code("corrupt", reopened.save, config("v3"))

    def test_invalid_active_revision_is_corrupt(self):
        self.store.save(config())
        with sqlite3.connect(self.path) as connection:
            connection.execute("UPDATE state SET revision = NULL")
        self.assert_code("corrupt", self.store.load)
        self.assert_code("corrupt", self.store.history)

    def test_ambiguous_json_with_duplicate_fields_is_corrupt(self):
        self.store.save(config())
        with sqlite3.connect(self.path) as connection:
            connection.execute("UPDATE revisions SET config_json = ? WHERE revision = 1", ('{"models": [], "models": []}',))
        self.assert_code("corrupt", self.store.load)

    def test_concurrent_writers_enforce_optimistic_revision(self):
        self.store.save(config())
        other = ConfigStore(self.path)
        self.addCleanup(other.close)
        barrier = threading.Barrier(2)
        outcomes = []

        def save(store, version):
            barrier.wait()
            try:
                outcomes.append(("saved", store.save(config(version, version), expected_revision=1)))
            except ConfigStoreError as error:
                outcomes.append(("error", error.code))

        threads = [threading.Thread(target=save, args=(self.store, "v2")),
                   threading.Thread(target=save, args=(other, "v3"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())
        self.assertCountEqual(outcomes, [("saved", 2), ("error", "conflict")])
        self.assertEqual(self.store.revision, 2)
        self.assertEqual(other.revision, 2)
        self.assertEqual(len(self.store.history()), 2)


if __name__ == "__main__":
    unittest.main()

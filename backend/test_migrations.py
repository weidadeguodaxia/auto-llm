"""Offline migration contracts: temporary databases and synthetic secrets only."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from backend import migrations as m, usage_rollup
from backend.config_store import ConfigStore, ConfigStoreError
from backend.key_vault import KeyVault, KeyVaultError
from backend.route_continuations import PersistentContinuationRoutes, RouteBinding, digest
from backend.usage import UsageStore


class FailOnce(sqlite3.Connection):
    """Inject a transient disk-style failure without changing migration SQL."""
    fail_statement = None
    fail_history_version = None

    def execute(self, sql, parameters=()):
        if (sql == self.fail_statement or
                sql.startswith("INSERT INTO schema_migrations")
                and parameters[0] == self.fail_history_version):
            self.fail_statement = self.fail_history_version = None
            raise sqlite3.OperationalError("synthetic-private-value-must-not-escape")
        return super().execute(sql, parameters)


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.paths = {kind: self.root / f"{kind}.sqlite3" for kind in m.MIGRATIONS}
        self.master = self.root / ".keys" / "master"
        self.env = {m.ENV_PATHS[kind]: str(path) for kind, path in self.paths.items()}
        self.env["AUTO_LLM_SECRETS_KEY_FILE"] = str(self.master)

    def connect(self, kind="config", *, factory=sqlite3.Connection):
        db = sqlite3.connect(self.paths[kind], isolation_level=None, factory=factory)
        self.addCleanup(db.close)
        return db

    def legacy(self, kind, version=1):
        db = self.connect(kind)
        for sql in m.MIGRATIONS[kind][version - 1].schema:
            # Original stores used IF NOT EXISTS. SQLite canonicalizes this.
            sql = sql.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ")
            sql = sql.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ")
            db.execute(sql)
        app, user, _ = m.LEGACY[kind]
        db.execute(f"PRAGMA application_id={app}")
        db.execute(f"PRAGMA user_version={user}")
        if kind == "config":
            db.execute("INSERT INTO revisions VALUES (1,'synthetic-date',?)",
                       (json.dumps({"models": [{"id": "sol"}]}),))
            db.execute("INSERT INTO state VALUES (1,1)")
        if kind == "usage" and version == 2:
            db.execute("INSERT INTO usage_aggregate_state VALUES (1,1)")
        return db

    def new_vault(self, *, legacy=False):
        vault = KeyVault(self.paths["key_vault"], self.master)
        self.context = {"identity": "synthetic", "base_url": "https://synthetic.invalid"}
        self.secret = "synthetic-private-key-never-plaintext"
        self.ref = vault.new_ref()
        vault.put("providers", self.ref, self.context, self.secret)
        if legacy:
            with closing(self.connect("key_vault")) as db:
                db.execute("DROP TABLE schema_migrations")
        return vault

    def rows(self, db):
        return db.execute("SELECT version,name,checksum,adopted FROM schema_migrations ORDER BY version").fetchall()

    def extra_chain(self):
        first = m.MIGRATIONS["config"][0]
        second_schema = (*first.schema, "CREATE TABLE step_two (value INTEGER NOT NULL)")
        second = m.Migration(2, "synthetic_two",
                             (second_schema[-1], "INSERT INTO step_two VALUES (2)"), second_schema)
        third_schema = (*second.schema, "CREATE TABLE step_three (value INTEGER NOT NULL)")
        third = m.Migration(3, "synthetic_three",
                            (third_schema[-1], "INSERT INTO step_three SELECT value+1 FROM step_two"),
                            third_schema)
        return first, second, third

    def cli(self, *args, env=None):
        output = io.StringIO()
        with patch.dict(os.environ, self.env if env is None else env, clear=True), redirect_stdout(output):
            code = m.main(list(args))
        return code, json.loads(output.getvalue())

    def test_jump_executes_every_missing_step_in_order_and_is_idempotent(self):
        db = self.connect()
        with patch.dict(m.MIGRATIONS, {"config": self.extra_chain()[:1]}):
            m.migrate_connection(db, "config", create=True)
        with patch.dict(m.MIGRATIONS, {"config": self.extra_chain()}):
            result = m.migrate_connection(db, "config")
            self.assertEqual((result.from_version, result.to_version, result.applied), (1, 3, (2, 3)))
            self.assertEqual(db.execute("SELECT value FROM step_three").fetchone(), (3,))
            self.assertEqual([row[0] for row in self.rows(db)], [1, 2, 3])
            before = self.rows(db)
            self.assertEqual(m.migrate_connection(db, "config").applied, ())
            self.assertEqual(self.rows(db), before)

    def test_failure_rolls_back_only_failing_step_then_identical_chain_retries(self):
        db = self.connect(factory=FailOnce)
        chain = self.extra_chain()
        with patch.dict(m.MIGRATIONS, {"config": chain}):
            db.fail_statement = chain[2].statements[-1]
            with self.assertRaisesRegex(m.MigrationError, "^migration_failed$"):
                m.migrate_connection(db, "config", create=True)
            self.assertFalse(db.in_transaction)
            self.assertEqual([r[0] for r in self.rows(db)], [1, 2])
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertIsNone(db.execute("SELECT name FROM sqlite_schema WHERE name='step_three'").fetchone())
            result = m.migrate_connection(db, "config")
            self.assertEqual(result.applied, (3,))
            self.assertEqual(db.execute("SELECT value FROM step_three").fetchone(), (3,))

    def test_history_insert_failure_rolls_back_ddl_and_data(self):
        db = self.connect(factory=FailOnce)
        with patch.dict(m.MIGRATIONS, {"config": self.extra_chain()}):
            db.fail_history_version = 3
            with self.assertRaises(m.MigrationError):
                m.migrate_connection(db, "config", create=True)
            self.assertEqual([r[0] for r in self.rows(db)], [1, 2])
            self.assertIsNone(db.execute("SELECT name FROM sqlite_schema WHERE name='step_three'").fetchone())
            self.assertEqual(m.migrate_connection(db, "config").applied, (3,))

    def test_first_step_failure_does_not_leave_empty_history_or_schema(self):
        db = self.connect(factory=FailOnce)
        db.fail_history_version = 1
        with self.assertRaises(m.MigrationError):
            m.migrate_connection(db, "config", create=True)
        self.assertEqual(m._schema(db, history=True), {})
        self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)
        self.assertEqual(m.migrate_connection(db, "config", create=True).applied, (1, 2, 3))

    def test_post_step_schema_validation_and_transaction_controls_fail_closed(self):
        db = self.connect()
        first, second, _ = self.extra_chain()
        with patch.dict(m.MIGRATIONS, {"config": (first,)}):
            m.migrate_connection(db, "config", create=True)
        for statements in ((second.statements[0],), ("COMMIT",), ("PRAGMA user_version=99",)):
            with self.subTest(statements=statements):
                bad = replace(second, statements=statements, schema=first.schema)
                with patch.dict(m.MIGRATIONS, {"config": (first, bad)}), self.assertRaises(m.MigrationError):
                    m.migrate_connection(db, "config")
                self.assertEqual(len(self.rows(db)), 1)
                self.assertIsNone(db.execute("SELECT name FROM sqlite_schema WHERE name='step_two'").fetchone())

    def test_invalid_chain_or_active_transaction_is_rejected_before_writes(self):
        db = self.connect()
        first, second, third = self.extra_chain()
        for chain in ((first, third), (second, first), (first, first)):
            with patch.dict(m.MIGRATIONS, {"config": chain}), self.assertRaisesRegex(m.MigrationError, "invalid_chain"):
                m.migrate_connection(db, "config", create=True)
        db.execute("BEGIN")
        with self.assertRaisesRegex(m.MigrationError, "active_transaction"):
            m.migrate_connection(db, "config", create=True)
        self.assertTrue(db.in_transaction)
        db.rollback()
        self.assertEqual(m._schema(db), {})

    def test_checksum_changes_include_sql_name_and_schema(self):
        db = self.connect()
        first = m.MIGRATIONS["config"][0]
        m.migrate_connection(db, "config", create=True)
        for changed in (replace(first, statements=(*first.statements, "DELETE FROM revisions")),
                        replace(first, name="renamed")):
            with patch.dict(m.MIGRATIONS, {"config": (changed,)}), self.assertRaises(m.MigrationError):
                m.migrate_connection(db, "config")
        self.assertNotEqual(first.checksum("config"), replace(first, schema=first.schema[::-1]).checksum("config"))

    def test_corrupt_unknown_future_and_malformed_history_are_rejected(self):
        changes = (
            "UPDATE schema_migrations SET checksum='tampered'",
            "UPDATE schema_migrations SET kind='other'",
            "UPDATE schema_migrations SET version=99 WHERE version=1",
            "UPDATE schema_migrations SET applied_at='invalid'",
            "DELETE FROM schema_migrations",
            "PRAGMA user_version=99",
            "PRAGMA application_id=0",
            "ALTER TABLE schema_migrations ADD COLUMN extra TEXT",
            "CREATE TABLE unrelated (value TEXT)",
            "CREATE TRIGGER unknown AFTER INSERT ON revisions BEGIN SELECT 1; END",
            "UPDATE state SET revision=999",
        )
        for i, sql in enumerate(changes):
            path = self.root / f"tampered-{i}.sqlite3"
            m.migrate_database("config", path, create=True)
            with sqlite3.connect(path) as db:
                db.execute(sql)
            before = path.read_bytes()
            with self.subTest(sql=sql), self.assertRaises(m.MigrationError):
                m.migrate_database("config", path)
            self.assertEqual(path.read_bytes(), before)
        for data in (b"not a sqlite file; synthetic-private-value", b""):
            path = self.root / "broken.sqlite3"
            path.write_bytes(data)
            with self.assertRaises(m.MigrationError):
                m.migrate_database("config", path, create=True)
            self.assertEqual(path.read_bytes(), data)

    def test_noncontiguous_history_is_not_replayed_or_repaired(self):
        db = self.connect()
        with patch.dict(m.MIGRATIONS, {"config": self.extra_chain()}):
            m.migrate_connection(db, "config", create=True)
            db.execute("DELETE FROM schema_migrations WHERE version=2")
            with self.assertRaises(m.MigrationError):
                m.migrate_connection(db, "config")
            self.assertEqual([r[0] for r in self.rows(db)], [1, 3])

    def test_baseline_config_preserves_revision_and_uses_existing_strict_checks(self):
        db = self.legacy("config")
        before = db.execute("SELECT * FROM revisions").fetchall()
        status = m.check_database("config", self.paths["config"])
        self.assertEqual((status.status, status.tracked), ("pending", False))
        self.assertNotIn(("table", m.HISTORY_TABLE, m.HISTORY_TABLE), m._schema(db, history=True))
        store = ConfigStore(self.paths["config"])
        self.addCleanup(store.close)
        self.assertEqual(store.revision, 1)
        self.assertEqual(store.load(), {"models": [{"id": "sol"}]})
        self.assertEqual(db.execute("SELECT * FROM revisions").fetchall(), before)
        self.assertEqual([r[3] for r in self.rows(db)], [1, 0, 0])
        self.assertIsNone(store.integration_token())

    def test_tracked_config_v1_upgrades_with_token_disabled_and_revisions_intact(self):
        path = self.paths["config"]
        with patch.dict(m.MIGRATIONS, {"config": m.MIGRATIONS["config"][:1]}):
            old_store = ConfigStore(path)
            old_store.save({"models": [{"id": "sol"}]}, expected_revision=0)
            old_store.close()
        result = m.migrate_database("config", path)
        self.assertEqual((result.from_version, result.applied), (1, (2, 3)))
        store = ConfigStore(path)
        self.addCleanup(store.close)
        self.assertEqual((store.revision, store.load(), store.integration_token()),
                         (1, {"models": [{"id": "sol"}]}, None))

    def test_config_v2_token_survives_upgrade_with_unknown_grants(self):
        path = self.paths["config"]
        with patch.dict(m.MIGRATIONS, {"config": m.MIGRATIONS["config"][:2]}):
            m.migrate_database("config", path, create=True)
        with closing(sqlite3.connect(path)) as db:
            db.execute("INSERT INTO integration_token VALUES(1,?,?)", (b"a" * 32, "original"))
            db.commit()
        store = ConfigStore(path)
        self.addCleanup(store.close)
        self.assertEqual(store.integration_token(), (b"a" * 32, "original", None, None))
        store.backfill_integration_grants(b"b" * 32, True, True)
        self.assertIsNone(store.integration_token().reveal_keys)
        store.backfill_integration_grants(b"a" * 32, False, True)
        self.assertEqual(store.integration_token(), (b"a" * 32, "original", 0, 1))
        store.set_integration_token(None)
        store.backfill_integration_grants(b"a" * 32, True, True)
        self.assertIsNone(store.integration_token())

    def test_baseline_schema_checks_types_constraints_indexes_and_extra_objects(self):
        bad_schemas = (
            tuple(s.replace("created_at TEXT NOT NULL", "created_at INTEGER") for s in m.CONFIG_SCHEMA),
            tuple(s.replace("CHECK (id = 1)", "") for s in m.CONFIG_SCHEMA),
            tuple(s.replace(" REFERENCES revisions(revision)", "") for s in m.CONFIG_SCHEMA),
            (*m.CONFIG_SCHEMA, "CREATE TABLE unrelated (id INTEGER)"),
        )
        for i, schema in enumerate(bad_schemas):
            path = self.root / f"bad-baseline-{i}.sqlite3"
            with sqlite3.connect(path) as db:
                for sql in schema:
                    db.execute(sql)
                db.execute(f"PRAGMA application_id={m.APPLICATION_IDS['config']}")
                db.execute("PRAGMA user_version=1")
                db.execute("INSERT INTO state VALUES(1,NULL)")
            before = path.read_bytes()
            with self.assertRaises(m.MigrationError):
                m.migrate_database("config", path)
            self.assertEqual(before, path.read_bytes())
        db = self.legacy("usage")
        db.execute("DROP INDEX usage_time")
        db.execute("CREATE INDEX usage_time ON requests(created_at ASC)")
        with self.assertRaises(m.MigrationError):
            m.migrate_database("usage", self.paths["usage"])

    def usage_row(self, i):
        return {"id": str(i), "created_at": 3600 + i * 1000, "key_id": "synthetic",
                "key_name": "synthetic", "requested_model": "model", "status": 429 if i % 3 == 0 else 200,
                "outcome": "completed", "input_tokens": 10 if i % 2 else None, "output_tokens": i,
                "cost_usd": i * .1 if i % 2 else None, "duration_ms": i * 12, "ttft_ms": i * 2}

    def seed_usage(self, db):
        for i in range(12):
            row = self.usage_row(i)
            db.execute("INSERT INTO requests (" + ",".join(row) + ") VALUES (" +
                       ",".join("?" for _ in row) + ")", list(row.values()))
        db.execute("INSERT INTO prices VALUES(1,?)", ('{"synthetic":true}',))

    def test_legacy_details_backfill_once_and_new_writes_and_pruning_match_rollups(self):
        db = self.legacy("usage")
        self.seed_usage(db)
        result = m.migrate_database("usage", self.paths["usage"])
        self.assertEqual((result.adopted, result.applied), ((1,), (2, 3)))
        store = UsageStore(self.paths["usage"])
        self.addCleanup(store.close)
        self.assertEqual(store.prices(), {"synthetic": True})
        store.record(self.usage_row(12))
        store.record(self.usage_row(12))
        for start, end in ((0, 20000), (4500, 12000)):
            with closing(store.connect()) as connection:
                expected = usage_rollup.stats(connection, start, end, "", [], search=True)
            actual = store.query(start=start, end=end)["stats"]
            for name, value in expected.items():
                if isinstance(value, float):
                    self.assertAlmostEqual(actual[name], value)
                else:
                    self.assertEqual(actual[name], value)
        self.assertEqual(store.clear(5600), 3)
        self.assertEqual(store.query(start=0, end=20000)["stats"]["total"], 10)
        self.assertEqual(m.migrate_database("usage", self.paths["usage"]).applied, ())
        self.assertEqual(db.execute("SELECT SUM(total) FROM usage_hourly").fetchone()[0], 10)

    def test_existing_aggregates_are_adopted_not_rebuilt_or_doubled(self):
        db = self.legacy("usage", 2)
        self.seed_usage(db)
        usage_rollup.rebuild(db)
        # Simulate aggregates retaining data no longer in details; adoption must
        # not rebuild and silently discard these totals.
        db.execute("DELETE FROM requests")
        before = db.execute("SELECT * FROM usage_hourly ORDER BY hour").fetchall()
        result = m.migrate_database("usage", self.paths["usage"])
        self.assertEqual((result.adopted, result.applied), ((1, 2), (3,)))
        self.assertEqual(db.execute("SELECT * FROM usage_hourly ORDER BY hour").fetchall(), before)
        self.assertEqual(db.execute("SELECT SUM(total) FROM usage_hourly").fetchone()[0], 12)

    def test_tracked_usage_v2_appends_quota_once_without_touching_statistics(self):
        db = self.connect('usage', factory=FailOnce)
        with patch.dict(m.MIGRATIONS, {'usage': m.MIGRATIONS['usage'][:2]}):
            m.migrate_connection(db, 'usage', create=True)
        self.seed_usage(db)
        usage_rollup.rebuild(db)
        before = [db.execute('SELECT * FROM ' + t).fetchall() for t in ('requests', 'usage_hourly', 'prices')]
        history = self.rows(db)
        db.fail_history_version = 3
        with self.assertRaises(m.MigrationError):
            m.migrate_connection(db, 'usage')
        self.assertFalse(db.execute("SELECT 1 FROM sqlite_schema WHERE name LIKE 'quota_%'").fetchall())
        self.assertEqual(self.rows(db), history)
        self.assertEqual(m.migrate_connection(db, 'usage').applied, (3,))
        self.assertEqual(self.rows(db)[:2], history)
        self.assertEqual([db.execute('SELECT * FROM ' + t).fetchall() for t in ('requests', 'usage_hourly', 'prices')], before)
        for table, names in [('quota_settings', ['id', 'enabled']), ('quota_rates', ['model', 'document'])]:
            self.assertEqual([r[1] for r in db.execute('PRAGMA table_info(' + table + ')')], names)
            self.assertIsNone(db.execute('SELECT * FROM ' + table).fetchone())
        for row in ((2, 1), (1, 2), (1, None)):
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute('INSERT INTO quota_settings VALUES(?,?)', row)
        self.assertIsNone(db.execute('SELECT * FROM quota_requests').fetchone())
        db.execute("UPDATE quota_plans SET limit_5h_usd='1' WHERE id='default'")
        self.assertEqual(m.migrate_connection(db, 'usage').applied, ())
        self.assertEqual(db.execute("SELECT limit_5h_usd FROM quota_plans").fetchall(), [('1',)])

    def test_partial_or_newer_legacy_aggregate_schema_is_not_silently_repaired(self):
        db = self.legacy("usage", 2)
        db.execute("UPDATE usage_aggregate_state SET version=99")
        with self.assertRaises(m.MigrationError):
            UsageStore(self.paths["usage"])
        db.execute("UPDATE usage_aggregate_state SET version=1")
        db.execute("DROP TABLE usage_hourly")
        with self.assertRaises(m.MigrationError):
            UsageStore(self.paths["usage"])

    def test_tracked_deleted_rollups_fail_closed_instead_of_legacy_auto_repair(self):
        path = self.paths["usage"]
        m.migrate_database("usage", path, create=True)
        with sqlite3.connect(path) as db:
            db.execute("DROP TABLE usage_hourly")
            db.execute("DROP TABLE usage_aggregate_state")
        with self.assertRaises(m.MigrationError):
            UsageStore(path)
        with closing(sqlite3.connect(path)) as db, self.assertRaises(m.MigrationError):
            usage_rollup.initialize(db)

    def test_vault_adoption_authenticates_matching_master_before_history_writes(self):
        vault = self.new_vault(legacy=True)
        original_master = self.master.read_bytes()
        before = vault.path.read_bytes()
        self.master.write_bytes(os.urandom(32))
        for operation in (m.check_database, m.migrate_database):
            with self.assertRaises(m.MigrationError):
                operation("key_vault", vault.path, master_key_path=self.master)
            self.assertEqual(vault.path.read_bytes(), before)
        with self.assertRaises(KeyVaultError):
            vault.get("providers", self.ref, self.context)
        self.assertEqual(vault.path.read_bytes(), before)
        self.master.unlink()
        with self.assertRaises(m.MigrationError):
            m.migrate_database("key_vault", vault.path, master_key_path=self.master)
        self.assertFalse(self.master.exists())
        self.master.write_bytes(original_master)
        self.master.chmod(0o600)
        self.assertEqual(vault.get("providers", self.ref, self.context), self.secret)
        with closing(self.connect("key_vault")) as db:
            self.assertEqual([r[3] for r in self.rows(db)], [1])
        self.assertNotIn(self.secret.encode(), vault.path.read_bytes())
        self.assertNotIn(original_master, vault.path.read_bytes())

    def test_vault_permissions_symlinks_metadata_and_binding_still_fail_closed(self):
        vault = self.new_vault()
        for path in (vault.path, self.master):
            path.chmod(0o644)
            with self.assertRaises(m.MigrationError):
                m.migrate_database("key_vault", vault.path, master_key_path=self.master)
            path.chmod(0o600)
        link = self.root / "link.sqlite3"
        link.symlink_to(vault.path)
        with self.assertRaises(m.MigrationError):
            m.migrate_database("key_vault", link, master_key_path=self.master)
        with self.assertRaises(KeyVaultError):
            vault.get("other-scope", self.ref, self.context)
        with self.assertRaises(KeyVaultError):
            vault.get("providers", self.ref, {"identity": "other"})
        with sqlite3.connect(vault.path) as db:
            db.execute("DELETE FROM vault_metadata")
        with self.assertRaises(KeyVaultError):
            vault.get("providers", self.ref, self.context)

    def test_all_current_stores_track_initialization_and_reject_newer_history(self):
        config = ConfigStore(self.paths["config"])
        config.save({"models": [{"id": "sol"}]})
        config.close()
        usage = UsageStore(self.paths["usage"])
        usage.record(self.usage_row(0))
        usage.close()
        routes = PersistentContinuationRoutes(self.paths["continuations"])
        routes.close()
        vault = self.new_vault()
        for kind, path in self.paths.items():
            result = m.check_database(kind, path, master_key_path=self.master)
            self.assertEqual((result.status, result.to_version), ("current", m.schema_targets[kind]))
            with sqlite3.connect(path) as db:
                self.assertEqual(len(self.rows(db)), m.schema_targets[kind])
                db.execute("PRAGMA user_version=999")
            with self.assertRaises(m.MigrationError):
                m.migrate_database(kind, path, master_key_path=self.master)
        with self.assertRaises(ConfigStoreError):
            ConfigStore(self.paths["config"])
        with self.assertRaises(m.MigrationError):
            UsageStore(self.paths["usage"])
        with self.assertRaises(m.MigrationError):
            PersistentContinuationRoutes(self.paths["continuations"])
        with self.assertRaises(KeyVaultError):
            vault.get("providers", self.ref, self.context)

    def test_legacy_continuations_preserve_ownership_and_reopen(self):
        from dataclasses import asdict
        db = self.legacy("continuations")
        binding = RouteBinding(digest("task"), digest("policy"), "provider", "model", "upstream", digest("key"))
        db.execute("INSERT INTO route_bindings VALUES(?,?,?,?,?)",
                   ("scope", digest("call"), "function_call", json.dumps(asdict(binding)), 2000))
        routes = PersistentContinuationRoutes(self.paths["continuations"], clock=lambda: 1000)
        self.addCleanup(routes.close)
        result = asyncio.run(routes.aresolve("scope", binding.task, [
            {"type": "function_call_output", "call_id": "call", "output": "synthetic"}]))
        self.assertEqual(result, binding)
        self.assertEqual([r[3] for r in self.rows(db)], [1, 0])
        routes.close()
        reopened = PersistentContinuationRoutes(self.paths["continuations"], clock=lambda: 1001)
        self.addCleanup(reopened.close)
        self.assertEqual(asyncio.run(reopened.aresolve("scope", binding.task, [
            {"type": "function_call_output", "call_id": "call", "output": "synthetic"}])), binding)
        from backend.route_continuations import BackgroundResponseRecord
        saved = asyncio.run(reopened.asave_background(BackgroundResponseRecord(
            key_id="k1", response_id="resp_bg_1", key_digest=digest("k1"),
            provider_id="p1", connection_hash=digest("c1"),
            public_model="gpt-6.3-astra", upstream_model="gpt-6.3-astra",
        )))
        self.assertEqual(saved.response_id, "resp_bg_1")
        loaded = asyncio.run(reopened.aget_background("k1", digest("k1"), "resp_bg_1"))
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.public_model, "gpt-6.3-astra")

    def test_concurrent_upgraders_apply_each_step_once(self):
        self.legacy("config")
        with patch.dict(m.MIGRATIONS, {"config": self.extra_chain()}), ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: m.migrate_database("config", self.paths["config"]), range(4)))
        self.assertEqual(sum(len(r.applied) for r in results), 2)
        with closing(self.connect()) as db:
            self.assertEqual([r[0] for r in self.rows(db)], [1, 2, 3])
            self.assertEqual(db.execute("SELECT * FROM step_three").fetchall(), [(3,)])

    def test_missing_files_are_declared_not_created_and_vault_bootstrap_forbidden(self):
        for kind, path in self.paths.items():
            for operation in (m.check_database, m.migrate_database):
                self.assertEqual(operation(kind, path, master_key_path=self.master).status, "not-created")
            self.assertFalse(path.exists())
        with self.assertRaises(m.MigrationError):
            m.migrate_database("key_vault", self.paths["key_vault"], master_key_path=self.master, create=True)
        self.assertFalse(self.master.exists())
        self.assertEqual(list(self.root.iterdir()), [])
        with self.assertRaisesRegex(m.MigrationError, "unknown_database"):
            m.migrate_database("unknown", self.root / "unknown.sqlite3", create=True)

    def test_cli_targets_never_reads_databases_environment_or_application(self):
        with patch.object(m, "environment_paths", side_effect=AssertionError("env accessed")), \
                patch.object(sqlite3, "connect", side_effect=AssertionError("DB accessed")), \
                patch.dict(sys.modules, {"backend.main": None, "dotenv": None}):
            code, targets = self.cli("--targets", env={})
        self.assertEqual(code, 0)
        self.assertEqual(targets, m.schema_targets)

    def test_cli_requires_explicit_absolute_paths_and_refuses_aliases_before_writes(self):
        for env, error in (({}, "missing_environment"),
                           ({**self.env, "AUTO_LLM_CONFIG_DB": "relative.sqlite3"}, "absolute_path_required"),
                           ({**self.env, "AUTO_LLM_USAGE_DB": str(self.paths["config"])}, "path_collision"),
                           ({**self.env, "AUTO_LLM_SECRETS_KEY_FILE": str(self.paths["config"])}, "path_collision")):
            code, output = self.cli("--apply", env=env)
            self.assertEqual((code, output["ok"], output["error"]), (1, False, error))
        self.assertEqual(list(self.root.iterdir()), [])
        self.legacy("config")
        os.link(self.paths["config"], self.paths["usage"])
        code, output = self.cli("--apply")
        self.assertEqual((code, output["error"]), (1, "path_collision"))
        self.assertEqual(m.check_database("config", self.paths["config"]).status, "pending")

    def test_cli_default_and_check_read_only_apply_reports_achieved_targets(self):
        self.legacy("config")
        before = self.paths["config"].read_bytes()
        for arguments in ((), ("--check",)):
            code, output = self.cli(*arguments)
            self.assertEqual(code, 0)
            self.assertEqual(output["results"][0]["status"], "pending")
            self.assertEqual(output["achieved_targets"]["config"], None)
            self.assertEqual(self.paths["config"].read_bytes(), before)
        code, output = self.cli("--apply")
        self.assertEqual((code, output["achieved_targets"]["config"]), (0, 3))
        for kind in ("usage", "continuations", "key_vault"):
            result = next(r for r in output["results"] if r["kind"] == kind)
            self.assertEqual(result["status"], "not-created")
            self.assertIsNone(output["achieved_targets"][kind])
            self.assertFalse(self.paths[kind].exists())
        self.assertFalse(self.master.exists())
        self.assertEqual(self.cli("--check")[1]["results"][0]["status"], "current")

    def test_cli_error_output_does_not_include_sql_paths_or_plaintext_values(self):
        self.paths["config"].write_bytes(b"synthetic-private-value")
        code, output = self.cli("--apply")
        self.assertEqual((code, output["ok"]), (1, False))
        encoded = json.dumps(output)
        self.assertNotIn(str(self.root), encoded)
        self.assertNotIn("synthetic-private-value", encoded)
        self.assertNotIn("SELECT", encoded)

    def test_actual_module_invocation_targets_and_apply_use_env_without_main(self):
        # No inherited service environment or .env. A real Python subprocess,
        # no network, verifies the packaging/updater entry point.
        for args in (["--targets"], ["--apply"], ["--check"]):
            completed = subprocess.run([sys.executable, "-m", "backend.migrations", *args],
                                       cwd=Path(__file__).resolve().parent.parent,
                                       env=self.env, capture_output=True, text=True, timeout=15)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            output = json.loads(completed.stdout)
            self.assertEqual(output if args == ["--targets"] else output["schema_targets"], m.schema_targets)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_actual_cli_upgrades_all_four_existing_databases_and_rejects_future_history(self):
        self.legacy("config")
        self.legacy("usage")
        self.legacy("continuations")
        vault = self.new_vault(legacy=True)
        command = [sys.executable, "-m", "backend.migrations", "--apply"]
        options = {"cwd": Path(__file__).resolve().parent.parent, "env": self.env,
                   "capture_output": True, "text": True, "timeout": 15}
        completed = subprocess.run(command, **options)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        output = json.loads(completed.stdout)
        self.assertEqual(output["achieved_targets"], m.schema_targets)
        self.assertEqual(vault.get("providers", self.ref, self.context), self.secret)
        self.assertNotIn(self.secret, completed.stdout + completed.stderr)
        self.assertNotIn(str(self.root), completed.stdout + completed.stderr)
        with sqlite3.connect(vault.path) as db:
            db.execute("PRAGMA user_version=999")
        completed = subprocess.run(command, **options)
        self.assertEqual(completed.returncode, 1)
        self.assertFalse(json.loads(completed.stdout)["ok"])
        self.assertEqual(completed.stderr, "")


if __name__ == "__main__":
    unittest.main()

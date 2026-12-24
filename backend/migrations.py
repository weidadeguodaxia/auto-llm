"""Forward-only SQLite upgrades, with no backup or downgrade facility.

Updater API: migrate_database(kind, path, master_key_path=..., create=False).
CLI: python -m backend.migrations --apply [--database KIND]
requires explicit, absolute AUTO_LLM_* database paths. Default / --check only
inspects. --targets prints the target mapping without reading databases or env.
Missing databases are reported as not-created, not created by the CLI. Application
stores explicitly create new databases; a vault is created only by KeyVault.
CLI stdout is JSON; exit 1 means stop the update. Earlier database/step commits
remain durable on failure. Retry with the same release to finish missing steps.

Append immutable Migration entries; never edit shipped SQL/schema/name entries.
Versions are database-local, contiguous integers, independent of release semver.
Each step, its validation, user_version and history commit together. There is
no cross-database transaction. Callers must not supply an active transaction.
Online means SQLite serializes writers, not that arbitrary future destructive
DDL is compatible with older processes: coordinate application writers in the
updater. A busy database fails safely and can be retried.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time


class MigrationError(sqlite3.DatabaseError):
    """Only fixed codes escape this module; never SQL, paths or row values."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


HISTORY_TABLE = "schema_migrations"
HISTORY_SQL = (
    "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, "
    "kind TEXT NOT NULL, name TEXT NOT NULL, checksum TEXT NOT NULL, "
    "applied_at INTEGER NOT NULL CHECK(applied_at >= 0), "
    "adopted INTEGER NOT NULL CHECK(adopted IN (0,1)))"
)


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    statements: tuple[str, ...]
    schema: tuple[str, ...]

    def checksum(self, kind):
        payload = [kind, self.version, self.name, self.statements, self.schema]
        return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class MigrationResult:
    kind: str
    from_version: int
    to_version: int
    applied: tuple[int, ...] = ()
    adopted: tuple[int, ...] = ()
    status: str = "ok"
    tracked: bool = True


CONFIG_SCHEMA = (
    "CREATE TABLE revisions (revision INTEGER PRIMARY KEY AUTOINCREMENT, "
    "created_at TEXT NOT NULL, config_json TEXT NOT NULL)",
    "CREATE TABLE state (id INTEGER PRIMARY KEY CHECK (id = 1), "
    "revision INTEGER REFERENCES revisions(revision))",
)
VAULT_SCHEMA = (
    "CREATE TABLE secrets (id TEXT PRIMARY KEY, scope TEXT NOT NULL, "
    "binding TEXT NOT NULL, ciphertext BLOB NOT NULL)",
    "CREATE TABLE vault_metadata (id INTEGER PRIMARY KEY CHECK(id=1), key_check BLOB NOT NULL)",
)
# Frozen v1 definition, also used by UsageStore's insert projection.
USAGE_COLUMNS = {
    "id": "TEXT PRIMARY KEY", "created_at": "REAL NOT NULL", "key_id": "TEXT NOT NULL",
    "key_name": "TEXT NOT NULL", "requested_model": "TEXT", "upstream_model": "TEXT",
    "provider_name": "TEXT", "source_ip": "TEXT", "user_agent": "TEXT", "endpoint": "TEXT",
    "request_type": "TEXT", "status": "INTEGER", "outcome": "TEXT", "input_tokens": "INTEGER",
    "output_tokens": "INTEGER", "reasoning_tokens": "INTEGER", "cached_tokens": "INTEGER",
    "cache_write_tokens": "INTEGER", "ttft_ms": "REAL", "duration_ms": "REAL", "tokens_per_second": "REAL",
    "error_summary": "TEXT", "cost_usd": "REAL", "price_version": "TEXT", "cost_note": "TEXT",
}
USAGE_SCHEMA = (
    "CREATE TABLE requests (" + ",".join(f"{k} {v}" for k, v in USAGE_COLUMNS.items()) + ")",
    "CREATE INDEX usage_time ON requests(created_at DESC)",
    "CREATE INDEX usage_key_time ON requests(key_id, created_at DESC)",
    "CREATE TABLE prices (singleton INTEGER PRIMARY KEY CHECK(singleton=1), document TEXT NOT NULL)",
)
# Keep historical aggregate SQL independent of future usage_rollup.py changes.
_DIMS = ("key_id", "key_name", "requested_model", "endpoint", "request_type", "status", "outcome")
_NUMBERS = ("input_tokens", "output_tokens", "reasoning_tokens", "cached_tokens", "cost_usd", "ttft_ms", "duration_ms")
_EXPRESSIONS = {
    "total": "1",
    "errors": "CASE WHEN status < 200 OR status >= 300 OR outcome != 'completed' THEN 1 ELSE 0 END",
    "errors_4xx": "CASE WHEN status >= 400 AND status < 500 THEN 1 ELSE 0 END",
    "errors_5xx": "CASE WHEN status >= 500 THEN 1 ELSE 0 END",
    **{f"status_{s}": f"CASE WHEN status={s} THEN 1 ELSE 0 END" for s in (401, 429, 499)},
    "unpriced": "cost_usd IS NULL",
    "unknown_usage": "input_tokens IS NULL OR output_tokens IS NULL",
}
for _name in _NUMBERS:
    _EXPRESSIONS[_name + "_sum"] = f"coalesce({_name},0)"
    _EXPRESSIONS[_name + "_n"] = f"{_name} IS NOT NULL"
_KEYS = ("hour", *_DIMS)
ROLLUP_SCHEMA = (
    "CREATE TABLE usage_aggregate_state (id INTEGER PRIMARY KEY, version INTEGER NOT NULL)",
    "CREATE TABLE usage_hourly (hour INTEGER NOT NULL," +
    ",".join(n + (" INTEGER" if n == "status" else " TEXT") + " NOT NULL" for n in _DIMS) + "," +
    ",".join(n + (" REAL NOT NULL" if n in ("cost_usd_sum", "ttft_ms_sum", "duration_ms_sum")
                 else " INTEGER NOT NULL") for n in _EXPRESSIONS) +
    ",PRIMARY KEY(" + ",".join(_KEYS) + ")) WITHOUT ROWID",
)
_DIM_SELECT = ",".join(f"coalesce({n},{-1 if n == 'status' else chr(39) + chr(39)})" for n in _DIMS)
ROLLUP_BACKFILL = (
    "INSERT INTO usage_hourly (" + ",".join((*_KEYS, *_EXPRESSIONS)) + ") "
    "SELECT CAST(created_at/3600 AS INTEGER)," + _DIM_SELECT + "," +
    ",".join(f"coalesce(sum({e}),0)" for e in _EXPRESSIONS.values()) +
    " FROM requests GROUP BY CAST(created_at/3600 AS INTEGER)," + _DIM_SELECT
)
CONTINUATION_SCHEMA = (
    "CREATE TABLE route_bindings (scope TEXT NOT NULL, call_hash TEXT NOT NULL, "
    "kind TEXT, binding TEXT, expires_at REAL NOT NULL, PRIMARY KEY(scope,call_hash)) WITHOUT ROWID",
    "CREATE INDEX route_expiry ON route_bindings(expires_at)",
)
BACKGROUND_RESPONSE_SCHEMA = (
    "CREATE TABLE background_responses ("
    "key_id TEXT NOT NULL, response_id TEXT NOT NULL, key_digest TEXT NOT NULL, "
    "provider_id TEXT NOT NULL, connection_hash TEXT NOT NULL, "
    "public_model TEXT NOT NULL, upstream_model TEXT NOT NULL, "
    "mapping_id TEXT, provider_name TEXT, route_scope TEXT, route_binding TEXT, "
    "quota_request_id TEXT, quota_rate TEXT, usage_request_id TEXT, usage_meta TEXT, "
    "saw_search INTEGER NOT NULL DEFAULT 0 CHECK(saw_search IN (0,1)), "
    "settled INTEGER NOT NULL DEFAULT 0 CHECK(settled IN (0,1)), "
    "deleted INTEGER NOT NULL DEFAULT 0 CHECK(deleted IN (0,1)), "
    "created_at REAL NOT NULL, expires_at REAL NOT NULL, "
    "PRIMARY KEY(key_id,response_id)) WITHOUT ROWID",
    "CREATE INDEX background_response_expiry ON background_responses(expires_at)",
)
# Frozen usage v3. Money is stored as canonical decimal USD, never SQLite REAL.
QUOTA_SCHEMA = (
    "CREATE TABLE quota_settings(id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL CHECK(enabled IN (0,1)))",
    "CREATE TABLE quota_rates(model TEXT PRIMARY KEY, document TEXT NOT NULL)",
    "CREATE TABLE quota_plans(id TEXT PRIMARY KEY, name TEXT NOT NULL, limit_5h_usd TEXT NOT NULL CHECK(CAST(limit_5h_usd AS NUMERIC)>0), "
    "limit_7d_usd TEXT NOT NULL CHECK(CAST(limit_7d_usd AS NUMERIC)>0))",
    "CREATE TABLE quota_assignments(key_id TEXT PRIMARY KEY, plan_id TEXT NOT NULL REFERENCES quota_plans(id))",
    "CREATE INDEX quota_assigned_plan ON quota_assignments(plan_id)",
    "CREATE TABLE quota_windows(id INTEGER PRIMARY KEY, key_id TEXT NOT NULL, period TEXT NOT NULL CHECK(period IN ('5h','7d')), "
    "expires_at INTEGER NOT NULL, used_usd TEXT NOT NULL, active INTEGER NOT NULL CHECK(active IN (0,1)))",
    "CREATE UNIQUE INDEX quota_active_window ON quota_windows(key_id,period) WHERE active=1",
    "CREATE TABLE quota_requests(request_id TEXT PRIMARY KEY, key_id TEXT NOT NULL, created_at INTEGER NOT NULL, "
    "window_5h INTEGER NOT NULL REFERENCES quota_windows(id), window_7d INTEGER NOT NULL REFERENCES quota_windows(id), "
    "state TEXT NOT NULL CHECK(state IN ('inflight','pending','settled')), amount_usd TEXT, "
    "CHECK((state='settled') = (amount_usd IS NOT NULL)))",
    "CREATE INDEX quota_pending ON quota_requests(key_id,created_at,request_id) WHERE state='pending'",
    "CREATE INDEX quota_inflight ON quota_requests(request_id) WHERE state='inflight'",
    "CREATE TABLE quota_audit(id INTEGER PRIMARY KEY, key_id TEXT, action TEXT NOT NULL, created_at INTEGER NOT NULL, "
    "reason TEXT, actor TEXT, document TEXT NOT NULL)",
    "CREATE INDEX quota_key_audit ON quota_audit(key_id,id DESC)",
)
INTEGRATION_TOKEN_SCHEMA = (
    "CREATE TABLE integration_token (id INTEGER PRIMARY KEY CHECK(id=1), "
    "digest BLOB NOT NULL CHECK(typeof(digest)='blob' AND length(digest)=32), updated_at TEXT NOT NULL)",
)
INTEGRATION_TOKEN_GRANTS = (
    "ALTER TABLE integration_token ADD COLUMN provision_keys INTEGER CHECK(provision_keys IN (0,1))",
    "ALTER TABLE integration_token ADD COLUMN reveal_keys INTEGER CHECK(reveal_keys IN (0,1))",
)
MIGRATIONS = {
    "config": (
        Migration(1, "configuration_revisions",
                  (*CONFIG_SCHEMA, "INSERT INTO state VALUES (1,NULL)"), CONFIG_SCHEMA),
        Migration(2, "integration_token", INTEGRATION_TOKEN_SCHEMA, (*CONFIG_SCHEMA, *INTEGRATION_TOKEN_SCHEMA)),
        Migration(3, "integration_token_grants", INTEGRATION_TOKEN_GRANTS,
                  (*CONFIG_SCHEMA, *INTEGRATION_TOKEN_SCHEMA, *INTEGRATION_TOKEN_GRANTS)),
    ),
    "key_vault": (Migration(1, "encrypted_credentials",
                            (*VAULT_SCHEMA, "INSERT INTO vault_metadata VALUES (1,:key_check)"), VAULT_SCHEMA),),
    "usage": (
        Migration(1, "request_details", USAGE_SCHEMA, USAGE_SCHEMA),
        Migration(2, "hourly_aggregates",
                  (*ROLLUP_SCHEMA, ROLLUP_BACKFILL, "INSERT INTO usage_aggregate_state VALUES (1,1)"),
                  (*USAGE_SCHEMA, *ROLLUP_SCHEMA)),
        Migration(3, "quota_ledger",
                  (*QUOTA_SCHEMA, "INSERT INTO quota_plans VALUES ('default','默认套餐','25','100')"),
                  (*USAGE_SCHEMA, *ROLLUP_SCHEMA, *QUOTA_SCHEMA)),
    ),
    "continuations": (
        Migration(1, "route_ownership", CONTINUATION_SCHEMA, CONTINUATION_SCHEMA),
        Migration(2, "background_responses", BACKGROUND_RESPONSE_SCHEMA,
                  (*CONTINUATION_SCHEMA, *BACKGROUND_RESPONSE_SCHEMA)),
    ),
}
APPLICATION_IDS = {"config": 0x414C4C4D, "key_vault": 0x414C4B56,
                   "usage": 0x414C5553, "continuations": 0x414C4354}
# Only schemas actually shipped without migration history may be adopted.
LEGACY = {"config": (0x414C4C4D, 1, (1,)), "key_vault": (0x414C4B56, 1, (1,)),
          "usage": (0, 0, (1, 2)), "continuations": (0, 0, (1,))}


def _chain(kind):
    steps = MIGRATIONS.get(kind)
    if not steps or kind not in APPLICATION_IDS:
        raise MigrationError("unknown_database")
    if (any(type(step.version) is not int or step.version != i
            or not step.name or not step.schema for i, step in enumerate(steps, 1))
            or len({step.name for step in steps}) != len(steps)):
        raise MigrationError("invalid_chain")
    return steps


def latest_version(kind):
    return _chain(kind)[-1].version


# Public manifest contract. These are SQLite schema versions, not release semver.
schema_targets = {kind: latest_version(kind) for kind in MIGRATIONS}


def _sql_tokens(sql):
    # Ignore formatting and keyword case, not constraints or literal contents.
    tokens = re.findall(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|\w+|[^\s]", sql)
    return tuple(t if t.startswith(("'", '"')) else t.lower() for t in tokens if t != ";")


def _schema(db, *, history=False):
    return {
        (row[0], row[1], row[2]): _sql_tokens(row[3])
        for row in db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema "
                              "WHERE name NOT GLOB 'sqlite_*' AND sql IS NOT NULL")
        if history or row[1] != HISTORY_TABLE
    }


def _expected(schema, *, history=False):
    with closing(sqlite3.connect(":memory:")) as reference:
        for statement in schema:
            reference.execute(statement)
        if history:
            reference.execute(HISTORY_SQL)
        return _schema(reference, history=history)


def _validate_data(db, kind, version):
    if kind == "config":
        rows = [tuple(r) for r in db.execute(
            "SELECT id,revision,(SELECT MAX(revision) FROM revisions) FROM state")]
        if len(rows) != 1 or rows[0][0] != 1 or rows[0][1] != rows[0][2]:
            raise MigrationError("invalid_schema")
    elif kind == "key_vault":
        rows = db.execute("SELECT id,typeof(key_check),length(key_check) FROM vault_metadata").fetchall()
        if len(rows) != 1 or tuple(rows[0])[:2] != (1, "blob") or rows[0][2] < 29:
            raise MigrationError("invalid_schema")
    elif kind == "usage" and version >= 2:
        if [tuple(r) for r in db.execute("SELECT id,version FROM usage_aggregate_state")] != [(1, 1)]:
            raise MigrationError("invalid_schema")
        if version >= 3 and not db.execute("SELECT 1 FROM quota_plans WHERE id='default'").fetchone():
            raise MigrationError("invalid_schema")


def inspect_connection(db, kind, *, allow_empty=False):
    """Validate schema/history; return (version, tracked). Does not write.

    Call within a transaction for a stable snapshot. Legacy versions are returned
    only after full known-schema validation. Empty is allowed solely for creation.
    Vault callers must additionally authenticate the master key before adoption.
    """
    steps = _chain(kind)
    app_id = db.execute("PRAGMA application_id").fetchone()[0]
    version = db.execute("PRAGMA user_version").fetchone()[0]
    actual = _schema(db, history=True)
    has_history = any(key[1] == HISTORY_TABLE for key in actual)
    if has_history:
        if app_id != APPLICATION_IDS[kind]:
            raise MigrationError("unknown_database")
        if version > len(steps):
            raise MigrationError("future_version")
        if version < 1:
            raise MigrationError("invalid_history")
        if actual != _expected(steps[version - 1].schema, history=True):
            raise MigrationError("invalid_schema")
        rows = db.execute("SELECT version,kind,name,checksum,applied_at,adopted "
                          "FROM schema_migrations ORDER BY version").fetchall()
        if len(rows) != version:
            raise MigrationError("invalid_history")
        for step, row in zip(steps, rows):
            if (tuple(row[:3]) != (step.version, kind, step.name)
                    or type(row[4]) is not int or row[4] < 0
                    or type(row[5]) is not int or row[5] not in (0, 1)):
                raise MigrationError("invalid_history")
            if row[3] != step.checksum(kind):
                raise MigrationError("checksum_mismatch")
        _validate_data(db, kind, version)
        return version, True
    if not actual and app_id == version == 0 and allow_empty:
        return 0, False
    legacy_app, legacy_version, candidates = LEGACY[kind]
    if app_id != legacy_app or version != legacy_version:
        raise MigrationError("future_version" if version > len(steps) else "unknown_database")
    for candidate in candidates:
        if actual == _expected(steps[candidate - 1].schema):
            _validate_data(db, kind, candidate)
            return candidate, False
    raise MigrationError("invalid_schema")


def _record(db, kind, step, *, adopted=False):
    db.execute("INSERT INTO schema_migrations VALUES (?,?,?,?,?,?)",
               (step.version, kind, step.name, step.checksum(kind), int(time.time()), int(adopted)))


def migrate_connection(db, kind, *, create=False, key_check=None, validate=None):
    """Apply all missing steps, owning one IMMEDIATE transaction per step.

    validate(db) is required for vaults and must authenticate vault_metadata
    against the separately held master key. key_check is ciphertext for creation,
    not a plaintext key. No caller-provided SQL or database values are logged.
    """
    steps = _chain(kind)
    if db.in_transaction:
        raise MigrationError("active_transaction")
    if kind == "key_vault" and validate is None:
        raise MigrationError("vault_authentication_required")
    initial = None
    applied, adopted = [], []
    try:
        # Re-inspect under the write lock each time: concurrent updaters may have
        # committed between steps. Never execute a step twice.
        while True:
            db.execute("BEGIN IMMEDIATE")
            version, tracked = inspect_connection(db, kind, allow_empty=create)
            if initial is None:
                initial = version
                if db.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                    raise MigrationError("corrupt_database")
                if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise MigrationError("invalid_schema")
            if version and validate:
                validate(db)  # Before any history/schema writes, including adoption.
            if not tracked and version:
                db.execute(HISTORY_SQL)
                for step in steps[:version]:
                    _record(db, kind, step, adopted=True)
                db.execute(f"PRAGMA application_id={APPLICATION_IDS[kind]}")
                db.execute(f"PRAGMA user_version={version}")
                inspect_connection(db, kind)
                db.commit()
                adopted.extend(range(1, version + 1))
                continue
            if version == len(steps):
                db.commit()
                return MigrationResult(kind, initial, version, tuple(applied), tuple(adopted))
            step = steps[version]
            if not tracked:
                db.execute(HISTORY_SQL)
            # Prevent accidental transaction control in future migration SQL;
            # executescript is intentionally never used (it implicitly commits).
            for statement in step.statements:
                if _sql_tokens(statement)[0] not in ("create", "alter", "drop", "insert", "update", "delete"):
                    raise MigrationError("invalid_chain")
                db.execute(statement, {"key_check": key_check})
            db.execute(f"PRAGMA application_id={APPLICATION_IDS[kind]}")
            db.execute(f"PRAGMA user_version={step.version}")
            _record(db, kind, step)
            inspect_connection(db, kind)
            if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise MigrationError("invalid_schema")
            if validate:
                validate(db)
            db.commit()
            applied.append(step.version)
    except BaseException as error:
        if db.in_transaction:
            db.rollback()
        if isinstance(error, MigrationError) or not isinstance(error, Exception):
            raise
        raise MigrationError("migration_failed") from None


def _new_file(path):
    missing = []
    parent = path.parent
    while not parent.exists():
        missing.append(parent)
        parent = parent.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    os.close(fd)


def migrate_database(kind, path, *, master_key_path=None, create=False):
    """Upgrade an existing file; explicitly create non-vault stores if requested.

    Missing files return status='not-created' unless create=True. Existing empty,
    malformed or symlink files are rejected, never overwritten or reinitialized.
    For vaults use the KeyVault security boundary (permissions, lock, key match).
    """
    _chain(kind)
    path = Path(path).absolute()
    created = False
    try:
        if not path.exists() and not path.is_symlink():
            if not create:
                return MigrationResult(kind, 0, 0, status="not-created", tracked=False)
            if kind == "key_vault":
                raise MigrationError("vault_creation_forbidden")
            try:
                _new_file(path)
                created = True
            except FileExistsError:
                pass
        if not stat.S_ISREG(path.lstat().st_mode):
            raise MigrationError("unsafe_path")
        if kind == "key_vault":
            if master_key_path is None:
                raise MigrationError("vault_authentication_required")
            from backend.key_vault import KeyVault
            return KeyVault(path, master_key_path).migrate()
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True,
                                     timeout=5, isolation_level=None)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            result = migrate_connection(db, kind, create=created)
            if kind in ("usage", "continuations"):
                db.execute("PRAGMA journal_mode=WAL")
            return result
    except MigrationError:
        raise
    except Exception:
        raise MigrationError("database_unavailable") from None


def check_database(kind, path, *, master_key_path=None):
    """Read-only preflight, including legacy/schema/history and vault key match."""
    _chain(kind)
    path = Path(path).absolute()
    try:
        if not path.exists() and not path.is_symlink():
            return MigrationResult(kind, 0, 0, status="not-created", tracked=False)
        if not stat.S_ISREG(path.lstat().st_mode):
            raise MigrationError("unsafe_path")
        vault = master = None
        if kind == "key_vault":
            if master_key_path is None:
                raise MigrationError("vault_authentication_required")
            from backend.key_vault import KeyVault, _private_file
            _private_file(path)
            vault = KeyVault(path, master_key_path)
            master = vault._master()
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True,
                                     timeout=5, isolation_level=None)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            version, tracked = inspect_connection(db, kind)
            if db.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                raise MigrationError("corrupt_database")
            if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise MigrationError("invalid_schema")
            if vault is not None:
                vault._verify_master(db, master)
            return MigrationResult(kind, version, version, tracked=tracked,
                                   status="current" if tracked and version == latest_version(kind) else "pending")
    except MigrationError:
        raise
    except Exception:
        raise MigrationError("database_unavailable") from None


ENV_PATHS = {"config": "AUTO_LLM_CONFIG_DB", "key_vault": "AUTO_LLM_SECRETS_DB",
             "usage": "AUTO_LLM_USAGE_DB", "continuations": "AUTO_LLM_CONTINUATIONS_DB"}


def environment_paths(environ=None, *, kinds=None):
    """CLI deliberately has no defaults and never imports main.py or .env."""
    env = os.environ if environ is None else environ
    def required(name):
        value = env.get(name)
        if not value:
            raise MigrationError("missing_environment")
        path = Path(value)
        if not path.is_absolute() or "\x00" in value:
            raise MigrationError("absolute_path_required")
        return path
    paths = {kind: required(ENV_PATHS[kind]) for kind in (kinds or ENV_PATHS)}
    master = required("AUTO_LLM_SECRETS_KEY_FILE") if "key_vault" in paths else None
    return paths, master


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="Apply all missing migrations.")
    mode.add_argument("--check", action="store_true", help="Read-only validation (the default).")
    mode.add_argument("--targets", action="store_true", help="Print manifest schema_targets only; no DB/env reads.")
    parser.add_argument("--database", choices=tuple(MIGRATIONS), action="append",
                        help="Repeat to select databases; default: all four.")
    args = parser.parse_args(argv)
    if args.targets:
        print(json.dumps(schema_targets, sort_keys=True))
        return 0
    results = []
    kind = None
    try:
        paths, master = environment_paths(kinds=args.database)
        # Reject accidental aliases before modifying any database.
        all_paths = [*paths.values(), *([master] if master is not None else [])]
        resolved = [p.resolve() for p in all_paths]
        identities = [(p.stat().st_dev, p.stat().st_ino) for p in all_paths if p.exists()]
        if len(set(resolved)) != len(resolved) or len(set(identities)) != len(identities):
            raise MigrationError("path_collision")
        operation = migrate_database if args.apply else check_database
        for kind, path in paths.items():
            results.append(asdict(operation(kind, path, master_key_path=master)))
    except (MigrationError, OSError, ValueError, RuntimeError) as error:
        code = error.code if isinstance(error, MigrationError) else "database_unavailable"
        print(json.dumps({"ok": False, "database": kind, "error": code, "results": results,
                          "schema_targets": schema_targets,
                          "achieved_targets": {r["kind"]: r["to_version"] if r["tracked"] else None for r in results}}))
        return 1
    print(json.dumps({"ok": True, "results": results, "schema_targets": schema_targets,
                      "achieved_targets": {r["kind"]: r["to_version"] if r["tracked"] else None for r in results}}))
    return 0


if __name__ == "__main__":
    # KeyVault imports backend.migrations too; keep exception/registry identity
    # canonical when this file was initially loaded as __main__ by python -m.
    from backend.migrations import main as cli_main
    raise SystemExit(cli_main())

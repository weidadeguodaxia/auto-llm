"""Atomic configuration revisions and integration-token verifier; no plaintext credentials."""
from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from threading import RLock
from typing import NamedTuple
from urllib.parse import urlsplit

from backend.effort_variants import valid_upstream_efforts
from backend.migrations import MigrationError, latest_version, migrate_connection


class IntegrationToken(NamedTuple):
    digest: bytes
    updated_at: str
    provision_keys: int | None
    reveal_keys: int | None


class ConfigStoreError(Exception):
    MESSAGES = {
        "invalid_config": "配置存储只接受无凭据的 JSON 配置",
        "conflict": "配置已被其他请求修改",
        "rubric_conflict": "职责版本与历史记录不一致",
        "not_found": "配置版本不存在",
        "corrupt": "配置数据库损坏或格式不受支持",
        "storage_error": "无法访问配置数据库",
    }

    def __init__(self, code: str):
        self.code = code if code in self.MESSAGES else "storage_error"
        super().__init__(self.MESSAGES[self.code])


_TOP_LEVEL = {"rubric", "models", "default_policy", "policies", "fallback"}
_MODEL_ID = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
_TIERS = {"SIMPLE", "MEDIUM", "COMPLEX", "REASONING"}
_APPLICATION_ID = 0x414C4C4D


def _validate_config(value: object) -> dict:
    if not isinstance(value, dict) or not set(value) <= _TOP_LEVEL or not value:
        raise ConfigStoreError("invalid_config")

    def fields(node: object, allowed: set[str]) -> dict:
        if not isinstance(node, dict) or not set(node) <= allowed:
            raise ConfigStoreError("invalid_config")
        return node

    def strings(node: dict, names: set[str]) -> None:
        if any(name in node and not isinstance(node[name], str) for name in names):
            raise ConfigStoreError("invalid_config")

    def string_list(node: object) -> None:
        if not isinstance(node, list) or any(not isinstance(item, str) for item in node):
            raise ConfigStoreError("invalid_config")

    model_ids: set[str] = set()
    if "models" in value:
        if not isinstance(value["models"], list):
            raise ConfigStoreError("invalid_config")
        for model in value["models"]:
            model = fields(model, {"id", "upstream", "upstream_efforts", "upstream_bare_none", "enabled", "description",
                                   "provider_id", "provider_type", "name", "context_window", "auto_compact_token_limit"})
            strings(model, {"id", "description"})
            if "provider_type" in model and model["provider_type"] != "openai":
                raise ConfigStoreError("invalid_config")
            if ("upstream" in model and model["upstream"] is not None and not isinstance(model["upstream"], str)
                    or "enabled" in model and type(model["enabled"]) is not bool):
                raise ConfigStoreError("invalid_config")
            bare_none = model.get("upstream_bare_none")
            efforts = model.get("upstream_efforts")
            if ((bare_none is not None and bare_none is not True)
                    or ((efforts is not None or bare_none) and not valid_upstream_efforts(model.get("upstream"), efforts, bool(bare_none)))):
                raise ConfigStoreError("invalid_config")
            for field in ("provider_id", "name"):
                if field in model and model[field] is not None and not isinstance(model[field], str):
                    raise ConfigStoreError("invalid_config")
            for field in ("context_window", "auto_compact_token_limit"):
                limit = model.get(field)
                if limit is not None and (type(limit) is not int or not 1000 <= limit <= 10_000_000):
                    raise ConfigStoreError("invalid_config")
            if (model.get("context_window") is not None and model.get("auto_compact_token_limit") is not None
                    and model["auto_compact_token_limit"] > model["context_window"]):
                raise ConfigStoreError("invalid_config")
            if "id" in model:
                if not _MODEL_ID.fullmatch(model["id"]):
                    raise ConfigStoreError("invalid_config")
                model_ids.add(model["id"])
    if "default_policy" in value and not isinstance(value["default_policy"], str):
        raise ConfigStoreError("invalid_config")
    if "policies" in value:
        if not isinstance(value["policies"], list):
            raise ConfigStoreError("invalid_config")
        for policy in value["policies"]:
            policy = fields(policy, {"id", "name", "description", "allowed_models", "tier_models", "final_default", "upstream_overrides", "rules"})
            strings(policy, {"id", "name", "description", "final_default"})
            if "allowed_models" in policy:
                string_list(policy["allowed_models"])
            if "tier_models" in policy:
                mapping = fields(policy["tier_models"], _TIERS)
                strings(mapping, _TIERS)
            if "upstream_overrides" in policy:
                overrides = policy["upstream_overrides"]
                if (not isinstance(overrides, dict)
                        or any(not isinstance(key, str) or not _MODEL_ID.fullmatch(key) or key not in model_ids
                               or not isinstance(target, str) for key, target in overrides.items())):
                    raise ConfigStoreError("invalid_config")
            # Validate historical rule data for safe reads; Policy discards it.
            if "rules" in policy:
                if not isinstance(policy["rules"], list):
                    raise ConfigStoreError("invalid_config")
                for rule in policy["rules"]:
                    rule = fields(rule, {"id", "label", "keywords", "target", "priority"})
                    strings(rule, {"id", "label", "target"})
                    if "keywords" in rule:
                        string_list(rule["keywords"])
                    if "priority" in rule and type(rule["priority"]) is not int:
                        raise ConfigStoreError("invalid_config")
    if "fallback" in value:
        fallback = fields(value["fallback"], {"jev_base_url", "llm_base_url", "classifier"})
        strings(fallback, {"jev_base_url", "llm_base_url", "classifier"})
        for name in ("jev_base_url", "llm_base_url"):
            if fallback.get(name):
                try:
                    parsed = urlsplit(fallback[name])
                    if parsed.username or parsed.password or parsed.query or parsed.fragment:
                        raise ConfigStoreError("invalid_config")
                except ValueError:
                    raise ConfigStoreError("invalid_config") from None
    rubric = value.get("rubric")
    if rubric is not None:
        rubric = fields(rubric, {"version", "tiers"})
        if (not isinstance(rubric.get("version"), str)
                or not rubric["version"].strip() or not isinstance(rubric.get("tiers"), dict)
                or not rubric["tiers"] or not set(rubric["tiers"]) <= _TIERS
                or any(not isinstance(v, str) for v in rubric["tiers"].values())):
            raise ConfigStoreError("invalid_config")
    try:
        # Round-trip both copies mutable data and rejects NaN, Infinity and non-JSON types.
        return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True))
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise ConfigStoreError("invalid_config") from None


class ConfigStore:
    def __init__(self, path: Path | str):
        self._lock = RLock()
        self._db: sqlite3.Connection | None = None
        path = Path(path).absolute()
        self.path = path
        created = False
        try:
            missing: list[Path] = []
            parent = path.parent
            while not parent.exists():
                missing.append(parent)
                parent = parent.parent
            for directory in reversed(missing):
                directory.mkdir(mode=0o700, exist_ok=True)
            try:
                flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(path, flags, 0o600)
                os.close(fd)
                created = True
            except FileExistsError:
                if path.is_symlink() or not path.is_file():
                    raise ConfigStoreError("storage_error") from None
            # mode=rw prevents SQLite silently recreating a removed file.
            self._db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5,
                                       isolation_level=None, check_same_thread=False)
            self._db.execute("PRAGMA foreign_keys = ON")
            self._db.execute("PRAGMA busy_timeout = 5000")
            if created:
                self._initialize()
            else:
                migrate_connection(self._db, "config")
                self._check_schema()
        except MigrationError:
            self.close()
            raise ConfigStoreError("corrupt") from None
        except ConfigStoreError:
            self.close()
            raise
        except (OSError, sqlite3.OperationalError, ValueError):
            self.close()
            raise ConfigStoreError("storage_error") from None
        except sqlite3.DatabaseError:
            self.close()
            raise ConfigStoreError("storage_error" if created else "corrupt") from None

    def _connection(self) -> sqlite3.Connection:
        if self._db is None:
            raise ConfigStoreError("storage_error")
        return self._db

    def _initialize(self) -> None:
        migrate_connection(self._connection(), "config", create=True)

    def _check_schema(self) -> None:
        db = self._connection()
        if (db.execute("PRAGMA application_id").fetchone()[0] != _APPLICATION_ID
                or db.execute("PRAGMA user_version").fetchone()[0] != latest_version("config")):
            raise ConfigStoreError("corrupt")
        expected = {"revisions": ["revision", "created_at", "config_json"], "state": ["id", "revision"]}
        for table, columns in expected.items():
            if [row[1] for row in db.execute(f"PRAGMA table_info({table})")] != columns:
                raise ConfigStoreError("corrupt")
        self._active_revision()

    def _active_revision(self) -> int:
        db = self._connection()
        rows = db.execute("SELECT id, revision, (SELECT MAX(revision) FROM revisions) FROM state").fetchall()
        if len(rows) != 1 or rows[0][0] != 1:
            raise ConfigStoreError("corrupt")
        active = rows[0][1]
        highest = rows[0][2]
        if active != highest:
            raise ConfigStoreError("corrupt")
        return active or 0

    def integration_token(self) -> IntegrationToken | None:
        with self._lock:
            row = self._connection().execute(
                "SELECT digest, updated_at, provision_keys, reveal_keys FROM integration_token WHERE id=1"
            ).fetchone()
            return IntegrationToken(*row) if row else None

    def set_integration_token(self, value: IntegrationToken | None) -> None:
        with self._lock:
            db = self._connection()
            if value is None:
                db.execute("DELETE FROM integration_token WHERE id=1")
            else:
                db.execute("INSERT INTO integration_token(id,digest,updated_at,provision_keys,reveal_keys) "
                           "VALUES (1,?,?,?,?) ON CONFLICT(id) DO UPDATE SET digest=excluded.digest, "
                           "updated_at=excluded.updated_at, provision_keys=excluded.provision_keys, "
                           "reveal_keys=excluded.reveal_keys", value)

    def backfill_integration_grants(self, digest: bytes, provision: bool, reveal: bool) -> None:
        # Never overwrite a token rotated or revoked after authentication.
        with self._lock:
            self._connection().execute(
                "UPDATE integration_token SET provision_keys=?, reveal_keys=? WHERE id=1 AND digest=? "
                "AND provision_keys IS NULL AND reveal_keys IS NULL", (provision, reveal, digest))

    @staticmethod
    def _decode(data: object) -> dict:
        def unique_object(pairs: list[tuple[str, object]]) -> dict:
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate JSON key")
                result[key] = value
            return result

        try:
            if not isinstance(data, str):
                raise ValueError()
            value = json.loads(data, object_pairs_hook=unique_object,
                               parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            return _validate_config(value)
        except (ValueError, TypeError, ConfigStoreError, RecursionError):
            raise ConfigStoreError("corrupt") from None

    @property
    def revision(self) -> int:
        with self._lock:
            try:
                return self._active_revision()
            except sqlite3.DatabaseError:
                raise ConfigStoreError("corrupt") from None

    def load(self) -> dict | None:
        with self._lock:
            try:
                revision = self._active_revision()
                if revision == 0:
                    return None
                row = self._connection().execute("SELECT config_json FROM revisions WHERE revision = ?", (revision,)).fetchone()
                if row is None:
                    raise ConfigStoreError("corrupt")
                return self._decode(row[0])
            except sqlite3.DatabaseError:
                raise ConfigStoreError("corrupt") from None

    def get_revision(self, revision: int) -> dict:
        with self._lock:
            try:
                if type(revision) is not int or revision <= 0:
                    raise ConfigStoreError("not_found")
                row = self._connection().execute("SELECT config_json FROM revisions WHERE revision = ?", (revision,)).fetchone()
                if row is None:
                    raise ConfigStoreError("not_found")
                return self._decode(row[0])
            except sqlite3.DatabaseError:
                raise ConfigStoreError("corrupt") from None

    def history(self) -> list[dict]:
        with self._lock:
            try:
                self._active_revision()
                rows = self._connection().execute(
                    "SELECT revision, created_at, revision = (SELECT revision FROM state WHERE id = 1) "
                    "FROM revisions ORDER BY revision DESC").fetchall()
                return [{"revision": revision, "created_at": created_at, "active": bool(active)}
                        for revision, created_at, active in rows]
            except sqlite3.DatabaseError:
                raise ConfigStoreError("corrupt") from None

    def known_rubrics(self) -> dict[str, dict[str, str]]:
        with self._lock:
            try:
                versions: dict[str, dict[str, str]] = {}
                for (data,) in self._connection().execute("SELECT config_json FROM revisions ORDER BY revision"):
                    rubric = self._decode(data).get("rubric")
                    if rubric:
                        existing = versions.get(rubric["version"])
                        if existing is not None and existing != rubric["tiers"]:
                            raise ConfigStoreError("corrupt")
                        versions[rubric["version"]] = rubric["tiers"]
                return versions
            except sqlite3.DatabaseError:
                raise ConfigStoreError("corrupt") from None

    def _save_in_transaction(self, config: dict, expected_revision: int | None) -> int:
        db = self._connection()
        active = self._active_revision()
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision != active):
            raise ConfigStoreError("conflict")
        rubric = config.get("rubric")
        if rubric:
            known = self.known_rubrics().get(rubric["version"])
            if known is not None and known != rubric["tiers"]:
                raise ConfigStoreError("rubric_conflict")
        data = json.dumps(config, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
        cursor = db.execute("INSERT INTO revisions (created_at, config_json) "
                            "VALUES (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), ?)", (data,))
        revision = cursor.lastrowid
        db.execute("UPDATE state SET revision = ? WHERE id = 1", (revision,))
        return revision

    def save(self, config: dict, *, expected_revision: int | None = None) -> int:
        validated = _validate_config(config)
        with self._lock:
            db = self._connection()
            try:
                db.execute("BEGIN IMMEDIATE")
                revision = self._save_in_transaction(validated, expected_revision)
                db.execute("COMMIT")
                return revision
            except ConfigStoreError:
                self._rollback()
                raise
            except (sqlite3.Error, ValueError, TypeError):
                self._rollback()
                raise ConfigStoreError("storage_error") from None
            except BaseException:
                self._rollback()
                raise

    def restore(self, revision: int, *, expected_revision: int | None = None) -> dict:
        with self._lock:
            db = self._connection()
            try:
                db.execute("BEGIN IMMEDIATE")
                config = self.get_revision(revision)
                self._save_in_transaction(config, expected_revision)
                db.execute("COMMIT")
                return config
            except ConfigStoreError:
                self._rollback()
                raise
            except (sqlite3.Error, ValueError, TypeError):
                self._rollback()
                raise ConfigStoreError("storage_error") from None
            except BaseException:
                self._rollback()
                raise

    def _rollback(self) -> None:
        try:
            db = self._connection()
            if db.in_transaction:
                db.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None

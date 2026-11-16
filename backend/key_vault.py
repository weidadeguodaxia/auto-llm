"""AES-256-GCM API-key values in SQLite; grants and public config stay separate.

A random master key is stored separately, never in SQLite or release snapshots.
Callers commit ciphertext before publishing its reference. Unreferenced ciphertext
cannot grant access and is pruned after the next successful metadata save.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from backend.migrations import inspect_connection, latest_version, migrate_connection


class KeyVaultError(Exception):
    def __init__(self):
        super().__init__("无法读取或保存加密凭据，请检查密钥库和主密钥")


_APPLICATION_ID = 0x414C4B56
_CHECK = b"auto-llm-key-vault-v1"


def _private_file(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise KeyVaultError()


def _private_parent(path: Path) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.is_symlink() or path.parent.stat().st_mode & 0o077:
        raise KeyVaultError()


@contextmanager
def metadata_read_lock(path: Path):
    """Keep a referenced JSON snapshot alive while decrypting its SQLite rows."""
    fd = None
    try:
        try:
            fd = os.open(str(path) + ".lock", os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            pass  # Legacy/absent stores are read-only until the first write.
        if fd is not None:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise KeyVaultError()
            fcntl.flock(fd, fcntl.LOCK_SH)
        yield
    except OSError:
        raise KeyVaultError() from None
    finally:
        if fd is not None:
            os.close(fd)


class KeyVault:
    def __init__(self, path: Path | str, master_key_path: Path | str):
        self.path = Path(path).absolute()
        self.master_key_path = Path(master_key_path).absolute()
        if self.path == self.master_key_path:
            raise KeyVaultError()

    @classmethod
    def beside(cls, path: Path):
        return cls(path.parent / "api-keys.sqlite3", path.parent / ".keys" / "api-keys.master")

    @contextmanager
    def _write_lock(self):
        fd = None
        try:
            _private_parent(self.path)
            fd = os.open(str(self.path) + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise KeyVaultError()
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        except OSError:
            raise KeyVaultError() from None
        finally:
            if fd is not None:
                os.close(fd)

    def _master(self, *, create: bool = False) -> bytes:
        try:
            if create and not self.master_key_path.exists():
                if self.path.exists() or self.path.is_symlink():
                    raise KeyVaultError()  # Never replace a lost key for an existing DB.
                _private_parent(self.master_key_path)
                fd = os.open(self.master_key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "wb") as file:
                    file.write(AESGCM.generate_key(bit_length=256))
                    file.flush()
                    os.fsync(file.fileno())
            fd = os.open(self.master_key_path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as file:
                info = os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size != 32:
                    raise KeyVaultError()
                value = file.read(33)
            if len(value) != 32:
                raise KeyVaultError()
            return value
        except OSError:
            raise KeyVaultError() from None

    @staticmethod
    def _encrypt(master: bytes, value: bytes, aad: bytes) -> bytes:
        nonce = secrets.token_bytes(12)
        return nonce + AESGCM(master).encrypt(nonce, value, aad)

    @staticmethod
    def _decrypt(master: bytes, value: bytes, aad: bytes) -> bytes:
        if not isinstance(value, bytes) or len(value) < 29:
            raise KeyVaultError()
        return AESGCM(master).decrypt(value[:12], value[12:], aad)

    def _connect(self, *, master: bytes | None = None, write: bool = False) -> sqlite3.Connection:
        db = None
        try:
            created = False
            if master is not None and write:
                try:
                    fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                    os.close(fd)
                    created = True
                except FileExistsError:
                    pass
            _private_file(self.path)
            master = master if master is not None else self._master()
            db = sqlite3.connect(self.path.as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True, timeout=5)
            if write:
                migrate_connection(db, "key_vault", create=created,
                                   key_check=self._encrypt(master, _CHECK, _CHECK) if created else None,
                                   validate=lambda connection: self._verify_master(connection, master))
            else:
                db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN")
                version, tracked = inspect_connection(db, "key_vault")
                self._verify_master(db, master)
                db.commit()
                if not tracked or version < latest_version("key_vault"):
                    db.close()
                    db = None
                    self.migrate()
                    return self._connect(master=master)
            return db
        except (OSError, sqlite3.Error, KeyVaultError, InvalidTag, ValueError):
            if db is not None:
                db.close()
            raise KeyVaultError() from None

    def _verify_master(self, db, master):
        row = db.execute("SELECT key_check FROM vault_metadata WHERE id=1").fetchone()
        if row is None or self._decrypt(master, row[0], _CHECK) != _CHECK:
            raise KeyVaultError()

    def migrate(self):
        """Updater entry point: existing vault only, never create/replace a key."""
        _private_file(self.path)
        master = self._master()
        with self._write_lock():
            _private_file(self.path)
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True,
                                         timeout=5, isolation_level=None)) as db:
                return migrate_connection(db, "key_vault",
                                          validate=lambda connection: self._verify_master(connection, master))

    @staticmethod
    def new_ref() -> str:
        return secrets.token_hex(24)

    @staticmethod
    def _binding(context: dict) -> str:
        return hashlib.sha256(json.dumps(context, sort_keys=True, ensure_ascii=True, allow_nan=False).encode()).hexdigest()

    @staticmethod
    def _aad(scope: str, ref: str, binding: str) -> bytes:
        return f"auto-llm:api-key:v1:{scope}:{ref}:{binding}".encode("ascii")

    def put(self, scope: str, ref: str, context: dict, value: str) -> None:
        try:
            with self._write_lock():
                master = self._master(create=True)
                binding = self._binding(context)
                ciphertext = self._encrypt(master, value.encode("utf-8"), self._aad(scope, ref, binding))
                with closing(self._connect(master=master, write=True)) as db, db:
                    db.execute("INSERT INTO secrets VALUES (?, ?, ?, ?)", (ref, scope, binding, ciphertext))
        except (sqlite3.Error, ValueError, UnicodeError):
            raise KeyVaultError() from None

    def get(self, scope: str, ref: str, context: dict) -> str:
        try:
            master = self._master()
            binding = self._binding(context)
            with closing(self._connect()) as db:
                row = db.execute("SELECT ciphertext FROM secrets WHERE id=? AND scope=? AND binding=?",
                                 (ref, scope, binding)).fetchone()
            if row is None:
                raise KeyVaultError()
            return self._decrypt(master, row[0], self._aad(scope, ref, binding)).decode("utf-8")
        except (sqlite3.Error, InvalidTag, ValueError, UnicodeError):
            raise KeyVaultError() from None

    def seal_entries(self, scope: str, entries: dict[str, dict]) -> dict[str, dict]:
        """Replace each api_key with a ciphertext reference bound to its other fields."""
        result = {}
        for identity, entry in entries.items():
            public = {name: value for name, value in entry.items() if name != "api_key"}
            ref = self.new_ref() if entry["api_key"] else None
            if ref:
                self.put(scope, ref, {"identity": identity, **public}, entry["api_key"])
            result[identity] = {**public, "api_key_ref": ref}
        return result

    def open_entries(self, scope: str, entries: dict[str, dict]) -> dict[str, dict]:
        result = {}
        for identity, entry in entries.items():
            if not isinstance(entry, dict) or "api_key" in entry or "api_key_ref" not in entry:
                raise KeyVaultError()
            public = {name: value for name, value in entry.items() if name != "api_key_ref"}
            ref = entry["api_key_ref"]
            if ref is not None and (not isinstance(ref, str) or len(ref) != 48):
                raise KeyVaultError()
            value = self.get(scope, ref, {"identity": identity, **public}) if ref is not None else ""
            result[identity] = {**public, "api_key": value}
        return result

    def prune(self, scope: str, active_ids: set[str]) -> None:
        if not self.path.exists() and not self.path.is_symlink():
            return
        try:
            with self._write_lock(), closing(self._connect(write=True)) as db, db:
                stale = [(row[0],) for row in db.execute("SELECT id FROM secrets WHERE scope=?", (scope,))
                         if row[0] not in active_ids]
                db.executemany("DELETE FROM secrets WHERE id=?", stale)
        except sqlite3.Error:
            raise KeyVaultError() from None

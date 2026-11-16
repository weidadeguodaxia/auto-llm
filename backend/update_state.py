"""Private, durable updater coordination. No credentials or exception text in state."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import time
import uuid

from backend.version import __version__

VERSION = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
ACTIVE = {"queued", "running"}


class UpdateError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def version_tuple(value):
    if not isinstance(value, str) or len(value) > 40 or not VERSION.fullmatch(value):
        raise UpdateError("invalid_version")
    return tuple(map(int, value.split(".")))


def read_json(path: Path, default=None):
    try:
        if path.stat().st_size > 2 * 1024 * 1024:
            raise UpdateError("state_invalid")
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default
    except (ValueError, OSError):
        raise UpdateError("state_invalid") from None


def atomic_json(path: Path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as out:
            json.dump(value, out, ensure_ascii=False, allow_nan=False)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        temp.unlink(missing_ok=True)


def install_root() -> Path | None:
    value = os.environ.get("AUTO_LLM_INSTALL_ROOT")
    return Path(value).resolve() if value and Path(value).is_absolute() else None


class UpdateState:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.directory = self.root / ".deploy" / "updates"
        self.path = self.directory / "state.json"

    @contextmanager
    def lock(self, name="state"):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(self.directory / f"{name}.lock", "a") as handle:
            os.chmod(handle.name, 0o600)
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise UpdateError("update_busy") from None
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def read(self):
        value = read_json(self.path, {"latest": None, "checked_at": None, "job": None, "history": []})
        if not isinstance(value, dict) or not isinstance(value.get("history"), list):
            raise UpdateError("state_invalid")
        return value

    def mutate(self, operation):
        with self.lock():
            value = self.read()
            result = operation(value)
            atomic_json(self.path, value)
            return result

    def installed(self):
        manifest = read_json(self.root / ".deploy/current/manifest.json", {})
        value = manifest.get("version", __version__)
        version_tuple(value)
        return value

    def snapshot(self):
        value = self.read()
        heartbeat = read_json(self.directory / "heartbeat.json", {})
        config = read_json(self.root / ".deploy/update-config.json", {})
        return {
            **{key: value.get(key) for key in ("latest", "checked_at", "job", "history")},
            "running_version": __version__, "installed_version": self.installed(),
            "enabled": True, "configured": bool(config.get("repository") and config.get("public_key")),
            "updater_online": 0 <= time.time() - heartbeat.get("at", 0) < 15,
        }

    def set_latest(self, release):
        def operation(state):
            # Only safe display metadata is exposed by the management API.
            state.update(latest={key: release[key] for key in ("version", "commit", "notes")},
                         checked_at=time.time(), checked_archive_sha256=release["archive_sha256"])
        self.mutate(operation)

    def enqueue(self, version):
        version_tuple(version)
        def operation(state):
            if state.get("job") and state["job"]["status"] in ACTIVE:
                raise UpdateError("update_busy")
            installed = self.installed()
            # Same-version retry is allowed only after an unsuccessful installation.
            previous = state.get("job")
            retry = previous and previous["status"] == "failed" and previous["target_version"] == version
            if version_tuple(version) < version_tuple(installed) or (version == installed and not retry):
                raise UpdateError("downgrade_forbidden")
            if not retry and (not state.get("latest") or state["latest"]["version"] != version):
                raise UpdateError("check_required")
            if previous:
                state["history"] = ([previous] + state["history"])[:30]
            now = time.time()
            job = dict(id=uuid.uuid4().hex, target_version=version, phase="queued", status="queued",
                       target_commit=previous["target_commit"] if retry else state["latest"]["commit"],
                       archive_sha256=previous["archive_sha256"] if retry else state["checked_archive_sha256"],
                       error_code=None, created_at=now, updated_at=now)
            state["job"] = job
            return job
        return self.mutate(operation)

    def phase(self, job_id, phase, *, status="running", error_code=None):
        def operation(state):
            job = state.get("job")
            if not job or job["id"] != job_id:
                raise UpdateError("job_changed")
            job.update(phase=phase, status=status, error_code=error_code, updated_at=time.time())
        self.mutate(operation)


def disabled_snapshot():
    return dict(enabled=False, configured=False, running_version=__version__, installed_version=__version__,
                latest=None, checked_at=None, job=None, history=[], updater_online=False)

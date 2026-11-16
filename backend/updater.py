"""Forward-only update worker. Runs outside the application service.

No backups, downgrade, request replay or automatic data restoration. After a stop
boundary, failures deliberately leave admission closed for operator repair/retry.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid

import httpx

from backend.update_source import ReleaseSource, safe_name
from backend.update_state import UpdateError, UpdateState, atomic_json, read_json, version_tuple

SERVICE = "auto-llm.service"
MAX_UNPACKED = 1536 * 1024 * 1024


def run(argv, *, cwd=None, env=None, timeout=300, code="command_failed"):
    try:
        result = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, timeout=timeout, check=False)
        if result.returncode:
            raise UpdateError(code)
        return result.stdout
    except (OSError, subprocess.TimeoutExpired):
        raise UpdateError(code) from None


def unpack(archive: Path, target: Path, manifest):
    """Explicit regular-file extraction; no tar links/devices/traversal/duplicates."""
    target.mkdir(mode=0o700)
    seen = set()
    total = 0
    try:
        with tarfile.open(archive, "r:gz") as tar:
            for entry in tar:
                if (not entry.isfile() or not safe_name(entry.name) or entry.name in seen
                        or entry.name not in manifest["files"]):
                    raise UpdateError("archive_invalid")
                total += entry.size
                if entry.size < 0 or total > MAX_UNPACKED:
                    raise UpdateError("archive_too_large")
                seen.add(entry.name)
                path = target / entry.name
                path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                digest = hashlib.sha256()
                with tar.extractfile(entry) as source, path.open("xb") as output:
                    while chunk := source.read(1024 * 1024):
                        output.write(chunk)
                        digest.update(chunk)
                path.chmod(0o600)
                if digest.hexdigest() != manifest["files"][entry.name]:
                    raise UpdateError("file_checksum")
        if seen != set(manifest["files"]):
            raise UpdateError("archive_incomplete")
    except UpdateError:
        raise
    except Exception:
        raise UpdateError("archive_invalid") from None


def verify_tree(target, manifest):
    for name, expected in manifest["files"].items():
        path = target / name
        if path.is_symlink() or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise UpdateError("file_checksum")


def prepare_runtime(target: Path):
    pins = [line.strip() for line in (target / "requirements.lock").read_text().splitlines()
            if line.strip() and not line.lstrip().startswith("#")]
    if not pins or any(not re.fullmatch(r"[A-Za-z0-9_.-]+==[A-Za-z0-9_.+!-]+", pin) for pin in pins):
        raise UpdateError("dependency_lock")
    if any(not path.is_file() or path.suffix != ".whl" or path.is_symlink()
           for path in (target / "wheels").iterdir()):
        raise UpdateError("dependency_wheels")
    python = target / ".venv/bin/python"
    if not python.exists():
        run([sys.executable, "-m", "venv", str(target / ".venv")], code="runtime_prepare")
    # The signed wheelhouse + lock are the entire dependency source. No pip network.
    run([str(python), "-m", "pip", "install", "--no-index", "--no-deps", "--only-binary=:all:",
         "--find-links", str(target / "wheels"), "-r", str(target / "requirements.lock")],
        cwd=target, timeout=300, code="dependencies")
    run([str(python), "-m", "pip", "check"], code="dependencies")
    return python


def probe(url, expected_version, *, commit=None, files=None):
    try:
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=3) as client:
            health = client.get(url + "/health")
            version = client.get(url + "/health/version")
            if health.status_code != 200 or health.json() != {"status": "ok", "mode": "managed"}:
                return False
            metadata = version.json()
            if version.status_code != 200 or metadata.get("version") != expected_version:
                return False
            if commit and metadata.get("commit") != commit:
                return False
            if client.get(url + "/v1/models").status_code != 401:
                return False
            if client.get(url + "/api/config").status_code != 401:
                return False
            index = client.get(url + "/")
            if index.status_code != 200:
                return False
            if files:
                if hashlib.sha256(index.content).hexdigest() != files.get("web/dist/index.html"):
                    return False
                assets = set(re.findall(r'(?:src|href)="(/assets/[A-Za-z0-9._-]+)"', index.text))
                if not assets:
                    return False
                for asset in assets:
                    response = client.get(url + asset)
                    if (response.status_code != 200 or hashlib.sha256(response.content).hexdigest()
                            != files.get("web/dist" + asset)):
                        return False
            return True
    except Exception:
        return False


def preflight(target: Path, manifest):
    """Run candidate using only synthetic state; never copy or read production DBs."""
    from backend.security import make_password_hash
    with tempfile.TemporaryDirectory(prefix="auto-llm-preflight-") as directory:
        data = Path(directory)
        env = {"PATH": os.defpath, "HOME": str(data), "PYTHONDONTWRITEBYTECODE": "1",
               "AUTO_LLM_MODE": "managed", "AUTO_LLM_MODEL_SYNC_ENABLED": "false",
               "AUTO_LLM_ADMIN_PASSWORD_HASH": make_password_hash(uuid.uuid4().hex),
               "AUTO_LLM_COOKIE_SECURE": "false"}
        for name, file in {
            "CONFIG_DB": "config.sqlite3", "USAGE_DB": "usage.sqlite3",
            "CONTINUATIONS_DB": "continuations.sqlite3", "SECRETS_DB": "api-keys.sqlite3",
            "SECRETS_KEY_FILE": ".keys/master", "ACCESS_FILE": "access.json",
            "CLASSIFIER_CONNECTIONS_FILE": "classifiers.json", "MODEL_CATALOG_CACHE": "catalog.json",
        }.items():
            env["AUTO_LLM_" + name] = str(data / file)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        process = subprocess.Popen(
            [str(target / ".venv/bin/python"), "-m", "uvicorn", "backend.main:app",
             "--host", "127.0.0.1", "--port", str(port), "--no-access-log"],
            cwd=target, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline and process.poll() is None:
                if probe(f"http://127.0.0.1:{port}", manifest["version"], commit=manifest["commit"],
                         files=manifest.get("files")):
                    return
                time.sleep(0.3)
            raise UpdateError("candidate_preflight")
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


class Updater:
    def __init__(self, root: Path):
        self.state = UpdateState(root)
        self.root = self.state.root
        self.directory = self.state.directory
        self.stop_boundary = False
        self._heartbeat_task = None

    def systemctl(self, action):
        return run(["systemctl", "--user", action, SERVICE], timeout=90, code="service_" + action)

    def pid(self):
        output = run(["systemctl", "--user", "show", SERVICE, "-p", "MainPID", "--value"],
                     timeout=10, code="service_status")
        try:
            return int(output.strip())
        except ValueError:
            raise UpdateError("service_status") from None

    def drain(self, job):
        atomic_json(self.directory / "drain.json", {"id": job["id"]})
        pid = self.pid()
        if not pid:
            return
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            ack = read_json(self.directory / "drained.json", {})
            if (ack.get("id") == job["id"] and ack.get("pid") == pid
                    and ack.get("active") == 0 and 0 <= time.time() - ack.get("at", 0) < 3):
                return
            time.sleep(0.5)
        raise UpdateError("drain_timeout")

    def clear_drain(self):
        (self.directory / "drain.json").unlink(missing_ok=True)
        (self.directory / "drained.json").unlink(missing_ok=True)

    def migrate(self, target, manifest):
        # Required paths are explicit. Never let migration defaults create a new
        # empty production database under the candidate release directory.
        required = ("CONFIG_DB", "USAGE_DB", "CONTINUATIONS_DB", "SECRETS_DB")
        if any(not os.environ.get("AUTO_LLM_" + name)
               or not Path(os.environ["AUTO_LLM_" + name]).is_absolute() for name in required):
            raise UpdateError("database_paths")
        result = json.loads(run(
            [str(target / ".venv/bin/python"), "-m", "backend.migrations", "--apply"],
            cwd=target, timeout=600, code="migration_failed"))
        if not result.get("ok") or result.get("schema_targets") != manifest["schema_targets"]:
            raise UpdateError("migration_failed")
        for kind, target_version in manifest["schema_targets"].items():
            actual = result.get("achieved_targets", {}).get(kind)
            if actual != target_version:
                # An unused credential vault may legitimately not exist yet; it
                # is initialized by KeyVault on first credential creation only.
                if kind != "key_vault" or actual is not None:
                    raise UpdateError("migration_incomplete")
                if Path(os.environ["AUTO_LLM_SECRETS_KEY_FILE"]).exists():
                    raise UpdateError("migration_incomplete")

    def switch(self, target):
        current = self.root / ".deploy/current"
        temporary = current.with_name("current." + uuid.uuid4().hex)
        try:
            temporary.symlink_to(target)
            os.replace(temporary, current)
            fd = os.open(current.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            temporary.unlink(missing_ok=True)

    def execute(self, job):
        self.stop_boundary = False
        def stage(phase):
            self.state.phase(job["id"], phase)
        try:
            installed = self.state.installed()
            if version_tuple(job["target_version"]) < version_tuple(installed):
                raise UpdateError("downgrade_forbidden")
            stage("downloading")
            source = ReleaseSource(self.root)
            manifest, url, raw, signature = source.release(job["target_version"])
            # A confirmed selection is bound to the checked commit, not a mutable tag.
            if (job["target_commit"] != manifest["commit"]
                    or job["archive_sha256"] != manifest["archive_sha256"]):
                raise UpdateError("release_changed")
            releases = self.root / ".deploy/releases"
            releases.mkdir(mode=0o700, parents=True, exist_ok=True)
            if shutil.disk_usage(releases).free < MAX_UNPACKED * 2:
                raise UpdateError("disk_space")
            # A retry gets a fresh tree/runtime, even when the failed version is
            # already current. Never repair dependencies in a live directory.
            target = releases / f"v{manifest['version']}-{manifest['commit'][:12]}-{job['id'][:8]}"
            # Never prepare/install dependencies into the currently running tree.
            active = (self.root / ".deploy/current").resolve()
            if target == active:
                stage("verifying")
                verify_tree(target, manifest)
            else:
                with tempfile.TemporaryDirectory(dir=releases, prefix=".download-") as directory:
                    archive = Path(directory) / manifest["archive"]
                    size, digest = source.download(url, limit=manifest["archive_size"], target=archive)
                    stage("verifying")
                    if (size, digest) != (manifest["archive_size"], manifest["archive_sha256"]):
                        raise UpdateError("archive_checksum")
                    candidate = Path(directory) / "candidate"
                    unpack(archive, candidate, manifest)
                    (candidate / "manifest.json").write_bytes(raw)
                    (candidate / "manifest.sig").write_bytes(signature)
                    if target.exists():
                        # Only a previous unactivated preparation of this exact release.
                        shutil.rmtree(target)
                    os.replace(candidate, target)
                stage("preparing")
                prepare_runtime(target)
            stage("preflight")
            targets = json.loads(run([str(target / ".venv/bin/python"), "-m", "backend.migrations", "--targets"],
                                     cwd=target, timeout=30, code="migration_targets"))
            if targets != manifest["schema_targets"]:
                raise UpdateError("migration_targets")
            # Reject missing/relative production paths while the old service is still running.
            if any(not os.environ.get("AUTO_LLM_" + name) or
                   not Path(os.environ["AUTO_LLM_" + name]).is_absolute()
                   for name in ("CONFIG_DB", "USAGE_DB", "CONTINUATIONS_DB", "SECRETS_DB", "SECRETS_KEY_FILE")):
                raise UpdateError("database_paths")
            check = json.loads(run(
                [str(target / ".venv/bin/python"), "-m", "backend.migrations", "--check"],
                cwd=target, timeout=60, code="database_preflight"))
            if not check.get("ok") or any(
                row["status"] == "not-created" and
                (row["kind"] != "key_vault" or Path(os.environ["AUTO_LLM_SECRETS_KEY_FILE"]).exists())
                for row in check["results"]
            ):
                raise UpdateError("database_preflight")
            preflight(target, manifest)
            stage("draining")
            self.drain(job)
            stage("stopping")
            # Persist boundary before stop, so a crash cannot accidentally reopen admission.
            atomic_json(self.directory / "boundary.json", {"id": job["id"], "target": str(target)})
            self.stop_boundary = True
            self.systemctl("stop")
            if self.pid():
                raise UpdateError("service_still_running")
            stage("migrating")
            self.migrate(target, manifest)
            stage("switching")
            self.switch(target)
            stage("starting")
            self.systemctl("start")
            stage("verifying_service")
            # Keep business closed but expose anonymous boundary checks during readiness
            # via health/version; full authorization checks follow admission reopen.
            config = read_json(self.root / ".deploy/update-config.json", {})
            health_url = config.get("health_url", "http://127.0.0.1:8000")
            if health_url not in {"http://127.0.0.1:8000", "http://10.188.0.98:8000"}:
                raise UpdateError("health_url")
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                if self.ready(health_url, manifest):
                    break
                time.sleep(0.5)
            else:
                raise UpdateError("service_health")
            if not probe(health_url, manifest["version"], commit=manifest["commit"], files=manifest.get("files")):
                raise UpdateError("service_acceptance")
            stage("completed")
            self.state.phase(job["id"], "completed", status="succeeded")
            (self.directory / "boundary.json").unlink(missing_ok=True)
            self.clear_drain()
        except Exception as error:
            code = error.code if isinstance(error, UpdateError) else "update_failed"
            phase = (self.state.read().get("job") or job)["phase"]
            self.state.phase(job["id"], phase, status="failed", error_code=code)
            if not self.stop_boundary and not (self.directory / "boundary.json").exists():
                self.clear_drain()

    def ready(self, url, manifest):
        try:
            with httpx.Client(trust_env=False, timeout=3) as client:
                health = client.get(url + "/health").json()
                version = client.get(url + "/health/version").json()
                return (health == {"status": "ok", "mode": "managed"}
                        and version == {"version": manifest["version"], "commit": manifest["commit"]})
        except Exception:
            return False

    def recover(self):
        job = self.state.read().get("job")
        boundary = read_json(self.directory / "boundary.json", {})
        if boundary and job and job["id"] == boundary.get("id") and job["status"] == "succeeded":
            (self.directory / "boundary.json").unlink()
            self.clear_drain()
            return
        if job and job["status"] == "running":
            self.state.phase(job["id"], job["phase"], status="failed", error_code="updater_interrupted")
        if boundary:
            atomic_json(self.directory / "drain.json", {"id": boundary["id"]})
        else:
            self.clear_drain()

    async def heartbeat(self):
        while True:
            atomic_json(self.directory / "heartbeat.json", {"at": time.time(), "pid": os.getpid()})
            await asyncio.sleep(2)

    async def serve(self):
        with self.state.lock("worker"):
            self.recover()
            heartbeat = asyncio.create_task(self.heartbeat())
            try:
                while True:
                    job = self.state.read().get("job")
                    if job and job["status"] == "queued":
                        await asyncio.to_thread(self.execute, job)
                    await asyncio.sleep(1)
            finally:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
                (self.directory / "heartbeat.json").unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--retry", action="store_true", help="Retry last failed version while Web service is down")
    parser.add_argument("--check", action="store_true", help="Verify the newest signed release without installing")
    parser.add_argument("--install", metavar="VERSION", help="Queue a checked version, also usable when Web is down")
    parser.add_argument("--confirm-no-backup", action="store_true")
    args = parser.parse_args()
    if sum(bool(x) for x in (args.serve, args.retry, args.check, args.install)) > 1:
        parser.error("choose one operation")
    updater = Updater(args.root)
    if args.retry:
        if not args.confirm_no_backup:
            parser.error("--retry requires --confirm-no-backup")
        job = updater.state.read().get("job")
        if not job or job["status"] != "failed":
            raise UpdateError("retry_unavailable")
        updater.state.enqueue(job["target_version"])
        print("retry_queued")
    elif args.check:
        manifest, _, _, _ = ReleaseSource(updater.root).release()
        updater.state.set_latest(manifest)
        print(json.dumps(updater.state.snapshot(), ensure_ascii=False))
    elif args.install:
        if not args.confirm_no_backup:
            parser.error("--install requires --confirm-no-backup")
        print(json.dumps(updater.state.enqueue(args.install), ensure_ascii=False))
    elif args.serve:
        asyncio.run(updater.serve())
    else:
        print(json.dumps(updater.state.snapshot(), ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except UpdateError as error:
        print(error.code, file=sys.stderr)
        raise SystemExit(1)

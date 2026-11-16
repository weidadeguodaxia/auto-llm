"""Offline updater contracts: synthetic releases, temporary state, no real processes.

Migration SQL belongs to test_migrations; only the worker's downtime boundary is
covered here. HTTP transports and subprocess entry points fail closed by default.
"""
from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import sys
import tarfile
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, call, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
import httpx

from backend import updater
from backend.update_gate import UpdateGate, UpdateGateMiddleware
from backend.update_source import ReleaseSource, safe_name, verify_manifest
from backend.update_state import UpdateError, UpdateState, atomic_json, read_json


def sha(data):
    return hashlib.sha256(data).hexdigest()


def tar_bytes(entries):
    """Entries are (name, bytes[, tar type]); never extract via tarfile."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        for name, content, *kind in entries:
            entry = tarfile.TarInfo(name)
            entry.type = kind[0] if kind else tarfile.REGTYPE
            entry.mode = 0o777
            if entry.isreg():
                entry.size = len(content)
            elif entry.issym() or entry.islnk():
                entry.linkname = "../../outside"
            archive.addfile(entry, io.BytesIO(content) if entry.isreg() else None)
    return stream.getvalue()


class OfflineFixture:
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory(prefix="updater-test-")))
        self.stack.enter_context(patch.dict(os.environ, {
            "AUTO_LLM_INSTALL_ROOT": str(self.root),
            "AUTO_LLM_SECRETS_KEY_FILE": str(self.root / ".keys/master"),
            **{"AUTO_LLM_" + name: str(self.root / (name.lower() + ".sqlite3"))
               for name in ("CONFIG_DB", "USAGE_DB", "CONTINUATIONS_DB", "SECRETS_DB")},
        }, clear=True))
        self.blocked = []
        for name in ("subprocess.run", "subprocess.Popen", "socket.create_connection",
                     "httpx.HTTPTransport.handle_request", "httpx.AsyncHTTPTransport.handle_async_request"):
            self.blocked.append(self.stack.enter_context(
                patch(name, side_effect=AssertionError("Offline test attempted external I/O: " + name))))
        # Also fail if production catches an unexpected external-I/O assertion.
        self.addCleanup(self.assert_no_external_io)
        self.private = Ed25519PrivateKey.generate()
        self.public = base64.b64encode(self.private.public_key().public_bytes(
            Encoding.Raw, PublicFormat.Raw)).decode()
        self.files = {name: ("synthetic " + name).encode() for name in (
            "backend/main.py", "backend/version.py", "backend/migrations.py",
            "web/dist/index.html", "requirements.lock")}
        self.files["requirements.lock"] = b"synthetic-dependency==1.0.0\n"
        self.archive = tar_bytes([(name, value) for name, value in self.files.items()])
        self.manifest = {
            "format": 1, "updater_protocol": 1, "version": "1.1.0", "commit": "a" * 40,
            "archive": "auto-llm-1.1.0.tar.gz", "archive_sha256": sha(self.archive),
            "archive_size": len(self.archive), "notes": "Synthetic release only",
            "files": {name: sha(value) for name, value in self.files.items()},
            "schema_targets": {"config": 1, "key_vault": 1, "usage": 1, "continuations": 1},
            "python": f"{sys.version_info.major}.{sys.version_info.minor}",
            "platform": sys.platform, "machine": platform.machine(),
        }
        self.configure()
        self.old = self.root / ".deploy/releases/old"
        self.old.mkdir(parents=True)
        atomic_json(self.old / "manifest.json", {"version": "1.0.0", "commit": "0" * 40})
        (self.old / "unchanged.txt").write_bytes(b"old running service")
        (self.root / ".deploy/current").symlink_to(self.old)
        self.state = UpdateState(self.root)

    def assert_no_external_io(self):
        for blocked in self.blocked:
            blocked.assert_not_called()

    def configure(self, **changes):
        atomic_json(self.root / ".deploy/update-config.json", {
            "repository": "https://releases.example.test/team/auto-llm",
            "public_key": self.public, **changes,
        })

    def signed(self, manifest=None):
        raw = json.dumps(self.manifest if manifest is None else manifest, sort_keys=True).encode()
        return raw, base64.b64encode(self.private.sign(raw))

    def assert_code(self, code, fn, *args, **kwargs):
        with self.assertRaises(UpdateError) as raised:
            fn(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)


class ReleaseVerificationTests(OfflineFixture, unittest.TestCase):
    def test_ed25519_accepts_exact_bytes_and_rejects_tamper_wrong_key_and_bad_encoding(self):
        raw, signature = self.signed()
        self.assertEqual(verify_manifest(raw, signature, self.public), self.manifest)
        wrong_key = base64.b64encode(Ed25519PrivateKey.generate().public_key().public_bytes(
            Encoding.Raw, PublicFormat.Raw)).decode()
        for data, sig, key in (
            (raw + b" ", signature, self.public), (raw, signature, wrong_key),
            (raw, b"not-base64!", self.public), (raw, signature, "invalid!"),
            (raw, base64.b64encode(b"short"), self.public),
        ):
            with self.subTest(signature=sig[:12], key=key[:12], changed=data != raw):
                self.assert_code("manifest_invalid", verify_manifest, data, sig, key)

    def test_valid_signature_does_not_bypass_manifest_validation(self):
        for changes in (
            {"version": "01.1.0"}, {"archive": "../release.tar.gz"},
            {"archive_size": True}, {"archive_sha256": "not-a-digest"},
            {"commit": "not-a-commit"}, {"python": "0.0"}, {"platform": "not-this-platform"},
            {"machine": "not-this-machine"}, {"files": {"../outside": "a" * 64}},
            {"files": {}}, {"updater_protocol": 999},
        ):
            with self.subTest(changes=changes):
                raw, signature = self.signed({**self.manifest, **changes})
                self.assert_code("manifest_invalid", verify_manifest, raw, signature, self.public)

    def test_pinned_origin_rejects_other_hosts_credentials_ports_queries_and_fragments(self):
        source = ReleaseSource(self.root)
        valid = source.origin + "/attachments/release"
        self.assertEqual(source._url(valid), valid)
        for url in (
            "http://releases.example.test/file", "https://other.example.test/file",
            "https://releases.example.test.evil.test/file", "//releases.example.test/file",
            "https://user:secret@releases.example.test/file",
            "https://releases.example.test:444/file", valid + "?token=secret", valid + "#fragment",
        ):
            with self.subTest(url=url):
                self.assert_code("release_origin", source._url, url)

    def test_repository_configuration_requires_https_and_plain_owner_repo(self):
        for repository in ("http://releases.example.test/team/repo",
                           "https://user:secret@releases.example.test/team/repo",
                           "https://releases.example.test/team/repo?token=secret",
                           "https://releases.example.test/team/repo/extra"):
            with self.subTest(repository=repository):
                self.configure(repository=repository)
                self.assert_code("updater_not_configured", ReleaseSource, self.root)

    def mock_http(self, handler):
        real_client = httpx.Client
        transport = httpx.MockTransport(handler)
        factory = self.stack.enter_context(patch("backend.update_source.httpx.Client",
            side_effect=lambda **kwargs: real_client(transport=transport, **kwargs)))
        return factory

    def test_download_hash_limit_and_redirect_never_follow_credentials(self):
        token = self.root / "release-token"
        token.write_text("synthetic-release-token")
        token.chmod(0o600)
        self.configure(token_file=str(token))
        seen = []

        def handler(request):
            seen.append(request)
            if request.url.path == "/redirect":
                return httpx.Response(302, headers={"Location": "https://other.example.test/steal"})
            return httpx.Response(200, content=b"synthetic archive")

        factory = self.mock_http(handler)
        source = ReleaseSource(self.root)
        target = self.root / "download.tar.gz"
        content = b"synthetic archive"
        self.assertEqual(source.download(source.origin + "/archive", limit=100, target=target),
                         (len(content), sha(content)))
        self.assertEqual(target.read_bytes(), content)
        self.assert_code("release_too_large", source.download, source.origin + "/archive", limit=2)
        self.assert_code("release_download", source.download, source.origin + "/redirect", limit=100)
        self.assertEqual(len(seen), 3)
        self.assertTrue(all(request.url.host == "releases.example.test" for request in seen))
        self.assertEqual(seen[0].headers["Authorization"], "token synthetic-release-token")
        for invocation in factory.call_args_list:
            self.assertIs(invocation.kwargs["follow_redirects"], False)
            self.assertIs(invocation.kwargs["trust_env"], False)
            self.assertIsNot(invocation.kwargs["verify"], False)

    def test_release_rejects_duplicate_assets_wrong_tag_and_cross_origin_attachment(self):
        raw, signature = self.signed()
        source = ReleaseSource(self.root)
        assets = [{"name": name, "browser_download_url": source.origin + "/" + name}
                  for name in ("manifest.json", "manifest.sig", self.manifest["archive"])]
        base = {"tag_name": "v1.1.0", "draft": False, "prerelease": False, "assets": assets}
        for label in ("valid", "duplicate", "tag", "origin", "draft", "prerelease"):
            release = deepcopy(base)
            if label == "duplicate":
                release["assets"].append(deepcopy(assets[0]))
            elif label == "tag":
                release["tag_name"] = "v9.9.9"
            elif label == "origin":
                release["assets"][2]["browser_download_url"] = "https://other.example.test/file"
            elif label in {"draft", "prerelease"}:
                release[label] = True
            responses = {source.api + "/releases/tags/v1.1.0": json.dumps(release).encode(),
                         source.origin + "/manifest.json": raw, source.origin + "/manifest.sig": signature}
            with self.subTest(label=label), patch.object(source, "download", side_effect=lambda url, **_: responses[url]):
                if label == "valid":
                    self.assertEqual(source.release("1.1.0")[0], self.manifest)
                else:
                    self.assert_code("release_origin" if label == "origin" else "release_invalid",
                                     source.release, "1.1.0")


class ArchiveTests(OfflineFixture, unittest.TestCase):
    def extract(self, entries, files=None):
        archive = self.root / "test.tar.gz"
        archive.write_bytes(tar_bytes(entries))
        target = self.root / ("unpacked-" + str(len(list(self.root.glob("unpacked-*")))))
        updater.unpack(archive, target, {"files": files if files is not None else self.manifest["files"]})
        return target

    def test_extract_checks_every_file_and_removes_executable_permissions(self):
        target = self.extract([(name, data) for name, data in self.files.items()])
        updater.verify_tree(target, self.manifest)
        for name, data in self.files.items():
            self.assertEqual((target / name).read_bytes(), data)
            self.assertEqual((target / name).stat().st_mode & 0o777, 0o600)
        (target / "backend/main.py").write_bytes(b"changed")
        self.assert_code("file_checksum", updater.verify_tree, target, self.manifest)

    def test_rejects_traversal_even_when_listed_in_manifest(self):
        for name in ("../outside", "/absolute", "a/../../outside", "a//b", "./a", "a/./b", "a\\..\\b"):
            with self.subTest(name=name):
                self.assertFalse(safe_name(name))
                self.assert_code("archive_invalid", self.extract, [(name, b"x")], {name: sha(b"x")})
        self.assertFalse((self.root / "outside").exists())

    def test_duplicate_links_directories_and_devices_are_rejected(self):
        digest = {"file": sha(b"x")}
        self.assert_code("archive_invalid", self.extract, [("file", b"x"), ("file", b"x")], digest)
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.DIRTYPE, tarfile.FIFOTYPE, tarfile.CHRTYPE):
            with self.subTest(kind=kind):
                self.assert_code("archive_invalid", self.extract, [("file", b"", kind)], digest)

    def test_file_checksum_missing_and_unlisted_members_fail_closed(self):
        self.assert_code("file_checksum", self.extract, [("file", b"tampered")], {"file": sha(b"expected")})
        self.assert_code("archive_incomplete", self.extract, [], {"file": sha(b"x")})
        self.assert_code("archive_invalid", self.extract, [("extra", b"x")], {"file": sha(b"x")})
        with patch.object(updater, "MAX_UNPACKED", 1):
            self.assert_code("archive_too_large", self.extract, [("file", b"xx")], {"file": sha(b"xx")})

    def test_verify_tree_rejects_symlink_to_matching_content(self):
        target = self.extract([(name, data) for name, data in self.files.items()])
        path = target / "backend/main.py"
        external = self.root / "matching-content"
        external.write_bytes(path.read_bytes())
        path.unlink()
        path.symlink_to(external)
        self.assert_code("file_checksum", updater.verify_tree, target, self.manifest)


class UpdateStateTests(OfflineFixture, unittest.TestCase):
    def test_independent_state_and_worker_locks_are_exclusive_and_released_on_error(self):
        other = UpdateState(self.root)
        for name in ("state", "worker"):
            with self.subTest(name=name):
                with self.state.lock(name):
                    with self.assertRaises(UpdateError) as caught:
                        with other.lock(name):
                            self.fail("second holder acquired exclusive lock")
                    self.assertEqual(caught.exception.code, "update_busy")
                with self.assertRaisesRegex(RuntimeError, "synthetic"):
                    with self.state.lock(name):
                        raise RuntimeError("synthetic")
                with other.lock(name):
                    pass

    def test_concurrent_enqueue_has_one_winner_and_no_lost_job(self):
        self.state.set_latest(self.manifest)
        barrier = threading.Barrier(2)

        def enqueue():
            barrier.wait(timeout=2)
            try:
                return UpdateState(self.root).enqueue("1.1.0")
            except UpdateError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: enqueue(), range(2)))
        winners = [result for result in results if isinstance(result, dict)]
        self.assertEqual(len(winners), 1, results)
        self.assertIn("update_busy", results)
        self.assertEqual(self.state.read()["job"], winners[0])
        self.assertEqual(self.state.path.stat().st_mode & 0o777, 0o600)

    def test_downgrade_same_version_and_unchecked_selection_are_rejected_without_mutation(self):
        self.state.set_latest(self.manifest)
        before = self.state.path.read_bytes()
        for version, code in (("0.9.9", "downgrade_forbidden"), ("1.0.0", "downgrade_forbidden"),
                              ("1.2.0", "check_required"), ("1.1.0-rc1", "invalid_version")):
            with self.subTest(version=version):
                self.assert_code(code, self.state.enqueue, version)
                self.assertEqual(self.state.path.read_bytes(), before)

    def test_failed_same_version_retry_is_allowed_but_success_and_downgrade_are_not(self):
        self.state.set_latest(self.manifest)
        original = self.state.enqueue("1.1.0")
        self.state.phase(original["id"], "verifying_service", status="failed", error_code="service_health")
        atomic_json(self.old / "manifest.json", {"version": "1.1.0"})
        retried = self.state.enqueue("1.1.0")
        self.assertNotEqual(retried["id"], original["id"])
        self.assertEqual(self.state.read()["history"][0]["error_code"], "service_health")
        self.state.phase(retried["id"], "completed", status="succeeded")
        self.assert_code("downgrade_forbidden", self.state.enqueue, "1.1.0")
        self.state.phase(retried["id"], "migrating", status="failed")
        atomic_json(self.old / "manifest.json", {"version": "1.2.0"})
        self.assert_code("downgrade_forbidden", self.state.enqueue, "1.1.0")

    def test_selection_is_bound_to_checked_commit_and_archive_not_later_checks(self):
        self.state.set_latest(self.manifest)
        job = self.state.enqueue("1.1.0")
        changed = {**self.manifest, "commit": "b" * 40, "archive_sha256": "c" * 64}
        self.state.set_latest(changed)
        persisted = UpdateState(self.root).read()["job"]
        self.assertEqual(persisted, job)
        self.assertEqual(persisted["target_commit"], self.manifest["commit"])
        self.assertEqual(persisted["archive_sha256"], self.manifest["archive_sha256"])
        self.assert_code("job_changed", self.state.phase, "wrong-job-id", "completed")
        self.assertEqual(self.state.read()["job"], persisted)

    def test_failed_retry_keeps_original_binding_when_latest_changes_or_is_missing(self):
        self.state.set_latest(self.manifest)
        original = self.state.enqueue("1.1.0")
        self.state.phase(original["id"], "starting", status="failed", error_code="service_start")
        atomic_json(self.old / "manifest.json", {"version": "1.1.0"})
        previous = original
        for latest_version in ("1.2.0", "1.1.0", None):
            with self.subTest(latest_version=latest_version):
                if latest_version is None:
                    self.state.mutate(lambda state: state.update(latest=None, checked_archive_sha256=None))
                else:
                    self.state.set_latest({**self.manifest, "version": latest_version,
                                           "commit": "b" * 40, "archive_sha256": "c" * 64})
                retried = self.state.enqueue("1.1.0")
                self.assertNotEqual(retried["id"], previous["id"])
                self.assertEqual(retried["target_commit"], original["target_commit"])
                self.assertEqual(retried["archive_sha256"], original["archive_sha256"])
                self.assertEqual(self.state.read()["history"][0]["id"], previous["id"])
                self.state.phase(retried["id"], "starting", status="failed", error_code="service_start")
                previous = retried
        # Retrying a failed job is not a blanket exemption for a different installation.
        self.assert_code("check_required", self.state.enqueue, "1.2.0")


class WorkerTests(OfflineFixture, unittest.TestCase):
    def worker(self, manifest=None):
        self.state.set_latest(self.manifest)
        job = self.state.enqueue(self.manifest["version"])
        worker = updater.Updater(self.root)
        selected = self.manifest if manifest is None else manifest
        raw, signature = self.signed(selected)
        source = self.stack.enter_context(patch.object(updater, "ReleaseSource")).return_value
        source.release.return_value = (selected, "https://releases.example.test/archive", raw, signature)

        def download(url, *, limit, target):
            target.write_bytes(self.archive)
            return len(self.archive), sha(self.archive)

        source.download.side_effect = download
        prepare = self.stack.enter_context(patch.object(updater, "prepare_runtime"))
        preflight = self.stack.enter_context(patch.object(updater, "preflight"))
        checks = {
            "--targets": self.manifest["schema_targets"],
            "--check": {"ok": True, "results": [
                {"kind": kind, "status": "ok"} for kind in self.manifest["schema_targets"]
            ]},
        }

        def command(argv, **kwargs):
            self.assertEqual(argv[1:3], ["-m", "backend.migrations"])
            self.assertIn(argv[-1], checks, "unexpected candidate command")
            self.assertEqual(kwargs["cwd"] / ".venv/bin/python", Path(argv[0]))
            return json.dumps(checks[argv[-1]]).encode()

        commands = self.stack.enter_context(patch.object(updater, "run", side_effect=command))
        self.stack.enter_context(patch.object(updater.shutil, "disk_usage",
            return_value=SimpleNamespace(free=10 * updater.MAX_UNPACKED)))
        control = self.stack.enter_context(patch.object(worker, "systemctl"))
        self.stack.enter_context(patch.object(worker, "pid", return_value=0))
        migrate = self.stack.enter_context(patch.object(worker, "migrate"))
        ready = self.stack.enter_context(patch.object(worker, "ready", return_value=True))
        probe = self.stack.enter_context(patch.object(updater, "probe", return_value=True))
        switch = self.stack.enter_context(patch.object(worker, "switch", wraps=worker.switch))
        target = self.root / (
            f".deploy/releases/v{selected['version']}-{selected['commit'][:12]}-{job['id'][:8]}")
        return SimpleNamespace(worker=worker, job=job, source=source, prepare=prepare,
            preflight=preflight, commands=commands, control=control, migrate=migrate,
            ready=ready, probe=probe, switch=switch, target=target, checks=checks)

    def assert_failed(self, rig, code, *, stopped):
        job = self.state.read()["job"]
        self.assertEqual(job["status"], "failed", job)
        self.assertEqual(job["error_code"], code, job)
        self.assertEqual((self.state.directory / "boundary.json").exists(), stopped)
        self.assertEqual((self.state.directory / "drain.json").exists(), stopped)
        if not stopped:
            rig.control.assert_not_called()
            rig.migrate.assert_not_called()
            rig.switch.assert_not_called()
            self.assertEqual((self.root / ".deploy/current").resolve(), self.old)
        self.assertEqual((self.old / "unchanged.txt").read_bytes(), b"old running service")

    def test_success_persists_completion_before_reopening_after_acceptance(self):
        rig = self.worker()
        events = []
        rig.migrate.side_effect = lambda *args: events.append("migrate")

        def control(action):
            self.assertTrue((self.state.directory / "drain.json").exists())
            self.assertEqual(read_json(self.state.directory / "boundary.json")["id"], rig.job["id"])
            events.append(action)

        def acceptance(url, version, *, commit, files):
            self.assertEqual((url, version, commit),
                             ("http://127.0.0.1:8000", "1.1.0", self.manifest["commit"]))
            self.assertEqual(files, self.manifest["files"])
            self.assertTrue((self.state.directory / "drain.json").exists())
            self.assertTrue((self.state.directory / "boundary.json").exists())
            self.assertEqual(self.state.read()["job"]["status"], "running")
            self.assertTrue(UpdateGate().request())
            events.append("acceptance")
            return True

        clear_drain = rig.worker.clear_drain

        def completed_cleanup():
            self.assertEqual(self.state.read()["job"]["status"], "succeeded")
            self.assertFalse((self.state.directory / "boundary.json").exists())
            events.append("reopen")
            clear_drain()

        rig.control.side_effect = control
        rig.probe.side_effect = acceptance
        with patch.object(rig.worker, "clear_drain", side_effect=completed_cleanup) as cleanup:
            rig.worker.execute(rig.job)
            self.assertEqual(self.state.read()["job"]["status"], "succeeded", self.state.read()["job"])
            cleanup.assert_called_once()
        self.assertEqual(events, ["stop", "migrate", "start", "acceptance", "reopen"])
        self.assertEqual(self.state.read()["job"]["status"], "succeeded")
        self.assertEqual((self.root / ".deploy/current").resolve(), rig.target)
        self.assertFalse((self.state.directory / "drain.json").exists())
        self.assertFalse((self.state.directory / "boundary.json").exists())
        rig.source.release.assert_called_once_with("1.1.0")
        rig.preflight.assert_called_once_with(rig.target, self.manifest)
        self.assertEqual([entry.args[0][-1] for entry in rig.commands.call_args_list],
                         ["--targets", "--check"])
        rig.probe.assert_called_once_with("http://127.0.0.1:8000", self.manifest["version"],
                                          commit=self.manifest["commit"], files=self.manifest["files"])

    def test_archive_checksum_failure_happens_before_prepare_or_stop(self):
        rig = self.worker()
        rig.source.download.side_effect = None
        rig.source.download.return_value = (self.manifest["archive_size"], "0" * 64)
        rig.worker.execute(rig.job)
        self.assert_failed(rig, "archive_checksum", stopped=False)
        rig.prepare.assert_not_called()

    def test_candidate_failure_before_stop_preserves_service_and_sanitizes_error(self):
        rig = self.worker()
        rig.preflight.side_effect = RuntimeError("synthetic secret must not enter state")
        rig.worker.execute(rig.job)
        self.assert_failed(rig, "update_failed", stopped=False)
        self.assertNotIn("synthetic secret", self.state.path.read_text())

    def test_drain_failure_clears_request_without_stopping_service(self):
        rig = self.worker()

        def fail_drain(job):
            atomic_json(self.state.directory / "drain.json", {"id": job["id"]})
            raise UpdateError("drain_timeout")

        with patch.object(rig.worker, "drain", side_effect=fail_drain):
            rig.worker.execute(rig.job)
        self.assert_failed(rig, "drain_timeout", stopped=False)

    def test_migration_target_mismatch_is_rejected_before_downtime(self):
        rig = self.worker()
        rig.checks["--targets"] = {"config": 999}
        rig.worker.execute(rig.job)
        self.assert_failed(rig, "migration_targets", stopped=False)
        rig.preflight.assert_not_called()

    def test_missing_database_path_is_rejected_before_downtime(self):
        rig = self.worker()
        with patch.dict(os.environ, {"AUTO_LLM_USAGE_DB": "relative.sqlite3"}):
            rig.worker.execute(rig.job)
        self.assert_failed(rig, "database_paths", stopped=False)

    def test_missing_master_key_path_is_rejected_before_downtime(self):
        rig = self.worker()
        del os.environ["AUTO_LLM_SECRETS_KEY_FILE"]
        rig.worker.execute(rig.job)
        self.assert_failed(rig, "database_paths", stopped=False)

    def test_failed_readonly_database_check_is_rejected_before_downtime(self):
        rig = self.worker()
        rig.checks["--check"] = {"ok": False, "results": []}
        rig.worker.execute(rig.job)
        self.assert_failed(rig, "database_preflight", stopped=False)
        rig.preflight.assert_not_called()

    def test_uncreated_required_database_is_rejected_before_downtime(self):
        rig = self.worker()
        rig.checks["--check"]["results"][0]["status"] = "not-created"
        rig.worker.execute(rig.job)
        self.assert_failed(rig, "database_preflight", stopped=False)
        rig.preflight.assert_not_called()

    def test_uncreated_optional_vault_does_not_block_update(self):
        rig = self.worker()
        self.assertFalse(Path(os.environ["AUTO_LLM_SECRETS_DB"]).exists())
        self.assertFalse(Path(os.environ["AUTO_LLM_SECRETS_KEY_FILE"]).exists())
        for row in rig.checks["--check"]["results"]:
            if row["kind"] == "key_vault":
                row["status"] = "not-created"
        rig.worker.execute(rig.job)
        self.assertEqual(self.state.read()["job"]["status"], "succeeded")
        self.assertEqual(rig.control.call_args_list, [call("stop"), call("start")])

    def test_missing_vault_with_existing_master_fails_preflight_before_downtime(self):
        rig = self.worker()
        master = Path(os.environ["AUTO_LLM_SECRETS_KEY_FILE"])
        master.parent.mkdir(mode=0o700)
        master.write_bytes(b"synthetic-master-key-for-tests!!!")
        master.chmod(0o600)
        before = master.read_bytes()
        vault = Path(os.environ["AUTO_LLM_SECRETS_DB"])
        self.assertFalse(vault.exists())
        for row in rig.checks["--check"]["results"]:
            if row["kind"] == "key_vault":
                row["status"] = "not-created"
        rig.worker.execute(rig.job)
        self.assert_failed(rig, "database_preflight", stopped=False)
        rig.preflight.assert_not_called()
        rig.ready.assert_not_called()
        rig.probe.assert_not_called()
        self.assertEqual([entry.args[0][-1] for entry in rig.commands.call_args_list],
                         ["--targets", "--check"])
        self.assertEqual(master.read_bytes(), before)
        self.assertFalse(vault.exists())

    def test_migration_failure_after_stop_does_not_restart_or_restore(self):
        rig = self.worker()
        rig.migrate.side_effect = UpdateError("migration_failed")
        rig.worker.execute(rig.job)
        self.assert_failed(rig, "migration_failed", stopped=True)
        rig.control.assert_called_once_with("stop")
        rig.switch.assert_not_called()
        self.assertEqual((self.root / ".deploy/current").resolve(), self.old)

    def test_start_failure_after_switch_does_not_roll_back_current(self):
        rig = self.worker()
        rig.control.side_effect = [None, UpdateError("service_start")]
        rig.worker.execute(rig.job)
        self.assert_failed(rig, "service_start", stopped=True)
        self.assertEqual(rig.control.call_args_list, [call("stop"), call("start")])
        rig.switch.assert_called_once_with(rig.target)
        self.assertEqual((self.root / ".deploy/current").resolve(), rig.target)

    def test_same_version_retry_prepares_fresh_tree_without_repairing_active_files(self):
        rig = self.worker()
        rig.control.side_effect = [None, UpdateError("service_start")]
        rig.worker.execute(rig.job)
        self.assert_failed(rig, "service_start", stopped=True)
        self.assertEqual((self.root / ".deploy/current").resolve(), rig.target)

        damaged_source = rig.target / "backend/main.py"
        damaged_source.write_bytes(b"damaged active source")
        damaged_runtime = rig.target / ".venv/bin/python"
        damaged_runtime.parent.mkdir(parents=True)
        damaged_runtime.write_bytes(b"damaged active runtime")
        self.state.set_latest({**self.manifest, "version": "1.2.0",
                               "commit": "b" * 40, "archive_sha256": "c" * 64})
        retry = self.state.enqueue(self.manifest["version"])
        fresh = self.root / (
            f".deploy/releases/v{self.manifest['version']}-{self.manifest['commit'][:12]}-{retry['id'][:8]}")
        self.assertNotEqual(fresh, rig.target)
        self.assertNotEqual(retry["id"], rig.job["id"])

        def prepare(target):
            self.assertEqual(target, fresh)
            self.assertEqual((self.root / ".deploy/current").resolve(), rig.target)
            self.assertEqual((target / "backend/main.py").read_bytes(), self.files["backend/main.py"])
            self.assertFalse((target / ".venv").exists())
            python = target / ".venv/bin/python"
            python.parent.mkdir(parents=True)
            python.write_bytes(b"fresh synthetic runtime")
            return python

        rig.control.reset_mock()
        rig.control.side_effect = None
        rig.prepare.reset_mock()
        rig.prepare.side_effect = prepare
        rig.worker.execute(retry)
        self.assertEqual(self.state.read()["job"]["status"], "succeeded", self.state.read()["job"])
        rig.prepare.assert_called_once_with(fresh)
        self.assertEqual(rig.source.download.call_count, 2)
        self.assertEqual(rig.control.call_args_list, [call("stop"), call("start")])
        self.assertEqual((self.root / ".deploy/current").resolve(), fresh)
        self.assertEqual((fresh / ".venv/bin/python").read_bytes(), b"fresh synthetic runtime")
        self.assertEqual(damaged_source.read_bytes(), b"damaged active source")
        self.assertEqual(damaged_runtime.read_bytes(), b"damaged active runtime")
        self.assertFalse((self.state.directory / "boundary.json").exists())
        self.assertFalse((self.state.directory / "drain.json").exists())

    def test_acceptance_failure_recloses_gate_without_rollback(self):
        rig = self.worker()
        rig.probe.return_value = False
        rig.worker.execute(rig.job)
        self.assert_failed(rig, "service_acceptance", stopped=True)
        self.assertEqual((self.root / ".deploy/current").resolve(), rig.target)
        self.assertEqual(rig.control.call_args_list, [call("stop"), call("start")])
        rig.switch.assert_called_once()

    def test_stop_command_failure_keeps_persisted_boundary_closed(self):
        rig = self.worker()
        rig.control.side_effect = UpdateError("service_stop")
        rig.worker.execute(rig.job)
        self.assert_failed(rig, "service_stop", stopped=True)
        rig.migrate.assert_not_called()
        rig.switch.assert_not_called()

    def test_replaced_commit_is_rejected_even_if_latest_was_rechecked(self):
        changed = {**self.manifest, "commit": "b" * 40}
        rig = self.worker(changed)
        self.state.set_latest(changed)
        rig.worker.execute(rig.job)
        self.assert_failed(rig, "release_changed", stopped=False)
        rig.source.download.assert_not_called()

    def test_replaced_archive_is_rejected_even_with_same_version_and_commit(self):
        changed = {**self.manifest, "archive_sha256": "c" * 64}
        rig = self.worker(changed)
        self.state.set_latest(changed)
        rig.worker.execute(rig.job)
        self.assert_failed(rig, "release_changed", stopped=False)

    def test_later_check_of_another_release_does_not_invalidate_queued_selection(self):
        rig = self.worker()
        self.state.set_latest({**self.manifest, "version": "1.2.0", "commit": "b" * 40})
        rig.worker.execute(rig.job)
        self.assertEqual(self.state.read()["job"]["status"], "succeeded")

    def test_recovery_marks_interrupted_running_job_failed_and_respects_stop_boundary(self):
        for crossed in (False, True):
            with self.subTest(crossed=crossed):
                root = self.root / ("recovery-stopped" if crossed else "recovery-before-stop")
                worker = updater.Updater(root)
                worker.state.set_latest(self.manifest)
                job = worker.state.enqueue("1.1.0")
                worker.state.phase(job["id"], "migrating" if crossed else "preflight")
                atomic_json(worker.directory / "drain.json", {"id": job["id"]})
                atomic_json(worker.directory / "drained.json", {"id": job["id"], "active": 0})
                if crossed:
                    atomic_json(worker.directory / "boundary.json", {"id": job["id"]})
                worker.recover()
                recovered = worker.state.read()["job"]
                self.assertEqual(recovered["status"], "failed")
                self.assertEqual(recovered["error_code"], "updater_interrupted")
                self.assertEqual(recovered["phase"], "migrating" if crossed else "preflight")
                self.assertEqual((worker.directory / "drain.json").exists(), crossed)
                self.assertEqual((worker.directory / "drained.json").exists(), crossed)
                worker.recover()
                self.assertEqual(worker.state.read()["job"], recovered)

    def test_recovery_does_not_mark_queued_job_failed(self):
        self.state.set_latest(self.manifest)
        job = self.state.enqueue("1.1.0")
        updater.Updater(self.root).recover()
        self.assertEqual(self.state.read()["job"], job)

    def test_recovery_recloses_admission_if_interrupted_during_final_acceptance(self):
        self.state.set_latest(self.manifest)
        job = self.state.enqueue("1.1.0")
        self.state.phase(job["id"], "verifying_service")
        atomic_json(self.state.directory / "boundary.json", {"id": job["id"], "target": str(self.old)})
        # Reproduce the former acceptance crash window or a lost drain marker.
        self.assertFalse((self.state.directory / "drain.json").exists())
        updater.Updater(self.root).recover()
        self.assertEqual(self.state.read()["job"]["error_code"], "updater_interrupted")
        gate = UpdateGate()
        self.assertTrue(gate.request(), "an unfinished stop boundary must keep admission closed")
        self.assertEqual(read_json(self.state.directory / "drain.json")["id"], job["id"])

    def test_recovery_cleans_only_boundary_matching_a_persisted_success(self):
        self.state.set_latest(self.manifest)
        job = self.state.enqueue("1.1.0")
        self.state.phase(job["id"], "completed", status="succeeded")
        completed = self.state.read()["job"]
        for boundary_id in ("different-job", job["id"]):
            with self.subTest(boundary_id=boundary_id):
                atomic_json(self.state.directory / "boundary.json", {"id": boundary_id})
                atomic_json(self.state.directory / "drain.json", {"id": boundary_id})
                atomic_json(self.state.directory / "drained.json", {"id": boundary_id})
                updater.Updater(self.root).recover()
                self.assertEqual(self.state.read()["job"], completed)
                keep_closed = boundary_id != job["id"]
                for name in ("boundary.json", "drain.json", "drained.json"):
                    self.assertEqual((self.state.directory / name).exists(), keep_closed)
                self.assertEqual(bool(UpdateGate().request()), keep_closed)


def scope(path="/v1/responses"):
    return {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": "POST", "path": path, "raw_path": path.encode(), "query_string": b"",
            "headers": [], "scheme": "https", "server": ("test", 443), "client": ("127.0.0.1", 1)}


class GateTests(OfflineFixture, unittest.IsolatedAsyncioTestCase):
    async def test_boundary_alone_blocks_business_before_worker_recovery(self):
        atomic_json(self.state.directory / "boundary.json", {"id": "interrupted-job"})
        gate = UpdateGate()
        self.assertFalse((self.state.directory / "drain.json").exists())
        self.assertEqual(gate.request()["id"], "interrupted-job")
        app, send = AsyncMock(), AsyncMock()
        await UpdateGateMiddleware(app, gate)(scope(), AsyncMock(), send)
        app.assert_not_awaited()
        self.assertEqual(send.await_args_list[0].args[0]["status"], 503)
        self.assertEqual(gate.active, 0)

    async def test_only_fixed_anonymous_get_probes_bypass_closed_gate(self):
        atomic_json(self.state.directory / "boundary.json", {"id": "job"})
        gate, app = UpdateGate(), AsyncMock()
        middleware = UpdateGateMiddleware(app, gate)
        for path in ("/v1/models", "/api/config"):
            for method, headers, allowed in (
                ("GET", [], True),
                ("GET", [(b"authorization", b"Bearer synthetic")], False),
                ("GET", [(b"cookie", b"auto_llm_admin=synthetic")], False),
                ("GET", [(b"Authorization", b"")], False),
                ("GET", [(b"Cookie", b"")], False),
                ("POST", [], False), ("HEAD", [], False),
            ):
                with self.subTest(path=path, method=method, headers=headers):
                    app.reset_mock()
                    send = AsyncMock()
                    request = {**scope(path), "method": method, "headers": headers}
                    await middleware(request, AsyncMock(), send)
                    if allowed:
                        app.assert_awaited_once()
                    else:
                        app.assert_not_awaited()
                        self.assertEqual(send.await_args_list[0].args[0]["status"], 503)
                    self.assertEqual(gate.active, 0)
        for path in ("/v1/responses", "/api/providers", "/api/config/", "/v1/models/"):
            app.reset_mock()
            send = AsyncMock()
            await middleware({**scope(path), "method": "GET"}, AsyncMock(), send)
            app.assert_not_awaited()
            self.assertEqual(send.await_args_list[0].args[0]["status"], 503)

    async def test_active_lifetime_includes_stream_send_and_post_body_cleanup(self):
        gate = UpdateGate()
        first_chunk, finish_stream, final_body, finish_app = (asyncio.Event() for _ in range(4))
        messages = []

        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"chunk", "more_body": True})
            first_chunk.set()
            await finish_stream.wait()
            await send({"type": "http.response.body", "body": b"done", "more_body": False})
            final_body.set()
            await finish_app.wait()

        middleware = UpdateGateMiddleware(app, gate)
        task = asyncio.create_task(middleware(scope(), AsyncMock(), AsyncMock(side_effect=messages.append)))
        try:
            await asyncio.wait_for(first_chunk.wait(), 2)
            self.assertEqual(gate.active, 1)
            atomic_json(self.state.directory / "drain.json", {"id": "synthetic-job"})
            rejected = []
            await middleware(scope(), AsyncMock(), AsyncMock(side_effect=rejected.append))
            self.assertEqual(rejected[0]["status"], 503)
            self.assertEqual(dict(rejected[0]["headers"])[b"retry-after"], b"15")
            self.assertEqual(json.loads(rejected[1]["body"])["error"]["code"], "update_maintenance")
            self.assertEqual(gate.active, 1)
            # A real report iteration must still acknowledge one active request.
            with patch("backend.update_gate.asyncio.sleep", new=AsyncMock(side_effect=asyncio.CancelledError)):
                with self.assertRaises(asyncio.CancelledError):
                    await gate.report()
            self.assertEqual(read_json(self.state.directory / "drained.json")["active"], 1)
            finish_stream.set()
            await asyncio.wait_for(final_body.wait(), 2)
            self.assertEqual(gate.active, 1, "final body does not end the ASGI app lifetime")
            finish_app.set()
            await asyncio.wait_for(task, 2)
            self.assertEqual(gate.active, 0)
            with patch("backend.update_gate.asyncio.sleep", new=AsyncMock(side_effect=asyncio.CancelledError)):
                with self.assertRaises(asyncio.CancelledError):
                    await gate.report()
            ack = read_json(self.state.directory / "drained.json")
            self.assertEqual((ack["id"], ack["pid"], ack["active"]), ("synthetic-job", os.getpid(), 0))
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_cancellation_and_send_failure_release_active_count(self):
        for error in (asyncio.CancelledError(), RuntimeError("disconnected")):
            gate = UpdateGate()

            async def app(scope, receive, send):
                self.assertEqual(gate.active, 1)
                await send({"type": "http.response.body", "body": b"x"})

            with self.subTest(error=type(error).__name__):
                middleware = UpdateGateMiddleware(app, gate)
                with self.assertRaises(type(error)):
                    await middleware(scope(), AsyncMock(), AsyncMock(side_effect=error))
                self.assertEqual(gate.active, 0)

    async def test_maintenance_exempts_health_and_update_controls_but_rejects_business_and_admin_mutations(self):
        gate = UpdateGate()
        atomic_json(self.state.directory / "drain.json", {"id": "job"})
        app = AsyncMock()
        middleware = UpdateGateMiddleware(app, gate)
        for path in ("/health", "/health/version", "/api/updates", "/api/updates/install", "/api/auth/login"):
            await middleware(scope(path), AsyncMock(), AsyncMock())
        self.assertEqual(app.await_count, 5)
        for path in ("/v1/responses", "/v1/models", "/api/config", "/api/providers"):
            send = AsyncMock()
            await middleware(scope(path), AsyncMock(), send)
            self.assertEqual(send.await_args_list[0].args[0]["status"], 503)
        self.assertEqual(app.await_count, 5)
        self.assertEqual(gate.active, 0)

    async def test_corrupt_drain_state_fails_closed(self):
        self.state.directory.mkdir(parents=True)
        (self.state.directory / "drain.json").write_text("{broken")
        app, send = AsyncMock(), AsyncMock()
        await UpdateGateMiddleware(app, UpdateGate())(scope(), AsyncMock(), send)
        app.assert_not_awaited()
        self.assertEqual(send.await_args_list[0].args[0]["status"], 503)


class UpdateApiTests(OfflineFixture, unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        from backend.security import make_password_hash
        cls.password = "synthetic-updater-admin-password"
        cls.password_hash = make_password_hash(cls.password)

    def setUp(self):
        super().setUp()
        # Do not enter app lifespan: no deployed stores, catalog sync, or background tasks.
        with patch("backend.jev.dotenv_values", return_value={}), patch.dict(os.environ, {}, clear=True):
            from backend import main
        from backend.access_store import AccessStore
        from backend.security import Security, SecuritySettings
        self.main = main
        self.security = Security(SecuritySettings(mode="managed", admin_password_hash=self.password_hash))
        self.stack.enter_context(patch.object(main, "SECURITY", self.security))
        self.access = AccessStore(self.root / "private/access.json")
        self.stack.enter_context(patch.object(main, "ACCESS_STORE", self.access))
        self.source = self.stack.enter_context(patch("backend.update_api.ReleaseSource")).return_value
        raw, signature = self.signed()
        self.source.release.return_value = (self.manifest, "unused", raw, signature)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),
                                       base_url="https://console.example.test")
        self.addAsyncCleanup(self.client.aclose)
        atomic_json(self.state.directory / "heartbeat.json", {"at": time.time()})
        self.state.set_latest(self.manifest)

    async def login(self):
        response = await self.client.post("/api/auth/login", json={"password": self.password})
        self.assertEqual(response.status_code, 200, response.text)
        return {"X-CSRF-Token": response.json()["csrf_token"]}

    async def install(self, headers=None, **payload):
        return await self.client.post("/api/updates/install", headers=headers or {},
            json={"version": "1.1.0", "confirm": "升级且不备份", **payload})

    async def test_anonymous_and_valid_virtual_key_cannot_read_check_or_install(self):
        self.access.create_provider({
            "id": "synthetic", "name": "Synthetic", "type": "openai",
            "base_url": "https://provider.example.test/v1", "api_key": "synthetic-provider-secret",
            "model_whitelist": [], "enabled": True,
        }, self.access.revision)
        key, token = self.access.create_key(
            {"name": "Synthetic business key", "provider_ids": ["synthetic"]}, self.access.revision)
        self.assertEqual(self.access.authenticate(token)["id"], key["id"])
        before = self.state.path.read_bytes()
        for headers in ({}, {"Authorization": "Bearer " + token}):
            with self.subTest(bearer=bool(headers)):
                self.assertEqual((await self.client.get("/api/updates", headers=headers)).status_code, 401)
                self.assertEqual((await self.client.post("/api/updates/check", headers=headers)).status_code, 401)
                self.assertEqual((await self.install(headers)).status_code, 401)
        self.assertEqual(self.state.path.read_bytes(), before)
        self.source.release.assert_not_called()

    async def test_admin_mutations_require_csrf_and_same_origin(self):
        headers = await self.login()
        before = self.state.path.read_bytes()
        for invalid in ({}, {"X-CSRF-Token": "wrong"},
                        {**headers, "Origin": "https://attacker.example.test"},
                        {**headers, "Sec-Fetch-Site": "cross-site"}):
            with self.subTest(headers=invalid):
                self.assertEqual((await self.client.post("/api/updates/check", headers=invalid)).status_code, 403)
                self.assertEqual((await self.install(invalid)).status_code, 403)
        self.source.release.assert_not_called()
        self.assertEqual(self.state.path.read_bytes(), before)

    async def test_anonymous_acceptance_probes_return_401_without_reopening_business(self):
        atomic_json(self.state.directory / "boundary.json", {"id": "acceptance-job"})
        for path in ("/v1/models", "/api/config"):
            response = await self.client.get(path)
            self.assertEqual(response.status_code, 401, response.text)
            authorized = await self.client.get(path, headers={"Authorization": "Bearer synthetic"})
            self.assertEqual(authorized.status_code, 503, authorized.text)
        response = await self.client.post("/v1/responses", json={"model": "synthetic", "input": "offline"})
        self.assertEqual(response.status_code, 503, response.text)
        await self.login()
        for path in ("/v1/models", "/api/config"):
            response = await self.client.get(path)
            self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual((await self.client.get("/api/updates")).status_code, 200)
        self.assertTrue(UpdateGate().request())

    async def test_admin_can_check_then_enqueue_but_api_never_executes_worker(self):
        headers = await self.login()
        self.state.path.unlink()
        check = await self.client.post("/api/updates/check", headers=headers)
        self.assertEqual(check.status_code, 200, check.text)
        self.assertEqual(check.json()["latest"]["version"], "1.1.0")
        self.assertEqual(set(check.json()["latest"]), {"version", "commit", "notes"})
        self.assertNotIn("public_key", check.text)
        with patch.object(updater.Updater, "execute") as execute:
            response = await self.install(headers)
            self.assertEqual(response.status_code, 202, response.text)
            self.assertEqual(response.json()["status"], "queued")
            execute.assert_not_called()
        self.assertEqual((await self.install(headers)).status_code, 409)
        status = await self.client.get("/api/updates")
        self.assertEqual(status.status_code, 200, status.text)
        self.assertEqual(status.headers["cache-control"], "no-store")

    async def test_exact_confirmation_no_extra_fields_and_live_updater_are_required(self):
        headers = await self.login()
        for payload in ({"confirm": "yes"}, {"rollback": True}, {"version": "../release"}):
            with self.subTest(payload=payload):
                self.assertEqual((await self.install(headers, **payload)).status_code, 422)
        atomic_json(self.state.directory / "heartbeat.json", {"at": time.time() - 60})
        response = await self.install(headers)
        self.assertEqual(response.status_code, 503, response.text)
        self.assertIsNone(self.state.read()["job"])

    async def test_demo_mode_cannot_update(self):
        from backend.security import Security, SecuritySettings
        with patch.object(self.main, "SECURITY", Security(SecuritySettings(mode="demo"))):
            self.assertEqual((await self.client.post("/api/updates/check")).status_code, 409)
            self.assertEqual((await self.install()).status_code, 409)
        self.source.release.assert_not_called()
        self.assertIsNone(self.state.read()["job"])


if __name__ == "__main__":
    unittest.main()

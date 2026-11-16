"""Build an offline-installable, signed release from one clean Git commit.

Signing keys are explicitly supplied by the operator; this command never creates
keys or reads business credentials. Output belongs outside the Git checkout.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
from pathlib import Path
import platform
import re
import subprocess
import sys
import tarfile
import tempfile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parent.parent


def command(*args, cwd=ROOT):
    return subprocess.check_output(args, cwd=cwd, stderr=subprocess.DEVNULL).decode().strip()


def build(output: Path, key_file: Path, notes_file: Path | None):
    if command("git", "status", "--porcelain"):
        raise ValueError("working_tree_not_clean")
    if key_file.is_symlink() or key_file.stat().st_mode & 0o077:
        raise ValueError("signing_key_permissions")
    private = Ed25519PrivateKey.from_private_bytes(base64.b64decode(key_file.read_text().strip(), validate=True))
    commit = command("git", "rev-parse", "HEAD")
    output = output.resolve()
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="auto-llm-release-") as directory:
        source = Path(directory) / "source"
        source.mkdir()
        # git archive pins tracked sources; no worktree private state or built output.
        archive = subprocess.check_output(["git", "archive", commit], cwd=ROOT)
        source_tar = Path(directory) / "source.tar"
        source_tar.write_bytes(archive)
        with tarfile.open(source_tar) as tar:
            for member in tar:
                if not member.isfile() and not member.isdir():
                    raise ValueError("source_links_not_allowed")
                if member.name.startswith("/") or ".." in Path(member.name).parts:
                    raise ValueError("source_path")
                tar.extract(member, source)
        namespace = {}
        exec((source / "backend/version.py").read_text(), namespace)
        version = namespace["__version__"]
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
            raise ValueError("version")
        if json.loads((source / "web/package.json").read_text())["version"] != version:
            raise ValueError("version_mismatch")
        subprocess.run(["npm", "ci", "--no-audit", "--no-fund"], cwd=source / "web", check=True)
        subprocess.run(["npm", "run", "build"], cwd=source / "web", check=True)
        stage = Path(directory) / "package"
        stage.mkdir()
        import shutil
        shutil.copytree(source / "backend", stage / "backend",
                        ignore=shutil.ignore_patterns("test_*.py", "__pycache__", "*.pyc", "requirements-dev.txt"))
        shutil.copytree(source / "evals", stage / "evals")
        shutil.copytree(source / "web/dist", stage / "web/dist")
        shutil.copyfile(source / "backend/requirements.lock", stage / "requirements.lock")
        wheels = stage / "wheels"
        wheels.mkdir()
        subprocess.run([sys.executable, "-m", "pip", "download", "--no-deps", "--only-binary=:all:",
                        "-r", str(stage / "requirements.lock"), "--dest", str(wheels)], check=True)
        # Read targets with the candidate code, not the currently running service.
        targets = json.loads(command(sys.executable, "-m", "backend.migrations", "--targets", cwd=source))
        files = {
            path.relative_to(stage).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(stage.rglob("*")) if path.is_file()
        }
        name = f"auto-llm-{version}.tar.gz"
        path = output / name
        if path.exists() or (output / "manifest.json").exists() or (output / "manifest.sig").exists():
            raise ValueError("output_exists")
        with tarfile.open(path, "w:gz") as tar:
            for relative in files:
                tar.add(stage / relative, arcname=relative, recursive=False)
        manifest = {
            "format": 1, "updater_protocol": 1, "version": version, "commit": commit,
            "python": f"{sys.version_info.major}.{sys.version_info.minor}",
            "platform": sys.platform, "machine": platform.machine(),
            "archive": name, "archive_size": path.stat().st_size,
            "archive_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "schema_targets": targets, "files": files,
            "notes": notes_file.read_text() if notes_file else f"AutoLLM {version}",
        }
        if len(manifest["notes"]) > 16000:
            raise ValueError("notes_too_large")
        raw = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        # Prove the exact wheelhouse and built frontend can boot before signing.
        # The runtime is temporary and intentionally absent from the archive.
        (stage / "manifest.json").write_bytes(raw)
        subprocess.run([
            sys.executable, "-c",
            "import json,sys; from pathlib import Path; "
            "from backend.updater import prepare_runtime,preflight; "
            "p=Path(sys.argv[1]); prepare_runtime(p); "
            "preflight(p,json.loads((p/'manifest.json').read_text()))",
            str(stage),
        ], cwd=source, check=True)
        (output / "manifest.json").write_bytes(raw)
        (output / "manifest.sig").write_bytes(base64.b64encode(private.sign(raw)))
        print(json.dumps({"version": version, "commit": commit, "output": str(output)}, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--signing-key-file", required=True, type=Path)
    parser.add_argument("--notes-file", type=Path)
    args = parser.parse_args()
    build(args.output, args.signing_key_file, args.notes_file)

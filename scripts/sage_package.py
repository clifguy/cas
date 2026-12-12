"""Build and verify the standalone SAGE distribution; transaction code is upstream.

This module uses only the standard library so a verified export needs no checkout.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

sys.dont_write_bytecode = True


class PackageError(ValueError):
    """An untrusted or incomplete package must not be installed."""


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inventory(root: Path) -> dict:
    result = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode) or not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            raise PackageError(f"Non-regular package path: {rel}")
        if path.is_file():
            result[rel] = {"sha256": digest(path), "mode": stat.S_IMODE(mode)}
        else:
            result[rel] = {"directory": True, "mode": stat.S_IMODE(mode)}
    return result


def _frontmatter(text: str) -> str:
    match = re.match(r"---\n(.*?\n)---\n", text, re.S)
    if not match:
        raise PackageError("SAGE entry point lacks frontmatter")
    return match.group(1)


def stamp_version(entry: Path, release: str, commit: str) -> None:
    """Record the sealing CAS release and commit in the packaged entry point's frontmatter."""
    text = entry.read_text()
    front = _frontmatter(text)
    # JSON string literals are valid YAML double-quoted scalars, whatever the release holds.
    stamp = f"metadata:\n  version: {json.dumps(release)}\n  source_commit: {json.dumps(commit)}\n"
    entry.write_text("---\n" + front + stamp + text[len("---\n" + front) :])


def validate_skill(root: Path, *, source: bool = False) -> None:
    entry = root / "SKILL.md"
    if not entry.is_file() or entry.is_symlink():
        raise PackageError("Missing SAGE entry point")
    text = entry.read_text()
    if not re.search(r"^name: sage$", text, re.M):
        raise PackageError("Expected skill name sage")
    if source:
        keys = re.findall(r"^([^\s#][^:]*):", _frontmatter(text), re.M)
        extra = sorted({k.strip().strip("'\"") for k in keys} - {"name", "description"})
        if extra:
            raise PackageError(
                f"Source frontmatter declares {extra}; only name and description are "
                "authored, and the build stamps metadata"
            )
    # Both Markdown links and the inherited backtick reference style are used.
    for path in root.rglob("*.md"):
        text = path.read_text()
        refs = re.findall(r"\]\(([^)#]+)(?:#[^)]*)?\)", text)
        refs += re.findall(r"`((?:reference/)?[\w./-]+\.md)`", text)
        for ref in refs:
            if ref.startswith(("https://", "http://", "#")):
                continue
            target = (path.parent / ref).resolve()
            if not target.is_relative_to(root.resolve()) or not target.is_file():
                raise PackageError(f"Unresolved/escaping reference in {path.name}: {ref}")


def verify_package(
    root: Path, *, installed: bool = False, manifest_path: Path | None = None
) -> dict:
    root = Path(root)
    mp = Path(manifest_path) if manifest_path else root / "manifest.json"
    if mp.is_symlink():
        raise PackageError("Symlink manifest")
    try:
        manifest = json.loads(mp.read_text())
        if (
            manifest["format"] != "cas-sage-v1"
            or manifest["skills"] != ["sage"]
            or not re.fullmatch("[0-9a-f]{40}", manifest["source_commit"])
        ):
            raise PackageError("Unsupported package identity or ownership")
        expected = manifest["files"]
        if not isinstance(expected, dict) or not expected:
            raise PackageError("Empty inventory")
        for name in expected:
            p = Path(name)
            if p.is_absolute() or ".." in p.parts or p.as_posix() != name:
                raise PackageError("Unsafe manifest path")
        if installed:
            actual = {
                "sage": {"directory": True, "mode": stat.S_IMODE((root / "sage").stat().st_mode)}
            }
            actual.update({"sage/" + k: v for k, v in inventory(root / "sage").items()})
            expected = {k: v for k, v in expected.items() if k == "sage" or k.startswith("sage/")}
        else:
            actual = inventory(root)
            actual.pop("manifest.json", None)
        if actual != expected:
            raise PackageError("Package inventory/hash/mode mismatch")
        validate_skill(root / "sage")
        return manifest
    except (KeyError, TypeError, OSError, json.JSONDecodeError) as exc:
        raise PackageError(f"Invalid SAGE package: {exc}") from exc


def verify_engine(root: Path) -> dict:
    """Check the immutable upstream export before including executable code."""
    manifest = json.loads((root / "runtime-manifest.json").read_text())
    names = {"transaction_engine.py", "package_safety.py", "standalone_layout.py"}
    if (
        manifest.get("format") != 1
        or set(manifest.get("files", {})) != names
        or not re.fullmatch("[0-9a-f]{40}", manifest["source"]["revision"])
    ):
        raise PackageError("Invalid shared-engine pin")
    actual = inventory(root)
    actual.pop("runtime-manifest.json", None)
    if actual != manifest["files"]:
        raise PackageError("Shared-engine export differs from pinned hashes/modes")
    return manifest


def build_package(source: Path, output: Path, commit: str, release: str) -> dict:
    source, output = Path(source), Path(output)
    if not re.fullmatch("[0-9a-f]{40}", commit) or not release.strip():
        raise PackageError("Exact canonical commit and CAS release identity required")
    if os.path.lexists(output):
        raise PackageError("Output already exists")
    validate_skill(source / "skills/sage", source=True)
    inventory(source / "skills/sage")
    verify_engine(source / "scripts/sage_installer")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".sage-build-", dir=output.parent) as temporary:
        stage = Path(temporary) / "package"
        stage.mkdir()
        shutil.copytree(source / "skills/sage", stage / "sage")
        shutil.copytree(source / "scripts/sage_installer", stage / "support")
        # The adapter is part of the verified distribution, not the installed skill.
        shutil.copy2(source / "scripts/sage_package.py", stage / "support/sage_package.py")
        shutil.copy2(source / "scripts/install_sage_skill.py", stage / "installer.py")
        stamp_version(stage / "sage/SKILL.md", release, commit)
        for p in stage.rglob("*"):
            p.chmod(0o755 if p.is_dir() else 0o644)
        manifest = {
            "format": "cas-sage-v1",
            "skills": ["sage"],
            "source_commit": commit,
            "cas_release": release,
            "files": inventory(stage),
        }
        (stage / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        verify_package(stage)
        # Fail rather than replacing an output created during the build.
        output.mkdir()
        try:
            for p in stage.iterdir():
                shutil.move(str(p), output / p.name)
        except BaseException:
            shutil.rmtree(output)
            raise
    return manifest


def archive_package(package: Path, output: Path) -> dict:
    """Zip a verified package's skill folder for hosts that install by upload.

    The bytes depend only on the package: entries are sorted, carry one fixed
    timestamp and the manifest's modes, and are stored uncompressed because
    compressed output varies between zlib builds.
    """
    package, output = Path(package), Path(output)
    manifest = verify_package(package)
    if os.path.lexists(output):
        raise PackageError("Output already exists")
    # Compare identity, not text: a case-insensitive volume accepts other spellings.
    if any(p.exists() and p.samefile(package) for p in output.resolve().parents):
        raise PackageError("Output must not be inside the package")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        for name, entry in sorted(manifest["files"].items()):
            if name != "sage" and not name.startswith("sage/"):
                continue
            folder = entry.get("directory", False)
            data = b"" if folder else (package / name).read_bytes()
            if not folder and hashlib.sha256(data).hexdigest() != entry["sha256"]:
                raise PackageError(f"Package changed after verification: {name}")
            info = zipfile.ZipInfo(name + "/" if folder else name, (1980, 1, 1, 0, 0, 0))
            info.create_system = 3  # Unix, so the modes below are read as such.
            info.external_attr = ((stat.S_IFDIR if folder else stat.S_IFREG) | entry["mode"]) << 16
            if folder:
                info.external_attr |= 0x10  # The MS-DOS directory flag.
            archive.writestr(info, data)
    payload = buffer.getvalue()
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Exclusive creation also refuses an output that appeared since the check above.
        stream = output.open("xb")
    except FileExistsError as exc:
        raise PackageError("Output already exists") from exc
    try:
        with stream:
            stream.write(payload)
    except BaseException:
        output.unlink()
        raise
    return {
        "source_commit": manifest["source_commit"],
        "cas_release": manifest["cas_release"],
        "sha256": hashlib.sha256(payload).hexdigest(),
    }


class SageVerifier:
    def verify(self, bundle, installed=False, manifest_path=None):
        return verify_package(Path(bundle), installed=installed, manifest_path=manifest_path)

    def validate_target(self, manifest, target_kind):
        if target_kind not in {"codex-personal", "claude-personal"}:
            raise PackageError("SAGE supports explicit personal targets only")
        if manifest.get("skills") != ["sage"]:
            raise PackageError("Unexpected owned skill")

    def root_names(self, manifest, target_kind):
        self.validate_target(manifest, target_kind)
        return ["sage", "manifest.json"]


def export_sources(repository: Path, revision: str, destination: Path) -> None:
    """Materialize committed blobs, never a checkout that can change during build."""
    paths = [
        "skills/sage",
        "scripts/sage_installer",
        "scripts/sage_package.py",
        "scripts/install_sage_skill.py",
    ]
    listing = subprocess.check_output(
        ["git", "-C", str(repository), "ls-tree", "-rz", revision, "--", *paths]
    )
    for record in listing.split(b"\0"):
        if not record:
            continue
        metadata, raw_path = record.split(b"\t", 1)
        mode, kind, oid = metadata.decode().split()
        relative = Path(raw_path.decode())
        if kind != "blob" or mode not in {"100644", "100755"}:
            raise PackageError("Only regular committed package sources are supported")
        if relative.is_absolute() or ".." in relative.parts:
            raise PackageError("Unsafe committed source path")
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(
            subprocess.check_output(["git", "-C", str(repository), "cat-file", "blob", oid])
        )
        target.chmod(int(mode[-3:], 8))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build")
    b.add_argument("--source", type=Path, required=True)
    b.add_argument("--output", type=Path, required=True)
    v = sub.add_parser("verify")
    v.add_argument("package", type=Path)
    a = sub.add_parser("archive")
    a.add_argument("package", type=Path)
    a.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "archive":
            print(json.dumps({"status": "archived", **archive_package(args.package, args.output)}))
            return
        if args.command == "verify":
            manifest = verify_package(args.package)
        else:
            # CLI seals only clean committed sources; tests can use fixture identities.
            status = subprocess.check_output(
                ["git", "-C", str(args.source), "status", "--porcelain", "--untracked-files=all"],
                text=True,
            )
            if status.strip():
                raise PackageError("Commit the candidate before sealing a release package")
            commit = subprocess.check_output(
                ["git", "-C", str(args.source), "rev-parse", "HEAD"], text=True
            ).strip()
            release = subprocess.check_output(
                ["git", "-C", str(args.source), "describe", "--tags", "--always"], text=True
            ).strip()
            with tempfile.TemporaryDirectory(prefix="sage-source-") as temporary:
                export = Path(temporary)
                export_sources(args.source, commit, export)
                manifest = build_package(export, args.output, commit, release)
        print(
            json.dumps(
                {
                    "status": "verified",
                    "source_commit": manifest["source_commit"],
                    "cas_release": manifest["cas_release"],
                }
            )
        )
    except (PackageError, OSError) as exc:
        parser.exit(2, str(exc) + "\n")


if __name__ == "__main__":
    main()

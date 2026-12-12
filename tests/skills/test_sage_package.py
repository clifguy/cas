"""Behavioral checks for the shipped standalone SAGE package adapter."""

import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
import yaml

from scripts import sage_package
from scripts.sage_package import (
    PackageError,
    archive_package,
    build_package,
    verify_package,
)

ROOT = Path(__file__).resolve().parents[2]
REV = "a" * 40


@pytest.fixture
def source(tmp_path):
    root = tmp_path / "source"
    shutil.copytree(ROOT / "skills/sage", root / "skills/sage")
    shutil.copytree(ROOT / "scripts/sage_installer", root / "scripts/sage_installer")
    shutil.copy2(ROOT / "scripts/install_sage_skill.py", root / "scripts/install_sage_skill.py")
    shutil.copy2(ROOT / "scripts/sage_package.py", root / "scripts/sage_package.py")
    return root


def test_complete_package_is_reproducible_and_detached(source, tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    a = build_package(source, one, REV, "3.0.2")
    b = build_package(source, two, REV, "3.0.2")
    assert a == b
    shutil.rmtree(source)
    assert not source.exists()
    assert verify_package(one) == a
    assert (one / "sage/reference/transfer.md").is_file()
    assert set(a["skills"]) == {"sage"}
    assert not (one / "sage/project-policy").exists()


@pytest.mark.parametrize("damage", ["delete", "extra", "modify", "mode", "symlink"])
def test_payload_inventory_detects_all_drift(source, tmp_path, damage):
    out = tmp_path / "package"
    build_package(source, out, REV, "3.0.2")
    p = out / "sage/reference/runtime.md"
    if damage == "delete":
        p.unlink()
    elif damage == "extra":
        (out / "sage/__pycache__").mkdir()
        (out / "sage/__pycache__/bad.pyc").write_bytes(b"bytecode")
    elif damage == "modify":
        p.write_text("changed")
    elif damage == "mode":
        p.chmod(0o755)
    else:
        p.unlink()
        p.symlink_to("/etc/hosts")
    with pytest.raises(PackageError):
        verify_package(out)


@pytest.mark.parametrize(
    "reference",
    [
        "reference/missing.md",
        "../../outside.md",
        "/tmp/source-only.md",
        "file:///tmp/source-only.md",
    ],
)
def test_missing_or_escaping_reference_refused_before_publication(source, tmp_path, reference):
    p = source / "skills/sage/SKILL.md"
    p.write_text(p.read_text() + "\nRead [required](" + reference + ").\n")
    out = tmp_path / "package"
    with pytest.raises(PackageError):
        build_package(source, out, REV, "3.0.2")
    assert not out.exists()


def test_existing_destination_is_preserved(source, tmp_path):
    out = tmp_path / "package"
    out.mkdir()
    (out / "owner").write_text("retain")
    with pytest.raises(PackageError):
        build_package(source, out, REV, "3.0.2")
    assert (out / "owner").read_text() == "retain"


def test_manifest_cannot_broaden_skill_ownership(source, tmp_path):
    out = tmp_path / "package"
    build_package(source, out, REV, "3.0.2")
    p = out / "manifest.json"
    manifest = json.loads(p.read_text())
    manifest["skills"].append("unrelated")
    p.write_text(json.dumps(manifest))
    with pytest.raises(PackageError):
        verify_package(out)


@pytest.mark.parametrize("host", ["codex-personal", "claude-personal"])
def test_detached_cli_install_verify_noop_and_rollback(source, tmp_path, host):
    out = tmp_path / "package"
    build_package(source, out, REV, "3.0.2")
    shutil.rmtree(source)
    assert not source.exists()
    root = tmp_path / "personal"
    root.mkdir()
    (root / "skills").mkdir()
    (root / "skills/manifest.json").write_text("host reserved")
    (root / "skills/unrelated").mkdir()
    (root / "skills/unrelated/keep").write_bytes(b"owner")

    def run(*args):
        process = subprocess.run(
            [sys.executable, str(out / "installer.py"), *args],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        assert process.returncode == 0, process.stderr
        return json.loads(process.stdout)

    plan = run("plan", "--root", str(root), "--target-kind", host, "--bundle", str(out))
    saved = tmp_path / "plan.json"
    saved.write_text(json.dumps(plan))
    applied = run("apply", "--plan", str(saved))
    assert (root / "skills/sage/SKILL.md").read_bytes() == (out / "sage/SKILL.md").read_bytes()
    assert run("verify", "--root", str(root), "--target-kind", host)["status"] == "verified"
    plan = run("plan", "--root", str(root), "--target-kind", host, "--bundle", str(out))
    assert plan["action"] == "already-current"
    assert (root / "skills/manifest.json").read_text() == "host reserved"
    assert (root / "skills/unrelated/keep").read_bytes() == b"owner"
    assert verify_package(out)["source_commit"] == REV
    run(
        "rollback",
        "--root",
        str(root),
        "--target-kind",
        host,
        "--transaction",
        applied["transaction"],
    )
    assert not (root / "skills/sage").exists()
    assert (root / "skills/unrelated/keep").read_bytes() == b"owner"


def test_changed_upstream_engine_is_not_packaged(source, tmp_path):
    p = source / "scripts/sage_installer/transaction_engine.py"
    p.write_text(p.read_text() + "\n# changed export\n")
    out = tmp_path / "package"
    with pytest.raises(PackageError):
        build_package(source, out, REV, "3.0.2")
    assert not out.exists()


def test_export_reads_committed_blobs_after_checkout_changes(source, tmp_path):
    from scripts.sage_package import export_sources

    def git(*args):
        return subprocess.check_output(["git", "-C", str(source), *args], text=True).strip()

    git("init", "-q")
    git("add", ".")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "core.hooksPath=/dev/null",
        "commit",
        "-qm",
        "fixture",
    )
    revision = git("rev-parse", "HEAD")
    expected = (source / "skills/sage/SKILL.md").read_bytes()
    (source / "skills/sage/SKILL.md").write_text("concurrent checkout change")
    export = tmp_path / "export"
    export_sources(source, revision, export)
    assert (export / "skills/sage/SKILL.md").read_bytes() == expected
    package = tmp_path / "package"
    assert build_package(export, package, revision, "fixture")["source_commit"] == revision


def _frontmatter(path: Path) -> dict:
    text = path.read_text()
    assert text.startswith("---\n")
    return yaml.safe_load(text.split("---\n", 2)[1])


@pytest.mark.parametrize("release", ["v3.9.0-2-g5d8b8a21", "v3.9.0: odd #release"])
def test_packaged_skill_reports_build_version(source, tmp_path, release):
    """The built entry point names the CAS release and commit it was sealed from."""
    out = tmp_path / "package"
    manifest = build_package(source, out, REV, release)
    built = _frontmatter(out / "sage/SKILL.md")
    original = _frontmatter(source / "skills/sage/SKILL.md")
    assert built["metadata"] == {"version": release, "source_commit": REV}
    assert {k: v for k, v in built.items() if k != "metadata"} == original
    assert verify_package(out) == manifest


def test_build_leaves_source_skill_unversioned(source, tmp_path):
    """The stamp lands in the package only; the repository source stays unversioned."""
    entry = source / "skills/sage/SKILL.md"
    before = entry.read_bytes()
    build_package(source, tmp_path / "package", REV, "v3.9.0")
    assert entry.read_bytes() == before
    assert "metadata" not in _frontmatter(entry)


@pytest.mark.parametrize(
    "authored",
    [
        "metadata:\n  version: 1.0.0",
        "version: 1.0.0",
        '"metadata":\n  version: 1.0.0',
        "metadata :\n  version: 1.0.0",
    ],
)
def test_hand_versioned_source_refused(source, tmp_path, authored):
    """A version written by hand into the source would compete with the build stamp."""
    entry = source / "skills/sage/SKILL.md"
    head, body = entry.read_text().split("\n---\n", 1)
    entry.write_text(head + "\n" + authored + "\n---\n" + body)
    out = tmp_path / "package"
    with pytest.raises(PackageError, match="only name and description"):
        build_package(source, out, REV, "v3.9.0")
    assert not out.exists()


def test_source_without_frontmatter_refused(source, tmp_path):
    """The version stamp has nowhere to go in an entry point without frontmatter."""
    entry = source / "skills/sage/SKILL.md"
    entry.write_text(entry.read_text().split("\n---\n", 1)[1].replace("\n", "\nname: sage\n", 1))
    out = tmp_path / "package"
    with pytest.raises(PackageError, match="frontmatter"):
        build_package(source, out, REV, "v3.9.0")
    assert not out.exists()


@pytest.fixture
def package(source, tmp_path):
    out = tmp_path / "package"
    build_package(source, out, REV, "v3.9.0")
    return out


def test_archive_holds_exactly_the_packaged_skill(package, tmp_path):
    """An uploaded archive carries the stamped skill folder and nothing else."""
    out = tmp_path / "sage.zip"
    result = archive_package(package, out)
    skill = {
        path.relative_to(package).as_posix(): path.read_bytes()
        for path in (package / "sage").rglob("*")
        if path.is_file()
    }
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
        files = {i.filename: archive.read(i) for i in archive.infolist() if not i.is_dir()}
        folders = {i.filename for i in archive.infolist() if i.is_dir()}
        assert len(archive.namelist()) == len(set(archive.namelist()))
    assert files == skill
    assert folders == {"sage/", "sage/reference/"}
    stamped = yaml.safe_load(files["sage/SKILL.md"].decode().split("---\n", 2)[1])
    assert stamped["metadata"] == {"version": "v3.9.0", "source_commit": REV}
    assert result["sha256"] == hashlib.sha256(out.read_bytes()).hexdigest()


def test_archive_is_reproducible(package, tmp_path):
    """The bytes follow from the package contents, not from when or where it was built."""
    one, two = tmp_path / "one.zip", tmp_path / "two.zip"
    archive_package(package, one)
    for path in package.rglob("*"):
        os.utime(path, (1_000_000_000, 1_000_000_000))
    archive_package(package, two)
    assert one.read_bytes() == two.read_bytes()
    with zipfile.ZipFile(one) as archive:
        # Compressed bytes depend on the zlib build; stored bytes do not.
        assert {i.compress_type for i in archive.infolist()} == {zipfile.ZIP_STORED}
        # Two archives made in the same clock tick would agree even with a live timestamp.
        assert {i.date_time for i in archive.infolist()} == {(1980, 1, 1, 0, 0, 0)}


def test_archive_carries_the_manifest_modes(package, tmp_path):
    # The builder gives every file one mode, so vary one here; a constant would pass otherwise.
    (package / "sage/reference/runtime.md").chmod(0o600)
    listing = json.loads((package / "manifest.json").read_text())
    listing["files"]["sage/reference/runtime.md"]["mode"] = 0o600
    (package / "manifest.json").write_text(json.dumps(listing))
    out = tmp_path / "sage.zip"
    archive_package(package, out)
    manifest = verify_package(package)["files"]
    with zipfile.ZipFile(out) as archive:
        for info in archive.infolist():
            mode = info.external_attr >> 16
            assert info.create_system == 3
            assert stat.S_IMODE(mode) == manifest[info.filename.rstrip("/")]["mode"]
            assert stat.S_ISDIR(mode) == info.is_dir()
            assert bool(info.external_attr & 0x10) == info.is_dir()


@pytest.mark.parametrize("damage", ["delete", "extra", "modify", "mode"])
def test_archive_refuses_package_that_fails_verification(package, tmp_path, damage):
    path = package / "sage/reference/runtime.md"
    if damage == "delete":
        path.unlink()
    elif damage == "extra":
        (package / "sage/notes.md").write_text("unlisted")
    elif damage == "modify":
        path.write_text("changed")
    else:
        path.chmod(0o755)
    out = tmp_path / "new" / "sage.zip"
    with pytest.raises(PackageError):
        archive_package(package, out)
    assert not out.parent.exists()


@pytest.mark.parametrize("existing", ["file", "dangling-symlink"])
def test_archive_preserves_existing_output(package, tmp_path, existing):
    out, target = tmp_path / "sage.zip", tmp_path / "absent"
    if existing == "file":
        out.write_bytes(b"owner")
    else:
        out.symlink_to(target)
    with pytest.raises(PackageError, match="already exists"):
        archive_package(package, out)
    if existing == "file":
        assert out.read_bytes() == b"owner"
    else:
        assert out.is_symlink() and not target.exists()


@pytest.mark.parametrize("route", ["direct", "new-folder", "symlink", "other-case"])
def test_archive_refuses_output_inside_the_package(package, tmp_path, route):
    """Writing there would leave a package that no longer verifies."""
    parent = package
    if route == "new-folder":
        parent = package / "new"
    elif route == "symlink":
        parent = tmp_path / "link"
        parent.symlink_to(package / "sage/reference")
    elif route == "other-case":
        parent = package.with_name(package.name.upper())
        if not parent.exists():
            pytest.skip("needs a case-insensitive volume")
    with pytest.raises(PackageError, match="inside the package"):
        archive_package(package, parent / "sage.zip")
    assert verify_package(package)["source_commit"] == REV


def test_archive_refuses_file_changed_after_verification(package, tmp_path, monkeypatch):
    def verify_then_change(root):
        manifest = verify_package(root)
        (package / "sage/reference/runtime.md").write_text("changed")
        return manifest

    monkeypatch.setattr(sage_package, "verify_package", verify_then_change)
    out = tmp_path / "sage.zip"
    with pytest.raises(PackageError, match="changed"):
        archive_package(package, out)
    assert not out.exists()


def test_archive_does_not_replace_output_created_meanwhile(package, tmp_path, monkeypatch):
    """The output can appear after the first check; it still belongs to whoever made it."""
    out = tmp_path / "sage.zip"

    def verify_then_create(root):
        manifest = verify_package(root)
        out.write_bytes(b"owner")
        return manifest

    monkeypatch.setattr(sage_package, "verify_package", verify_then_create)
    monkeypatch.setattr(sage_package.os.path, "lexists", lambda path: False)
    with pytest.raises(PackageError, match="already exists"):
        archive_package(package, out)
    assert out.read_bytes() == b"owner"


def test_archive_failed_write_leaves_no_partial_output(package, tmp_path, monkeypatch):
    out = tmp_path / "sage.zip"
    real_open = Path.open

    class FullDisk(io.FileIO):
        def write(self, data):
            super().write(bytes(data)[:10])
            raise OSError("No space left on device")

    def open_output(self, mode="r", *args, **kwargs):
        if self == out:
            return FullDisk(str(self), mode.replace("b", ""))
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_output)
    with pytest.raises(OSError, match="No space left"):
        archive_package(package, out)
    assert not out.exists()


def test_archive_command_runs_from_the_detached_package(package, source, tmp_path):
    shutil.rmtree(source)

    def run(output):
        return subprocess.run(
            [
                sys.executable,
                str(package / "support/sage_package.py"),
                "archive",
                str(package),
                "--output",
                str(output),
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

    out = tmp_path / "sage.zip"
    done = run(out)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {
        "status": "archived",
        "source_commit": REV,
        "cas_release": "v3.9.0",
        "sha256": hashlib.sha256(out.read_bytes()).hexdigest(),
    }
    before = out.read_bytes()
    refused = run(out)
    assert refused.returncode == 2
    assert "already exists" in refused.stderr
    assert refused.stdout == ""
    assert out.read_bytes() == before
    assert verify_package(package)["source_commit"] == REV

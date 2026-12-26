"""Private directories, owner binding and exclusive files."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import pytest

from scripts.private_evaluation import custody
from scripts.private_evaluation.refusals import Reason, Refused
from tests.helpers.private_evaluation import private_directory, short_directory


@pytest.fixture
def base():
    with short_directory() as folder:
        yield folder


@pytest.fixture
def pair(base: Path) -> tuple[Path, Path]:
    parent = private_directory(base / "parent")
    return private_directory(base / "in"), private_directory(parent / "out")


def refusal(call: Callable[[], object]) -> Reason:
    with pytest.raises(Refused) as caught:
        call()
    return caught.value.reason


def test_two_private_directories_are_accepted(pair: tuple[Path, Path]) -> None:
    custody.check_roots(*pair)
    fd = custody.open_root(pair[1])
    try:
        assert os.path.samestat(os.fstat(fd), pair[1].stat())
    finally:
        os.close(fd)


def _checkout(base: Path) -> None:
    (base / "parent" / ".git").mkdir()


def _linked(base: Path) -> None:
    (base / "parent" / ".git").write_text("gitdir: elsewhere")


def _bare(base: Path) -> None:
    (base / "parent" / "HEAD").touch()
    (base / "parent" / "objects").mkdir()
    (base / "parent" / "refs").mkdir()


def _own_repository(base: Path) -> None:
    (base / "parent" / "out" / ".git").mkdir()


def _shared(base: Path) -> None:
    (base / "parent" / "out").chmod(0o750)


def _others(base: Path) -> None:
    (base / "parent" / "out").chmod(0o701)


def _writable_ancestor(base: Path) -> None:
    (base / "parent").chmod(0o770)


@pytest.mark.parametrize(
    ("arrange", "reason"),
    [
        (_checkout, Reason.CHECKOUT),
        (_linked, Reason.CHECKOUT),
        (_bare, Reason.CHECKOUT),
        (_own_repository, Reason.CHECKOUT),
        (_shared, Reason.ROOT_ACCESS),
        (_others, Reason.ROOT_ACCESS),
        (_writable_ancestor, Reason.ANCESTOR_ACCESS),
    ],
)
def test_unsafe_directory_is_refused(
    base: Path, pair: tuple[Path, Path], arrange: Callable[[Path], None], reason: Reason
) -> None:
    custody.check_roots(*pair)
    arrange(base)
    assert refusal(lambda: custody.check_roots(*pair)) is reason


def test_sticky_shared_ancestor_is_accepted(base: Path, pair: tuple[Path, Path]) -> None:
    (base / "parent").chmod(0o1777)
    custody.check_roots(*pair)


def test_links_and_unphysical_paths_are_refused(base: Path, pair: tuple[Path, Path]) -> None:
    (base / "via").symlink_to(base / "parent")
    (base / "direct").symlink_to(base / "parent" / "out")
    for path in (base / "via" / "out", base / "direct", base / "parent" / ".." / "in"):
        assert path.is_dir()
        assert refusal(lambda path=path: custody.check_root(path)) is Reason.ROOT_PATH
    assert refusal(lambda: custody.check_root(Path("in"))) is Reason.ROOT_PATH
    assert refusal(lambda: custody.check_root(base / "absent")) is Reason.ROOT_PATH
    (base / "file").touch(mode=0o600)
    assert refusal(lambda: custody.check_root(base / "file")) is Reason.ROOT_PATH


def test_directory_of_another_owner_is_refused(
    pair: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    custody.check_root(pair[0])
    monkeypatch.setattr(custody.os, "getuid", lambda: os.stat(pair[0]).st_uid + 1)
    assert refusal(lambda: custody.check_root(pair[0])) is Reason.ROOT_ACCESS


def test_ancestor_of_another_owner_is_refused(
    base: Path, pair: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    original = Path.stat

    def stat(path: Path, **options: bool) -> os.stat_result:
        found = original(path, **options)
        if path != base / "parent":
            return found
        return os.stat_result((*found[:4], found.st_uid + 1, *found[5:]))

    custody.check_root(pair[1])
    monkeypatch.setattr(Path, "stat", stat)
    assert refusal(lambda: custody.check_root(pair[1])) is Reason.ANCESTOR_ACCESS


def test_folders_inside_an_output_cannot_be_redirected(base: Path, pair: tuple[Path, Path]) -> None:
    output = pair[1]
    made = custody.private_folder(output, "runs")
    assert custody.private_folder(output, "runs") == made == output / "runs"
    (output / "cache").symlink_to(private_directory(base / "elsewhere"))
    assert refusal(lambda: custody.private_folder(output, "cache")) is Reason.ROOT_PATH
    made.chmod(0o755)
    assert refusal(lambda: custody.private_folder(output, "runs")) is Reason.ROOT_ACCESS


def test_roots_must_be_separate(pair: tuple[Path, Path]) -> None:
    source, output = pair
    assert refusal(lambda: custody.check_roots(source, source)) is Reason.ROOTS_OVERLAP
    inside = private_directory(source / "nested")
    assert refusal(lambda: custody.check_roots(source, inside)) is Reason.ROOTS_OVERLAP
    assert refusal(lambda: custody.check_roots(inside, source)) is Reason.ROOTS_OVERLAP


def test_directory_swapped_after_the_check_is_refused(
    base: Path, pair: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    output = pair[1]
    original = custody.check_root

    def swap(path: Path) -> os.stat_result:
        found = original(path)
        path.rename(base / "moved")
        private_directory(path)
        return found

    monkeypatch.setattr(custody, "check_root", swap)
    assert refusal(lambda: custody.open_root(output)) is Reason.ROOT_CHANGED


def test_private_file_must_be_an_ordinary_owned_file(
    base: Path, pair: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    source = pair[0]
    good = source / "good"
    good.write_bytes(b"value")
    good.chmod(0o600)
    fd = custody.open_root(source)
    try:
        assert custody.read_private(fd, "good") == b"value"
        with monkeypatch.context() as patch:
            patch.setattr(custody.os, "getuid", lambda: good.stat().st_uid + 1)
            assert refusal(lambda: custody.read_private(fd, "good")) is Reason.INPUT_FILE
        assert refusal(lambda: custody.read_private(fd, "absent")) is Reason.INPUT_MISSING
        (source / "link").symlink_to(good)
        assert refusal(lambda: custody.read_private(fd, "link")) is Reason.INPUT_FILE
        os.mkfifo(source / "pipe", 0o600)
        assert refusal(lambda: custody.read_private(fd, "pipe")) is Reason.INPUT_FILE
        good.chmod(0o640)
        assert refusal(lambda: custody.read_private(fd, "good")) is Reason.INPUT_FILE
        good.chmod(0o600)
        os.link(good, base / "second-name")
        assert refusal(lambda: custody.read_private(fd, "good")) is Reason.INPUT_FILE
    finally:
        os.close(fd)


def test_new_files_are_private_and_never_replaced(base: Path) -> None:
    path = base / "record"
    custody.write_new(path, b"first")
    assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        custody.write_new(path, b"second")
    assert path.read_bytes() == b"first"


def test_output_belongs_to_one_owner_and_deployment(pair: tuple[Path, Path]) -> None:
    output = pair[1]
    custody.bind_owner(output, "one", "here")
    marker = (output / "owner.json").read_bytes()
    custody.bind_owner(output, "one", "here")
    for other in (("two", "here"), ("one", "there")):
        assert refusal(lambda other=other: custody.bind_owner(output, *other)) is (
            Reason.OWNER_MISMATCH
        )
    assert (output / "owner.json").read_bytes() == marker


def test_first_use_requires_an_empty_output(pair: tuple[Path, Path]) -> None:
    output = pair[1]
    (output / "leftover").symlink_to(output / "missing")
    assert refusal(lambda: custody.bind_owner(output, "one", "here")) is Reason.OUTPUT_OCCUPIED
    assert not (output / "owner.json").exists()


def test_only_one_command_uses_an_output_at_a_time(pair: tuple[Path, Path]) -> None:
    first, second = custody.open_root(pair[1]), custody.open_root(pair[1])
    try:
        custody.lock(first)
        assert refusal(lambda: custody.lock(second)) is Reason.OUTPUT_BUSY
    finally:
        os.close(first)
    custody.lock(second)
    os.close(second)


def test_environment_keeps_only_what_a_run_needs(tmp_path: Path) -> None:
    before = {
        "PATH": "/bin",
        "HOME": "/home/user",
        "LC_ALL": "C",
        "PGPASSWORD": "x",
        "PGSERVICE": "x",
        "SAGE_PG_PASSWORD": "x",
        "SAGE_CONFIG_PATH": "/live",
        "SAGE_VAULT_ROOT": "/live",
        "GIT_DIR": "/repo",
        "SOME_API_KEY": "x",
    }
    after = custody.private_environment(before, tmp_path)
    assert {k: after[k] for k in ("PATH", "LC_ALL")} == {"PATH": "/bin", "LC_ALL": "C"}
    assert after["HOME"] == str(tmp_path / "tmp")
    assert after["SAGE_VAULT_ROOT"] == str(tmp_path / "tmp" / "vaults")
    assert after["HF_HOME"] == "/home/user/.cache/huggingface"
    chosen = custody.private_environment(before | {"HF_HOME": "/models"}, tmp_path)
    assert chosen["HF_HOME"] == "/models"
    assert "x" not in after.values() and "GIT_DIR" not in after
    assert after["TMPDIR"] == str(tmp_path / "tmp")
    assert after["SAGE_CONFIG_PATH"] == str(tmp_path / "stack-config.yaml")
    assert after["PGHOST"] == str(tmp_path / "pg")
    assert after["HF_HUB_OFFLINE"] == after["TRANSFORMERS_OFFLINE"] == "1"

"""A killed test run leaves a private server behind; the next session reclaims it."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import warnings
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from scripts.private_evaluation import storage
from tests.helpers import private_evaluation
from tests.helpers.private_evaluation import (
    ROOT,
    environment,
    postgres_bin,
    short_directory,
    sweep_abandoned_directories,
)

_RUN = """
import asyncio, json, sys
from pathlib import Path
from scripts.private_evaluation import storage
from tests.helpers.private_evaluation import postgres_bin, short_directory

async def main():
    with short_directory(Path(sys.argv[1])) as root:
        async with storage.disposable_server(postgres_bin(), root / "pg"):
            key, segment = storage.recorded_memory(root / "pg")
            found = [str(root), storage.server_pid(root / "pg"), key, segment]
            print(json.dumps(found), flush=True)
            await asyncio.sleep(300)

asyncio.run(main())
"""


class Run:
    """A separate process holding a real server inside its own directory."""

    def __init__(self, base: Path) -> None:
        self.process = subprocess.Popen(
            [sys.executable, "-c", _RUN, str(base)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            cwd=ROOT,
            env=environment(),
        )
        assert self.process.stdout is not None
        while not (line := self.process.stdout.readline()).startswith("["):
            assert line, "the run ended before its server started"
        root, self.server, key, segment = json.loads(line)
        self.root = Path(root)
        self.memory = (key, segment)

    def kill(self) -> None:
        # The server inherited the pipe, so waiting for its end would never return.
        self.process.kill()
        self.process.wait()
        self.process.stdout.close()

    def finish(self) -> None:
        """Leave nothing behind, whatever the test did."""
        self.kill()
        if self.root.exists():
            storage.stop_abandoned(self.root / "pg")
            shutil.rmtree(self.root)


@pytest.fixture
def base() -> Iterator[Path]:
    with short_directory() as folder:
        yield folder


@pytest.fixture
def run(base: Path) -> Iterator[Run]:
    postgres_bin()
    made = Run(base)
    try:
        yield made
    finally:
        made.finish()


def unique(name: str) -> str:
    """A directory name that no other process can have in its command line."""
    return f"pe-{name}-{os.urandom(8).hex()}"


def quietly(base: Path) -> list[Path]:
    """Sweep, and fail on any warning."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        return sweep_abandoned_directories(base)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_killed_run_is_reclaimed_by_the_next_sweep(base: Path, run: Run) -> None:
    run.kill()
    # The premise: the server and everything it holds outlive the run.
    assert alive(run.server) and (run.root / "pg" / ".s.PGSQL.5432").exists()
    assert storage.memory_attachments(*run.memory)
    assert quietly(base) == [run.root]
    assert not alive(run.server) and not run.root.exists()
    assert storage.memory_attachments(*run.memory) is None
    assert quietly(base) == []


def test_live_run_is_left_alone(base: Path, run: Run) -> None:
    assert quietly(base) == []
    assert storage.server_pid(run.root / "pg") == run.server
    assert storage.memory_attachments(*run.memory)


def test_only_the_abandoned_run_is_reclaimed(base: Path, run: Run) -> None:
    other = Run(base)
    try:
        other.kill()
        assert quietly(base) == [other.root]
        assert storage.server_pid(run.root / "pg") == run.server
    finally:
        other.finish()


@pytest.mark.parametrize("stop", ["before", "during"])
def test_interrupted_sweep_can_be_repeated(
    base: Path, run: Run, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    run.kill()
    (run.root / "another").mkdir()
    remove = shutil.rmtree

    def interrupted(path: Any, *args: Any, **options: Any) -> None:
        if stop == "during":
            remove(path, *args, **options)
        raise KeyboardInterrupt

    monkeypatch.setattr(shutil, "rmtree", interrupted)
    with pytest.raises(KeyboardInterrupt):
        sweep_abandoned_directories(base)
    monkeypatch.undo()
    assert run.root.exists()
    assert quietly(base) == [run.root]
    assert not run.root.exists() and storage.memory_attachments(*run.memory) is None
    assert quietly(base) == []


def test_marker_is_the_last_file_removed(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without its marker a directory is never swept, so it must go last."""
    seen = []
    with short_directory(base) as folder:
        (folder / "a").mkdir()
        (folder / "z").write_text("")
        marker = folder / private_evaluation.MARKER
        assert marker.is_file()
        unlink = Path.unlink

        def watched(path: Path, *args: Any, **options: Any) -> None:
            if path == marker:
                seen.append(sorted(p.name for p in folder.iterdir()))
            unlink(path, *args, **options)

        monkeypatch.setattr(Path, "unlink", watched)
    assert seen == [[private_evaluation.MARKER]] and not folder.exists()


def test_marker_is_locked_before_it_has_its_name(
    base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sweep that finds a named marker unlocked takes the directory."""
    refused = []
    rename = Path.rename

    def watched(path: Path, target: Path) -> Path:
        with path.open() as other:
            with pytest.raises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            refused.append(target.name)
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", watched)
    with short_directory(base):
        pass
    assert refused == [private_evaluation.MARKER]


@pytest.mark.parametrize("moment", ["before it is examined", "before it is locked"])
def test_directory_its_owner_removes_meanwhile_is_ignored(
    base: Path, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    folder = base / "pe-finishing"
    folder.mkdir()
    (folder / private_evaluation.MARKER).touch()
    lstat, flock = Path.lstat, fcntl.flock

    def examined(path: Path) -> os.stat_result:
        if path == folder and folder.exists():
            shutil.rmtree(folder)
        return lstat(path)

    def locked(*args: Any) -> None:
        shutil.rmtree(folder)
        flock(*args)

    if moment == "before it is examined":
        monkeypatch.setattr(Path, "lstat", examined)
    else:
        monkeypatch.setattr(fcntl, "flock", locked)
    assert quietly(base) == []
    assert not folder.exists()


def test_directory_named_by_a_running_process_is_kept(base: Path) -> None:
    folder = base / unique("abandoned")
    folder.mkdir()
    (folder / private_evaluation.MARKER).touch()
    user = subprocess.Popen([sys.executable, "-c", "input()", str(folder)], stdin=subprocess.PIPE)
    try:
        with pytest.warns(UserWarning, match=f"{folder.name}.*another process"):
            assert sweep_abandoned_directories(base) == []
        assert folder.exists()
    finally:
        user.communicate(b"\n")
    assert quietly(base) == [folder]


def test_refusal_keeps_the_directory_and_the_sweep_continues(
    base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept, taken = unique("kept"), unique("taken")
    for name in (kept, taken):
        (base / name / "pg" / "data").mkdir(parents=True)
        (base / name / private_evaluation.MARKER).touch()
    (base / kept / "pg" / "data" / "postmaster.pid").write_text("unreadable")
    stop = storage.stop_abandoned

    def refuse(folder: Path) -> None:
        if folder.parent.name == kept:
            raise storage.Refused(storage.Reason.SERVER_MEMORY)
        stop(folder)

    monkeypatch.setattr(storage, "stop_abandoned", refuse)
    with pytest.warns(UserWarning, match=f"{kept}.*shared memory"):
        assert sweep_abandoned_directories(base) == [base / taken]
    assert (base / kept / "pg" / "data" / "postmaster.pid").exists()


def test_unrecognized_directories_are_never_touched(base: Path) -> None:
    unmarked = base / "pe-unmarked"
    unmarked.mkdir()
    elsewhere = base / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / private_evaluation.MARKER).touch()
    (base / "pe-link").symlink_to(elsewhere)
    (base / "pe-file").touch()
    linked = base / "pe-linkedmarker"
    linked.mkdir()
    (linked / private_evaluation.MARKER).symlink_to(elsewhere / private_evaluation.MARKER)
    assert quietly(base) == []
    assert unmarked.exists() and linked.exists() and (base / "pe-link").is_symlink()
    assert (elsewhere / private_evaluation.MARKER).exists()


def test_session_start_sweeps_before_it_needs_a_server() -> None:
    """The sweep must also run where no shared test server is configured."""
    env = environment()
    env.pop("SAGE_TEST_PG_DSN", None)
    with short_directory() as unlocked:
        abandoned = Path(str(unlocked) + "-x")
        abandoned.mkdir()
        (abandoned / private_evaluation.MARKER).touch()
        try:
            subprocess.run(
                [sys.executable, "-m", "pytest", "-q", "-n", "0", "-p", "no:cacheprovider"]
                + ["tests/sage/test_pg_isolation.py::test_guard_accepts_prefixed_throwaway"],
                check=True,
                capture_output=True,
                cwd=ROOT,
                env=env,
                timeout=120,
            )
            assert not abandoned.exists() and unlocked.exists()
        finally:
            shutil.rmtree(abandoned, ignore_errors=True)


@pytest.mark.skipif(
    sys.platform == "darwin",
    reason="PostgreSQL on macOS also holds semaphores, which each run would leave behind",
)
def test_killed_server_is_reclaimed_with_its_memory(base: Path, run: Run) -> None:
    """Killed outright, a server cannot release its own shared memory."""
    run.kill()
    os.kill(run.server, signal.SIGKILL)
    deadline = time.monotonic() + 10
    while alive(run.server) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert storage.memory_attachments(*run.memory) is not None
    assert quietly(base) == [run.root]
    assert storage.memory_attachments(*run.memory) is None

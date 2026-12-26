"""Private directories and files: who may reach them, and what may leave them."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import resource
import stat
import sys
from collections.abc import Mapping
from pathlib import Path

from .refusals import Reason, Refused

_KEEP = frozenset(
    {
        "PATH",
        "USER",
        "LOGNAME",
        "LANG",
        "TZ",
        "PYTHONPATH",
        "VIRTUAL_ENV",
        "HF_HOME",
        "HF_HUB_CACHE",
    }
)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def encode(value: object) -> bytes:
    """Readable, deterministic JSON that refuses values JSON cannot express."""
    return (json.dumps(value, allow_nan=False, indent=2, sort_keys=True) + "\n").encode()


def check_root(path: Path) -> os.stat_result:
    """Accept a physical directory only this account can enter or replace."""
    try:
        if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_dir():
            raise Refused(Reason.ROOT_PATH)
    except OSError as exc:
        raise Refused(Reason.ROOT_PATH) from exc
    found = path.stat()
    if found.st_uid != os.getuid() or found.st_mode & 0o077:
        raise Refused(Reason.ROOT_ACCESS)
    for folder in (path, *path.parents):
        # A linked worktree has a .git file; a bare repository has neither form.
        if os.path.lexists(folder / ".git") or all(
            os.path.lexists(folder / name) for name in ("HEAD", "objects", "refs")
        ):
            raise Refused(Reason.CHECKOUT)
    for folder in path.parents:
        parent = folder.stat()
        shared = parent.st_mode & 0o022 and not parent.st_mode & stat.S_ISVTX
        if shared or parent.st_uid not in (0, os.getuid()):
            raise Refused(Reason.ANCESTOR_ACCESS)
    return found


def check_roots(first: Path, second: Path) -> None:
    """Compare by identity, since two spellings can name one directory."""
    pair = check_root(first), check_root(second)
    for inner, outer in ((second, pair[0]), (first, pair[1])):
        if any(os.path.samestat(p.stat(), outer) for p in (inner, *inner.parents)):
            raise Refused(Reason.ROOTS_OVERLAP)


def private_folder(output: Path, name: str) -> Path:
    """Create or reuse a folder of the output, refusing one redirected elsewhere."""
    folder = output / name
    folder.mkdir(mode=0o700, exist_ok=True)
    check_root(folder)
    return folder


def open_root(path: Path) -> int:
    """Pin the directory that was checked, not whatever the path names later."""
    checked = check_root(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise Refused(Reason.ROOT_CHANGED) from exc
    if not os.path.samestat(os.fstat(fd), checked):
        os.close(fd)
        raise Refused(Reason.ROOT_CHANGED)
    return fd


def read_private(root: int, name: str) -> bytes:
    """Read one file directly inside a pinned directory, following no link."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
    except FileNotFoundError as exc:
        raise Refused(Reason.INPUT_MISSING) from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise Refused(Reason.INPUT_FILE) from exc
        raise
    with os.fdopen(fd, "rb") as handle:
        found = os.fstat(fd)
        if (
            not stat.S_ISREG(found.st_mode)
            or found.st_uid != os.getuid()
            or found.st_mode & 0o077
            or found.st_nlink != 1
        ):
            raise Refused(Reason.INPUT_FILE)
        return handle.read()


def write_new(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Create a file. An existing one, or a link in its place, is an error."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(fd)


def lock(root: int) -> None:
    """Hold the output for this process; the kernel releases it if we die."""
    try:
        fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        raise Refused(Reason.OUTPUT_BUSY) from exc


def bind_owner(output: Path, owner: str, deployment: str) -> None:
    """Give an empty output to one owner and deployment, then hold it to them."""
    marker = encode({"format": 1, "owner": owner, "deployment": deployment})
    path = output / "owner.json"
    if not os.path.lexists(path):
        if any(output.iterdir()):
            raise Refused(Reason.OUTPUT_OCCUPIED)
        write_new(path, marker)
    root = os.open(output, os.O_RDONLY | os.O_DIRECTORY)
    try:
        if read_private(root, "owner.json") != marker:
            raise Refused(Reason.OWNER_MISMATCH)
    finally:
        os.close(root)


def private_environment(before: Mapping[str, str], run: Path) -> dict[str, str]:
    """Keep what programs need and point every storage default at the run.

    Credentials, client defaults and Git overrides are dropped by omission.
    SAGE reads its stack configuration from the environment, so the default is
    replaced rather than removed: without it the code would find the live one.
    The same holds for the vault tree. Downloaded models stay where they are.
    """
    kept = {k: v for k, v in before.items() if k in _KEEP or k.startswith("LC_")}
    scratch = str(run / "tmp")
    models = Path(before.get("XDG_CACHE_HOME") or f"{before.get('HOME', '')}/.cache")
    kept.setdefault("HF_HOME", str(models / "huggingface"))
    return kept | {
        "HOME": scratch,
        "SAGE_VAULT_ROOT": f"{scratch}/vaults",
        "TMPDIR": scratch,
        "SQLITE_TMPDIR": scratch,
        "PGHOST": str(run / "pg"),
        "SAGE_CONFIG_PATH": str(run / "stack-config.yaml"),
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "HF_HUB_DISABLE_TELEMETRY": "1",
    }


def redirect_output(log: Path) -> int:
    """Send this process's output, native libraries included, to a private log.

    Returns a descriptor for the original error stream, kept from child
    processes, so the command can still report one fixed sentence.
    """
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    sys.stdout.flush()
    sys.stderr.flush()
    terminal = os.dup(2)
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    os.dup2(fd, 1)
    os.dup2(fd, 2)
    os.close(fd)
    return terminal

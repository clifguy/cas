"""What a run leaves behind, and how to tell later that it is intact."""

from __future__ import annotations

import importlib.metadata
import json
import os
import platform
import subprocess
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import IO, Any, Self

from .custody import digest, encode, open_root, read_private, write_new
from .refusals import Reason, Refused
from .settings import strict_json

_REPOSITORY = Path(__file__).resolve().parents[2]
#: Still open when the completion record is written, so its digest cannot be.
_UNRECORDED = {"complete.json", "diagnostics.log"}


class QueryLog:
    """One lossless outcome for every approved query, and no other."""

    def __init__(self, path: Path, approved: Iterable[str]) -> None:
        self._path = path
        self._approved = set(approved)
        self._rows: dict[str, dict[str, Any]] = {}
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        self._file: IO[str] = os.fdopen(fd, "w", encoding="utf-8")

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self._file.close()

    def scored(self, query_id: str, evidence: dict[str, Any]) -> None:
        self._record({"id": query_id, "outcome": "scored", "evidence": evidence})

    def excluded(self, query_id: str, reason: str, evidence: dict[str, Any]) -> None:
        if not isinstance(reason, str) or not reason.strip():
            raise Refused(Reason.EVIDENCE_FORMAT)
        self._record(
            {"id": query_id, "outcome": "excluded", "reason": reason, "evidence": evidence}
        )

    def _record(self, row: dict[str, Any]) -> None:
        if row["id"] not in self._approved:
            raise Refused(Reason.QUERY_UNKNOWN)
        if row["id"] in self._rows:
            raise Refused(Reason.QUERY_REPEATED)
        try:
            line = json.dumps(row, allow_nan=False, sort_keys=True)
        except (TypeError, ValueError) as exc:
            raise Refused(Reason.EVIDENCE_FORMAT) from exc
        kept = json.loads(line)
        # Integer keys become text and tuples become lists without an error.
        if kept != row:
            raise Refused(Reason.EVIDENCE_FORMAT)
        self._rows[row["id"]] = kept
        self._file.write(line + "\n")
        self._file.flush()

    def finish(self) -> dict[str, int]:
        """Compare the stored file with what was recorded, then count outcomes."""
        if set(self._rows) != self._approved:
            raise Refused(Reason.QUERY_UNACCOUNTED)
        os.fsync(self._file.fileno())
        stored = [json.loads(line) for line in self._path.read_text("utf-8").splitlines()]
        if stored != list(self._rows.values()):
            raise Refused(Reason.EVIDENCE_CHANGED)
        outcomes = [row["outcome"] for row in stored]
        return {kind: outcomes.count(kind) for kind in ("scored", "excluded")}


def _git(*arguments: str) -> str | None:
    try:
        return subprocess.run(
            ["git", "-C", str(_REPOSITORY), *arguments],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except OSError, subprocess.CalledProcessError:
        return None


def software() -> dict[str, Any]:
    """Identify the code and libraries that produced a result."""
    changes = _git("status", "--porcelain")
    return {
        "commit": _git("rev-parse", "HEAD"),
        "uncommitted_changes": None if changes is None else bool(changes),
        "harness": {p.name: digest(p.read_bytes()) for p in Path(__file__).parent.glob("*.py")},
        "lock_sha256": digest((_REPOSITORY / "uv.lock").read_bytes()),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "packages": {d.name: d.version for d in importlib.metadata.distributions()},
    }


def _inventory(folder: Path) -> dict[str, str]:
    """Digest every file below a folder, refusing anything but ordinary files."""
    found = {}
    for path in sorted(folder.rglob("*")):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise Refused(Reason.EVIDENCE_CHANGED)
        if path.is_file():
            found[path.relative_to(folder).as_posix()] = digest(path.read_bytes())
    return found


def _recorded(folder: Path) -> dict[str, str]:
    return {k: v for k, v in _inventory(folder).items() if k not in _UNRECORDED}


def complete(folder: Path, now: datetime) -> None:
    """Mark a fresh run finished. Written last, so its absence means unfinished."""
    record = {
        "mode": "fresh",
        "finished_at": now.isoformat(),
        "files": _recorded(folder),
        "not_recorded": sorted(_UNRECORDED),
    }
    write_new(folder / "complete.json", encode(record))


def verify(folder: Path) -> str:
    """Return ``fresh`` or ``historical_reuse`` once the stored files still match."""
    root = open_root(folder)
    try:
        if os.path.lexists(folder / "record.json"):
            record, mode = strict_json(read_private(root, "record.json")), "historical_reuse"
            found = _inventory(folder / "files")
        elif os.path.lexists(folder / "complete.json"):
            record, mode = strict_json(read_private(root, "complete.json")), "fresh"
            found = _recorded(folder)
        else:
            raise Refused(Reason.INCOMPLETE)
    finally:
        os.close(root)
    if record.get("mode") != mode or record.get("files") != found:
        raise Refused(Reason.EVIDENCE_CHANGED)
    return mode


def import_history(archive: Path, target: Path, now: datetime) -> None:
    """Copy earlier evidence byte for byte, labelled as reuse and nothing more."""
    os.close(open_root(archive))
    paths = sorted(archive.rglob("*"))
    if any(p.is_symlink() or not (p.is_dir() or p.is_file()) for p in paths):
        raise Refused(Reason.INPUT_FILE)
    target.mkdir(mode=0o700)
    copy = target / "files"
    copy.mkdir(mode=0o700)
    files = {}
    for path in paths:
        relative = path.relative_to(archive)
        if path.is_dir():
            (copy / relative).mkdir(mode=0o700)
            continue
        data = path.read_bytes()
        files[relative.as_posix()] = digest(data)
        write_new(copy / relative, data, 0o400)
    if not files:
        raise Refused(Reason.INPUT_MISSING)
    if _inventory(archive) != files or _inventory(copy) != files:
        raise Refused(Reason.INPUT_CHANGED)
    write_new(
        target / "record.json",
        encode({"mode": "historical_reuse", "imported_at": now.isoformat(), "files": files}),
    )

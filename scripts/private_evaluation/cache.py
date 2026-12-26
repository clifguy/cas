"""A vector cache that belongs to one owner, source and model."""

from __future__ import annotations

import hashlib
import math
import os
import sqlite3
import stat
import struct
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Self

from .custody import digest, encode
from .refusals import Reason, Refused


@dataclass(frozen=True)
class CacheIdentity:
    owner: str
    deployment: str
    vault: str
    model: str
    revision: str
    dimension: int

    @property
    def filename(self) -> str:
        return f"vectors-{digest(encode(asdict(self)))[:16]}.sqlite"


class VectorCache:
    """Vectors keyed by text. The stored identity decides, not the file's name."""

    def __init__(self, path: Path, identity: CacheIdentity) -> None:
        self._layout = struct.Struct(f"<{identity.dimension}d")
        expected = encode(asdict(identity)).decode()
        if not os.path.lexists(path):
            self._create(path, expected)
        found = path.lstat()
        if not stat.S_ISREG(found.st_mode) or found.st_uid != os.getuid() or found.st_mode & 0o077:
            raise Refused(Reason.CACHE_MISMATCH)
        self._db = sqlite3.connect(path)
        try:
            stored = self._db.execute("SELECT value FROM identity").fetchall()
        except sqlite3.DatabaseError as exc:
            self._db.close()
            raise Refused(Reason.CACHE_MISMATCH) from exc
        if stored != [(expected,)]:
            self._db.close()
            raise Refused(Reason.CACHE_MISMATCH)

    @staticmethod
    def _create(path: Path, identity: str) -> None:
        """Build the file under another name, so a cache is whole or absent."""
        partial = path.with_name(path.name + ".partial")
        partial.unlink(missing_ok=True)
        os.close(os.open(partial, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
        db = sqlite3.connect(partial)
        try:
            with db:
                db.execute("CREATE TABLE identity (value TEXT NOT NULL)")
                db.execute("CREATE TABLE vectors (key BLOB PRIMARY KEY, value BLOB)")
                db.execute("INSERT INTO identity VALUES (?)", (identity,))
        finally:
            db.close()
        partial.rename(path)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self._db.close()

    @staticmethod
    def _key(text: str) -> bytes:
        return hashlib.sha256(text.encode()).digest()

    def get(self, texts: Iterable[str]) -> dict[str, list[float]]:
        """Return the cached vectors; texts without one are simply absent."""
        found = {}
        for text in texts:
            row = self._db.execute(
                "SELECT value FROM vectors WHERE key = ?", (self._key(text),)
            ).fetchone()
            if row:
                found[text] = list(self._layout.unpack(row[0]))
        return found

    def put(self, vectors: Mapping[str, Sequence[float]]) -> None:
        rows = []
        for text, vector in vectors.items():
            if len(vector) * 8 != self._layout.size or not all(map(math.isfinite, vector)):
                raise Refused(Reason.CACHE_VECTOR)
            rows.append((self._key(text), self._layout.pack(*vector)))
        with self._db:
            self._db.executemany("INSERT OR REPLACE INTO vectors VALUES (?, ?)", rows)

"""Divide the suite's files between jobs that share no state.

Files, not tests, are divided: several files depend on their tests running in
order in one process, which ``--dist loadfile`` already protects within a job.
Each job works out its own share, so the division is a function of the path alone
and a new file is assigned without being listed anywhere.
"""

from __future__ import annotations

import re
import zlib
from argparse import ArgumentTypeError


def parse_shard(value: str) -> tuple[int, int]:
    """Read ``K/N`` as shard K of N, counting from 1."""
    match = re.fullmatch(r"([0-9]+)/([0-9]+)", value)
    if match is not None:
        index, count = int(match[1]), int(match[2])
        if 1 <= index <= count:
            return index, count
    raise ArgumentTypeError(f"{value!r} is not K/N with 1 <= K <= N")


def shard_of(path: str, count: int) -> int:
    """The shard, from 1 to ``count``, that runs the file at this posix path.

    A checksum rather than ``hash()``, which differs between processes.
    """
    return zlib.crc32(path.encode("utf-8")) % count + 1

"""Termination signals that take effect only where stopping is safe.

A signal is always noted. It raises :class:`Interrupted` at once inside
:func:`allowed`, at the next :func:`check` otherwise. Creating and removing the
disposable server is therefore never cut short.
"""

from __future__ import annotations

import signal
from collections.abc import Iterator
from contextlib import contextmanager
from types import FrameType

SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


class Interrupted(KeyboardInterrupt):
    """Not an ``Exception``, so an experiment cannot swallow it by accident."""


_received = False
_raised = False
_allowed = False


def _receive(number: int, frame: FrameType | None) -> None:
    global _received
    _received = True
    if _allowed:
        check()


def install() -> None:
    for each in SIGNALS:
        signal.signal(each, _receive)


def check() -> None:
    """Raise for a signal received earlier. Later signals only get noted."""
    global _raised, _allowed
    if _received and not _raised:
        _raised, _allowed = True, False
        raise Interrupted


@contextmanager
def allowed() -> Iterator[None]:
    """Let a signal stop the enclosed work immediately. Do not nest."""
    global _allowed
    _allowed = True
    try:
        check()
        yield
    finally:
        _allowed = False

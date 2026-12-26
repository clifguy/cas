"""Termination signals that take effect only where stopping is safe.

The signal handler never raises. An exception raised from a handler can surface
between any two instructions, including inside the event loop or while the
database client holds a lock, and either can then wait forever.

A signal is only noted. Inside :func:`allowed` the event loop then cancels the
task, so the work stops at an ``await``. Anywhere else the signal waits for the
next :func:`check`. Creating and removing the disposable server is therefore
never cut short.
"""

from __future__ import annotations

import asyncio
import signal
from collections.abc import Iterator
from contextlib import contextmanager
from types import FrameType

SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


class Interrupted(BaseException):
    """Not an ``Exception``, so an experiment cannot swallow it by accident."""


_received = False
_stoppable: asyncio.Task | None = None


def _receive(number: int, frame: FrameType | None) -> None:
    global _received
    _received = True
    if _stoppable is not None:
        _stoppable.get_loop().call_soon_threadsafe(_cancel, _stoppable)


def _cancel(task: asyncio.Task) -> None:
    # The loop runs this later, when the task may no longer be stoppable.
    if task is _stoppable:
        task.cancel()


def install() -> None:
    """Handle each signal, unless the caller chose to ignore it, as ``nohup`` does."""
    for each in SIGNALS:
        if signal.getsignal(each) is not signal.SIG_IGN:
            signal.signal(each, _receive)


def check() -> None:
    """Raise if a signal has been received."""
    if _received:
        raise Interrupted


@contextmanager
def allowed() -> Iterator[None]:
    """Let a signal stop the enclosed work at its next ``await``. Do not nest."""
    global _stoppable
    _stoppable = task = asyncio.current_task()
    try:
        check()
        yield
    except asyncio.CancelledError:
        if not _received:
            raise
        task.uncancel()
        raise Interrupted from None
    finally:
        _stoppable = None

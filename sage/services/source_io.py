"""Run work on source files away from the event loop."""

import asyncio
import contextlib
import threading
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from sage.adapters.interfaces import SourcePathResolver
from sage.instrumentation.performance import offload
from sage.vault_source_binding import OpenedSource, VaultSourceStore

# Its own threads, so that slow transfers do not hold up projections.
_WORKERS = 4
_executor = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="sage-source")


async def run_source_work[T](work: Callable[[], T]) -> T:
    """Return ``work()``, run on a source thread.

    A thread cannot be stopped, so a caller cancelled while its work runs waits
    for it to end. What the caller cleans up next, and the vault it holds, stay
    in place until then. Work still waiting for a thread is dropped instead.
    """
    loop = asyncio.get_running_loop()
    begun, ended = threading.Lock(), asyncio.Event()

    def run() -> T | None:
        if not begun.acquire(blocking=False):
            return None  # Dropped: nobody waits for the answer.
        try:
            return work()
        finally:
            loop.call_soon_threadsafe(ended.set)

    try:
        return await offload(_executor, "source", run)
    except asyncio.CancelledError:
        # Whoever takes the lock first decides whether the work is done.
        if not begun.acquire(blocking=False):
            while not ended.is_set():
                # A request's cancel scope cancels again on every pass of the loop.
                with contextlib.suppress(asyncio.CancelledError):
                    await ended.wait()
        raise


async def open_source_work(work: Callable[[], OpenedSource]) -> OpenedSource:
    """Return the source ``work()`` opens, or close it if the caller is cancelled first."""
    opened: list[OpenedSource] = []
    try:
        await run_source_work(lambda: opened.append(work()))
    except BaseException:
        for source in opened:
            source.close()
        raise
    return opened[0]


def source_resolver(store: VaultSourceStore, storage_root: Path) -> SourcePathResolver | None:
    """Only local sources can have directory aliases."""
    if not store.has_local_tree:
        return None

    async def resolve(paths: Collection[str]) -> dict[str, str]:
        return await run_source_work(lambda: store.source_locations(storage_root, list(paths)))

    return resolve

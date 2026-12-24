"""Force two writers to overlap at a named point, and prove that they did.

A schedule holds one writer at a seam -- just before or just after a chosen
call -- while a second writer runs. The order comes from events and from the
locks the second writer is observed waiting on, never from a delay. Timeouts
here only end a hung test.
"""

import asyncio
import reprlib
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from typing import Any

import pytest

from sage.api.errors import SAGEError

LIMIT = 10


class Seam:
    """Hold the first matching call to ``target.name`` until released.

    ``after`` holds the call once it has returned instead of before it runs.
    ``when`` receives the call's arguments and selects which call to hold.
    ``backend_pid`` is the Postgres backend of the held call, when its first
    argument is a connection.
    """

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        target: Any,
        name: str,
        *,
        when: Callable[..., bool] = lambda *args, **kwargs: True,
        after: bool = False,
    ) -> None:
        self.reached = asyncio.Event()
        self.release = asyncio.Event()
        self.backend_pid: int | None = None
        self.waiting = False
        original = getattr(target, name)

        async def held(*args: Any, **kwargs: Any) -> Any:
            if self.reached.is_set() or not when(*args, **kwargs):
                return await original(*args, **kwargs)
            result = await original(*args, **kwargs) if after else None
            info = getattr(args[0], "info", None) if args else None
            self.backend_pid = getattr(info, "backend_pid", None)
            self.reached.set()
            self.waiting = True
            await self.release.wait()
            self.waiting = False
            return result if after else await original(*args, **kwargs)

        monkeypatch.setattr(target, name, held)

    @asynccontextmanager
    async def holding(self, writer: Coroutine[Any, Any, Any]) -> AsyncIterator[asyncio.Task]:
        """Run ``writer`` to the seam, yield its task, then release it.

        Fails when the writer finishes without reaching the seam, so a
        schedule that never happened cannot pass.
        """
        task = asyncio.create_task(writer)
        reached = asyncio.create_task(self.reached.wait())
        try:
            async with asyncio.timeout(LIMIT):
                await asyncio.wait({task, reached}, return_when=asyncio.FIRST_COMPLETED)
            if not self.reached.is_set():
                await task
                pytest.fail("the writer finished without reaching the seam")
            async with asyncio.timeout(LIMIT):
                yield task
            assert self.waiting, "the writer did not stay at the seam"
            self.release.set()
            async with asyncio.timeout(LIMIT):
                await asyncio.wait({task})
        finally:
            self.release.set()
            reached.cancel()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, reached, return_exceptions=True)


@asynccontextmanager
async def _ending_on_failure(writer: asyncio.Task) -> AsyncIterator[None]:
    """Cancel ``writer`` when the proof that it waited fails."""
    try:
        yield
    except BaseException:
        writer.cancel()
        await asyncio.gather(writer, return_exceptions=True)
        raise


async def blocked_on(store: Any, backend_pid: int | None, writer: asyncio.Task) -> None:
    """Return once Postgres reports a session waiting on ``backend_pid``."""
    async with _ending_on_failure(writer):
        assert backend_pid is not None, "the held call exposed no Postgres backend"
        async with asyncio.timeout(LIMIT), store._pool.connection() as observer:
            while not writer.done():
                waiting = await observer.execute(
                    "SELECT 1 FROM pg_locks WHERE NOT granted AND %s = ANY(pg_blocking_pids(pid))",
                    (backend_pid,),
                )
                if await waiting.fetchone():
                    return
                await asyncio.sleep(0.01)
        await writer
        pytest.fail("the second writer never waited on the first")


def _waits_for(task: asyncio.Task, writer: asyncio.Task) -> bool:
    """Whether ``task`` is ``writer`` or work that ``writer`` is awaiting."""
    return task is writer or any(
        _waits_for(parent, writer) for parent in task._asyncio_awaited_by or ()
    )


async def queued_on(lock: asyncio.Lock, writer: asyncio.Task) -> None:
    """Return once ``writer`` is waiting for ``lock``, which another task holds."""
    async with _ending_on_failure(writer):
        assert lock.locked(), "the first writer does not hold the lock"
        async with asyncio.timeout(LIMIT):
            while not writer.done():
                waiting = lock._waiters or ()
                if any(
                    task._fut_waiter in waiting and _waits_for(task, writer)
                    for task in asyncio.all_tasks()
                ):
                    return
                await asyncio.sleep(0)
        await writer
        pytest.fail("the second writer never waited for the lock")


async def outcome(writer: Awaitable[Any]) -> Any:
    """The writer's result, or the exception it raised."""
    return (await asyncio.gather(writer, return_exceptions=True))[0]


def assert_refused(result: Any, code: str, status: int, **detail: Any) -> None:
    """``result`` is the typed refusal, carrying at least these detail fields."""
    assert isinstance(result, SAGEError), reprlib.repr(result)
    assert (result.code, result.status_code) == (code, status)
    assert {key: result.detail.get(key) for key in detail} == detail

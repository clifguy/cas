"""How a call that runs work on a source thread ends."""

import asyncio
import threading
from concurrent.futures import Future
from pathlib import Path

import pytest

import sage.services.source_io as source_io
from sage.services.source_io import run_source_work
from tests.helpers.slow_library import LIMIT


async def test_a_cancelled_caller_waits_for_its_thread():
    started, release, ended = threading.Event(), threading.Event(), []

    def work():
        started.set()
        release.wait(LIMIT)
        ended.append(True)

    task = asyncio.create_task(run_source_work(work))
    await asyncio.to_thread(started.wait, LIMIT)
    try:
        for _ in range(3):
            task.cancel()
            await asyncio.sleep(0.01)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ended == [True]


async def test_work_still_waiting_for_a_thread_is_dropped_when_its_caller_is_cancelled():
    started, release, ran = threading.Semaphore(0), threading.Event(), []

    def hold():
        started.release()
        release.wait(LIMIT)

    held = [asyncio.create_task(run_source_work(hold)) for _ in range(source_io._WORKERS)]
    try:
        for _ in held:
            assert await asyncio.to_thread(started.acquire, timeout=LIMIT)
        late = asyncio.create_task(run_source_work(lambda: ran.append(True)))
        await asyncio.sleep(0.01)
        late.cancel()
        ended, _ = await asyncio.wait({late}, timeout=1)
        assert ended and late.cancelled()
    finally:
        release.set()
        await asyncio.gather(*held)
    await run_source_work(lambda: None)
    assert ran == []


async def test_work_a_thread_picks_up_as_its_caller_goes_is_not_run(monkeypatch):
    """The pool can no longer take the work back, but the work has not begun."""
    taken, ran = [], []

    class Pool:
        def submit(self, call, *args):
            future = Future()
            future.set_running_or_notify_cancel()
            taken.append(lambda: call(*args))
            return future

    monkeypatch.setattr(source_io, "_executor", Pool())
    caller = asyncio.create_task(run_source_work(lambda: ran.append(True)))
    await asyncio.sleep(0)
    caller.cancel()
    ended, _ = await asyncio.wait({caller}, timeout=1)
    assert ended and caller.cancelled()
    taken[0]()
    assert ran == []


async def test_an_error_reaches_the_caller():
    with pytest.raises(FileNotFoundError):
        await run_source_work(lambda: Path("/nonexistent/x").stat())

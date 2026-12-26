"""A run whose progress is streamed, owned by the vault's services.

A response ends when its client goes away; the work it reports on must not be
cut off with it. The run is therefore a task of its own, held by the vault's
services, and the response only reads what the run reports. When the response
ends first, the run is told, and settles what it has begun.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable, Coroutine
from typing import Any

#: How long a stream may say nothing. Shorter than any idle limit between the
#: server and a browser.
KEEPALIVE_SECONDS = 15.0

#: A comment line, which a reader of an event stream ignores.
KEEPALIVE = ": keepalive\n\n"

#: Response headers that ask whatever passes the stream on not to compress it:
#: a compressor holds the end of each event until more is written. Neither
#: header binds an intermediary, and one may ignore both.
UNCOMPRESSED_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "Content-Encoding": "identity",
}

type Report = Callable[[str], None]


async def stream_run(
    owner: set[asyncio.Task[None]],
    run: Callable[[Report], Coroutine[Any, Any, None]],
    client_lost: Callable[[asyncio.Task[None]], object],
) -> AsyncGenerator[str, None]:
    """Start ``run`` and yield each line it reports, until it ends.

    ``owner`` holds the task from its start to its end, so it outlives the
    response. An error ``run`` raises ends the stream by propagating. If the
    stream is closed or cancelled first, ``client_lost`` is called with the
    task and the stream ends at once, leaving the run to finish.
    """
    lines: asyncio.Queue[str | None] = asyncio.Queue()

    async def drive() -> None:
        try:
            await run(lines.put_nowait)
        finally:
            lines.put_nowait(None)

    # Eager, so that no other work comes between this call and the run's first
    # step: by then the run holds the vault and owns what it is to remove.
    task = asyncio.create_task(drive(), eager_start=True)
    owner.add(task)
    task.add_done_callback(owner.discard)
    ended = False
    try:
        while True:
            try:
                line = await asyncio.wait_for(lines.get(), KEEPALIVE_SECONDS)
            except TimeoutError:
                line = KEEPALIVE
            if line is None:
                break
            yield line
        ended = True
        await task
    finally:
        if not ended:
            # Read the outcome, which no response is left to raise.
            task.add_done_callback(lambda done: done.cancelled() or done.exception())
            client_lost(task)


async def close_stream(stream: AsyncGenerator[str, None]) -> None:
    """Close a response's stream, so that ``stream_run`` learns its client is lost.

    For the response's background task. A response cancelled while it reads the
    stream has ended it; one cancelled while it writes a line has not, and the
    stream would stay open until it is collected. A stream that has ended is
    left as it is. The task runs because the server reports a lost client as a
    disconnect, which cancels the response; a response whose write raised would
    skip it.
    """
    await stream.aclose()


async def end_runs(owner: set[asyncio.Task[None]]) -> None:
    """Cancel each run still held and wait for it to stop.

    For a server that is shutting down. A run whose client has gone belongs to
    no request, so the server's own wait for requests does not cover it. It is
    cancelled while its stores are still open, as a running MCP call is, and
    start-up resumes the document it was on.
    """
    runs = set(owner)
    for task in runs:
        task.cancel()
    await asyncio.gather(*runs, return_exceptions=True)

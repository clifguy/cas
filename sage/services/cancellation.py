"""How a cancelled call ends."""

import asyncio
import functools
import logging
from collections.abc import Callable, Coroutine

logger = logging.getLogger(__name__)


def cancelled_once[**P, R](
    operation: Callable[P, Coroutine[None, None, R]],
) -> Callable[P, Coroutine[None, None, R]]:
    """Pass a caller's cancellation on to ``operation`` once, and wait for it to end.

    A request's cancel scope delivers its cancellation again on every pass of the
    event loop. The database driver answers the first by waiting to learn whether
    its statement took effect; a second makes it drop the connection, and a commit
    under way then lands after the operation has looked. There is no time limit:
    the caller waits as long as the operation takes to stop.
    """

    @functools.wraps(operation)
    async def run(*args: P.args, **kwargs: P.kwargs) -> R:
        task = asyncio.create_task(operation(*args, **kwargs))
        cancelled = None
        while not task.done():
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError as exc:
                if cancelled is None:
                    cancelled = exc
                    task.cancel()
        if cancelled is None:
            return task.result()
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("an operation failed after its caller was cancelled", exc_info=error)
        raise cancelled

    return run

"""Per-document asyncio lock manager for concurrency control (BH-005, BH-006).

Application-level locking: different documents can be written concurrently;
writes to the same document are serialized. Prevents callers from seeing
raw store-level lock-contention errors.
"""

import asyncio
import contextlib
from collections import defaultdict
from collections.abc import Iterator


class DocumentLockManager:
    """Per-document asyncio locks using lazy initialization."""

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.service_holds = 0

    @contextlib.contextmanager
    def hold_services(self) -> Iterator[None]:
        """Keep this vault installed for the entire call, including cancellation cleanup.

        Ingests, restores, recomputes (including deferred abstracts), lifecycle
        and metadata updates share this count. A migration checks pipeline work
        separately so an ordinary edit never turns it away. Production vault
        deletion runs in another process and cannot see these holds. It destroys
        the data an update would write, so in-process test deletion ignores them too.
        """
        self.service_holds += 1
        try:
            yield
        finally:
            self.service_holds -= 1

    def lock(self, document_id: str) -> asyncio.Lock:
        """Return the lock for use as an async context manager."""
        return self._locks[document_id]

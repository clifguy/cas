"""A document library that takes its time, and a measure of what waits for it."""

import asyncio
import threading
import time
from collections import Counter

import httpx

import sage.mcp_init as mcp_init
import sage.vault_source_binding as binding
from sage.config import StackDocumentStoreConfig
from sage.services.vault_source_errors import wrap_vault_source_store
from sage.vault_source_binding import DocumentStoreVaultSourceStore
from sage.vault_source_document_store import SharePointGraphClient

DELAY = 0.3
LIMIT = 30
#: The longest a held call waits. Should it hold the event loop, nothing can release it.
HOLD = 5


class SlowLibrary:
    """A one-directory document library that takes ``delay`` over every request.

    While ``open`` is cleared, a request that has begun waits. ``stamp`` is added to
    what is stored, as a library that rewrites files does.
    """

    def __init__(self):
        self.items, self.delay = {}, 0.0
        self.begun, self.seen = Counter(), Counter()
        self.stamp = b""
        self.open = threading.Event()
        self.open.set()

    def __call__(self, request):
        self.begun[request.method] += 1
        time.sleep(self.delay)
        if not self.open.wait(HOLD):
            self.open.set()
        self.seen[request.method] += 1
        path, _, verb = request.url.path.split("root:/", 1)[1].partition(":/")
        if request.method == "PUT":
            self.items[path] = request.read() + self.stamp
            return httpx.Response(201, json={})
        if path not in self.items:
            return httpx.Response(404)
        if verb == "content":
            return httpx.Response(200, content=self.items[path])
        return httpx.Response(
            200,
            json={
                "size": len(self.items[path]),
                "@microsoft.graph.downloadUrl": "https://x.example",
            },
        )

    async def reached(self, method):
        """Wait until a request of ``method`` is on its way."""
        async with asyncio.timeout(LIMIT):
            while not self.begun[method]:
                await asyncio.sleep(0.005)


def slow_library(monkeypatch):
    """Point the server's vault-source store at a new slow library, and return it."""
    library = SlowLibrary()
    client = SharePointGraphClient(
        site_id="s",
        drive_id="d",
        root_path="vaults",
        token_provider=lambda: "t",
        http_client=httpx.Client(transport=httpx.MockTransport(library)),
        sleep=lambda seconds: None,
    )
    store = wrap_vault_source_store(
        DocumentStoreVaultSourceStore(StackDocumentStoreConfig(), client=client)
    )
    monkeypatch.setattr(mcp_init, "resolve_stack_vault_source_store", lambda config: store)
    return library


def slow_hashing(monkeypatch):
    """Make hashing a local file take ``DELAY``; the list of the files hashed since."""
    real, hashed = binding.hash_file, []

    def slow(path):
        time.sleep(DELAY)
        hashed.append(path)
        return real(path)

    monkeypatch.setattr(binding, "hash_file", slow)
    return hashed


async def longest_stall(call):
    """Run ``call`` beside a 5 ms ticker; its result and the ticker's longest gap."""
    gaps, stop = [], False

    async def tick():
        last = time.perf_counter()
        while not stop:
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    ticker = asyncio.create_task(tick())
    await asyncio.sleep(0.02)
    try:
        result = await asyncio.wait_for(call, LIMIT)
    finally:
        await asyncio.sleep(0.02)
        stop = True
        await ticker
    return result, max(gaps)

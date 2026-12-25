"""A batch whose client goes away settles what it committed before it stops."""

import asyncio
import json

import httpx

from sage import mcp_server
from tests.sage.test_batch_ingest_endpoint import batch_app  # noqa: F401


def _request(vault_id):
    versions = (1, 2, 3)
    entries = [
        {
            "source_type": "markdown",
            "parsed_metadata": {"title": "Report", "version": f"v{n}", "doc_type": "note"},
        }
        for n in versions
    ]
    return httpx.Request(
        "POST",
        f"http://test/sage_vaults/{vault_id}/documents:batch",
        files=[("files", (f"v{n}.md", f"body {n}".encode(), "text/markdown")) for n in versions],
        data={"metadata": json.dumps({"infer_edges": True, "files": entries})},
    )


async def _graph(vault):
    docs, _ = await vault.graph_store.query_documents(limit=100, default_exclude_failed=False)
    names = {d.id: d.source_path.rsplit("/", 1)[-1] for d in docs}
    return {
        names[d.id]: (
            d.lifecycle_status,
            d.pipeline_status,
            [
                names[e.target_id]
                for e in await vault.graph_store.get_edges_by_source(d.id, "supersedes")
            ],
        )
        for d in docs
    }


async def test_disconnect_during_the_second_file(batch_app, monkeypatch):  # noqa: F811
    app, vault_id, _ = batch_app
    vault = mcp_server._vaults[vault_id]
    request = _request(vault_id)
    body = request.read()
    index = vault.ingestion_service._stage2_indexing
    entered, release, gone = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = 0

    async def held(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            entered.set()
            await release.wait()
        return await index(*args, **kwargs)

    monkeypatch.setattr(vault.ingestion_service, "_stage2_indexing", held)
    messages = iter([{"type": "http.request", "body": body, "more_body": False}])

    async def receive():
        message = next(messages, None)
        if message is not None:
            return message
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        return None

    path = request.url.path
    scope = {
        "type": "http",
        # The version uvicorn announces: Starlette then cancels on disconnect.
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(k.lower(), v) for k, v in request.headers.raw],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
    }
    call = asyncio.create_task(app(scope, receive, send))
    await asyncio.wait_for(entered.wait(), 10)
    gone.set()
    await asyncio.sleep(0.1)
    release.set()
    await asyncio.gather(call, return_exceptions=True)

    settled = {
        "v1.md": ("archived", "abstraction_complete", []),
        "v2.md": ("active", "abstraction_complete", ["v1.md"]),
    }
    for _ in range(100):
        if await _graph(vault) == settled:
            break
        await asyncio.sleep(0.05)
    assert await _graph(vault) == settled

"""A client that disconnects from a streamed run leaves no document half processed."""

import asyncio
import json

import httpx

from sage.models.schemas import IngestRequest
from tests.helpers.pipeline_wait import TERMINAL_PIPELINE_STATES, await_pipeline_idle
from tests.helpers.writer_schedules import LIMIT, Seam
from tests.sage.test_source_unreadable_refusal import _BATCH, _VAULT_ID, vault  # noqa: F401

#: What the installed uvicorn advertises. Below 2.4 a streamed response watches
#: for the disconnect and cancels its own scope.
SERVED_ASGI = {"version": "3.0", "spec_version": "2.3"}


async def _post(app, request, disconnected):
    """Drive ``app`` with ``request``, then disconnect when the event is set."""
    body = [{"type": "http.request", "body": request.read(), "more_body": False}]

    async def receive():
        if body:
            return body.pop()
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(_message):
        return None

    scope = {
        "type": "http",
        "asgi": SERVED_ASGI,
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": request.url.path,
        "raw_path": request.url.raw_path,
        "query_string": b"",
        "root_path": "",
        "headers": [(name.lower(), value) for name, value in request.headers.raw],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
    }
    await app(scope, receive, send)


async def _disconnected_at(monkeypatch, app, store, request, write):
    """Disconnect at ``write`` and hold the read that settles the document.

    Returns once the call has ended, having shown that it waited for that read.
    """
    disconnected = asyncio.Event()
    call = asyncio.create_task(_post(app, request, disconnected))
    try:
        async with asyncio.timeout(LIMIT):
            await write.reached.wait()
            read = Seam(monkeypatch, store, "get_document")
            disconnected.set()
            await read.reached.wait()
            for _ in range(20):
                await asyncio.sleep(0)
            assert not call.done(), "the response ended before its document was settled"
            read.release.set()
            await call
    finally:
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)


async def _finished(services, document_id):
    await await_pipeline_idle(
        services.graph_store,
        document_id,
        service=services.ingestion_service,
        accept=TERMINAL_PIPELINE_STATES - {"failed"},
    )


async def test_a_disconnected_batch_upload_finishes_its_file_and_starts_no_other(
    vault,  # noqa: F811
    monkeypatch,
):
    app, _root = vault
    services = app.state.vault_registry[_VAULT_ID]
    files = [
        ("files", (f"{name}.md", f"# {name}\n\nBody of {name}.".encode(), "text/markdown"))
        for name in ("first", "second")
    ]
    metadata = json.dumps({"files": [{"source_type": "markdown"}] * 2})
    request = httpx.Request(
        "POST", f"http://test{_BATCH}", files=files, data={"metadata": metadata}
    )
    write = Seam(monkeypatch, services.graph_store, "insert_document", after=True)
    await _disconnected_at(monkeypatch, app, services.graph_store, request, write)
    [document] = await services.graph_store.list_all_documents()
    assert document.title == "first"
    await _finished(services, document.id)
    assert await services.graph_store.get_total_document_count() == 1


async def test_a_disconnected_deferred_run_finishes_its_document_and_starts_no_other(
    vault,  # noqa: F811
    monkeypatch,
):
    app, root = vault
    services = app.state.vault_registry[_VAULT_ID]
    store = services.graph_store
    for name in ("first", "second"):
        source = root / f"{name}.md"
        source.write_text(f"# {name}\n\nBody of {name}.")
        result = await services.ingestion_service.ingest(IngestRequest(source=source.name))
        await _finished(services, result.document.id)
        await store.update_document(result.document.id, {"pipeline_status": "abstraction_skipped"})
    started = []

    def begins(document_id, *_args, **kwargs):
        if kwargs.get("processing_stage") != "abstraction":
            return False
        started.append(document_id)
        return True

    write = Seam(monkeypatch, store, "update_document", when=begins, after=True)
    request = httpx.Request(
        "POST", f"http://test/sage_vaults/{_VAULT_ID}/maintenance/reabstract-deferred", json={}
    )
    await _disconnected_at(monkeypatch, app, store, request, write)
    await _finished(services, started[0])
    others = [d for d in await store.list_all_documents() if d.id != started[0]]
    assert [d.pipeline_status for d in others] == ["abstraction_skipped"]
    assert not services.maintenance_service._reabstract_lock.locked()

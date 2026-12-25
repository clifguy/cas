"""A client that disconnects from a streamed run leaves no document half processed."""

import asyncio
import json

import httpx
import pytest

from sage.api.routers import ingestion
from sage.models.schemas import IngestRequest
from tests.helpers.pipeline_wait import TERMINAL_PIPELINE_STATES, await_pipeline_idle
from tests.helpers.writer_schedules import LIMIT, Seam
from tests.sage.test_source_unreadable_refusal import _BATCH, _VAULT_ID, vault  # noqa: F401

#: What the installed uvicorn advertises. Below 2.4 a streamed response watches
#: for the disconnect and cancels its own scope.
SERVED_ASGI = {"version": "3.0", "spec_version": "2.3"}


async def _post(app, request, disconnected, writing=None):
    """Drive ``app`` with ``request``, then disconnect when the event is set.

    With ``writing``, the response is held in the write of its first line, and
    is lost there instead of while it waits for a line.
    """
    body = [{"type": "http.request", "body": request.read(), "more_body": False}]

    async def receive():
        if body:
            return body.pop()
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if writing is not None and message.get("body"):
            writing.set()
            await asyncio.Event().wait()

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


async def _disconnected_at(app, services, request, write, lost_in):
    """Disconnect while ``write`` is held, then let the work it left finish.

    The response ends without waiting for that work, which the vault's services
    hold until it does.
    """
    disconnected = asyncio.Event()
    writing = asyncio.Event() if lost_in == "write" else None
    call = asyncio.create_task(_post(app, request, disconnected, writing))
    try:
        async with asyncio.timeout(LIMIT):
            await write.reached.wait()
            if writing is not None:
                await writing.wait()
            disconnected.set()
            await call
            runs = set(getattr(services, "streamed_runs", ()))
            assert len(runs) == 1, "the vault's services hold no run"
            write.release.set()
            await asyncio.wait(runs)
    finally:
        write.release.set()
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)


async def _finished(services, document_id):
    await await_pipeline_idle(
        services.graph_store,
        document_id,
        service=services.ingestion_service,
        accept=TERMINAL_PIPELINE_STATES - {"failed"},
    )


@pytest.mark.parametrize("lost_in", ["read", "write"])
async def test_a_disconnected_batch_upload_finishes_its_file_and_starts_no_other(
    vault,  # noqa: F811
    monkeypatch,
    lost_in,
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
    # Held here: an unreferenced stream is closed by being collected.
    streams, start = [], ingestion.stream_uploaded_batch_ingest

    def held(*args, **kwargs):
        streams.append(start(*args, **kwargs))
        return streams[-1]

    monkeypatch.setattr(ingestion, "stream_uploaded_batch_ingest", held)
    write = Seam(monkeypatch, services.graph_store, "insert_document", after=True)
    await _disconnected_at(app, services, request, write, lost_in)
    [document] = await services.graph_store.list_all_documents()
    assert document.title == "first"
    await _finished(services, document.id)
    assert await services.graph_store.get_total_document_count() == 1


@pytest.mark.parametrize("lost_in", ["read", "write"])
async def test_a_disconnected_deferred_run_finishes_its_document_and_starts_no_other(
    vault,  # noqa: F811
    monkeypatch,
    lost_in,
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
    await _disconnected_at(app, services, request, write, lost_in)
    await _finished(services, started[0])
    others = [d for d in await store.list_all_documents() if d.id != started[0]]
    assert [d.pipeline_status for d in others] == ["abstraction_skipped"]
    assert not services.maintenance_service._reabstract_lock.locked()

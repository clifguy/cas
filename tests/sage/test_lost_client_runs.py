"""What a streamed run leaves behind when its client goes away."""

import asyncio
import io
import json
import tempfile
import threading
from pathlib import Path

import httpx
import pytest
import yaml

from app.backend.ingest_streaming_service import IngestStreamingService
from app.backend.models import IngestFileItem, IngestRequest
from sage.api.errors import PipelineWorkInFlightError
from sage.api.routers import ingestion
from sage.app import create_app
from sage.config import VaultConfig
from sage.services import batch_ingest, batch_ingest_stream
from sage.services.batch_ingest_stream import UploadedFile, stream_uploaded_batch_ingest
from tests.deploy._stub_server import serve_uvicorn_on_this_loop
from tests.helpers.writer_schedules import LIMIT
from tests.sage.test_batch_ingest_endpoint import batch_app  # noqa: F401
from tests.sage.test_cancelled_streams import _post
from tests.sage.test_reload_refused_mid_migration import registry  # noqa: F401
from tests.sage.test_reload_refused_under_ingest import _replace

SPECS = Path(__file__).parents[2] / "docs" / "fs"


@pytest.fixture
def services(batch_app):  # noqa: F811
    app, vault_id, _ = batch_app
    return app.state.vault_registry[vault_id]


def _hold(monkeypatch, service, name, nth):
    """Hold the ``nth`` call of ``service.name`` before it begins."""
    entered, release = asyncio.Event(), asyncio.Event()
    inner = getattr(service, name)
    calls = 0

    async def held(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == nth:
            entered.set()
            await release.wait()
        return await inner(*args, **kwargs)

    monkeypatch.setattr(service, name, held)
    return entered, release


def _run_of(services):
    """The one run the vault's services hold."""
    runs = list(getattr(services, "streamed_runs", ()))
    assert len(runs) == 1, "the vault's services hold no run"
    return runs[0]


async def _lose(stream, services, entered, release, during=None):
    """Read ``stream`` until ``entered``, abandon it, and let the run finish."""

    async def read():
        async for _ in stream:
            pass

    client = asyncio.create_task(read())
    try:
        async with asyncio.timeout(LIMIT):
            await entered.wait()
            client.cancel()
            await asyncio.wait({client})
            run = _run_of(services)
            if during is not None:
                await during()
            release.set()
            await asyncio.wait({run})
    finally:
        release.set()
        await asyncio.gather(client, return_exceptions=True)


def _uploads(*versions):
    return [
        UploadedFile(
            filename=f"v{n}.md",
            file=io.BytesIO(f"body {n}".encode()),
            source_type="markdown",
            parsed_metadata={"title": "Report", "version": f"v{n}", "doc_type": "note"},
        )
        for n in versions
    ]


async def _stored(services):
    docs, _ = await services.graph_store.query_documents(limit=20, default_exclude_failed=False)
    return {d.version_label: (d.lifecycle_status, str(d.pipeline_status)) for d in docs}


async def test_uploaded_bytes_last_until_the_run_ends(services, monkeypatch, tmp_path):
    """The second file has not been read when the client goes, and is still stored."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    held = _hold(monkeypatch, services.ingestion_service, "ingest", 2)

    async def during():
        assert list(tmp_path.glob("sage-batch-ingest-*/1/v2.md"))

    await _lose(stream_uploaded_batch_ingest(_uploads(1, 2, 3), services), services, *held, during)
    assert await _stored(services) == {
        "v1": ("archived", "abstraction_complete"),
        "v2": ("active", "abstraction_complete"),
    }
    assert not list(tmp_path.glob("sage-batch-ingest-*"))


async def test_links_are_not_made_unasked(services, monkeypatch):
    held = _hold(monkeypatch, services.ingestion_service, "_stage2_indexing", 2)
    await _lose(
        stream_uploaded_batch_ingest(_uploads(1, 2, 3), services, infer_edges=False),
        services,
        *held,
    )
    assert {v: s for v, (s, _) in (await _stored(services)).items()} == {
        "v1": "active",
        "v2": "active",
    }


def _co_located(services, tmp_path):
    files = []
    for n in (1, 2, 3):
        path = tmp_path / f"v{n}.md"
        path.write_text(f"body {n}")
        files.append(
            IngestFileItem(
                file_path=str(path),
                source_type="markdown",
                parsed_metadata={"title": "Report", "version": f"v{n}", "doc_type": "note"},
            )
        )
    body = IngestRequest(vault_id=services.config.vault.id, files=files, infer_edges=True)
    return IngestStreamingService(services).stream(body)


async def test_the_co_located_route_settles_the_same(services, monkeypatch, tmp_path):
    held = _hold(monkeypatch, services.ingestion_service, "_stage2_indexing", 2)
    await _lose(_co_located(services, tmp_path).body_iterator, services, *held)
    assert await _stored(services) == {
        "v1": ("archived", "abstraction_complete"),
        "v2": ("active", "abstraction_complete"),
    }


async def test_a_co_located_client_lost_while_a_line_is_written_stops_the_batch(
    services, monkeypatch, tmp_path
):
    """The response is cancelled in its write, not in the stream it reads."""
    entered, release = _hold(monkeypatch, services.ingestion_service, "_stage2_indexing", 1)
    writing, gone = asyncio.Event(), asyncio.Event()
    request = httpx.Request("POST", "http://test/app/ingest", content=b"{}")

    # Held here: an unreferenced stream is closed by being collected.
    response = _co_located(services, tmp_path)

    async def app(scope, receive, send):
        await receive()
        await response(scope, receive, send)

    call = asyncio.create_task(_post(app, request, gone, writing))
    try:
        async with asyncio.timeout(LIMIT):
            await writing.wait()
            await entered.wait()
            gone.set()
            await call
            run = _run_of(services)
            release.set()
            await run
    finally:
        release.set()
        await asyncio.gather(call, return_exceptions=True)
    assert set(await _stored(services)) == {"v1"}


async def test_a_lost_run_counts_as_a_running_ingest(services, monkeypatch):
    held = _hold(monkeypatch, services.ingestion_service, "_stage2_indexing", 1)

    async def during():
        with pytest.raises(PipelineWorkInFlightError):
            with services.ingestion_service.exclude_pipeline_work():
                pass

    await _lose(stream_uploaded_batch_ingest(_uploads(1), services), services, *held, during)


@pytest.mark.parametrize("how", ["reload", "update"])
async def test_the_vault_is_not_replaced_until_a_lost_batch_has_ended(
    registry,  # noqa: F811
    monkeypatch,
    how,
):
    service, vaults = registry
    old = vaults["test_vault"]
    held = _hold(monkeypatch, old.ingestion_service, "_stage2_indexing", 2)
    tried = []
    resolve = batch_ingest.resolve_and_execute

    async def refused():
        with pytest.raises(PipelineWorkInFlightError):
            await _replace(how, service, old)
        tried.append(vaults["test_vault"] is old)

    async def linking(*args, **kwargs):
        await refused()
        return await resolve(*args, **kwargs)

    monkeypatch.setattr(batch_ingest, "resolve_and_execute", linking)
    await _lose(stream_uploaded_batch_ingest(_uploads(1, 2, 3), old), old, *held, refused)
    assert tried == [True, True]
    assert await _stored(old) == {
        "v1": ("archived", "abstraction_complete"),
        "v2": ("active", "abstraction_complete"),
    }
    await _replace(how, service, old)
    assert vaults["test_vault"] is not old


class HeldFile(io.BytesIO):
    """A received file whose first read waits, on its own thread, to be released."""

    def __init__(self, content):
        super().__init__(content)
        self.reading, self._released = asyncio.Event(), threading.Event()
        self._loop = asyncio.get_running_loop()

    def read(self, *args):
        self._loop.call_soon_threadsafe(self.reading.set)
        assert self._released.wait(LIMIT), "the copy was never released"
        return super().read(*args)

    def release(self):
        self._released.set()


@pytest.mark.parametrize("how", ["reload", "update"])
async def test_the_vault_is_not_replaced_while_an_upload_is_staged(
    registry,  # noqa: F811
    how,
):
    service, vaults = registry
    old = vaults["test_vault"]
    uploads = _uploads(1, 2)
    uploads[1].file = held = HeldFile(b"body 2")

    async def read():
        return [chunk async for chunk in stream_uploaded_batch_ingest(uploads, old)]

    client = asyncio.create_task(read())
    try:
        async with asyncio.timeout(LIMIT):
            await held.reading.wait()
            with pytest.raises(PipelineWorkInFlightError) as refusal:
                await _replace(how, service, old)
            assert refusal.value.code == "pipeline_work_in_flight"
            assert vaults["test_vault"] is old
            held.release()
            chunks = await client
    finally:
        held.release()
        await asyncio.gather(client, return_exceptions=True)
    summary = json.loads(chunks[-1].removeprefix("data: "))
    assert (summary["event_type"], summary["error_count"]) == ("summary", 0)
    assert set(await _stored(old)) == {"v1", "v2"}


async def test_the_vault_is_held_on_every_pass_from_staging_to_the_run(services):
    """A gap of one pass of the loop is enough for a replacement to begin."""
    stream = stream_uploaded_batch_ingest(_uploads(1, 2, 3), services)
    first = asyncio.create_task(anext(stream))
    ended = False
    async with asyncio.timeout(LIMIT):
        while not ended:
            await asyncio.sleep(0)
            ended = first.done()
            with pytest.raises(PipelineWorkInFlightError):
                services.ingestion_service.refuse_replacement()
    assert "started" in await first
    await stream.aclose()
    async with asyncio.timeout(LIMIT):
        await _run_of(services)


async def test_a_run_holds_the_vault_and_its_files_from_its_streams_first_step(
    services, monkeypatch, tmp_path
):
    """The vault is held throughout, from the response's first step to the run's end."""
    from sage.services.streamed_run import end_runs

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    stream = stream_uploaded_batch_ingest(_uploads(1), services)
    client = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)
    with pytest.raises(PipelineWorkInFlightError):
        services.ingestion_service.refuse_replacement()
    async with asyncio.timeout(LIMIT):
        while not services.streamed_runs:
            await asyncio.sleep(0)
    with pytest.raises(PipelineWorkInFlightError):
        services.ingestion_service.refuse_replacement()
    await end_runs(services.streamed_runs)
    services.ingestion_service.refuse_replacement()
    assert not list(tmp_path.glob("sage-batch-ingest-*"))
    await asyncio.gather(client, return_exceptions=True)
    await stream.aclose()


async def test_a_stream_closed_between_events_stops_the_batch(services):
    """A response cancelled while it writes a line leaves its stream to be closed."""
    stream = stream_uploaded_batch_ingest(_uploads(1, 2, 3), services)
    await anext(stream)
    await stream.aclose()
    async with asyncio.timeout(LIMIT):
        await _run_of(services)
    assert set(await _stored(services)) == {"v1"}


async def test_the_server_reports_a_lost_client_as_a_disconnect():
    """From 2.4 on, a loss raises from the write, and the response's background task is skipped."""
    announced = []

    async def app(scope, receive, send):
        announced.append(scope["asgi"]["spec_version"])
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body"})

    async with serve_uvicorn_on_this_loop(app) as url, httpx.AsyncClient() as client:
        await client.get(url)
    assert [tuple(map(int, version.split("."))) < (2, 4) for version in announced] == [True]


async def test_an_upload_that_cannot_be_staged_leaves_no_folder(services, monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    staged = []

    class Uncopyable(io.BytesIO):
        def read(self, *args):
            staged.extend(tmp_path.glob("sage-batch-ingest-*/0/v1.md"))
            raise OSError("no space left")

    uploads = _uploads(1, 2)
    uploads[1].file = Uncopyable()
    with pytest.raises(OSError, match="no space left"):
        await anext(stream_uploaded_batch_ingest(uploads, services))
    assert staged and not list(tmp_path.glob("sage-batch-ingest-*"))


async def test_a_failure_after_the_client_has_gone_is_logged_once(
    services, monkeypatch, caplog, tmp_path
):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    entered, release = asyncio.Event(), asyncio.Event()

    async def failing(self, **kwargs):
        entered.set()
        await release.wait()
        raise RuntimeError("pipeline boom")

    monkeypatch.setattr(batch_ingest_stream.BatchIngestService, "run", failing)
    await _lose(stream_uploaded_batch_ingest(_uploads(1), services), services, entered, release)
    assert [r.message for r in caplog.records if r.levelname == "ERROR"] == [
        "Batch ingest failed; ending the SSE stream"
    ]
    assert not list(tmp_path.glob("sage-batch-ingest-*"))


async def test_a_quiet_run_sends_a_line_the_reader_ignores(services, monkeypatch):
    monkeypatch.setattr("sage.services.streamed_run.KEEPALIVE_SECONDS", 0.02)
    entered, release = _hold(monkeypatch, services.ingestion_service, "_stage2_indexing", 1)
    asyncio.get_running_loop().call_later(0.2, release.set)
    chunks = [c async for c in stream_uploaded_batch_ingest(_uploads(1), services)]
    assert ": keepalive\n\n" in chunks
    events = [json.loads(c.removeprefix("data: ")) for c in chunks if not c.startswith(":")]
    assert [e["event_type"] for e in events] == ["progress", "progress", "summary"]


async def test_shutdown_stops_a_lost_run_before_its_stores_close(
    minimal_vault_config_dict, monkeypatch
):
    """It is stopped where start-up can resume it, not failed by a closed store."""
    monkeypatch.setenv("SAGE_TEST_STUB_PROVIDERS", "1")
    config = VaultConfig.model_validate(minimal_vault_config_dict)
    app = create_app(config=config)
    seen = []
    async with asyncio.timeout(3 * LIMIT):
        async with app.router.lifespan_context(app):
            services = app.state.vault_registry[config.vault.id]
            entered, _ = _hold(monkeypatch, services.ingestion_service, "_stage2_indexing", 1)
            stream = stream_uploaded_batch_ingest(_uploads(1), services)
            await anext(stream)
            await entered.wait()
            await stream.aclose()
            run = _run_of(services)
            close = services.close_storage

            async def closing():
                seen.append((run.done(), await _stored(services)))
                await close()

            monkeypatch.setattr(services, "close_storage", closing)
    assert seen == [(True, {"v1": ("active", "abstraction_interrupted")})]


@pytest.mark.parametrize(
    ("spec", "path"),
    [
        ("sage/sage_core_api.openapi.yaml", "/sage_vaults/{vault_id}/documents:batch"),
        (
            "sage/sage_core_api.openapi.yaml",
            "/sage_vaults/{vault_id}/maintenance/reabstract-deferred",
        ),
        ("cas_app_api.openapi.yaml", "/app/ingest"),
    ],
)
def test_the_published_stream_says_what_a_lost_client_leaves(spec, path):
    operation = yaml.safe_load((SPECS / spec).read_text())["paths"][path]["post"]
    text = " ".join(operation["responses"]["200"]["description"].split())
    assert ": keepalive" in text
    assert "about every 15 seconds" in text
    assert "If the client goes away before the `summary`" in text


def test_the_route_says_links_follow_the_request():
    [route] = [r for r in ingestion.router.routes if r.path.endswith("/documents:batch")]
    for text in (route.responses[200]["description"], route.endpoint.__doc__):
        assert "linked if the request asked for links" in " ".join(text.split())

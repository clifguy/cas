"""A vault keeps its services through an update, including cancellation cleanup."""

import asyncio
from pathlib import Path

import pytest
import yaml

from sage import mcp_init, mcp_server
from sage.api.errors import PipelineWorkInFlightError
from sage.api.routers.maintenance import _format_reabstract_stream
from sage.models.schemas import BulkLifecycleRequest, BulkMetadataRequest
from tests.helpers.writer_schedules import LIMIT, Seam, outcome
from tests.sage.test_mcp_tool_conformance import _all_registered_tools
from tests.sage.test_reload_refused_mid_migration import (  # noqa: F401
    _vault_section,
    app,
    client,
    config_writes,
    mcp_vault,
    registry,
)
from tests.sage.test_reload_refused_under_ingest import _replace
from tests.sage.test_supersede_atomicity import _make_doc

VID = "test_vault"
updates = pytest.mark.parametrize("operation", ["metadata", "lifecycle"])


async def _update(v, operation, count=1, *, missing=False, preview=False):
    docs = [_make_doc(f"{i:08x}_item") for i in range(1, count + 1)]
    if not missing:
        for doc in docs:
            await v.graph_store.insert_document(doc)
    if operation == "metadata":
        request = BulkMetadataRequest(
            items=[{"document_id": doc.id, "project": "changed"} for doc in docs], dry_run=preview
        )
        return v.metadata_service.bulk_update_metadata(request)
    request = BulkLifecycleRequest(
        items=[{"document_id": doc.id, "action": "archive"} for doc in docs], dry_run=preview
    )
    return v.lifecycle_service.bulk_set_lifecycle(request)


@updates
@pytest.mark.parametrize("count", [1, 3])
@pytest.mark.parametrize("how", ["reload", "update"])
async def test_refused_under_an_update_then_admitted(
    registry,  # noqa: F811
    monkeypatch,
    operation,
    count,
    how,
    config_writes,  # noqa: F811
):
    service, vaults = registry
    v = vaults[VID]
    call = await _update(v, operation, count)
    seam = Seam(monkeypatch, v.graph_store, "update_document", after=True)
    async with seam.holding(call) as writer:
        with pytest.raises(PipelineWorkInFlightError):
            await _replace(how, service, v)
        assert vaults[VID] is v and not config_writes
    result = await writer
    assert result.success_count == len(result.results) == count
    await _replace(how, service, v)
    assert vaults[VID] is not v


@updates
async def test_an_update_that_starts_as_the_services_are_swapped_is_not_cut_off(
    registry,  # noqa: F811
    monkeypatch,
    operation,
):
    service, vaults = registry
    v = vaults[VID]
    call = await _update(v, operation, 3)
    build = Seam(monkeypatch, mcp_init, "initialize_services", after=True)
    reload = asyncio.create_task(service.reload_vault(VID))
    try:
        await asyncio.wait_for(build.reached.wait(), LIMIT)
        # Queue the swap first. Only the update's synchronous first step
        # runs before the swap checks whether it can close these stores.
        build.release.set()
        writer = asyncio.create_task(call, eager_start=True)
        try:
            with pytest.raises(PipelineWorkInFlightError):
                await reload
        finally:
            result = await outcome(writer)
        assert result.success_count == 3
    finally:
        build.release.set()
        await outcome(reload)
    assert vaults[VID] is v


@updates
@pytest.mark.parametrize("preview", [False, True])
async def test_nothing_runs_between_an_updates_start_and_its_hold(registry, operation, preview):  # noqa: F811
    _, vaults = registry
    v = vaults[VID]
    task = asyncio.create_task(await _update(v, operation, preview=preview), eager_start=True)
    count = v.ingestion_service._service_holds
    await task
    assert count == 1
    assert v.ingestion_service._service_holds == 0


@updates
@pytest.mark.parametrize("end", ["success", "missing", "exception", "cancel"])
async def test_an_update_stops_refusing_when_it_ends(registry, operation, end, monkeypatch):  # noqa: F811
    service, vaults = registry
    v = vaults[VID]
    call = await _update(v, operation, missing=end == "missing")
    read = v.graph_store.get_document

    async def reading(*args, **kwargs):
        if end == "exception":
            raise RuntimeError("storage offline")
        return await read(*args, **kwargs)

    monkeypatch.setattr(v.graph_store, "get_document", reading)
    seam = Seam(monkeypatch, v.graph_store, "get_document")
    if end == "cancel":
        seam = Seam(monkeypatch, v.graph_store, "update_document", after=True)
        copying = Seam(monkeypatch, v.content_store, "update_chunk_metadata")
        # Leave the reads unblocked while holding the committed write.
        monkeypatch.setattr(v.graph_store, "get_document", read)
    async with seam.holding(call) as writer:
        if end == "cancel":
            writer.cancel()
            try:
                await asyncio.wait_for(copying.reached.wait(), LIMIT)
                with pytest.raises(PipelineWorkInFlightError):
                    v.ingestion_service.refuse_replacement()
            finally:
                copying.release.set()
        else:
            with pytest.raises(PipelineWorkInFlightError):
                v.ingestion_service.refuse_replacement()
    result = await outcome(writer)
    if end == "cancel":
        assert isinstance(result, asyncio.CancelledError)
    elif end == "exception":
        assert isinstance(result, RuntimeError) and str(result) == "storage offline"
    else:
        assert result.success_count == int(end == "success")
    await service.reload_vault(VID)
    assert vaults[VID] is not v


@updates
async def test_a_migration_is_admitted_beside_an_update(registry, monkeypatch, operation):  # noqa: F811
    _, vaults = registry
    v = vaults[VID]
    at = Seam(monkeypatch, v.graph_store, "get_document")
    async with at.holding(await _update(v, operation)) as writer:
        await v.maintenance_service.migrate_vault()
    assert (await writer).success_count == 1


async def test_a_migration_refuses_as_before_beside_a_deferred_run(registry, monkeypatch):  # noqa: F811
    _, vaults = registry
    v = vaults[VID]
    at = Seam(monkeypatch, v.graph_store, "list_all_documents")
    async with at.holding(v.maintenance_service.reabstract_deferred()) as writer:
        with pytest.raises(PipelineWorkInFlightError):
            await v.maintenance_service.migrate_vault()
    await writer


@pytest.mark.parametrize("surface", ["mcp", "stream", "lost"])
async def test_refused_under_a_deferred_abstract_run(mcp_vault, monkeypatch, surface):  # noqa: F811
    v = mcp_vault
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    read = v.graph_store.list_all_documents

    async def held():
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cleaning.set()
            await release.wait()
            raise
        return await read()

    monkeypatch.setattr(v.graph_store, "list_all_documents", held)

    async def stream():
        events = v.maintenance_service.reabstract_deferred_events()
        async for _ in _format_reabstract_stream(events, v):
            pass

    async with asyncio.timeout(LIMIT):
        task = asyncio.create_task(
            mcp_server.recompute_deferred_vault_abstracts(VID) if surface == "mcp" else stream()
        )
        try:
            await entered.wait()
            if surface == "lost":
                [run] = v.streamed_runs
                task.cancel()
                await cleaning.wait()
            with pytest.raises(PipelineWorkInFlightError):
                v.ingestion_service.refuse_replacement()
        finally:
            release.set()
            result = await outcome(task)
        if surface == "lost":
            assert isinstance(await outcome(run), asyncio.CancelledError)
        else:
            assert not isinstance(result, BaseException), result
        v.ingestion_service.refuse_replacement()


@updates
@pytest.mark.parametrize("surface", ["rest", "mcp"])
@pytest.mark.parametrize("how", ["reload", "update"])
async def test_rest_and_mcp_report_the_refusal_under_an_update(
    app,  # noqa: F811
    client,  # noqa: F811
    tmp_vault_dir,
    operation,
    surface,
    how,
    monkeypatch,
    config_writes,  # noqa: F811
):
    v = app.state.vault_registry[VID]
    at = Seam(monkeypatch, v.graph_store, "get_document")
    section = _vault_section(tmp_vault_dir, "Renamed")
    async with at.holding(await _update(v, operation)) as writer:
        if surface == "rest":
            response = (
                await client.post(f"/sage_vaults/{VID}/maintenance/reload")
                if how == "reload"
                else await client.put(f"/sage_vaults/{VID}/config", json={"vault": section})
            )
            assert response.status_code == 409
            assert response.json()["code"] == "pipeline_work_in_flight"
        else:
            result = (
                await mcp_server.reload_vault(VID)
                if how == "reload"
                else await mcp_server.update_vault_config(VID, vault=section)
            )
            assert result["error"] == "pipeline_work_in_flight"
        assert not config_writes
    assert (await writer).success_count == 1


@pytest.mark.parametrize(
    "tool,path,method",
    [("reload_vault", "maintenance/reload", "post"), ("update_vault_config", "config", "put")],
)
@pytest.mark.parametrize("surface", ["rest", "mcp"])
def test_the_published_reasons_name_the_updates(tool, path, method, surface):
    if surface == "rest":
        spec = yaml.safe_load(
            (Path(__file__).parents[2] / "docs/fs/sage/sage_core_api.openapi.yaml").read_text()
        )
        description = spec["paths"][f"/sage_vaults/{{vault_id}}/{path}"][method]["responses"][
            "409"
        ]["description"]
    else:
        description = _all_registered_tools()[tool].description
    for name in ("update_lifecycles", "update_metadata", "recompute_deferred_vault_abstracts"):
        assert name in description

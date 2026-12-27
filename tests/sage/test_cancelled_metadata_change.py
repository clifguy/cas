"""Search follows the stored document when a caller cancels an edit or a link."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sage.adapters.content_store_postgres import PostgresContentStore
from sage.models.schemas import BulkMetadataRequest
from sage.services import metadata
from sage.services.batch_inference import EdgePlan, PlannedEdge, resolve_and_execute
from sage.services.document_surface import compose_document_surface
from sage.services.passage_structure import indexed_structure
from tests.helpers.writer_schedules import LIMIT, Seam, outcome
from tests.sage.test_batch_edge_planning import (
    _by_mcp,
    _by_upload,
    minimal_vault_config_dict,  # noqa: F401
)
from tests.sage.test_batch_ingest_endpoint import _client, batch_app  # noqa: F401
from tests.sage.test_cancelled_lifecycle_change import (
    SETTLED,
    _cancel_through,
    _state,
    stub_content_store,  # noqa: F401
)
from tests.sage.test_cancelled_processing import _cancel_at, _cancel_in_a_scope, _slow_commit
from tests.sage.test_writer_reuse import vault  # noqa: F401


def _edit(v, *, preview=False, multiple=False, **changes):
    items = [{"document_id": v.old, **changes}]
    if multiple:
        items.append({"document_id": v.new, "title": "later"})
    return v.metadata.bulk_update_metadata(BulkMetadataRequest(items=items, dry_run=preview))


async def _agrees(store, content, doc_id):
    doc = await store.get_document(doc_id)
    chunks = await content.get_all_chunks(doc_id)
    assert chunks
    expected = compose_document_surface(doc_id, doc)
    filters = (doc.doc_type, doc.project, doc.lifecycle_status)
    for chunk in chunks:
        assert (chunk.doc_type, chunk.project, chunk.lifecycle_status) == filters
        assert chunk.indexed_structure == indexed_structure(chunk.heading_path, doc.title)
    if isinstance(content, PostgresContentStore):
        async with content._pool.connection() as conn:
            rows = await conn.execute(
                "SELECT matchable,doc_type,project,lifecycle_status "
                "FROM document_surface WHERE document_id = %s",
                (doc_id,),
            )
            assert await rows.fetchall() == [(expected.matchable, *filters)]
    else:
        surface = content.stored_document_surface(doc_id)
        assert (surface.matchable, surface.doc_type, surface.project, surface.lifecycle_status) == (
            expected.matchable,
            *filters,
        )


@pytest.mark.parametrize(
    "patch",
    [
        {"title": "renamed"},
        {"tags": {"add": ["plural"]}},
        {"doc_type": "record"},
        {"project": "edited"},
    ],
)
@pytest.mark.parametrize(
    "point", ["stored", "before", "after", "before structure", "after structure"]
)
async def test_a_cancelled_metadata_change_settles_its_document(vault, monkeypatch, patch, point):  # noqa: F811
    text = "title" in patch or "tags" in patch
    if "structure" in point and not text:
        # Vary both kinds of fields while the last search write is in progress.
        patch = {**patch, "title": "new"}
    if point == "stored":
        at = Seam(monkeypatch, vault.store, "update_document", after=True)
    else:
        name = "update_document_surface_text" if text else "update_chunk_metadata"
        at = Seam(
            monkeypatch,
            vault.content,
            "update_indexed_structure" if "structure" in point else name,
            after=point.startswith("after"),
        )
    await _cancel_at(at, _edit(vault, **patch))
    doc = await vault.store.get_document(vault.old)
    for key, value in patch.items():
        if key == "tags":
            assert "plural" in doc.tags
        else:
            assert getattr(doc, key) == value
    await _agrees(vault.store, vault.content, vault.old)


async def test_a_metadata_change_still_committing_when_cancelled_agrees_with_search(vault):  # noqa: F811
    async with _slow_commit(vault.store._pool, "edited", "project") as committing:
        await _cancel_in_a_scope(_edit(vault, project="edited"), committing)
        await committing(False)
        await _agrees(vault.store, vault.content, vault.old)


async def test_cancelling_again_does_not_stop_the_copy(vault, monkeypatch):  # noqa: F811
    at = Seam(monkeypatch, vault.store, "update_document", after=True)
    copying, writer = await _cancel_through(
        monkeypatch, vault, _edit(vault, project="edited"), at=at
    )
    copying.release.set()
    assert isinstance(await outcome(writer), asyncio.CancelledError)
    await _agrees(vault.store, vault.content, vault.old)


async def test_a_failed_filter_copy_does_not_stop_the_text_refresh(vault, monkeypatch):  # noqa: F811
    failing = AsyncMock(side_effect=RuntimeError("filter copy failed"))
    monkeypatch.setattr(vault.content, "update_chunk_metadata", failing)
    at = Seam(monkeypatch, vault.store, "update_document", after=True)
    await _cancel_at(at, _edit(vault, title="renamed"))
    failing.assert_awaited_once()
    assert (await vault.store.get_document(vault.old)).title == "renamed"
    await _agrees(vault.store, vault.content, vault.old)


async def test_a_cancelled_metadata_batch_starts_no_later_item(vault, monkeypatch):  # noqa: F811
    before = await vault.store.get_document(vault.new)
    at = Seam(monkeypatch, vault.store, "update_document", after=True)
    await _cancel_at(at, _edit(vault, multiple=True, project="edited"))
    assert (await vault.store.get_document(vault.old)).project == "edited"
    assert await vault.store.get_document(vault.new) == before


async def test_a_cancelled_metadata_preview_writes_nothing(vault, monkeypatch):  # noqa: F811
    before = await vault.store.get_document(vault.old)
    copy = AsyncMock(wraps=vault.content.update_chunk_metadata)
    monkeypatch.setattr(vault.content, "update_chunk_metadata", copy)
    at = Seam(monkeypatch, metadata, "require_active_unique_keys")
    await _cancel_at(at, _edit(vault, preview=True, doc_type="record"))
    copy.assert_not_awaited()
    assert await vault.store.get_document(vault.old) == before


async def test_a_cancellation_before_the_store_leaves_a_running_job_alone(vault, monkeypatch):  # noqa: F811
    attempt = await vault.content.begin_processing_attempt(vault.old)
    at = Seam(monkeypatch, vault.store, "update_document")
    await _cancel_at(at, _edit(vault, title="not stored"))
    coverage, _, _ = await vault.content.read_processing_artifacts(vault.old)
    assert coverage.attempt == attempt


@pytest.mark.parametrize("point", ["commit", "stored", "before copy", "after copy", "existing"])
@pytest.mark.parametrize("repeated", [False, True])
async def test_a_cancelled_batch_link_settles_the_replaced_version(
    vault,  # noqa: F811
    monkeypatch,
    point,
    repeated,
    graph_ops_service,
    lock_manager,
):
    plan = EdgePlan(
        edges=[
            PlannedEdge(
                vault.new, vault.old, "supersedes", 1, "version_chain", "[version_chain] newer"
            )
        ]
    )
    if point == "existing":
        doc = await vault.store.get_document(vault.old)
        transition = vault.lifecycle.prepare_supersede(
            doc, vault.new, rationale="newer", rationale_kind="version_chain"
        )
        await vault.store.insert_edge(transition.edge)
    call = resolve_and_execute(
        plan, {}, vault.store, graph_ops_service, vault.lifecycle, lock_manager, vault.content
    )
    if point == "commit":
        async with _slow_commit(vault.store._pool, "archived", "lifecycle_status") as committing:
            if repeated:
                await _cancel_in_a_scope(call, committing)
            else:
                writer = asyncio.create_task(call)
                await committing()
                writer.cancel()
                assert isinstance(await outcome(writer), asyncio.CancelledError)
            await committing(False)
        state, carried = await _state(vault, vault.old)
        assert carried == {state}
        return
    if "copy" in point:
        at = Seam(monkeypatch, vault.content, "update_chunk_metadata", after=point == "after copy")
    else:
        at = Seam(
            monkeypatch,
            vault.store,
            "update_document" if point == "existing" else "supersede_atomic",
            after=True,
        )
    if repeated:
        await _cancel_in_a_scope(call, at.reached.wait)
    else:
        await _cancel_at(at, call)
    assert await _state(vault, vault.old) == SETTLED


@pytest.mark.parametrize("surface", ["rest", "mcp"])
@pytest.mark.parametrize("count", [1, 2])
@pytest.mark.parametrize("operation", ["metadata", "link", "disconnect"])
async def test_cancelled_calls_settle_over_both_surfaces(
    batch_app,  # noqa: F811
    tmp_path,
    monkeypatch,
    surface,
    count,
    operation,
):
    app, vid, _ = batch_app
    services = app.state.vault_registry[vid]
    store, content = services.graph_store, services.content_store
    paths = [tmp_path / f"Report_v{n}.md" for n in range(1, count + 2)]
    for path in paths:
        path.write_text(f"# {path.name}\n\nbody of {path.name}")
    send = _by_upload if surface == "rest" else _by_mcp
    async with _client(app) as client:
        if operation == "metadata":
            await send(app, services, paths[:1])
            if count == 2:
                path = tmp_path / "another.md"
                path.write_text("# Another\n\nmore text")
                await send(app, services, [path])
            docs, _ = await store.query_documents(limit=5)
            assert len(docs) == count
            items = [{"document_id": doc.id, "project": "edited"} for doc in docs]
            at = Seam(monkeypatch, store, "update_document", after=True)
            if surface == "rest":
                call = client.post(f"/sage_vaults/{vid}/metadata", json={"items": items})
            else:
                call = app.state.mcp_mounts["/mcp"].call_tool(
                    "update_metadata", {"vault_id": vid, "items": items}
                )
            await _cancel_at(at, call)
            assert (await store.get_document(docs[0].id)).project == "edited"
            await _agrees(store, content, docs[0].id)
            for doc in docs[1:]:
                assert await store.get_document(doc.id) == doc
            return
        at = Seam(monkeypatch, store, "supersede_atomic", after=True)
        call = send(app, services, paths)
        if surface == "rest":
            request = asyncio.create_task(call)
            try:
                async with asyncio.timeout(LIMIT):
                    await at.reached.wait()
                    [run] = services.streamed_runs
                    request.cancel()
                    await outcome(request)
                    assert not run.done()
                    if operation == "link":
                        run.cancel()
                    else:
                        at.release.set()
                    result = await outcome(run)
                    assert (
                        isinstance(result, asyncio.CancelledError)
                        if operation == "link"
                        else result is None
                    )
            finally:
                at.release.set()
                await asyncio.gather(request, return_exceptions=True)
        elif operation == "disconnect":
            # The tool owns its batch directly. A completed request links every version.
            at.release.set()
            await call
        else:
            await _cancel_at(at, call)
        docs, _ = await store.query_documents(limit=5)
        assert len(docs) == count + 1
        assert sum(doc.lifecycle_status == "archived" for doc in docs) == (
            count if operation == "disconnect" else 1
        )
        for doc in docs:
            assert await _state(SimpleNamespace(store=store, content=content), doc.id) == (
                doc.lifecycle_status,
                {doc.lifecycle_status},
            )

"""A title or tag edit that sets the title's vector aside says so in coverage."""

from pathlib import Path

import pytest
import yaml

from sage import mcp_server
from sage.adapters.interfaces import DocumentSurface
from sage.adapters.stubs import StubContentStore, StubGraphStore
from sage.models.enums import PipelineStatus
from sage.models.schemas import UpdateMetadataRequest
from sage.services.metadata import MetadataService
from tests.sage.test_embedding_resend import (
    TITLE_GAP,
    _gaps,
    _idle,
    _ledger,
    _queue,
    _recompute,
    _recording,
    _retitle,
    _title_embedded,
)
from tests.sage.test_embedding_resend import shipped as _shipped
from tests.sage.test_embedding_resend import vault as _shared_vault
from tests.sage.test_processing_resume import _only, _when_generating

vault, shipped = _shared_vault, _shipped


async def _edit(vault, document_id, **fields):
    service = MetadataService(vault.graph_store, vault.ingestion._locks, vault.config, vault.store)
    await service._update_metadata(document_id, UpdateMetadataRequest(**fields))


async def _coverage(vault, document_id):
    return (await vault.graph_store.get_document(document_id)).processing_coverage


@pytest.mark.parametrize("fields", [{"title": "Beta"}, {"tags": {"add": ["zebra"]}}], ids=str)
async def test_a_retitled_document_reports_its_title_without_a_vector(vault, fields):
    document_id = await _queue(vault)
    await _idle(vault, document_id)
    ledger = await _ledger(vault, document_id)
    vault.embedder.embedded.clear()
    before = await vault.graph_store.get_document(document_id)
    await _edit(vault, document_id, **fields)
    assert await _gaps(vault, document_id) == [TITLE_GAP]
    assert not await _title_embedded(vault, document_id)
    assert vault.embedder.embedded == [] and await _ledger(vault, document_id) == ledger
    after = await vault.graph_store.get_document(document_id)
    assert after.pipeline_status == before.pipeline_status
    assert int(after.version_token) == int(before.version_token) + 1


async def test_recompute_embeds_a_retitled_title_and_clears_the_gap(vault):
    document_id = await _queue(vault)
    await _idle(vault, document_id)
    await _retitle(vault, document_id, "Beta")
    assert await _gaps(vault, document_id) == [TITLE_GAP]
    assert await _recompute(vault, document_id) == ["Beta"]
    assert await _title_embedded(vault, document_id) and await _gaps(vault, document_id) == []


@pytest.mark.parametrize("field", ["title", "version_label", "project"])
async def test_an_edit_that_leaves_the_embedded_text_unchanged_reports_nothing(vault, field):
    document_id = await _queue(vault)
    title = (await _idle(vault, document_id)).title
    before = await _coverage(vault, document_id)
    vault.embedder.embedded.clear()
    await _edit(vault, document_id, **{field: title if field == "title" else "x"})
    after = await _coverage(vault, document_id)
    assert after.passage_embeddings == before.passage_embeddings
    assert vault.embedder.embedded == [] and await _title_embedded(vault, document_id)
    if field != "title":
        assert after == before


async def test_an_edit_during_a_recomputed_abstract_reports_the_title(vault):
    document_id = await _queue(vault)
    await _idle(vault, document_id)
    vault.embedder.embedded.clear()

    async def edit(call):
        if call == 2:
            await _retitle(vault, document_id, "Edited")

    _when_generating(vault, edit)
    await vault.ingestion.reabstract(document_id)
    assert (await _idle(vault, document_id)).pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE
    assert vault.abstraction.calls == 3
    assert await _gaps(vault, document_id) == [TITLE_GAP]
    assert vault.embedder.embedded == [] and not await _title_embedded(vault, document_id)


@pytest.mark.parametrize("allowance", ["open", "spent"])
async def test_a_title_embedded_for_an_edit_is_charged(vault, allowance):
    before = {}

    async def edit(call):
        if call > 1:
            return
        doc = await _only(vault)
        if allowance == "spent":
            async with vault.store._pool.connection() as conn:
                await conn.execute(
                    "UPDATE documents SET embedding_accounting = jsonb_set(embedding_accounting,"
                    " '{tokens}', embedding_accounting->'max_tokens') WHERE id = %s",
                    (doc.id,),
                )
        before.update(await _ledger(vault, doc.id))
        vault.embedder.embedded.clear()
        await _retitle(vault, doc.id, "Edited")

    _when_generating(vault, edit)
    document_id = await _queue(vault)
    doc = await _idle(vault, document_id)
    assert doc.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE
    after = await _ledger(vault, document_id)
    if allowance == "open":
        assert vault.embedder.embedded == ["Edited"]
        assert after["tokens"] > before["tokens"]
        assert await _title_embedded(vault, document_id) and await _gaps(vault, document_id) == []
    else:
        assert vault.embedder.embedded == []
        assert after["tokens"] == before["tokens"]
        assert TITLE_GAP in await _gaps(vault, document_id)


async def test_a_retitled_recording_reports_its_title(vault):
    document_id = await _recording(vault)
    await _retitle(vault, document_id, "Harbour at dawn")
    assert await _gaps(vault, document_id) == [TITLE_GAP, "media_recording"]
    await _recompute(vault, document_id)
    assert await _gaps(vault, document_id) == ["media_recording"]


@pytest.mark.parametrize("graph", ["postgres", "stub"])
async def test_the_stub_reports_a_retitled_title_as_the_store_does(vault, graph):
    document_id = await _queue(vault)
    doc = await _idle(vault, document_id)
    graph_store = vault.graph_store
    if graph == "stub":
        graph_store = StubGraphStore()
        await graph_store.insert_document(doc)
    content = StubContentStore()
    content.bind_processing_store(graph_store)
    await content.upsert_document_surface(
        DocumentSurface(
            document_id=document_id,
            matchable="Old",
            orienting="",
            embedding=[0.1] * 768,
            authored_embedding=True,
        )
    )
    await content.update_document_surface_text(document_id, "Old", "other")
    stored = await graph_store.get_document(document_id)
    assert stored.processing_coverage.passage_embeddings.limitations == []
    await content.update_document_surface_text(document_id, "New", "")
    after = await graph_store.get_document(document_id)
    assert after.processing_coverage.passage_embeddings.limitations == [TITLE_GAP]
    assert after.processing_coverage.attempt == stored.processing_coverage.attempt
    assert after.version_token == stored.version_token


def test_update_metadata_says_what_a_title_edit_does_to_search():
    spec = Path(__file__).parents[2] / "docs/fs/sage/sage_core_api.openapi.yaml"
    paths = yaml.safe_load(spec.read_text())["paths"]
    [operation] = [
        operation
        for path in paths.values()
        for operation in path.values()
        if isinstance(operation, dict) and operation.get("operationId") == "update_metadata"
    ]
    for text in (mcp_server.update_metadata.__doc__, operation["description"]):
        assert TITLE_GAP in text and "recompute_pipeline" in text

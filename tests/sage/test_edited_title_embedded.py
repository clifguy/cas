"""A metadata edit pays for its own title vector and publishes only for that edit."""

import asyncio
import copy
from unittest.mock import AsyncMock

import pytest

from sage.models.schemas import UpdateMetadataRequest
from sage.services.metadata import MetadataService
from sage.storage.locks import DocumentLockManager
from tests.helpers.writer_schedules import LIMIT, Seam, queued_on
from tests.sage.test_batch_edge_planning import _by_upload
from tests.sage.test_batch_ingest_endpoint import _client
from tests.sage.test_batch_ingest_endpoint import batch_app as _batch_app
from tests.sage.test_embedding_resend import (
    TITLE_GAP,
    _fail_on,
    _gaps,
    _idle,
    _ledger,
    _queue,
    _recompute,
    _recording,
    _retitle,
    _row,
    _title_embedded,
    _vectors,
)
from tests.sage.test_embedding_resend import (
    shipped as _shipped,
)
from tests.sage.test_embedding_resend import (
    vault as _shared_vault,
)
from tests.sage.test_semantic_query_size_refusal import call_surface

vault, shipped, batch_app = _shared_vault, _shipped, _batch_app


def _service(v, *, elsewhere=False):
    ingestion = v.ingestion
    if elsewhere:
        ingestion = copy.copy(ingestion)
        ingestion._locks = DocumentLockManager()
    return MetadataService(
        v.graph_store, ingestion._locks, v.config, v.store, ingestion.embed_edited_title
    )


async def _edit(service, key, **fields):
    response = await service._update_metadata(key, UpdateMetadataRequest(**fields))
    return response.document


async def _ready(v):
    key = await _queue(v)
    doc = await _idle(v, key)
    v.embedder.embedded.clear()
    return doc


@pytest.mark.parametrize("fields", [{"title": "Beta"}, {"tags": {"add": ["zebra"]}}])
async def test_an_edited_title_is_embedded_and_the_gap_is_gone(vault, fields):
    doc = await _ready(vault)
    before = await _ledger(vault, doc.id)
    result = await _edit(_service(vault), doc.id, **fields)
    text = "Beta" if "title" in fields else f"{doc.title} zebra"
    assert vault.embedder.embedded == [text]
    assert (await _ledger(vault, doc.id))["tokens"] == before[
        "tokens"
    ] + vault.embedder.count_tokens(text)
    assert await _title_embedded(vault, doc.id)
    assert await _gaps(vault, doc.id) == []
    assert (
        result.processing_coverage
        == (await vault.graph_store.get_document(doc.id)).processing_coverage
    )


@pytest.mark.parametrize("surface", ["rest", "mcp"])
async def test_the_production_services_embed_an_edited_title(
    batch_app, surface, tmp_path, monkeypatch
):
    app, vid, _ = batch_app
    services = app.state.vault_registry[vid]
    provider = services.ingestion_service._embedding
    query = "seafaring"

    async def embed(texts):
        return [[float(t in {"Sailing", query})] + [0.0] * 767 for t in texts]

    monkeypatch.setattr(provider, "embed", embed)
    source = tmp_path / "Guide.md"
    source.write_text("# Guide\n\nA quiet day.")
    await _by_upload(app, services, [source])
    [doc] = await services.graph_store.list_all_documents()

    async def hits():
        _, payload = await call_surface((app, provider, []), surface, mode="semantic", query=query)
        return [r["document"]["id"] for r in payload["results"]]

    assert await hits() == []
    items = [{"document_id": doc.id, "title": "Sailing"}]
    if surface == "rest":
        async with _client(app) as client:
            response = await client.post(f"/sage_vaults/{vid}/metadata", json={"items": items})
            assert response.status_code == 200
    else:
        await app.state.mcp_mounts["/mcp"].call_tool(
            "update_metadata", {"vault_id": vid, "items": items}
        )
    assert (await services.graph_store.get_document(doc.id)).title == "Sailing"
    assert await hits() == [doc.id]


@pytest.mark.parametrize("case", ["same", "equivalent", "project", "gap", "preview"])
async def test_an_edit_that_leaves_the_text_unchanged_sends_nothing(vault, case):
    doc = await _ready(vault)
    if case not in {"same", "equivalent"}:
        await _retitle(vault, doc.id, "Beta")
        assert await _gaps(vault, doc.id) == [TITLE_GAP]
    fields = {
        "same": {"title": doc.title},
        "equivalent": {"title": "Guide Guide"},
        "project": {"project": "next"},
        "gap": {"title": "Beta"},
        "preview": {"title": "Gamma", "dry_run": True},
    }
    ledger = await _ledger(vault, doc.id)
    async with asyncio.timeout(LIMIT):
        await _edit(_service(vault), doc.id, **fields[case])
    assert vault.embedder.embedded == []
    assert await _ledger(vault, doc.id) == ledger
    assert await _title_embedded(vault, doc.id) == (case in {"same", "equivalent"})
    if case == "equivalent":
        assert doc.title == "Guide"
        assert (await vault.graph_store.get_document(doc.id)).title == "Guide Guide"


@pytest.mark.parametrize("case", ["error", "spent", "long", "recording", "provider", "scope"])
async def test_a_failed_or_refused_embedding_keeps_the_edit_and_the_gap(vault, case, monkeypatch):
    key = await _recording(vault) if case == "recording" else (await _ready(vault)).id
    vault.embedder.embedded.clear()
    before = await _vectors(vault, key)
    prior = await _gaps(vault, key)
    title = "X" * 2049 if case == "long" else "Edited"
    if case == "error":
        _fail_on(vault, title)
    if case == "provider":
        monkeypatch.setattr(vault.embedder, "_max_input_tokens", 4096)
    if case in {"spent", "scope"}:
        column = "tokens" if case == "spent" else "max_tokens"
        amount = (await _ledger(vault, key))["max_tokens"] if case == "spent" else 1
        async with vault.store._pool.connection() as conn:
            await conn.execute(
                "UPDATE documents SET embedding_accounting=jsonb_set(embedding_accounting,"
                " %s::text[], to_jsonb(%s::int)) WHERE id=%s",
                ([column], amount, key),
            )
    result = await _edit(_service(vault), key, title=title)
    assert result.title == (await vault.graph_store.get_document(key)).title == title
    assert result.processing_coverage.passage_embeddings.limitations == [TITLE_GAP, *prior]
    assert await _gaps(vault, key) == [TITLE_GAP, *prior]
    assert not await _title_embedded(vault, key)
    assert await _vectors(vault, key) == before
    assert vault.embedder.embedded == ([title] if case == "error" else [])


async def test_an_edit_during_processing_leaves_the_title_to_the_run(vault, monkeypatch):
    service = _service(vault)
    abstract = Seam(monkeypatch, vault.abstraction, "generate_abstract")
    key = await _queue(vault)
    async with asyncio.timeout(LIMIT):
        await abstract.reached.wait()
        vault.embedder.embedded.clear()
        model = Seam(monkeypatch, vault.embedder, "embed", when=lambda texts: texts == ["Edited"])
        edit = asyncio.create_task(_edit(service, key, title="Edited"))
        entered = asyncio.create_task(model.reached.wait())
        try:
            await asyncio.wait({edit, entered}, return_when=asyncio.FIRST_COMPLETED)
            abstract.release.set()
            await entered
            # If the edit took the model, give the resumed job its turn too.
            if not edit.done():
                await _idle(vault, key)
                model.release.set()
                await edit
            assert edit.done()
            assert TITLE_GAP in (await edit).processing_coverage.passage_embeddings.limitations
        finally:
            abstract.release.set()
            model.release.set()
            entered.cancel()
            if not edit.done():
                edit.cancel()
            await asyncio.gather(edit, entered, return_exceptions=True)
        await _idle(vault, key)
    assert vault.embedder.embedded == ["Edited"]
    assert await _title_embedded(vault, key)
    assert await _gaps(vault, key) == []


def _mark_vectors(vault, monkeypatch):
    calls = []

    async def embed(texts):
        calls.extend(texts)
        return [[float(i + 1)] + [0.0] * 767 for i in range(len(calls) - len(texts), len(calls))]

    monkeypatch.setattr(vault.embedder, "embed", embed)
    return calls


async def _vector(vault, key):
    row = await _row(
        vault,
        "SELECT matchable, (embedding::real[])[1] FROM document_surface WHERE document_id=%s",
        key,
    )
    return tuple(row)


@pytest.mark.parametrize("where", ["charge", "model", "write"])
@pytest.mark.parametrize("elsewhere", [False, True])
async def test_two_overlapping_edits_leave_the_newer_title(vault, monkeypatch, where, elsewhere):
    doc = await _ready(vault)
    service = _service(vault)
    other = _service(vault, elsewhere=elsewhere)
    calls = _mark_vectors(vault, monkeypatch)
    target, name = {
        "charge": (vault.store, "admit_embedding"),
        "model": (vault.embedder, "embed"),
        "write": (vault.store, "publish_processing"),
    }[where]
    at = Seam(monkeypatch, target, name, after=where == "model")
    async with at.holding(_edit(service, doc.id, title="Older")) as first:
        second = asyncio.create_task(_edit(other, doc.id, title="Newer"))
        if where == "write" and not elsewhere:
            await queued_on(service._locks.lock(doc.id), second)
        else:
            await second
    assert (await first).title == "Older"
    assert (await second).title == "Newer"
    assert calls == (["Newer"] if where == "charge" else ["Older", "Newer"])
    assert await _vector(vault, doc.id) == ("Newer", calls.index("Newer") + 1)
    assert await _title_embedded(vault, doc.id)
    assert await _gaps(vault, doc.id) == []


async def test_an_older_vector_stays_out_when_the_newer_edit_could_not_update_search(
    vault, monkeypatch
):
    """The newer edit's failed search write leaves the attempt as the older edit saw it."""
    doc = await _ready(vault)
    service = _service(vault)
    calls = _mark_vectors(vault, monkeypatch)
    model = Seam(monkeypatch, vault.embedder, "embed", after=True)
    async with model.holding(_edit(service, doc.id, title="Older")) as first:
        attempt = (await vault.graph_store.get_document(doc.id)).processing_coverage.attempt
        with monkeypatch.context() as patch:
            failing = AsyncMock(side_effect=RuntimeError("search write failed"))
            patch.setattr(vault.store, "update_document_surface_text", failing)
            newer = await _edit(service, doc.id, title="Newer")
        failing.assert_awaited_once()
        assert newer.processing_coverage.attempt == attempt
    await first
    assert calls == ["Older", "Newer"]
    assert await _vector(vault, doc.id) == ("Newer", 2)


@pytest.mark.parametrize("full", [True, False])
async def test_a_recompute_that_overtakes_an_edit_keeps_its_own_vector(vault, monkeypatch, full):
    doc = await _ready(vault)
    service = _service(vault)
    calls = _mark_vectors(vault, monkeypatch)
    model = Seam(monkeypatch, vault.embedder, "embed", after=True)
    async with model.holding(_edit(service, doc.id, title="Edited")) as edit:
        if full:
            await _recompute(vault, doc.id)
        else:
            await vault.ingestion.reabstract(doc.id)
            await _idle(vault, doc.id)
    assert (await edit).title == "Edited"
    assert calls == (["Edited", "Edited"] if full else ["Edited"])
    assert await _gaps(vault, doc.id) == ([] if full else [TITLE_GAP])
    assert await _title_embedded(vault, doc.id) == full
    if full:
        assert await _vector(vault, doc.id) == ("Edited", 2)


async def test_the_response_carries_this_edits_values(vault, monkeypatch):
    doc = await _ready(vault)
    service = _service(vault)
    model = Seam(monkeypatch, vault.embedder, "embed")
    async with model.holding(_edit(service, doc.id, title="Edited", project="first")) as edit:
        snapshot = await vault.graph_store.get_document(doc.id)
        later = await _edit(service, doc.id, project="second")
    result = await edit
    assert result.project == "first" and later.project == "second"
    assert result.version_token == snapshot.version_token != later.version_token
    assert result.processing_coverage.passage_embeddings.limitations == []
    assert await _title_embedded(vault, doc.id)


async def test_an_edit_cancelled_while_embedding_is_stored_and_reports_the_gap(vault, monkeypatch):
    doc = await _ready(vault)
    service = _service(vault)
    model = Seam(monkeypatch, vault.embedder, "embed")
    async with model.holding(_edit(service, doc.id, title="Edited")) as edit:
        edit.cancel()
    with pytest.raises(asyncio.CancelledError):
        await edit
    assert (await vault.graph_store.get_document(doc.id)).title == "Edited"
    assert await _gaps(vault, doc.id) == [TITLE_GAP]
    assert not await _title_embedded(vault, doc.id)


async def test_edit_of_a_document_predating_coverage_reports_the_gap_until_recompute(vault):
    doc = await _ready(vault)
    async with vault.store._pool.connection() as conn:
        await conn.execute(
            "UPDATE documents SET processing_coverage = NULL, embedding_accounting = NULL "
            "WHERE id = %s",
            (doc.id,),
        )
    result = await _edit(_service(vault), doc.id, title="Sailing")
    assert result.title == "Sailing"
    assert vault.embedder.embedded == []
    assert not await _title_embedded(vault, doc.id)
    assert await _ledger(vault, doc.id) is None
    coverage = result.processing_coverage
    assert coverage.passage_embeddings.limitations == [TITLE_GAP]
    assert coverage.passage_embeddings.scope == "unknown"
    assert coverage.passage_embeddings.identity is None
    assert coverage.attempt == 0
    assert await _gaps(vault, doc.id) == [TITLE_GAP]
    await _recompute(vault, doc.id)
    assert await _title_embedded(vault, doc.id)
    assert await _gaps(vault, doc.id) == []

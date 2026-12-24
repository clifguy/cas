"""Processing that read an older row never replaces work accepted since.

Two services over one database stand for two server processes. Each has its own
stores, locks and adapters, so only the document row orders their work.
"""

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import sage.mcp_server as mcp_server
from sage.adapters.content_store_postgres import PostgresContentStore
from sage.adapters.stubs import SeededEmbeddingProvider
from sage.api.errors import (
    DocumentNotFoundError,
    ProcessingAllowanceUnavailableError,
    RecomputePipelineAlreadyInFlightError,
)
from sage.api.routers.documents import router
from sage.config import VaultConfig
from sage.models.enums import SourceType
from sage.models.schemas import IngestRequest, MediaProperties, UpdateMetadataRequest
from sage.services import ingestion as ingestion_module
from sage.services.ingestion import IngestionService
from sage.services.metadata import MetadataService
from sage.source_adapters.markdown_adapter import MarkdownAdapter
from sage.storage.locks import DocumentLockManager
from sage.storage.postgres.graph_store import PostgresGraphStore
from tests.helpers.pipeline_wait import TERMINAL_PIPELINE_STATES, await_pipeline_idle
from tests.helpers.writer_schedules import LIMIT, Seam, outcome

TEXT = "# Guide\n\nAlabaster text.\n"
OTHER_TEXT = "# Guide\n\nBergamot text.\n"
NEWER = "9.0.0"
REASON = "Reviewed by the operator"
OTHER_REASON = "Reviewed elsewhere"


@pytest.fixture
async def vault(graph_store, pg_pool, minimal_vault_config_dict, tmp_vault_dir):
    """Two servers over one settled document. ``store`` belongs to neither."""
    config = VaultConfig.model_validate(
        # A finished run then reads abstraction_skipped, never an abstract's status.
        {**minimal_vault_config_dict, "abstraction": {"enabled": False}}
    )

    def server():
        return IngestionService(
            graph_store=PostgresGraphStore(pg_pool),
            lock_manager=DocumentLockManager(),
            content_store=PostgresContentStore(pg_pool),
            embedding_provider=SeededEmbeddingProvider(),
            abstraction_provider=None,
            config=config,
            source_adapters={SourceType.MARKDOWN: MarkdownAdapter()},
        )

    older, newer = server(), server()
    (tmp_vault_dir / "sources" / "guide.md").write_text(TEXT)
    stored = await older.ingest(IngestRequest(source="guide.md", source_type=SourceType.MARKDOWN))
    await await_pipeline_idle(graph_store, stored.document.id, service=older)
    yield SimpleNamespace(
        older=older,
        newer=newer,
        store=graph_store,
        pool=pg_pool,
        scratch=tmp_vault_dir / "scratch.md",
        id=stored.document.id,
    )
    for service in (older, newer):
        await service.stop_worker(restamp=False)


def _upgrade(vault, service, *, media=None):
    """Give one server an adapter of a later version that reads the file differently."""
    vault.scratch.write_text(OTHER_TEXT)

    class Upgraded(MarkdownAdapter):
        VERSION = NEWER

        async def project(self, source_path, config=None):
            retained = await super().project(source_path, config)
            projection = await super().project(vault.scratch, config)
            projection.content_hash = retained.content_hash
            projection.media_properties = media
            return projection

    service._adapters = {SourceType.MARKDOWN: Upgraded()}


async def _row(vault):
    return await vault.store.get_document(vault.id)


async def _settled(vault, service):
    await await_pipeline_idle(
        vault.store, vault.id, service=service, accept=TERMINAL_PIPELINE_STATES
    )
    return await _row(vault)


async def _found(vault):
    """The words of either text that keyword search finds."""
    return [
        word
        for word in ("alabaster", "bergamot")
        if [r.document_id for r in await vault.newer._content_store.search_bm25(word)]
    ]


async def _assert_newer_work_served(vault):
    row = await _settled(vault, vault.newer)
    assert (row.pipeline_status, row.pipeline_error) == ("abstraction_skipped", None)
    assert (row.adapter_version, await _found(vault)) == (NEWER, ["bergamot"])


async def _purge_row(vault):
    async with vault.pool.connection() as conn:
        await conn.execute("DELETE FROM documents WHERE id = %s", (vault.id,))


async def _reason_recorded(vault, reason):
    async with vault.pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT embedding_accounting->'authorization'->>'decision' FROM documents "
            "WHERE id = %s",
            (vault.id,),
        )
        return (await cursor.fetchone())[0] == reason


async def _reached(seam):
    async with asyncio.timeout(LIMIT):
        await seam.reached.wait()


def _checked(monkeypatch, service):
    """Hold a recompute between its allowance check and its write."""
    return Seam(monkeypatch, service, "_refuse_uncovered_indexing", after=True)


def _projected(monkeypatch):
    """Hold a recompute once it has read its source."""
    return Seam(monkeypatch, ingestion_module, "_run_inspected_projection", after=True)


def _assert_overtaken(result, vault):
    assert isinstance(result, RecomputePipelineAlreadyInFlightError), result
    assert (result.code, result.status_code) == ("recompute_pipeline_already_in_flight", 409)
    assert "Nothing was changed" in result.message and vault.id in result.message
    assert set(result.detail) == {"document_id", "start_time"}
    assert vault.id not in vault.older._inflight


async def test_a_recompute_overtaken_after_its_allowance_check_is_refused(vault, monkeypatch):
    seam = _checked(monkeypatch, vault.older)
    async with seam.holding(vault.older.recompute_pipeline(vault.id)) as held:
        _upgrade(vault, vault.newer)
        accepted = await vault.newer.recompute_pipeline(vault.id, reprocessing_decision=REASON)
        await _assert_newer_work_served(vault)
        before = await _row(vault)
    refusal = await outcome(held)
    await _settled(vault, vault.older)
    _assert_overtaken(refusal, vault)
    assert refusal.detail["start_time"] < accepted["dispatched_at"]
    assert await _row(vault) == before


async def test_a_recompute_does_not_displace_newer_work_still_indexing(vault, monkeypatch):
    seam = _checked(monkeypatch, vault.older)
    async with seam.holding(vault.older.recompute_pipeline(vault.id)) as held:
        _upgrade(vault, vault.newer)
        running = Seam(monkeypatch, vault.newer, "_stage2_indexing")
        await vault.newer.recompute_pipeline(vault.id, reprocessing_decision=REASON)
        await _reached(running)
        before = await _row(vault)
    refusal = await outcome(held)
    after = await _row(vault)
    running.release.set()
    _assert_overtaken(refusal, vault)
    assert after == before
    await _assert_newer_work_served(vault)


async def test_a_recompute_held_before_the_allowance_check_keeps_that_answer(vault, monkeypatch):
    seam = _projected(monkeypatch)
    async with seam.holding(vault.older.recompute_pipeline(vault.id)) as held:
        _upgrade(vault, vault.newer)
        await vault.newer.recompute_pipeline(vault.id, reprocessing_decision=REASON)
        await _assert_newer_work_served(vault)
    refusal = await outcome(held)
    assert isinstance(refusal, ProcessingAllowanceUnavailableError), refusal
    assert refusal.detail["reason"] == "changed"
    await _assert_newer_work_served(vault)


async def _edit(vault, service, **fields):
    metadata = MetadataService(
        service._store, service._locks, service._config, service._content_store
    )
    await metadata._update_metadata(vault.id, UpdateMetadataRequest(**fields))


async def test_a_refused_recompute_can_be_repeated_with_its_recorded_reason(vault, monkeypatch):
    _upgrade(vault, vault.older)
    seam = _checked(monkeypatch, vault.older)
    call = vault.older.recompute_pipeline(vault.id, reprocessing_decision=REASON)
    async with seam.holding(call) as held:
        await _edit(vault, vault.newer, title="Edited")
    _assert_overtaken(await outcome(held), vault)
    assert await _reason_recorded(vault, REASON)
    await vault.older.recompute_pipeline(vault.id, reprocessing_decision=REASON)
    row = await _settled(vault, vault.older)
    assert (row.title, row.pipeline_status, row.adapter_version) == (
        "Edited",
        "abstraction_skipped",
        NEWER,
    )


@pytest.mark.parametrize(
    "edit", [{"title": "Edited"}, {"tags": {"add": ["edited"]}}], ids=["title", "tags"]
)
async def test_a_title_or_tag_edit_while_projecting_asks_for_another_call(vault, monkeypatch, edit):
    seam = _projected(monkeypatch)
    async with seam.holding(vault.older.recompute_pipeline(vault.id)) as held:
        await _edit(vault, vault.older, **edit)
        before = await _row(vault)
    _assert_overtaken(await outcome(held), vault)
    assert await _row(vault) == before
    await vault.older.recompute_pipeline(vault.id)
    assert (await _settled(vault, vault.older)).pipeline_status == "abstraction_skipped"


@pytest.mark.parametrize("reason", [None, REASON], ids=["no_reason", "with_reason"])
async def test_a_document_purged_while_it_is_projected_is_not_found(vault, monkeypatch, reason):
    seam = _projected(monkeypatch)
    call = vault.older.recompute_pipeline(vault.id, reprocessing_decision=reason)
    async with seam.holding(call) as held:
        await _purge_row(vault)
    refusal = await outcome(held)
    assert isinstance(refusal, DocumentNotFoundError), refusal
    assert not vault.older._inflight


async def test_an_allowance_refusal_stands_when_the_reread_fails(vault, monkeypatch):
    _upgrade(vault, vault.older)
    check = vault.older._refuse_uncovered_indexing

    async def unreachable(_document_id):
        raise ConnectionError("the store is gone")

    async def refuse_then_lose_the_store(*args):
        try:
            await check(*args)
        finally:
            monkeypatch.setattr(vault.older._store, "get_document", unreachable)

    monkeypatch.setattr(vault.older, "_refuse_uncovered_indexing", refuse_then_lose_the_store)
    refusal = await outcome(vault.older.recompute_pipeline(vault.id))
    assert isinstance(refusal, ProcessingAllowanceUnavailableError), refusal
    assert not vault.older._inflight


async def test_a_document_purged_after_the_allowance_check_is_not_found(vault, monkeypatch):
    seam = _checked(monkeypatch, vault.older)
    async with seam.holding(vault.older.recompute_pipeline(vault.id)) as held:
        await _purge_row(vault)
    refusal = await outcome(held)
    assert isinstance(refusal, DocumentNotFoundError), refusal
    assert not vault.older._inflight


@pytest.mark.parametrize("point", ["projecting", "refused"])
async def test_a_cancelled_recompute_leaves_newer_work_to_finish(vault, monkeypatch, point):
    seam = _projected(monkeypatch) if point == "projecting" else _checked(monkeypatch, vault.older)
    call = asyncio.create_task(vault.older.recompute_pipeline(vault.id))
    await _reached(seam)
    _upgrade(vault, vault.newer)
    running = Seam(monkeypatch, vault.newer, "_stage2_indexing")
    await vault.newer.recompute_pipeline(vault.id, reprocessing_decision=REASON)
    await _reached(running)
    before = await _row(vault)
    if point == "refused":
        reread = Seam(monkeypatch, vault.older._store, "get_document")
        seam.release.set()
        await _reached(reread)
    call.cancel()
    assert isinstance(await outcome(call), asyncio.CancelledError)
    after, claims = await _row(vault), dict(vault.older._inflight)
    running.release.set()
    assert (after, claims) == (before, {})
    await _assert_newer_work_served(vault)


async def test_recompute_under_a_new_adapter_version_refreshes_media_properties(vault):
    media = MediaProperties(media_type="audio/mpeg", duration_seconds=12.5)
    _upgrade(vault, vault.older, media=media)
    await vault.older.recompute_pipeline(vault.id, reprocessing_decision=REASON)
    assert (await _settled(vault, vault.older)).media_properties == media
    # An adapter that reads none clears what the last projection stored.
    _upgrade(vault, vault.older)
    await vault.older.recompute_pipeline(vault.id, reprocessing_decision=OTHER_REASON)
    assert (await _settled(vault, vault.older)).media_properties is None


# --- Repeating a call that another recompute overtook -------------------------


@pytest.mark.parametrize("embeds", [False, True], ids=["reuses", "embeds"])
@pytest.mark.parametrize("overtaking_reason", [None, OTHER_REASON], ids=["no_reason", "own_reason"])
async def test_a_call_another_recompute_overtook_is_repeated(
    vault, monkeypatch, overtaking_reason, embeds
):
    if embeds:
        await vault.newer._content_store.remove_document(vault.id)
    _upgrade(vault, vault.older)
    seam = _checked(monkeypatch, vault.older)
    call = vault.older.recompute_pipeline(vault.id, reprocessing_decision=REASON)
    async with seam.holding(call) as held:
        await vault.newer.recompute_pipeline(vault.id, reprocessing_decision=overtaking_reason)
        await _settled(vault, vault.newer)
    _assert_overtaken(await outcome(held), vault)
    if embeds:
        # That run charged the allowance under its own adapter version, and the
        # refused call had already used its reason.
        refusal = await outcome(
            vault.older.recompute_pipeline(vault.id, reprocessing_decision=REASON)
        )
        assert isinstance(refusal, ProcessingAllowanceUnavailableError), refusal
        assert refusal.detail == {
            "document_id": vault.id,
            "allowance": "embedding",
            "reason": "changed",
        }
    reason = "Not given before" if embeds else REASON
    await vault.older.recompute_pipeline(vault.id, reprocessing_decision=reason)
    row = await _settled(vault, vault.older)
    assert (row.pipeline_status, row.adapter_version) == ("abstraction_skipped", NEWER)


# --- Published text -----------------------------------------------------------


def _flat(text):
    return re.sub(r"\s+", " ", text)


async def test_the_published_409_states_both_cases():
    spec = Path(__file__).resolve().parents[2] / "docs/fs/sage/sage_core_api.openapi.yaml"
    [operation] = [
        operation
        for path in yaml.safe_load(spec.read_text())["paths"].values()
        for operation in path.values()
        if isinstance(operation, dict) and operation.get("operationId") == "recompute_pipeline"
    ]
    [route] = [r for r in router.routes if r.operation_id == "recompute_pipeline"]
    for description in (
        operation["responses"]["409"]["description"],
        route.responses[409]["description"],
    ):
        text = _flat(description)
        assert "already being processed" in text
        assert "a title or tag edit, accepted after this call read it. Nothing was changed" in text
    [tool] = [t for t in await mcp_server.mcp.list_tools() if t.name == "recompute_pipeline"]
    [line] = [
        entry
        for entry in _flat(tool.description).split(" - ")
        if entry.startswith("``recompute_pipeline_already_in_flight``")
    ]
    assert "accepted after this call read the document" in line and "nothing changed" in line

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
from sage.adapters.interfaces import AbstractionUnderwayError, ProcessingOvertakenError
from sage.adapters.stubs import SeededEmbeddingProvider, StubContentStore
from sage.api.errors import (
    DocumentNotFoundError,
    ProcessingAllowanceUnavailableError,
    RecomputePipelineAlreadyInFlightError,
)
from sage.api.routers.documents import router
from sage.config import VaultConfig
from sage.models.enums import SourceType
from sage.models.schemas import (
    IngestRequest,
    MediaProperties,
    SetLifecycleRequest,
    UpdateMetadataRequest,
)
from sage.services import ingestion as ingestion_module
from sage.services.ingestion import IngestionService
from sage.services.lifecycle import LifecycleService
from sage.services.metadata import MetadataService
from sage.source_adapters.markdown_adapter import MarkdownAdapter
from sage.storage.locks import DocumentLockManager
from sage.storage.postgres.graph_store import PostgresGraphStore
from scripts import reproject_active_documents
from scripts.reindex_chunks_with_heading_context import reindex_with_services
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

    async def refuse_then_lose_the_store(*args, **kwargs):
        try:
            await check(*args, **kwargs)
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


# --- Taking a document over -------------------------------------------------


class _Record:
    """One document held in memory, for the store that keeps no attempts itself."""

    def __init__(self, doc):
        self.doc, self.stage = doc, None

    async def get_document(self, _document_id):
        return self.doc

    async def get_processing_stage(self, _document_id):
        return self.stage

    async def update_document(self, _document_id, updates, **_kwargs):
        self.doc = self.doc.model_copy(update=updates)
        return self.doc


@pytest.fixture(params=["postgres", "stub"])
async def takeover(request, vault):
    """A store to take the document over with, and the ways the document can change."""
    if request.param == "postgres":
        store = vault.newer._content_store

        async def sql(statement, *args):
            async with vault.pool.connection() as conn:
                await conn.execute(statement, (*args, vault.id))

        async def generation():
            await sql(
                "UPDATE documents SET processing_coverage = "
                "jsonb_set(processing_coverage, '{projection,generation}', '99') WHERE id = %s"
            )

        async def version():
            await vault.store.update_document(vault.id, {"title": "Edited"})

        async def rebuild():
            # The stage alone, so that nothing else can explain the refusal.
            await vault.store.update_document(
                vault.id,
                {"pipeline_error": None},
                processing_stage="indexing",
                advance_processing_attempt=False,
                advance_version=False,
            )

        async def status(value):
            await sql("UPDATE documents SET pipeline_status = %s WHERE id = %s", value)

        async def read():
            return await _row(vault), await vault.store.get_processing_stage(vault.id)

    else:
        record = _Record(await _row(vault))
        store = StubContentStore()
        store.bind_processing_store(record)

        async def generation():
            coverage = record.doc.processing_coverage
            moved = coverage.projection.model_copy(update={"generation": 99})
            await record.update_document(
                vault.id,
                {"processing_coverage": coverage.model_copy(update={"projection": moved})},
            )

        async def version():
            await record.update_document(vault.id, {"version_token": "99"})

        async def rebuild():
            record.stage = "indexing"

        async def status(value):
            await record.update_document(vault.id, {"pipeline_status": value})

        async def read():
            return record.doc, record.stage

    async def attempt():
        await store.begin_processing_attempt(vault.id)

    return SimpleNamespace(
        begin=store.begin_processing_attempt,
        id=vault.id,
        read=read,
        status=status,
        change={
            "attempt": attempt,
            "generation": generation,
            "version": version,
            "rebuild_outstanding": rebuild,
        },
    )


async def test_an_expected_attempt_that_moved_changes_nothing(takeover):
    listed = (await takeover.read())[0].processing_coverage.attempt
    await takeover.change["attempt"]()
    before = await takeover.read()
    with pytest.raises(ProcessingOvertakenError) as refusal:
        await takeover.begin(takeover.id, expected_attempt=listed)
    assert refusal.value.reason == "changed"
    assert await takeover.read() == before
    assert await takeover.begin(takeover.id, expected_attempt=listed + 1) == listed + 2


@pytest.mark.parametrize("changed", ["attempt", "generation", "version", "rebuild_outstanding"])
async def test_a_document_changed_since_it_was_read_is_not_taken_over(takeover, changed):
    row, _ = await takeover.read()
    await takeover.change[changed]()
    before = await takeover.read()
    assert before[0].processing_coverage.projection.generation is not None
    with pytest.raises(ProcessingOvertakenError) as refusal:
        await takeover.begin(takeover.id, unchanged_since=row)
    expected = "rebuild_outstanding" if changed == "rebuild_outstanding" else "changed"
    assert refusal.value.reason == expected
    assert await takeover.read() == before


async def test_a_moved_attempt_with_a_rebuild_outstanding_is_named_for_the_rebuild(takeover):
    listed = (await takeover.read())[0].processing_coverage.attempt
    await takeover.change["attempt"]()
    await takeover.change["rebuild_outstanding"]()
    before = await takeover.read()
    with pytest.raises(ProcessingOvertakenError) as refusal:
        await takeover.begin(takeover.id, expected_attempt=listed)
    assert refusal.value.reason == "rebuild_outstanding"
    assert await takeover.read() == before


async def test_an_unchanged_document_is_taken_over(takeover):
    row, _ = await takeover.read()
    attempt = await takeover.begin(takeover.id, unchanged_since=row)
    assert attempt == row.processing_coverage.attempt + 1
    with pytest.raises(ValueError):
        await takeover.begin(takeover.id, unchanged_since=row, expected_attempt=attempt)


async def test_an_abstract_underway_is_still_named_as_such(takeover):
    row, _ = await takeover.read()
    await takeover.change["attempt"]()
    await takeover.status("abstraction_in_progress")
    before = await takeover.read()
    for named in (
        {"unchanged_since": row},
        {"expected_attempt": row.processing_coverage.attempt},
    ):
        with pytest.raises(AbstractionUnderwayError):
            await takeover.begin(takeover.id, spare_abstraction=True, **named)
        with pytest.raises(ProcessingOvertakenError):
            await takeover.begin(takeover.id, **named)
    assert await takeover.read() == before


async def test_a_takeover_that_names_nothing_is_as_before(takeover):
    attempt = (await takeover.read())[0].processing_coverage.attempt
    await takeover.change["rebuild_outstanding"]()
    assert await takeover.begin(takeover.id) == attempt + 1
    assert await takeover.begin(takeover.id, spare_abstraction=True) == attempt + 2
    await takeover.status("abstraction_in_progress")
    with pytest.raises(AbstractionUnderwayError):
        await takeover.begin(takeover.id, spare_abstraction=True)


# --- The reprojection command -------------------------------------------------


def _reproject(vault):
    """The command, run in the older server's process."""
    service = vault.older
    services = SimpleNamespace(
        config=service._config,
        graph_store=service._store,
        ingestion_service=service,
        content_store=service._content_store,
    )
    return reproject_active_documents.reproject_vault_with_services(
        service._config.vault.id,
        services,
        execute=True,
        allow_hash_drift=False,
        source_types=frozenset({"markdown"}),
    )


async def test_a_reprojection_overtaken_after_it_read_the_source_changes_nothing(
    vault, monkeypatch, capfd
):
    seam = Seam(monkeypatch, reproject_active_documents, "_run_inspected_projection", after=True)
    async with seam.holding(_reproject(vault)) as held:
        _upgrade(vault, vault.newer)
        await vault.newer.recompute_pipeline(vault.id, reprocessing_decision=REASON)
        await _assert_newer_work_served(vault)
        before = await _row(vault)
    assert await held == (0, 0, 1)
    assert await _row(vault) == before
    await _assert_newer_work_served(vault)
    assert "ProcessingOvertakenError" in capfd.readouterr().err


async def test_a_reprojection_leaves_work_admitted_after_its_listing_to_finish(vault, monkeypatch):
    seam = Seam(monkeypatch, vault.older._store, "list_all_documents", after=True)
    async with seam.holding(_reproject(vault)) as held:
        _upgrade(vault, vault.newer)
        running = Seam(monkeypatch, vault.newer, "_stage2_indexing")
        await vault.newer.recompute_pipeline(vault.id, reprocessing_decision=REASON)
        await _reached(running)
        before = await _row(vault)
    result, after = await held, await _row(vault)
    running.release.set()
    assert (result, after) == ((0, 0, 1), before)
    await _assert_newer_work_served(vault)


async def test_a_reprojection_does_not_read_a_source_the_document_has_left(vault, monkeypatch):
    seam = Seam(monkeypatch, vault.older._store, "list_all_documents", after=True)
    async with seam.holding(_reproject(vault)) as held:
        left = (await _row(vault)).source_path
        (vault.scratch.parent / "sources" / "moved.md").write_text(TEXT)
        await vault.newer.ingest(
            IngestRequest(
                source="moved.md",
                source_type=SourceType.MARKDOWN,
                force=True,
                document_id=vault.id,
            )
        )
        await _settled(vault, vault.newer)
        moved = (await _row(vault)).source_path
        assert moved != left
        _upgrade(vault, vault.newer)
        await vault.newer.recompute_pipeline(vault.id, reprocessing_decision=REASON)
        await _assert_newer_work_served(vault)
    assert await held == (0, 0, 1)
    await _assert_newer_work_served(vault)
    assert (await _row(vault)).source_path == moved


# --- The passage reindex command ----------------------------------------------

ADVICE = "Run this again once"


async def _reindex(vault, *, reason=None, reading=None):
    """The command, run in the older server's process.

    ``reading`` runs once a document's row and passages have been read.
    """
    service = vault.older

    async def configuration_for(doc):
        if reading is not None:
            await reading(doc)
        return await service.passage_configuration(doc)

    return await reindex_with_services(
        graph=service._store,
        store=service._content_store,
        embedder=service._embedding,
        configuration_for=configuration_for,
        execute=True,
        batch_size=8,
        reprocessing_decision=reason,
    )


async def _rebuild_elsewhere(vault):
    _upgrade(vault, vault.newer)
    await vault.newer.recompute_pipeline(vault.id, reprocessing_decision=REASON)


async def _archive(vault):
    service = vault.newer
    lifecycle = LifecycleService(
        service._store, service._locks, service._config, service._content_store
    )
    await lifecycle._set_lifecycle(vault.id, SetLifecycleRequest(action="archive"))


async def _passage_states(vault):
    chunks = await vault.newer._content_store.get_all_chunks(vault.id)
    return {c.lifecycle_status for c in chunks}


def _assert_skipped(vault, capfd, *words):
    out = capfd.readouterr().out
    [line] = [line for line in out.splitlines() if "skipped: " in line]
    assert vault.id in line and all(word in line for word in words), line
    assert "1 skipped" in out and ADVICE in out and "recompute_pipeline" in out


@pytest.mark.parametrize("reason", [OTHER_REASON, None], ids=["with_reason", "without_reason"])
async def test_a_reindex_keeps_passages_replaced_after_it_read(vault, capfd, reason):
    async def replaced(_doc):
        await _rebuild_elsewhere(vault)
        await _assert_newer_work_served(vault)

    assert await _reindex(vault, reason=reason, reading=replaced) == 0
    _assert_skipped(vault, capfd)
    await _assert_newer_work_served(vault)


@pytest.mark.parametrize("point", ["after_the_read", "after_the_takeover"])
async def test_a_reindex_does_not_undo_an_archive(vault, monkeypatch, capfd, point):
    attempt = (await _row(vault)).processing_coverage.attempt
    if point == "after_the_read":
        await _reindex(vault, reason=REASON, reading=lambda _doc: _archive(vault))
    else:
        seam = Seam(monkeypatch, vault.older._content_store, "publish_processing")
        async with seam.holding(_reindex(vault, reason=REASON)):
            await _archive(vault)
        # Taken over before the archive, which the publish then found.
        attempt += 1
    row = await _row(vault)
    assert (row.lifecycle_status, await _passage_states(vault)) == ("archived", {"archived"})
    assert row.processing_coverage.attempt == attempt
    _assert_skipped(vault, capfd)


async def test_a_reindex_does_not_displace_a_rebuild_that_has_not_published(
    vault, monkeypatch, capfd
):
    running = Seam(monkeypatch, vault.newer, "_stage2_indexing")
    await _rebuild_elsewhere(vault)
    await _reached(running)
    before = await _row(vault)
    await _reindex(vault, reason=OTHER_REASON)
    after = await _row(vault)
    running.release.set()
    assert after == before
    _assert_skipped(vault, capfd, "a rebuild", "is outstanding")
    await _assert_newer_work_served(vault)


async def test_a_rebuild_admitted_before_the_reindex_read_is_not_undone(vault, monkeypatch, capfd):
    """The command reads the row, then passages the rebuild has replaced since."""
    running = Seam(monkeypatch, vault.newer, "_stage2_indexing")
    await _rebuild_elsewhere(vault)
    await _reached(running)
    reads = []
    seam = Seam(
        monkeypatch,
        vault.older._content_store,
        "get_all_chunks",
        # The first read is the plan's.
        when=lambda document_id: reads.append(document_id) or len(reads) == 2,
        after=True,
    )
    async with seam.holding(_reindex(vault, reason=OTHER_REASON)):
        running.release.set()
        await _assert_newer_work_served(vault)
    _assert_skipped(vault, capfd)
    await _assert_newer_work_served(vault)


async def test_a_failed_rebuild_is_left_for_recompute(vault, capfd):
    await vault.store.update_document(
        vault.id,
        {"pipeline_status": "failed", "pipeline_error": "the disk was full"},
        processing_stage="indexing",
        advance_processing_attempt=False,
    )
    before = await _row(vault)
    await _reindex(vault, reason=REASON)
    assert await _row(vault) == before
    _assert_skipped(vault, capfd, "a rebuild", "is outstanding")


async def test_a_document_changed_after_planning_is_reindexed_as_it_is_now(
    vault, monkeypatch, capfd
):
    seam = Seam(monkeypatch, vault.older._store, "list_all_documents", after=True)
    async with seam.holding(_reindex(vault)) as held:
        await _rebuild_elsewhere(vault)
        await _assert_newer_work_served(vault)
    assert await held == 0
    out = capfd.readouterr().out
    assert "0 skipped" in out and ADVICE not in out
    await _assert_newer_work_served(vault)


async def test_skipped_documents_are_named_and_the_rest_are_done(vault, capfd):
    service = vault.older
    (vault.scratch.parent / "sources" / "other.md").write_text("# Other\n\nCelestine text.\n")
    other = await service.ingest(IngestRequest(source="other.md", source_type=SourceType.MARKDOWN))
    await await_pipeline_idle(vault.store, other.document.id, service=service)

    async def replaced(doc):
        if doc.id == vault.id:
            await _rebuild_elsewhere(vault)
            await _assert_newer_work_served(vault)

    attempt = other.document.processing_coverage.attempt
    assert await _reindex(vault, reason=OTHER_REASON, reading=replaced) == 0
    _assert_skipped(vault, capfd)
    done = await vault.store.get_document(other.document.id)
    assert done.processing_coverage.projection.generation > attempt
    await _assert_newer_work_served(vault)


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

"""Work already under way is not taken over by a script or another process.

The passage scripts replace what a pending or running abstract reads, and
``recompute_abstract`` in one process could start over another's rebuild. Each
decides and takes the document in one write.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from sage.adapters.interfaces import AbstractionUnderwayError
from sage.adapters.stubs import StubContentStore
from sage.api.errors import (
    ReabstractDocumentAlreadyInFlightError,
    ReabstractRequiresRecomputeError,
)
from sage.models.enums import PipelineStatus, SourceType
from sage.services.ingestion import IngestionService
from scripts.reindex_chunks_with_heading_context import reindex_with_services
from scripts.reproject_active_documents import reproject_vault_with_services
from tests.helpers.writer_schedules import Seam
from tests.sage.test_embedding_resend import _idle, _queue
from tests.sage.test_embedding_resend import shipped as _shipped
from tests.sage.test_embedding_resend import vault as _shared_vault
from tests.sage.test_processing_resume import _document, _when_generating

pytestmark = pytest.mark.asyncio

vault = _shared_vault
shipped = _shipped

COMPLETE = PipelineStatus.ABSTRACTION_COMPLETE
OTHER = b"# Other\n\nOther body.\n"
UNDERWAY = ["indexing_complete", "abstraction_in_progress"]


async def _reindex(vault):
    await reindex_with_services(
        graph=vault.graph_store,
        store=vault.store,
        embedder=vault.embedder,
        configuration_for=vault.ingestion.passage_configuration,
        execute=True,
        batch_size=8,
        # Without a reason, passages already current are not written at all.
        reprocessing_decision="rewrite the passages",
    )


async def _reproject(vault):
    services = SimpleNamespace(
        config=vault.config,
        graph_store=vault.graph_store,
        ingestion_service=vault.ingestion,
        content_store=vault.store,
    )
    return await reproject_vault_with_services(
        vault.config.vault.id,
        services,
        execute=True,
        allow_hash_drift=False,
        source_types=frozenset({"markdown"}),
    )


SCRIPTS = {"reindex": _reindex, "reproject": _reproject}


@pytest.fixture(params=list(SCRIPTS))
def script(request):
    return request.param


async def _set_status(vault, document_id, status):
    return await vault.graph_store.update_document(
        document_id, {"pipeline_status": status}, advance_version=False
    )


def _before_takeover(vault, monkeypatch, document_id, action):
    """Run ``action`` once, just before the document's attempt is opened."""
    begin, done = vault.store.begin_processing_attempt, []

    async def beginning(target, **kwargs):
        if target == document_id and not done:
            done.append(await action())
        return await begin(target, **kwargs)

    monkeypatch.setattr(vault.store, "begin_processing_attempt", beginning)
    return done


# --- The passage scripts -----------------------------------------------------


async def test_a_running_abstract_survives_a_script(vault, script, capfd):
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold(call):
        if call == 1:
            entered.set()
            await release.wait()

    _when_generating(vault, hold)
    document_id = await _queue(vault)
    await asyncio.wait_for(entered.wait(), 10)
    running = await _document(vault, document_id)
    assert running.pipeline_status == PipelineStatus.ABSTRACTION_IN_PROGRESS
    await SCRIPTS[script](vault)
    assert await _document(vault, document_id) == running
    out, err = capfd.readouterr()
    assert any(document_id in line and "abstract" in line for line in (out + err).splitlines())
    release.set()
    done = await _idle(vault, document_id)
    assert done.pipeline_status == COMPLETE and done.semantic_abstract
    assert vault.abstraction.calls == 1


@pytest.mark.parametrize("status", UNDERWAY)
async def test_a_script_passes_over_the_document_and_does_the_rest(vault, script, status, capfd):
    held = await vault.ingest("a.md", b"# Guide\n\nBody.\n", SourceType.MARKDOWN)
    other = await vault.ingest("b.md", OTHER, SourceType.MARKDOWN)
    before = await _set_status(vault, held, status)
    vault.store.writes = 0
    result = await SCRIPTS[script](vault)
    assert await _document(vault, held) == before
    assert vault.store.writes == 1, "only the other document is rewritten"
    assert (await _document(vault, other)).pipeline_status == COMPLETE
    if script == "reproject":
        assert result == (1, 0, 1)
    else:
        assert "1 skipped" in capfd.readouterr().out


@pytest.mark.parametrize("status", UNDERWAY)
async def test_an_abstract_started_after_the_document_was_read(vault, script, status, monkeypatch):
    document_id = await vault.ingest("a.md", OTHER, SourceType.MARKDOWN)
    vault.store.writes = 0
    started = _before_takeover(
        vault, monkeypatch, document_id, lambda: _set_status(vault, document_id, status)
    )
    await SCRIPTS[script](vault)
    assert await _document(vault, document_id) == started[0]
    assert vault.store.writes == 0


async def test_reprojection_restores_the_status_the_document_reached(vault, monkeypatch):
    """The abstract finished after the documents were listed."""
    document_id = await vault.ingest("a.md", OTHER, SourceType.MARKDOWN)
    await _set_status(vault, document_id, "abstraction_in_progress")
    seam = Seam(monkeypatch, vault.graph_store, "list_all_documents", after=True)
    async with seam.holding(_reproject(vault)) as held:
        await _set_status(vault, document_id, "abstraction_complete")
    assert await held == (1, 0, 0)
    assert (await _document(vault, document_id)).pipeline_status == COMPLETE


async def test_reprojection_does_not_restore_over_newer_work(vault, monkeypatch):
    document_id = await vault.ingest("a.md", OTHER, SourceType.MARKDOWN)
    stage2, newer = vault.ingestion._stage2_indexing, []

    async def then_newer(*args, **kwargs):
        await stage2(*args, **kwargs)
        newer.append(
            await vault.graph_store.update_document(
                document_id,
                {"pipeline_status": "abstraction_in_progress"},
                advance_version=False,
                processing_stage="abstraction",
            )
        )

    monkeypatch.setattr(vault.ingestion, "_stage2_indexing", then_newer)
    assert await _reproject(vault) == (0, 0, 1)
    assert await _document(vault, document_id) == newer[0]


class _Record:
    """One document held in memory, for the store that keeps no attempts itself."""

    def __init__(self, doc):
        self.doc = doc

    async def get_document(self, _document_id):
        return self.doc

    async def update_document(self, _document_id, updates, **_kwargs):
        self.doc = self.doc.model_copy(update=updates)
        return self.doc


@pytest.mark.parametrize("backend", ["postgres", "stub"])
async def test_a_refused_attempt_changes_nothing(vault, backend):
    document_id = await vault.ingest("a.md", OTHER, SourceType.MARKDOWN)
    store = vault.store
    if backend == "stub":
        vault.graph_store = _Record(await _document(vault, document_id))
        store = StubContentStore()
        store.bind_processing_store(vault.graph_store)
    for status in UNDERWAY:
        before = await _set_status(vault, document_id, status)
        with pytest.raises(AbstractionUnderwayError):
            await store.begin_processing_attempt(document_id, spare_abstraction=True)
        assert await _document(vault, document_id) == before
    attempt = before.processing_coverage.attempt
    assert await store.begin_processing_attempt(document_id) == attempt + 1
    await _set_status(vault, document_id, "abstraction_complete")
    assert await store.begin_processing_attempt(document_id, spare_abstraction=True) == attempt + 2


# --- Recomputing the abstract across processes -------------------------------


def _second_service(vault):
    first = vault.ingestion
    return IngestionService(
        graph_store=first._store,
        lock_manager=first._locks,
        content_store=vault.store,
        embedding_provider=vault.embedder,
        abstraction_provider=vault.abstraction,
        config=vault.config,
        source_adapters=first._adapters,
    )


def _before_admission(vault, monkeypatch, action):
    """Run ``action`` between the check and the write that starts the abstract."""
    stamp, calls = vault.ingestion._stamp_pipeline_status, []

    async def stamping(document_id, status, *args, **kwargs):
        if status == PipelineStatus.ABSTRACTION_IN_PROGRESS and "expected_attempt" not in kwargs:
            calls.append(await action(len(calls)))
        return await stamp(document_id, status, *args, **kwargs)

    monkeypatch.setattr(vault.ingestion, "_stamp_pipeline_status", stamping)
    return calls


async def test_a_rebuild_another_service_starts_is_not_taken_over(vault, monkeypatch):
    document_id = await _queue(vault)
    await _idle(vault, document_id)
    second = _second_service(vault)
    vault.embedder.embedded.clear()
    held = asyncio.Event()

    async def hold():
        held.set()
        await asyncio.Future()

    async def rebuild(call):
        if call:
            return None
        vault.embedder.during_embed = hold
        # A reason is needed for the rebuild to send inputs already embedded.
        await second.recompute_pipeline(document_id, reprocessing_decision="rebuild")
        return await _document(vault, document_id)

    calls = _before_admission(vault, monkeypatch, rebuild)
    try:
        with pytest.raises(ReabstractRequiresRecomputeError):
            await vault.ingestion.reabstract(document_id)
        assert len(calls) == 1
        assert await vault.graph_store.get_processing_stage(document_id) == "indexing"
        assert document_id not in vault.ingestion._inflight
        assert document_id in second._inflight
    finally:
        vault.embedder.during_embed = None
        await second.stop_worker()


@pytest.mark.parametrize("changes", [1, 2, 3])
async def test_a_document_that_keeps_changing_is_checked_three_times(vault, monkeypatch, changes):
    document_id = await _queue(vault)
    await _idle(vault, document_id)

    async def change(call):
        if call < changes:
            await vault.store.begin_processing_attempt(document_id)

    calls = _before_admission(vault, monkeypatch, change)
    if changes < 3:
        await vault.ingestion.reabstract(document_id)
        assert (await _idle(vault, document_id)).pipeline_status == COMPLETE
        assert len(calls) == changes + 1 and vault.abstraction.calls == 2
        return
    before = await _document(vault, document_id)
    with pytest.raises(ReabstractDocumentAlreadyInFlightError):
        await vault.ingestion.reabstract(document_id)
    after = await _document(vault, document_id)
    assert len(calls) == 3 and vault.abstraction.calls == 1
    assert after.pipeline_status == before.pipeline_status == COMPLETE
    assert document_id not in vault.ingestion._inflight


async def test_a_status_change_alone_is_checked_again(vault, monkeypatch):
    document_id = await _queue(vault)
    await _idle(vault, document_id)

    async def change(call):
        if not call:
            await _set_status(vault, document_id, "abstraction_interrupted")

    calls = _before_admission(vault, monkeypatch, change)
    await vault.ingestion.reabstract(document_id)
    assert (await _idle(vault, document_id)).pipeline_status == COMPLETE
    assert len(calls) == 2

"""An embedding input whose vector was lost is sent again by the next run.

An input is debited before the embedder is called, so an interruption can spend
it without storing its vector. A later processing run may send it once more, and
is charged for it from the same allowance (CAS-ADR-059).
"""

from __future__ import annotations

import asyncio
import hashlib

import pytest

from sage.adapters.stubs import StubContentStore
from sage.models.enums import PipelineStatus, SourceType
from sage.models.schemas import IngestRequest, UpdateMetadataRequest
from sage.services.metadata import MetadataService
from sage.services.selective_embedding import reindex_passages
from sage.source_adapters.audio_video_adapter import AudioAdapter
from tests.helpers.pipeline_wait import TERMINAL_PIPELINE_STATES, await_pipeline_idle
from tests.sage.test_text_before_first_heading_migration import vault as _shared_vault

pytestmark = pytest.mark.asyncio

vault = _shared_vault

BODY = b"# Guide\n\nGuide body.\n\n## Part\n\nPart saffron.\n"
TITLE_GAP = "document_title_not_embedded"
UNCERTAIN = "embedding_prior_uncertain_work"


@pytest.fixture(autouse=True)
async def shipped(vault, monkeypatch):
    async def no_backoff(_seconds):
        return None

    vault.ship_adapters()
    monkeypatch.setattr(vault.ingestion, "_sleep_for_backoff", no_backoff)
    yield
    # A call a failing test left held would otherwise outlive the store.
    await vault.ingestion.stop_worker()


async def _queue(vault, body=BODY, *, inline=False):
    (vault.root / "sources" / "a.md").write_bytes(body)
    request = IngestRequest(source="a.md", source_type=SourceType.MARKDOWN)
    return (await vault.ingestion.ingest(request, wait_for_pipeline=inline)).document.id


async def _idle(vault, document_id):
    accept = TERMINAL_PIPELINE_STATES | {"abstraction_interrupted"}
    return await await_pipeline_idle(
        vault.graph_store, document_id, service=vault.ingestion, accept=accept
    )


async def _recompute(vault, document_id, reason=None):
    """Run the pipeline again and return the inputs it embedded."""
    vault.embedder.embedded.clear()
    await vault.ingestion.recompute_pipeline(document_id, reprocessing_decision=reason)
    await _idle(vault, document_id)
    return list(vault.embedder.embedded)


async def _vectors(vault, document_id):
    chunks = await vault.store.get_all_chunks(document_id)
    stored = await vault.store.read_embedding_vectors(document_id, list(range(len(chunks))))
    return len(stored), len(chunks)


async def _row(vault, sql, document_id):
    async with vault.store._pool.connection() as conn:
        return await (await conn.execute(sql, (document_id,))).fetchone()


async def _title_embedded(vault, document_id):
    row = await _row(
        vault,
        "SELECT embedding IS NOT NULL AND authored_embedding FROM document_surface "
        "WHERE document_id = %s",
        document_id,
    )
    return row[0]


async def _ledger(vault, document_id):
    return (
        await _row(vault, "SELECT embedding_accounting FROM documents WHERE id = %s", document_id)
    )[0]


async def _gaps(vault, document_id):
    doc = await vault.graph_store.get_document(document_id)
    return doc.processing_coverage.passage_embeddings.limitations


async def _retitle(vault, document_id, title):
    service = MetadataService(vault.graph_store, vault.ingestion._locks, vault.config, vault.store)
    await service._update_metadata(document_id, UpdateMetadataRequest(title=title))


def _limit(vault, **selection):
    vault.config.adapter_defaults = {"markdown": {"discovery_selection": selection}}


def _fail_on(vault, wanted, error=ConnectionError("embedder unavailable")):
    """Fail the first embedder call that carries ``wanted``."""

    async def during():
        if any(wanted in text for text in vault.embedder.embedded):
            vault.embedder.during_embed = None
            raise error

    vault.embedder.during_embed = during


# --- The ledger --------------------------------------------------------------


@pytest.fixture(params=["postgres", "stub"])
async def ledger(request, vault):
    """An admission bound to one document, over either store."""
    document_id = await vault.ingest("a.md", BODY, SourceType.MARKDOWN)
    await _idle(vault, document_id)
    package = await vault.store.read_abstraction_evidence(document_id)
    identity = package.identity.processing_identity()
    store = vault.store
    if request.param == "stub":
        store = StubContentStore()
        store.bind_processing_store(vault.graph_store)
        store._processing_delegate = None
    else:
        async with store._pool.connection() as conn:
            await conn.execute(
                "UPDATE documents SET embedding_accounting = NULL WHERE id = %s", (document_id,)
            )

    class Ledger:
        async def run(self):
            """Begin the next processing run."""
            self.attempt = await vault.store.begin_processing_attempt(document_id)
            return self.attempt

        async def admit(self, text, tokens=1, *, attempt=None, **limits):
            limits = {"max_inputs": 4, "max_tokens": 10, **limits}
            return await store.admit_embedding(
                document_id, attempt or self.attempt, identity, text, tokens, **limits
            )

        async def legacy(self, inputs, tokens):
            """Replace the ledger by one written before sends were recorded."""
            from sage.models.coverage import canonical_configuration_hash

            old = {
                "identity": canonical_configuration_hash(identity.model_dump(mode="json")),
                "source": identity.source_hash,
                "inputs": {hashlib.sha256(k.encode()).hexdigest(): v for k, v in inputs.items()},
                "tokens": tokens,
                "max_inputs": 4,
                "max_tokens": 10,
                "authorization": None,
            }
            if store is not vault.store:
                store._embedding_accounting[document_id] = old
                return
            from psycopg.types.json import Jsonb

            async with store._pool.connection() as conn:
                await conn.execute(
                    "UPDATE documents SET embedding_accounting = %s WHERE id = %s",
                    (Jsonb(old), document_id),
                )

        async def read(self):
            if store is not vault.store:
                return store._embedding_accounting[document_id]
            return await _ledger(vault, document_id)

    bound = Ledger()
    await bound.run()
    return bound


async def test_an_input_is_sent_once_in_a_run_and_again_in_the_next(ledger):
    assert await ledger.admit("a", 3) == "admitted"
    assert await ledger.admit("a", 3) == "consumed"
    first = ledger.attempt
    await ledger.run()
    assert await ledger.admit("a", 3, attempt=first) == "stale"
    assert await ledger.admit("a", 3) == "admitted"
    assert await ledger.admit("a", 3) == "consumed"
    stored = await ledger.read()
    assert stored["tokens"] == sum(stored["inputs"].values()) == 6


async def test_sending_again_stays_within_the_token_limit(ledger):
    assert await ledger.admit("a", 6) == "admitted"
    await ledger.run()
    assert await ledger.admit("a", 6) == "limited"
    assert await ledger.admit("b", 4) == "admitted"
    await ledger.run()
    assert await ledger.admit("b", 1) == "limited"


async def test_sending_again_stays_within_the_input_limit(ledger):
    for _ in range(4):
        assert await ledger.admit("a", 0) == "admitted"
        await ledger.run()
    assert await ledger.admit("a", 0) == "limited"
    assert await ledger.admit("b", 0) == "limited"


async def test_a_reserve_is_kept_from_one_caller_and_not_another(ledger):
    kept = {"reserved_inputs": 1, "reserved_tokens": 2}
    assert await ledger.admit("a", 9, **kept) == "limited"
    assert await ledger.admit("a", 8, **kept) == "admitted"
    assert await ledger.admit("b", 1, **kept) == "limited"
    assert await ledger.admit("b", 1) == "admitted"
    assert await ledger.admit("c", 0) == "admitted"
    assert await ledger.admit("d", 0, **kept) == "limited"
    assert await ledger.admit("d", 0) == "admitted"


async def test_a_ledger_from_before_sends_were_recorded_counts_each_input_once(ledger):
    await ledger.legacy({"a": 2, "b": 2, "c": 2}, 6)
    assert await ledger.admit("a", 2) == "admitted"
    assert await ledger.admit("a", 2) == "consumed"
    assert await ledger.admit("d", 0) == "limited", "four of four inputs were sent"
    stored = await ledger.read()
    assert stored["tokens"] == sum(stored["inputs"].values()) == 8
    assert len(stored["inputs"]) == 3


# --- Healing -----------------------------------------------------------------


async def test_a_restart_during_embedding_loses_no_vectors(vault):
    entered = asyncio.Event()

    async def held():
        if any("Part saffron" in text for text in vault.embedder.embedded):
            entered.set()
            await asyncio.Future()

    vault.embedder.during_embed = held
    document_id = await _queue(vault)
    await asyncio.wait_for(entered.wait(), 10)
    await vault.ingestion.stop_worker()
    assert await _vectors(vault, document_id) == (0, 2), "control: the restart lost the vectors"
    vault.embedder.during_embed = None
    await vault.ingestion.recover_incomplete_documents()
    await _idle(vault, document_id)
    assert await _vectors(vault, document_id) == (2, 2)
    assert UNCERTAIN not in await _gaps(vault, document_id)


async def test_a_title_edit_during_embedding_loses_no_vectors(vault):
    async def during():
        if not any("Part saffron" in text for text in vault.embedder.embedded):
            return
        vault.embedder.during_embed = None
        [doc] = await vault.graph_store.list_all_documents()
        await _retitle(vault, doc.id, "Beta")

    vault.embedder.during_embed = during
    document_id = await _queue(vault)
    await _idle(vault, document_id)
    assert vault.embedder.during_embed is None, "control: the edit must land during the call"
    await vault.ingestion.recover_incomplete_documents()
    await _idle(vault, document_id)
    assert await _vectors(vault, document_id) == (2, 2)
    assert await _title_embedded(vault, document_id)


async def test_one_embedder_failure_is_healed_by_a_recompute(vault):
    _fail_on(vault, "Part saffron")
    document_id = await _queue(vault)
    doc = await _idle(vault, document_id)
    assert doc.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE
    assert await _vectors(vault, document_id) == (0, 2), "control: the failure lost the vectors"
    assert UNCERTAIN in await _gaps(vault, document_id)
    before = await _ledger(vault, document_id)
    assert len(await _recompute(vault, document_id)) == 2
    assert await _vectors(vault, document_id) == (2, 2)
    coverage = (await vault.graph_store.get_document(document_id)).processing_coverage
    assert coverage.passage_embeddings.scope == "complete"
    assert coverage.passage_embeddings.limitations == []
    after = await _ledger(vault, document_id)
    assert after["inputs"].keys() == before["inputs"].keys()
    assert after["tokens"] == sum(after["inputs"].values()) > before["tokens"]
    assert await _recompute(vault, document_id) == []


async def test_a_spent_allowance_is_healed_only_with_a_reason(vault):
    document_id = await _queue(vault)
    await _idle(vault, document_id)
    async with vault.store._pool.connection() as conn:
        await conn.execute(
            "UPDATE chunks SET embedding = NULL WHERE document_id = %s AND chunk_index = 1",
            (document_id,),
        )
        await conn.execute(
            "UPDATE documents SET embedding_accounting = jsonb_set(embedding_accounting, "
            "'{tokens}', embedding_accounting->'max_tokens') WHERE id = %s",
            (document_id,),
        )
    assert await _recompute(vault, document_id) == []
    assert await _vectors(vault, document_id) == (1, 2)
    assert "embedding_limited" in await _gaps(vault, document_id)
    [sent] = await _recompute(vault, document_id, "restore the lost vectors")
    assert "Part saffron" in sent
    assert await _vectors(vault, document_id) == (2, 2)


async def test_control_an_unchanged_recompute_embeds_nothing(vault):
    document_id = await _queue(vault)
    await _idle(vault, document_id)
    assert await _recompute(vault, document_id) == []
    assert await _recompute(vault, document_id, "a reason sends nothing that is present") == []


# --- The title ---------------------------------------------------------------


async def test_restoring_a_title_restores_its_vector(vault):
    document_id = await _queue(vault)
    original = (await _idle(vault, document_id)).title
    await _retitle(vault, document_id, "Beta")
    await _retitle(vault, document_id, original)
    assert not await _title_embedded(vault, document_id), "control: the edit set the vector aside"
    assert len(await _recompute(vault, document_id)) == 1
    assert await _title_embedded(vault, document_id)


async def test_passages_cannot_take_the_whole_allowance_from_the_title(vault):
    _limit(vault, max_excerpts=1)
    document_id = await _queue(vault)
    await _idle(vault, document_id)
    assert await _title_embedded(vault, document_id)
    assert await _vectors(vault, document_id) == (0, 2)
    gaps = await _gaps(vault, document_id)
    assert "embedding_limited" in gaps and TITLE_GAP not in gaps


async def test_passages_leave_room_for_a_later_title(vault):
    _limit(vault, max_excerpts=64)
    body = b"".join(b"# S%d\n\nBody %d.\n\n" % (i, i) for i in range(70))
    document_id = await _queue(vault, body)
    await _idle(vault, document_id)
    assert (await _vectors(vault, document_id))[0] == 61, "the title and two reserved inputs"
    await _retitle(vault, document_id, "Beta")
    assert len(await _recompute(vault, document_id)) == 1
    assert await _title_embedded(vault, document_id)


@pytest.mark.parametrize("cause", ["spent", "failed", "too-long"])
async def test_a_title_without_a_vector_is_reported(vault, monkeypatch, cause):
    if cause == "failed":
        vault.config.abstraction.max_attempts = 1
        _fail_on(vault, "")
    elif cause == "too-long":
        monkeypatch.setattr(
            vault.embedder,
            "count_tokens",
            lambda text: 10**6 if text.startswith("Guide") and "body" not in text else 5,
        )
    document_id = await _queue(vault, inline=cause == "failed")
    if cause == "spent":
        await _idle(vault, document_id)
        assert TITLE_GAP not in await _gaps(vault, document_id)
        await _retitle(vault, document_id, "Beta")
        async with vault.store._pool.connection() as conn:
            await conn.execute(
                "UPDATE documents SET embedding_accounting = jsonb_set(embedding_accounting, "
                "'{tokens}', embedding_accounting->'max_tokens') WHERE id = %s",
                (document_id,),
            )
        assert await _recompute(vault, document_id) == []
    else:
        await _idle(vault, document_id)
    assert not await _title_embedded(vault, document_id)
    gaps = await _gaps(vault, document_id)
    assert TITLE_GAP in gaps
    assert ("embedding_failed" in gaps) is (cause == "failed")


async def test_reindexing_passages_keeps_the_title_gap(vault):
    _fail_on(vault, "")
    document_id = await _queue(vault)
    doc = await _idle(vault, document_id)
    assert await _gaps(vault, document_id) == [TITLE_GAP], "control: only the title is missing"
    chunks = await vault.store.get_all_chunks(document_id)
    await reindex_passages(
        vault.store, vault.embedder, doc, chunks, configuration={}, decision="a reason"
    )
    assert TITLE_GAP in await _gaps(vault, document_id)


async def test_a_title_changed_while_passages_embed_gets_its_vector(vault):
    """The record can change before the edit reaches the index and stops the run."""

    async def during():
        if any("Part saffron" in text for text in vault.embedder.embedded):
            vault.embedder.during_embed = None
            [doc] = await vault.graph_store.list_all_documents()
            await vault.graph_store.update_document(doc.id, {"title": "Beta"})

    vault.embedder.during_embed = during
    document_id = await _queue(vault)
    await _idle(vault, document_id)
    assert vault.embedder.during_embed is None, "control: the edit must land during the call"
    matchable = await _row(
        vault, "SELECT matchable FROM document_surface WHERE document_id = %s", document_id
    )
    assert matchable == ("Beta",)
    assert await _title_embedded(vault, document_id)


async def test_a_failed_title_call_still_embeds_the_passages(vault):
    _fail_on(vault, "")
    document_id = await _queue(vault)
    doc = await _idle(vault, document_id)
    assert doc.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE
    assert await _vectors(vault, document_id) == (2, 2)
    assert await _gaps(vault, document_id) == [TITLE_GAP]
    assert len(await _recompute(vault, document_id)) == 1
    assert await _title_embedded(vault, document_id)
    assert await _gaps(vault, document_id) == []


async def test_a_failed_run_reports_the_missing_title_too(vault):
    async def unavailable():
        raise ConnectionError("embedder unavailable")

    vault.embedder.during_embed = unavailable
    document_id = await _queue(vault, inline=True)
    doc = await _idle(vault, document_id)
    assert doc.pipeline_status == PipelineStatus.FAILED
    assert {TITLE_GAP, "embedding_failed"} <= set(await _gaps(vault, document_id))


async def test_a_restart_during_the_title_call_resumes_indexing(vault):
    entered = asyncio.Event()

    async def held():
        entered.set()
        await asyncio.Future()

    vault.embedder.during_embed = held
    document_id = await _queue(vault)
    await asyncio.wait_for(entered.wait(), 10)
    assert len(vault.embedder.embedded) == 1, "control: the title is embedded first"
    await vault.ingestion.stop_worker()
    assert await vault.graph_store.get_processing_stage(document_id) == "indexing"
    vault.embedder.during_embed = None
    await vault.ingestion.recover_incomplete_documents()
    await _idle(vault, document_id)
    assert await _title_embedded(vault, document_id)
    assert await _vectors(vault, document_id) == (2, 2)


async def test_a_passage_that_reads_as_the_title_shares_its_vector(vault):
    document_id = await _queue(vault, b"a")
    await _idle(vault, document_id)
    assert vault.embedder.embedded == ["a"]
    assert await _vectors(vault, document_id) == (1, 1)
    assert await _title_embedded(vault, document_id)
    assert await _gaps(vault, document_id) == []


# --- Recordings --------------------------------------------------------------


async def _recording(vault):
    from tests.helpers import media_fixtures as fx

    vault.ingestion._adapters[SourceType.AUDIO] = AudioAdapter()
    (vault.root / "sources" / "harbour.wav").write_bytes(fx.wav())
    result = await vault.ingestion.ingest(
        IngestRequest(source="harbour.wav", source_type=SourceType.AUDIO), wait_for_pipeline=False
    )
    await _idle(vault, result.document.id)
    return result.document.id


async def test_an_unchanged_recording_is_recomputed_without_a_call(vault):
    document_id = await _recording(vault)
    assert await _title_embedded(vault, document_id)
    assert await _recompute(vault, document_id) == []
    assert await _title_embedded(vault, document_id)
    assert await _recompute(vault, document_id, "a reason sends nothing that is present") == []
    assert await _title_embedded(vault, document_id)
    doc = await vault.graph_store.get_document(document_id)
    assert doc.indexed_at is not None
    assert doc.processing_coverage.passage_embeddings.limitations == ["media_recording"]


async def test_a_retitled_recording_embeds_its_new_title(vault):
    document_id = await _recording(vault)
    await _retitle(vault, document_id, "Harbour at dawn")
    assert await _recompute(vault, document_id) == ["Harbour at dawn"]
    assert await _title_embedded(vault, document_id)


async def test_a_title_edited_while_it_is_embedded_is_not_overwritten(vault):
    async def during():
        vault.embedder.during_embed = None
        [doc] = await vault.graph_store.list_all_documents()
        await _retitle(vault, doc.id, "Harbour at dusk")

    vault.embedder.during_embed = during
    document_id = await _recording(vault)
    assert vault.embedder.during_embed is None
    row = await _row(
        vault, "SELECT matchable FROM document_surface WHERE document_id = %s", document_id
    )
    assert row == ("Harbour at dusk",)
    assert await _title_embedded(vault, document_id)
    assert vault.embedder.embedded[-1] == "Harbour at dusk", "the vector is of the new title"


async def test_a_recording_reports_a_title_without_a_vector(vault):
    _fail_on(vault, "")
    document_id = await _recording(vault)
    assert not await _title_embedded(vault, document_id)
    coverage = (await vault.graph_store.get_document(document_id)).processing_coverage
    assert coverage.passage_embeddings.scope == "not_applicable"
    assert coverage.passage_embeddings.limitations == [TITLE_GAP, "media_recording"]


async def test_new_source_bytes_set_the_old_title_vector_aside(vault):
    """The vector of the replaced source is not taken as proof for the new one."""
    document_id = await _recording(vault)
    async with vault.store._pool.connection() as conn:
        await conn.execute(
            "UPDATE documents SET embedding_accounting = "
            "jsonb_set(embedding_accounting, '{source}', '\"sha256:other\"') WHERE id = %s",
            (document_id,),
        )
    assert len(await _recompute(vault, document_id)) == 1

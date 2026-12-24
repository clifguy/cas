"""Stopped processing continues from its stored checkpoint.

A title or tag edit replaces text a running job was about to publish, so the job
loses its attempt. The server that ran it admits the document again. Startup
recovery does the same for work a restart dropped.
"""

from __future__ import annotations

import asyncio

import pytest

from sage.adapters.stubs import StubGraphStore
from sage.models.enums import PipelineStatus, SourceType
from sage.models.schemas import IngestRequest
from tests.helpers.writer_schedules import Seam
from tests.sage.test_embedding_resend import (
    TITLE_GAP,
    _gaps,
    _idle,
    _queue,
    _retitle,
    _title_embedded,
    _vectors,
)
from tests.sage.test_embedding_resend import shipped as _shipped
from tests.sage.test_embedding_resend import vault as _shared_vault

pytestmark = pytest.mark.asyncio

vault = _shared_vault
shipped = _shipped

COMPLETE = PipelineStatus.ABSTRACTION_COMPLETE


@pytest.fixture(autouse=True)
def links(vault, monkeypatch, shipped):
    """Record each document whose mentions are linked."""
    linked = []

    async def link(document_id):
        linked.append(document_id)

    monkeypatch.setattr(vault.ingestion, "_infer_identifier_mention_edges", link)
    return linked


async def _document(vault, document_id):
    return await vault.graph_store.get_document(document_id)


async def _only(vault):
    [doc] = await vault.graph_store.list_all_documents()
    return doc


def _when_generating(vault, action):
    """Run ``action`` once, inside each abstract call it is given a turn in."""
    generate = vault.abstraction.generate_abstract

    async def generating(*args, **kwargs):
        result = await generate(*args, **kwargs)
        await action(vault.abstraction.calls)
        return result

    vault.abstraction.generate_abstract = generating


async def _hold_abstract(vault):
    """Queue a document and stop the server while its abstract is generated."""
    entered = asyncio.Event()

    async def hold(call):
        if call == 1:
            entered.set()
            await asyncio.Future()

    _when_generating(vault, hold)
    document_id = await _queue(vault)
    await asyncio.wait_for(entered.wait(), 10)
    await vault.ingestion.stop_worker()
    assert await vault.graph_store.get_processing_stage(document_id) == "abstraction"
    return document_id


async def _lose_a_vector(vault, document_id, limitation="embedding_failed"):
    async with vault.store._pool.connection() as conn:
        await conn.execute(
            "UPDATE chunks SET embedding = NULL WHERE document_id = %s AND chunk_index = 1",
            (document_id,),
        )
        await conn.execute(
            "UPDATE documents SET processing_coverage = jsonb_set(processing_coverage, "
            "'{passage_embeddings,limitations}', to_jsonb(%s::text[])) WHERE id = %s",
            ([limitation], document_id),
        )


# --- Startup recovery --------------------------------------------------------


async def test_a_run_resumed_after_indexing_links_mentions(vault, links):
    document_id = await _hold_abstract(vault)
    links.clear()
    assert await vault.ingestion.recover_incomplete_documents() == 1
    assert (await _idle(vault, document_id)).pipeline_status == COMPLETE
    assert links == [document_id]


async def test_recompute_abstract_links_nothing(vault, links):
    document_id = await _queue(vault)
    await _idle(vault, document_id)
    links.clear()
    await vault.ingestion.reabstract(document_id)
    await _idle(vault, document_id)
    assert vault.abstraction.calls == 2 and links == []


async def test_recovery_leaves_a_document_finished_after_it_was_listed(vault, monkeypatch):
    document_id = await _queue(vault)
    finished = await _idle(vault, document_id)
    listed = finished.model_copy(update={"pipeline_status": PipelineStatus.ABSTRACTION_IN_PROGRESS})

    async def stale_listing():
        return [listed]

    monkeypatch.setattr(vault.graph_store, "list_all_documents", stale_listing)
    assert await vault.ingestion.recover_incomplete_documents() == 0
    assert await _document(vault, document_id) == finished
    assert document_id not in vault.ingestion._inflight


@pytest.mark.parametrize("limitation", ["embedding_failed", "embedding_consumed", TITLE_GAP])
async def test_recovery_of_a_pending_abstract_restores_lost_vectors(vault, limitation):
    document_id = await _hold_abstract(vault)
    await _lose_a_vector(vault, document_id, limitation)
    vault.embedder.embedded.clear()
    assert await vault.ingestion.recover_incomplete_documents() == 1
    assert (await _idle(vault, document_id)).pipeline_status == COMPLETE
    assert await _vectors(vault, document_id) == (2, 2)
    assert len(vault.embedder.embedded) == 1


async def test_recovery_does_not_index_again_for_a_budget_limit(vault):
    document_id = await _hold_abstract(vault)
    await _lose_a_vector(vault, document_id, "embedding_limited")
    before = await _document(vault, document_id)
    assert await vault.ingestion.recover_incomplete_documents() == 1
    after = await _idle(vault, document_id)
    assert after.pipeline_status == COMPLETE
    assert after.projected_at == before.projected_at


@pytest.mark.parametrize("cause", ["adapter", "source"])
async def test_recovery_completes_the_abstract_when_vectors_cannot_be_restored(
    vault, monkeypatch, cause
):
    document_id = await _hold_abstract(vault)
    await _lose_a_vector(vault, document_id)
    before = await vault.store.get_all_chunks(document_id)
    if cause == "adapter":
        adapter = type(vault.ingestion.registered_adapters[SourceType.MARKDOWN])
        monkeypatch.setattr(adapter, "VERSION", "99.0.0")
    else:

        async def unreadable(*_args, **_kwargs):
            raise ConnectionError("source store unavailable")

        monkeypatch.setattr("sage.services.ingestion._run_inspected_projection", unreadable)
    # A restart before the work is reached leaves the same choice open.
    monkeypatch.setattr(vault.ingestion, "_enqueue_abstraction_job", lambda job: None)
    assert await vault.ingestion.recover_incomplete_documents() == 1
    vault.ingestion._inflight.clear()
    monkeypatch.undo()
    if cause == "adapter":
        monkeypatch.setattr(adapter, "VERSION", "99.0.0")
    else:
        monkeypatch.setattr("sage.services.ingestion._run_inspected_projection", unreadable)
    stages = []

    async def generating(_call):
        stages.append(await vault.graph_store.get_processing_stage(document_id))

    _when_generating(vault, generating)
    assert await vault.ingestion.recover_incomplete_documents() == 1
    after = await _idle(vault, document_id)
    assert (after.pipeline_status, after.pipeline_error) == (COMPLETE, None)
    assert after.semantic_abstract
    assert stages == ["abstraction"], "a retry must not index from a source it cannot read"
    assert await vault.store.get_all_chunks(document_id) == before


# --- An edit during processing -----------------------------------------------


@pytest.mark.parametrize("inline", [False, True], ids=["queued", "inline"])
@pytest.mark.parametrize("edits", [1, 2])
@pytest.mark.parametrize("stage", ["title", "passages", "abstract"])
async def test_an_edit_during_processing_is_resumed(vault, links, stage, edits, inline):
    left = list(range(edits))

    async def edit():
        if left:
            await _retitle(vault, (await _only(vault)).id, f"Edited {left.pop()}")

    async def embedding():
        passages = any("Part saffron" in text for text in vault.embedder.embedded)
        if passages == (stage == "passages"):
            await edit()

    async def generating(_call):
        await edit()

    if stage == "abstract":
        _when_generating(vault, generating)
    else:
        vault.embedder.during_embed = embedding
    document_id = await _queue(vault, inline=inline)
    doc = await _idle(vault, document_id)
    assert left == [], "control: every edit must land during processing"
    assert (doc.pipeline_status, doc.pipeline_error) == (COMPLETE, None)
    assert doc.title == "Edited 0" and doc.semantic_abstract
    assert await _vectors(vault, document_id) == (2, 2)
    assert await _gaps(vault, document_id) == []
    assert document_id in links
    # An edit after indexing does not repeat it, so the title waits for a recompute.
    assert await _title_embedded(vault, document_id) is (stage != "abstract")
    assert vault.abstraction.calls == (1 + edits if stage == "abstract" else 1)
    assert document_id not in vault.ingestion._inflight


async def test_edits_that_spend_the_abstract_allowance_end_as_failed(vault):
    async def edit(call):
        await _retitle(vault, (await _only(vault)).id, f"Edited {call}")

    _when_generating(vault, edit)
    document_id = await _queue(vault)
    doc = await _idle(vault, document_id)
    assert vault.abstraction.calls == 3
    assert doc.pipeline_status == PipelineStatus.FAILED
    assert "spent" in doc.pipeline_error and doc.semantic_abstract is None


async def test_a_resumed_document_reads_as_in_progress(vault):
    seen = []

    async def edit(call):
        doc = await _only(vault)
        seen.append(doc.pipeline_status)
        if call == 1:
            await _retitle(vault, doc.id, "Edited")

    _when_generating(vault, edit)
    await _idle(vault, await _queue(vault))
    assert seen == [PipelineStatus.ABSTRACTION_IN_PROGRESS] * 2


async def test_a_newer_run_is_not_taken_over(vault):
    """The edit and a newer admission both land before the old job looks."""
    admitted = []

    async def replace(call):
        doc = await _only(vault)
        if call > 1:
            return
        await _retitle(vault, doc.id, "Edited")
        newer = await vault.graph_store.update_document(
            doc.id,
            {"pipeline_status": "projection_complete"},
            advance_version=False,
            processing_stage="indexing",
        )
        admitted.append(newer)

    _when_generating(vault, replace)
    document_id = await _queue(vault)
    while document_id in vault.ingestion._inflight:
        await asyncio.sleep(0.01)
    assert await _document(vault, document_id) == admitted[0]
    assert vault.abstraction.calls == 1


async def test_a_document_whose_source_changed_is_not_resumed(vault):
    async def replace(_call):
        doc = await _only(vault)
        await vault.graph_store.update_document(doc.id, {"source_content_hash": "sha256:other"})
        await _retitle(vault, doc.id, "Edited")

    _when_generating(vault, replace)
    document_id = await _queue(vault)
    while document_id in vault.ingestion._inflight:
        await asyncio.sleep(0.01)
    doc = await _document(vault, document_id)
    assert doc.pipeline_status == PipelineStatus.ABSTRACTION_INTERRUPTED
    assert vault.abstraction.calls == 1


async def test_an_edit_does_not_widen_recompute_abstract_to_indexing(vault, links):
    document_id = await _queue(vault)
    await _idle(vault, document_id)
    await _lose_a_vector(vault, document_id)
    links.clear()
    vault.embedder.embedded.clear()

    async def edit(call):
        if call == 2:
            await _retitle(vault, document_id, "Edited")

    _when_generating(vault, edit)
    await vault.ingestion.reabstract(document_id)
    assert (await _idle(vault, document_id)).pipeline_status == COMPLETE
    assert vault.abstraction.calls == 3, "control: the edit interrupted the abstract"
    assert links == [] and vault.embedder.embedded == []


def _edit_before_admission(vault, monkeypatch, edits):
    """Edit the title between each read of a document and the write it decides."""
    current, left = vault.ingestion._indexed_projection_is_current, list(range(edits))

    async def checking(document_id):
        answer = await current(document_id)
        doc = await _document(vault, document_id)
        if left and doc.pipeline_status == PipelineStatus.ABSTRACTION_INTERRUPTED:
            await _retitle(vault, document_id, f"Again {left.pop()}")
        return answer

    monkeypatch.setattr(vault.ingestion, "_indexed_projection_is_current", checking)
    return left


async def test_an_edit_while_the_document_is_being_resumed(vault, monkeypatch):
    left = _edit_before_admission(vault, monkeypatch, 2)

    async def edit(call):
        if call == 1:
            await _retitle(vault, (await _only(vault)).id, "Edited")

    _when_generating(vault, edit)
    doc = await _idle(vault, await _queue(vault))
    assert left == [], "control: both edits must land before the admission"
    assert (doc.pipeline_status, doc.title) == (COMPLETE, "Again 0")
    assert vault.abstraction.calls == 2


async def test_an_edit_while_startup_recovery_takes_up_a_document(vault, monkeypatch):
    document_id = await _hold_abstract(vault)
    left = _edit_before_admission(vault, monkeypatch, 1)
    assert await vault.ingestion.recover_incomplete_documents() == 1
    doc = await _idle(vault, document_id)
    assert left == [], "control: the edit must land before the admission"
    assert (doc.pipeline_status, doc.title) == (COMPLETE, "Again 0")


def _edit_before_write(vault, monkeypatch, write):
    """Edit the title just before the first write of one kind, and say if it did."""
    method = "admit_embedding" if write == "admission" else "publish_embedding_increment"
    owner = vault.store
    if write == "inspection":
        import sage.services.ingestion as owner

        method = "publish_inspection"
    original, landed = getattr(owner, method), []

    async def writing(*args, **kwargs):
        vectors = len(args[2]) if method == "publish_embedding_increment" else 0
        due = {
            "inspection": True,
            "admission": "reserved_inputs" in kwargs,
            "full batch": vectors == 128,
            "last batch": 0 < vectors < 128,
            "completion": bool(kwargs.get("indexing_complete")),
        }[write]
        if due and not landed:
            landed.append(write)
            await _retitle(vault, (await _only(vault)).id, "Edited")
        return await original(*args, **kwargs)

    monkeypatch.setattr(owner, method, writing)
    return landed


@pytest.mark.parametrize("inline", [False, True], ids=["queued", "inline"])
@pytest.mark.parametrize(
    "write", ["inspection", "admission", "full batch", "last batch", "completion"]
)
async def test_an_edit_is_not_a_failed_attempt(vault, monkeypatch, caplog, write, inline):
    waits = []

    async def backoff(attempt):
        waits.append(attempt)

    monkeypatch.setattr(vault.ingestion, "_sleep_for_backoff", backoff)

    # Equal sections share one input, so one call fills more than one batch.
    body = b"# Guide\n\n" + b"## Part\n\nPart saffron.\n\n" * 130
    if write == "inspection":
        # An edit replaces nothing until a first run has stored something.
        await _idle(vault, await _queue(vault, body))
    landed = _edit_before_write(vault, monkeypatch, write)
    if write == "inspection":
        request = IngestRequest(source="a.md", source_type=SourceType.MARKDOWN, force=True)
        result = await vault.ingestion.ingest(request, wait_for_pipeline=inline)
        doc = await _idle(vault, result.document.id)
    else:
        doc = await _idle(vault, await _queue(vault, body, inline=inline))
    assert landed == [write], "control: the edit must land before that write"
    assert doc.pipeline_status == COMPLETE and waits == []
    assert not [record for record in caplog.records if "failed" in record.getMessage()]


async def test_two_servers_do_not_both_resume(vault, monkeypatch):
    """The check and the admission are one write, so the second one is refused."""
    stamp = vault.ingestion._stamp_pipeline_status
    raced = []

    async def racing(document_id, status, *args, **kwargs):
        if "expected_admission_attempt" in kwargs and not raced:
            raced.append(
                await vault.graph_store.update_document(
                    document_id,
                    {"pipeline_status": "projection_complete"},
                    advance_version=False,
                    processing_stage="indexing",
                )
            )
        return await stamp(document_id, status, *args, **kwargs)

    monkeypatch.setattr(vault.ingestion, "_stamp_pipeline_status", racing)

    async def edit(_call):
        await _retitle(vault, (await _only(vault)).id, "Edited")

    _when_generating(vault, edit)
    document_id = await _queue(vault)
    claim = vault.ingestion._inflight[document_id]
    while document_id in vault.ingestion._inflight:
        await asyncio.sleep(0.01)
    assert await _document(vault, document_id) == raced[0]
    # The other server's attempt is not this one's to settle when it stops.
    assert claim.processing_attempt < raced[0].processing_coverage.attempt


async def test_a_stopping_server_does_not_resume(vault):
    entered = asyncio.Event()

    async def edit_then_hold(_call):
        await _retitle(vault, (await _only(vault)).id, "Edited")
        entered.set()
        await asyncio.Future()

    _when_generating(vault, edit_then_hold)
    document_id = await _queue(vault)
    await asyncio.wait_for(entered.wait(), 10)
    await vault.ingestion.stop_worker()
    doc = await _document(vault, document_id)
    assert doc.pipeline_status == PipelineStatus.ABSTRACTION_INTERRUPTED
    assert vault.abstraction.calls == 1
    assert document_id not in vault.ingestion._inflight


async def test_a_server_that_stops_while_readmitting_leaves_nothing_in_progress(vault, monkeypatch):
    """The admission is stored, but the job is cancelled before it hears of it."""
    update, admitted = vault.graph_store.update_document, asyncio.Event()

    async def held(*args, **kwargs):
        doc = await update(*args, **kwargs)
        if kwargs.get("expected_pipeline_status") is not None:
            admitted.set()
            await asyncio.Future()
        return doc

    monkeypatch.setattr(vault.graph_store, "update_document", held)

    async def edit(_call):
        await _retitle(vault, (await _only(vault)).id, "Edited")

    _when_generating(vault, edit)
    document_id = await _queue(vault)
    await asyncio.wait_for(admitted.wait(), 10)
    doc = await _document(vault, document_id)
    assert doc.pipeline_status == PipelineStatus.INDEXING_COMPLETE, "control: it was admitted"
    await asyncio.wait_for(vault.ingestion.stop_worker(), 10)
    doc = await _document(vault, document_id)
    assert doc.pipeline_status == PipelineStatus.ABSTRACTION_INTERRUPTED
    assert "stopped" in doc.pipeline_error
    assert document_id not in vault.ingestion._inflight


async def test_a_resumed_document_no_longer_reports_the_interruption(vault):
    document_id = await _hold_abstract(vault)
    assert (await _document(vault, document_id)).pipeline_error, "control: the stop is reported"
    errors = []

    async def generating(_call):
        errors.append((await _document(vault, document_id)).pipeline_error)

    _when_generating(vault, generating)
    assert await vault.ingestion.recover_incomplete_documents() == 1
    await _idle(vault, document_id)
    assert errors == [None]


async def test_lost_vectors_are_restored_once_per_job(vault, monkeypatch):
    document_id = await _hold_abstract(vault)
    await _lose_a_vector(vault, document_id)
    reads = []

    async def unreadable(*_args, **_kwargs):
        reads.append(True)
        raise ConnectionError("source store unavailable")

    monkeypatch.setattr("sage.services.ingestion._run_inspected_projection", unreadable)

    async def fail_first(call):
        if call == 2:
            raise ConnectionError("model unavailable")

    _when_generating(vault, fail_first)
    assert await vault.ingestion.recover_incomplete_documents() == 1
    assert (await _idle(vault, document_id)).pipeline_status == COMPLETE
    assert vault.abstraction.calls == 3, "control: the job was tried twice"
    assert len(reads) == 1


@pytest.mark.parametrize("over", ["postgres", "stub"])
async def test_an_update_can_depend_on_the_status_it_read(vault, over):
    document_id = await _queue(vault)
    doc = await _idle(vault, document_id)
    store = vault.graph_store
    if over == "stub":
        store = StubGraphStore()
        await store.insert_document(doc)

    async def update(title, status):
        return await store.update_document(
            document_id, {"title": title}, expected_pipeline_status=status
        )

    assert await update("Refused", "abstraction_interrupted") is None
    assert (await store.get_document(document_id)).title == doc.title
    assert (await update("Accepted", "abstraction_complete")).title == "Accepted"


async def test_an_edit_after_a_forced_reingest_is_resumed(vault):
    document_id = await _queue(vault)
    await _idle(vault, document_id)
    pending = [True]

    async def edit(_call):
        if pending:
            pending.pop()
            await _retitle(vault, document_id, "Edited")

    _when_generating(vault, edit)
    await vault.ingestion.ingest(
        IngestRequest(source="a.md", source_type=SourceType.MARKDOWN, force=True),
        wait_for_pipeline=False,
    )
    doc = await _idle(vault, document_id)
    assert not pending and doc.pipeline_status == COMPLETE


@pytest.mark.parametrize("inline", [False, True], ids=["queued", "inline"])
async def test_an_edit_before_the_stored_source_record_is_resumed(vault, monkeypatch, inline):
    """An edit is not newer work, so the call that wrote the document finishes it."""
    document_id = await _queue(vault)
    await _idle(vault, document_id)
    record = Seam(
        monkeypatch,
        vault.store,
        "publish_processing",
        when=lambda doc_id, attempt, dimensions, **kwargs: "source_retention" in dimensions,
    )
    request = IngestRequest(source="a.md", source_type=SourceType.MARKDOWN, force=True)
    call = vault.ingestion.ingest(request, wait_for_pipeline=inline)
    async with record.holding(call) as writer:
        before = await _document(vault, document_id)
        await _retitle(vault, document_id, "Edited")
        edited = await _document(vault, document_id)
        assert edited.pipeline_status == PipelineStatus.ABSTRACTION_INTERRUPTED
        assert edited.processing_coverage.attempt > before.processing_coverage.attempt
    assert (await writer).document.title == "Edited"
    doc = await _idle(vault, document_id)
    assert (doc.pipeline_status, doc.pipeline_error, doc.title) == (COMPLETE, None, "Edited")
    assert document_id not in vault.ingestion._inflight

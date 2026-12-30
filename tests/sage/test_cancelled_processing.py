"""What a cancelled call leaves behind: its claim, and the document it had begun."""

import asyncio
import contextlib

import anyio
import pytest

from sage.api.errors import (
    DocumentNotFoundError,
    NoProjectionError,
    ReabstractDocumentAlreadyInFlightError,
    RecomputePipelineAlreadyInFlightError,
)
from sage.models.enums import SourceType
from sage.models.schemas import IngestRequest, UpdateMetadataRequest
from sage.services import ingestion as ingestion_module
from sage.services.cancellation import cancelled_once
from sage.services.ingestion import _AbstractionJob
from sage.services.metadata import MetadataService
from sage.storage.locks import DocumentLockManager
from tests.helpers.pipeline_wait import TERMINAL_PIPELINE_STATES, await_pipeline_idle
from tests.helpers.writer_schedules import LIMIT, Seam, outcome, queued_on
from tests.sage.test_abstraction_queue import _GatedAbstractionProvider
from tests.sage.test_embedding_resend import _idle, _ledger, _queue, _retitle
from tests.sage.test_embedding_resend import vault as stored_vault  # noqa: F401
from tests.sage.test_processing_resume import _when_generating
from tests.sage.test_supersede_precondition_table_driven import _seed_file
from tests.sage.test_writer_reuse import _force, _processed, _reuse_write, vault  # noqa: F401


async def _cancel_at(seam, call):
    """Run ``call`` to the seam, cancel it there, and confirm that it was cancelled."""
    writer = asyncio.create_task(call)
    async with asyncio.timeout(LIMIT):
        await seam.reached.wait()
    writer.cancel()
    assert isinstance(await outcome(writer), asyncio.CancelledError)


async def test_cancelled_while_reading_its_source_releases_the_claim(vault, monkeypatch):  # noqa: F811
    seam = Seam(monkeypatch, vault.content, "embedding_scope_is_compatible")
    before = await vault.store.get_document(vault.new)
    await _cancel_at(seam, vault.ingestion.recompute_pipeline(vault.new))
    assert vault.new not in vault.ingestion._inflight, "a claim outlived its cancelled caller"
    assert await vault.store.get_document(vault.new) == before


@pytest.mark.parametrize("operation", ["reabstract", "recompute_pipeline"])
async def test_a_cancelled_call_admits_a_recompute_and_a_migration(
    vault,  # noqa: F811
    monkeypatch,
    operation,
):
    seam = Seam(monkeypatch, vault.store, "update_document")
    await _cancel_at(seam, getattr(vault.ingestion, operation)(vault.new))
    with vault.ingestion.exclude_pipeline_work():
        pass
    await vault.ingestion.recompute_pipeline(vault.new)
    await _processed(vault.store, vault.ingestion, vault.new)


async def test_stopping_the_worker_settles_a_document_whose_older_job_started_later(
    vault,  # noqa: F811
    monkeypatch,
):
    """The older job runs after the newer call recorded its attempt on their shared claim."""
    ingestion, provider = vault.ingestion, _GatedAbstractionProvider()
    monkeypatch.setattr(ingestion, "_abstraction", provider)
    await ingestion.reabstract(vault.old)
    async with asyncio.timeout(LIMIT):
        await provider.entered.wait()
    await ingestion.reabstract(vault.new)
    older = ingestion._inflight[vault.new].processing_attempt
    await ingestion.ingest(_force(), wait_for_pipeline=False)
    claim = ingestion._inflight[vault.new]
    assert (claim.pending, claim.processing_attempt > older) == (2, True)
    seam = Seam(
        monkeypatch,
        vault.store,
        "get_processing_stage",
        when=lambda target, *args, **kwargs: target == vault.new,
    )
    provider.gate.set()
    async with asyncio.timeout(LIMIT):
        await seam.reached.wait()
    await ingestion.stop_worker()
    stored = await vault.store.get_document(vault.new)
    assert stored.pipeline_status == "abstraction_interrupted"


async def test_taking_the_claim_twice_holds_one_share(vault):  # noqa: F811
    ingestion = vault.ingestion
    async with ingestion._claim_until_queued() as held:
        for _ in range(2):
            assert ingestion._take_claim(held, vault.new, "ingest", allow_join=True) is None
        assert ingestion._inflight[vault.new].pending == 1
        with pytest.raises(RuntimeError):
            ingestion._take_claim(held, vault.old, "ingest")
        assert vault.old not in ingestion._inflight
    assert not ingestion._inflight


async def test_a_hand_over_without_a_share_is_refused(vault, monkeypatch):  # noqa: F811
    ingestion, queued = vault.ingestion, []
    monkeypatch.setattr(ingestion, "_enqueue_abstraction_job", queued.append)
    async with ingestion._claim_until_queued() as held:
        ingestion._take_claim(held, vault.new, "ingest")
    job = _AbstractionJob(document_id=vault.new, projection=None, doc_type=None)
    with pytest.raises(RuntimeError):
        ingestion._hand_over(held, job)
    with pytest.raises(RuntimeError):
        ingestion._record_admission(held, 7)
    assert (queued, held.attempt, ingestion._inflight) == ([], None, {})


# --- An ingest holds the claim from its store write -------------------------


def _new(vault, **fields):  # noqa: F811
    _seed_file(vault.root, "fresh.md", "# Fresh\n\nA body not seen before.")
    return IngestRequest(source="fresh.md", source_type=SourceType.MARKDOWN, **fields)


def _request(vault, kind):  # noqa: F811
    return _new(vault) if kind == "new" else _force(metadata={"title": "Renamed"})


async def _state(vault, document_id):  # noqa: F811
    stored = await vault.store.get_document(document_id)
    return stored.pipeline_status, stored.processing_coverage.attempt


@pytest.mark.parametrize("inline", [True, False], ids=["inline", "queued"])
@pytest.mark.parametrize("kind", ["new", "forced"])
async def test_processing_calls_are_refused_while_an_ingest_embeds(
    vault,  # noqa: F811
    monkeypatch,
    kind,
    inline,
):
    ingestion = vault.ingestion
    if kind == "forced":
        # Stored vectors would be kept, and the embedder never called.
        await vault.content.remove_document(vault.new)
    seam = Seam(monkeypatch, ingestion._embedding, "embed")
    writer = asyncio.create_task(ingestion.ingest(_request(vault, kind), wait_for_pipeline=inline))
    try:
        async with asyncio.timeout(LIMIT):
            await seam.reached.wait()
        documents, _ = await vault.store.query_documents(limit=10)
        [document_id] = [
            d.id for d in documents if d.source_path == ("fresh.md" if kind == "new" else "new.md")
        ]
        before = await _state(vault, document_id)
        recompute = await outcome(ingestion.recompute_pipeline(document_id))
        reabstract = await outcome(ingestion.reabstract(document_id))
        assert isinstance(recompute, RecomputePipelineAlreadyInFlightError), recompute
        assert isinstance(reabstract, ReabstractDocumentAlreadyInFlightError), reabstract
        assert await _state(vault, document_id) == before
    finally:
        seam.release.set()
        await outcome(writer)
    assert (await writer).document.id == document_id
    await _processed(vault.store, ingestion, document_id)
    assert not ingestion._inflight


@pytest.mark.parametrize("inline", [True, False], ids=["inline", "queued"])
async def test_a_forced_reingest_is_claimed_at_its_write(vault, monkeypatch, inline):  # noqa: F811
    seam = _reuse_write(monkeypatch, vault, vault.new)
    async with seam.holding(vault.ingestion.ingest(_force(), wait_for_pipeline=inline)) as writer:
        assert vault.ingestion.is_processing(vault.new)
    await writer
    await _processed(vault.store, vault.ingestion, vault.new)


@pytest.mark.parametrize("inline", [True, False], ids=["inline", "queued"])
async def test_a_new_document_is_claimed_at_its_insert(vault, monkeypatch, inline):  # noqa: F811
    seam = Seam(monkeypatch, vault.store, "insert_document")
    async with seam.holding(
        vault.ingestion.ingest(_new(vault), wait_for_pipeline=inline)
    ) as writer:
        claimed = list(vault.ingestion._inflight)
    assert claimed == [(await writer).document.id]
    await _processed(vault.store, vault.ingestion, claimed[0])


async def test_an_inline_ingest_stays_claimed_while_it_resumes_after_an_edit(
    stored_vault,  # noqa: F811
):
    service, held, release = stored_vault.ingestion, asyncio.Event(), asyncio.Event()

    async def generating(call):
        if call == 1:
            [document] = (await stored_vault.graph_store.query_documents(limit=10))[0]
            await _retitle(stored_vault, document.id, "Edited")
            return
        held.set()
        await release.wait()

    stored_vault.ship_adapters()
    _when_generating(stored_vault, generating)
    writer = asyncio.create_task(_queue(stored_vault, inline=True))
    try:
        async with asyncio.timeout(LIMIT):
            await held.wait()
        [document] = (await stored_vault.graph_store.query_documents(limit=10))[0]
        assert service.is_processing(document.id)
        refusal = await outcome(service.recompute_pipeline(document.id))
        assert isinstance(refusal, RecomputePipelineAlreadyInFlightError), refusal
    finally:
        release.set()
        await outcome(writer)
        await service.stop_worker()
    assert (await _idle(stored_vault, await writer)).pipeline_status == "abstraction_complete"
    assert not service._inflight


def _stored_source_record(monkeypatch, vault):  # noqa: F811
    """The first write after the one that stored the document."""
    return Seam(
        monkeypatch,
        vault.content,
        "publish_processing",
        when=lambda _document_id, _attempt, dimensions, *args, **kwargs: (
            "source_retention" in dimensions
        ),
    )


@pytest.mark.parametrize("kind", ["new", "superseding", "forced"])
async def test_an_ingests_claim_carries_the_attempt_its_write_stored(
    vault,  # noqa: F811
    monkeypatch,
    kind,
):
    ingestion = vault.ingestion
    superseding = kind == "superseding"
    request = _new(vault, predecessor_id=vault.old) if superseding else _request(vault, kind)
    seam = _stored_source_record(monkeypatch, vault)
    async with seam.holding(ingestion.ingest(request, wait_for_pipeline=False)) as writer:
        [(document_id, claim)] = ingestion._inflight.items()
        assert claim.processing_attempt == (await _state(vault, document_id))[1]
    await writer
    await _processed(vault.store, ingestion, document_id)


async def test_recompute_is_refused_between_a_queued_ingests_write_and_its_job(
    vault,  # noqa: F811
    monkeypatch,
):
    seam = _stored_source_record(monkeypatch, vault)
    async with seam.holding(vault.ingestion.ingest(_new(vault), wait_for_pipeline=False)) as writer:
        documents, _ = await vault.store.query_documents(limit=10)
        [document_id] = [d.id for d in documents if d.source_path == "fresh.md"]
        refusal = await outcome(vault.ingestion.recompute_pipeline(document_id))
        assert isinstance(refusal, RecomputePipelineAlreadyInFlightError), refusal
        assert (await _state(vault, document_id))[1] == 1
        absent = await outcome(vault.ingestion.reabstract(document_id))
        assert isinstance(absent, NoProjectionError), absent
    await writer
    await _processed(vault.store, vault.ingestion, document_id)


@pytest.mark.parametrize("inline", [True, False], ids=["inline", "queued"])
async def test_reabstract_answers_no_projection_before_passages_are_stored(
    vault,  # noqa: F811
    monkeypatch,
    inline,
):
    seam = Seam(monkeypatch, vault.content, "save_abstraction_evidence")
    writer = asyncio.create_task(vault.ingestion.ingest(_new(vault), wait_for_pipeline=inline))
    try:
        async with asyncio.timeout(LIMIT):
            await seam.reached.wait()
        documents, _ = await vault.store.query_documents(limit=10)
        [document_id] = [d.id for d in documents if d.source_path == "fresh.md"]
        refusal = await outcome(vault.ingestion.reabstract(document_id))
        assert isinstance(refusal, NoProjectionError), refusal
    finally:
        seam.release.set()
        await outcome(writer)
    await _processed(vault.store, vault.ingestion, document_id)


@pytest.mark.parametrize("inline", [True, False], ids=["inline", "queued"])
@pytest.mark.parametrize("kind", ["new", "forced"])
async def test_a_cancelled_ingest_leaves_no_claim(vault, monkeypatch, kind, inline):  # noqa: F811
    request = _request(vault, kind)
    seam = Seam(
        monkeypatch,
        vault.store,
        "insert_document" if kind == "new" else "update_document",
        when=lambda *args, **kwargs: kwargs.get("processing_stage") == "indexing",
        after=True,
    )
    await _cancel_at(seam, vault.ingestion.ingest(request, wait_for_pipeline=inline))
    await _processed(vault.store, vault.ingestion, await _id_of(vault, request.source))
    assert not vault.ingestion._inflight, "a claim outlived its cancelled caller"
    with vault.ingestion.exclude_pipeline_work():
        pass


async def test_a_refused_superseding_ingest_leaves_no_claim(vault, monkeypatch):  # noqa: F811
    seam = Seam(monkeypatch, vault.store, "insert_with_supersede_atomic")
    request = _new(vault, predecessor_id=vault.old)
    async with seam.holding(vault.ingestion.ingest(request)) as writer:
        await vault.store.remove_document(vault.old)
    assert isinstance(await outcome(writer), DocumentNotFoundError)
    assert not vault.ingestion._inflight


async def test_a_job_an_inline_ingest_overtook_does_not_report_that_ingests_failure(
    vault,  # noqa: F811
    monkeypatch,
):
    """Both share one claim; the ingest the caller waits for fails to generate."""
    ingestion = vault.ingestion
    held = Seam(monkeypatch, ingestion, "_generate_and_publish")
    await ingestion.reabstract(vault.new)
    async with asyncio.timeout(LIMIT):
        await held.reached.wait()

    async def unavailable(*_args, **_kwargs):
        raise RuntimeError("the inline run's provider failed")

    generate = ingestion._abstraction.generate_abstract
    monkeypatch.setattr(ingestion._abstraction, "generate_abstract", unavailable)
    inline = await outcome(ingestion.ingest(_force(), wait_for_pipeline=True))
    after = await _state(vault, vault.new)
    error = (await vault.store.get_document(vault.new)).pipeline_error
    monkeypatch.setattr(ingestion._abstraction, "generate_abstract", generate)
    held.release.set()
    await await_pipeline_idle(vault.store, vault.new, service=ingestion)
    stored = await vault.store.get_document(vault.new)
    assert (await _state(vault, vault.new), stored.pipeline_error) == (after, error), inline
    assert not ingestion._inflight


# --- A cancelled call that recorded its start queues the document -------------


async def _id_of(vault, source):  # noqa: F811
    documents, _ = await vault.store.query_documents(limit=10)
    [document_id] = [d.id for d in documents if d.source_path == source]
    return document_id


def _start(monkeypatch, store, *, after=True):
    """Hold the write that records the start of processing."""
    return Seam(
        monkeypatch,
        store,
        "update_document",
        when=lambda *args, **kwargs: kwargs.get("processing_stage") is not None,
        after=after,
    )


@pytest.fixture
def queued(vault, monkeypatch):  # noqa: F811
    """The jobs queued during the test, which still run."""
    return _recording(vault.ingestion, monkeypatch)


def _recording(ingestion, monkeypatch):
    jobs, enqueue = [], ingestion._enqueue_abstraction_job

    def record(job):
        jobs.append(job)
        enqueue(job)

    monkeypatch.setattr(ingestion, "_enqueue_abstraction_job", record)
    return jobs


async def _interrupt(vault):  # noqa: F811
    await vault.store.update_document(vault.new, {"pipeline_status": "abstraction_interrupted"})
    return await _state(vault, vault.new)


@pytest.fixture
async def shipped(stored_vault, monkeypatch):  # noqa: F811
    """The Postgres-backed vault, stopped before its store goes away."""

    async def no_backoff(_seconds):
        return None

    stored_vault.ship_adapters()
    monkeypatch.setattr(stored_vault.ingestion, "_sleep_for_backoff", no_backoff)
    yield stored_vault
    await stored_vault.ingestion.stop_worker()


@pytest.mark.parametrize(
    "case",
    [
        "reabstract",
        "recompute_pipeline",
        "new-inline",
        "new-queued",
        "forced-inline",
        "forced-queued",
        "embedding",
    ],
)
async def test_a_cancelled_call_that_recorded_its_start_finishes_the_document(
    vault,  # noqa: F811
    monkeypatch,
    queued,
    case,
):
    ingestion, source = vault.ingestion, "new.md"
    if case in ("reabstract", "recompute_pipeline"):
        seam, call = _start(monkeypatch, vault.store), getattr(ingestion, case)(vault.new)
    elif case.startswith("forced"):
        seam = _start(monkeypatch, vault.store)
        call = ingestion.ingest(_force(), wait_for_pipeline=case.endswith("inline"))
    else:
        source = "fresh.md"
        seam = (
            Seam(monkeypatch, ingestion._embedding, "embed")
            if case == "embedding"
            else Seam(monkeypatch, vault.store, "insert_document", after=True)
        )
        call = ingestion.ingest(_new(vault), wait_for_pipeline=not case.endswith("queued"))
    await _cancel_at(seam, call)
    document_id = await _id_of(vault, source)
    await _processed(vault.store, ingestion, document_id)
    [job] = queued
    assert (job.document_id, job.links_mentions) == (document_id, case != "reabstract")
    assert not ingestion._inflight


async def test_cancelling_again_and_again_does_not_stop_the_tidy_up(vault, monkeypatch):  # noqa: F811
    seam = _start(monkeypatch, vault.store)
    writer = asyncio.create_task(vault.ingestion.recompute_pipeline(vault.new))
    async with asyncio.timeout(LIMIT):
        await seam.reached.wait()
    read = Seam(monkeypatch, vault.store, "get_document")
    writer.cancel()
    try:
        async with asyncio.timeout(LIMIT):
            await read.reached.wait()
        for _ in range(20):
            writer.cancel()
            await asyncio.sleep(0)
        assert not writer.done(), "the call ended before its document was settled"
    finally:
        read.release.set()
    assert isinstance(await outcome(writer), asyncio.CancelledError)
    await _processed(vault.store, vault.ingestion, vault.new)


async def test_the_tidy_up_outlasts_a_cancellation_that_is_delivered_again(vault, monkeypatch):  # noqa: F811
    """The claim's own guard, without the service methods' single delivery in front of it."""
    ingestion, begun, release, finished = vault.ingestion, asyncio.Event(), asyncio.Event(), []

    async def tidy_up(held):
        begun.set()
        await release.wait()
        finished.append(held.document_id)

    monkeypatch.setattr(ingestion, "_queue_cancelled_start", tidy_up)

    async def call():
        async with ingestion._claim_until_queued() as held:
            ingestion._take_claim(held, vault.new, "ingest")
            held.admitting = True
            await asyncio.Event().wait()

    writer = asyncio.create_task(call())
    await asyncio.sleep(0)
    writer.cancel()
    try:
        async with asyncio.timeout(LIMIT):
            await begun.wait()
        for _ in range(20):
            writer.cancel()
            await asyncio.sleep(0)
        assert not writer.done(), "the call ended before its tidy-up"
        assert vault.new in ingestion._inflight
    finally:
        release.set()
    assert isinstance(await outcome(writer), asyncio.CancelledError)
    assert (finished, ingestion._inflight) == ([vault.new], {})


async def test_a_call_cancelled_at_its_write_leaves_an_unfinished_document_alone(
    vault,  # noqa: F811
    monkeypatch,
    queued,
):
    before = await _interrupt(vault)
    seam = _start(monkeypatch, vault.store, after=False)
    await _cancel_at(seam, vault.ingestion.recompute_pipeline(vault.new))
    assert (await _state(vault, vault.new), queued) == (before, [])
    assert not vault.ingestion._inflight


async def test_a_cancelled_joiner_that_wrote_nothing_leaves_the_live_job_alone(
    vault,  # noqa: F811
    monkeypatch,
    queued,
):
    ingestion, provider = vault.ingestion, _GatedAbstractionProvider()
    monkeypatch.setattr(ingestion, "_abstraction", provider)
    await ingestion.reabstract(vault.new)
    async with asyncio.timeout(LIMIT):
        await provider.entered.wait()
    before, live = await _state(vault, vault.new), list(queued)
    await _cancel_at(_reuse_write(monkeypatch, vault, vault.new), ingestion.ingest(_force()))
    assert (await _state(vault, vault.new), queued) == (before, live)
    provider.gate.set()
    await _processed(vault.store, ingestion, vault.new)
    assert (await _state(vault, vault.new))[1] == before[1]


async def test_a_cancelled_joiner_leaves_a_live_job_that_resumed_after_an_edit_alone(
    shipped, monkeypatch
):
    ingestion, store = shipped.ingestion, shipped.graph_store
    jobs = _recording(ingestion, monkeypatch)
    entered, proceed = [asyncio.Event(), asyncio.Event()], [asyncio.Event(), asyncio.Event()]

    async def generating(call):
        entered[call - 1].set()
        await proceed[call - 1].wait()

    _when_generating(shipped, generating)
    document_id = await _queue(shipped)
    async with asyncio.timeout(LIMIT):
        await entered[0].wait()
    seam = Seam(
        monkeypatch,
        store,
        "update_document",
        when=lambda *args, **kwargs: kwargs.get("processing_stage") == "indexing",
    )
    tidying = Seam(monkeypatch, ingestion, "_queue_cancelled_start")
    # The joiner holds the document's lock here, so the edit comes from another server.
    elsewhere = MetadataService(store, DocumentLockManager(), shipped.config, shipped.store)
    joiner = asyncio.create_task(ingestion.ingest(_force("a.md")))
    try:
        async with asyncio.timeout(LIMIT):
            await seam.reached.wait()
            await elsewhere._update_metadata(document_id, UpdateMetadataRequest(title="Edited"))
            proceed[0].set()
            await queued_on(ingestion._locks.lock(document_id), ingestion._worker_task)
            joiner.cancel()
            await tidying.reached.wait()
            await entered[1].wait()
            before = (await store.get_document(document_id)).processing_coverage.attempt
            tidying.release.set()
            assert isinstance(await outcome(joiner), asyncio.CancelledError)
    finally:
        # A failure above must not leave the job waiting when the fixture stops it.
        for held in (*proceed, seam.release, tidying.release):
            held.set()
    await _processed(store, ingestion, document_id)
    after = (await store.get_document(document_id)).processing_coverage.attempt
    assert (after, len(jobs), shipped.abstraction.calls) == (before, 1, 2)


async def test_a_cancelled_call_overtaken_elsewhere_queues_nothing(vault, monkeypatch, queued):  # noqa: F811
    seam = Seam(monkeypatch, vault.ingestion._embedding, "embed")
    writer = asyncio.create_task(vault.ingestion.ingest(_new(vault), wait_for_pipeline=True))
    async with asyncio.timeout(LIMIT):
        await seam.reached.wait()
    document_id = await _id_of(vault, "fresh.md")
    await vault.store.update_document(
        document_id, {"pipeline_status": "abstraction_in_progress"}, processing_stage="abstraction"
    )
    newer = await _state(vault, document_id)
    writer.cancel()
    assert isinstance(await outcome(writer), asyncio.CancelledError)
    assert (await _state(vault, document_id), queued) == (newer, [])
    assert not vault.ingestion._inflight


async def test_a_call_cancelled_after_its_document_finished_queues_nothing(
    vault,  # noqa: F811
    monkeypatch,
    queued,
):
    seam = Seam(monkeypatch, vault.ingestion, "_run_background_pipeline", after=True)
    writer = asyncio.create_task(vault.ingestion.ingest(_new(vault), wait_for_pipeline=True))
    async with asyncio.timeout(LIMIT):
        await seam.reached.wait()
    document_id = await _id_of(vault, "fresh.md")
    before = await _state(vault, document_id)
    assert before[0] == "abstraction_complete", "control: the document must have finished"
    writer.cancel()
    assert isinstance(await outcome(writer), asyncio.CancelledError)
    assert (await _state(vault, document_id), queued) == (before, [])
    assert not vault.ingestion._inflight


async def test_a_cancelled_recompute_keeps_its_recorded_reason(shipped, monkeypatch):
    ingestion, store = shipped.ingestion, shipped.graph_store
    document_id = await _queue(shipped)
    await _processed(store, ingestion, document_id)
    await store.update_document(document_id, {"pipeline_status": "abstraction_interrupted"})
    before = await store.get_document(document_id)
    jobs = _recording(ingestion, monkeypatch)
    seam = Seam(monkeypatch, ingestion, "_open_allowances", after=True)
    await _cancel_at(
        seam, ingestion.recompute_pipeline(document_id, reprocessing_decision="Read again")
    )
    assert "Read again" in str(await _ledger(shipped, document_id))
    after = await store.get_document(document_id)
    assert (after.pipeline_status, after.processing_coverage.attempt, jobs) == (
        before.pipeline_status,
        before.processing_coverage.attempt,
        [],
    )
    assert not ingestion._inflight


async def test_a_cancelled_reabstract_that_lost_its_write_queues_nothing(
    vault,  # noqa: F811
    monkeypatch,
    queued,
):
    ingestion, update = vault.ingestion, vault.store.update_document
    check = ingestion._refuse_uncovered_reabstract
    refused = asyncio.Event()

    async def overtaken(document_id, decision):
        doc = await check(document_id, decision)
        await update(
            document_id,
            {"pipeline_status": "abstraction_in_progress"},
            processing_stage="abstraction",
        )
        refused.set()
        return doc

    monkeypatch.setattr(ingestion, "_refuse_uncovered_reabstract", overtaken)
    lost = Seam(
        monkeypatch, ingestion, "_refuse_uncovered_reabstract", when=lambda *_: refused.is_set()
    )
    writer = asyncio.create_task(ingestion.reabstract(vault.new))
    async with asyncio.timeout(LIMIT):
        await lost.reached.wait()
    newer = await _state(vault, vault.new)
    writer.cancel()
    assert isinstance(await outcome(writer), asyncio.CancelledError)
    assert (await _state(vault, vault.new), queued) == (newer, [])
    assert not ingestion._inflight


async def test_a_tidy_up_that_cannot_reach_the_store_releases_and_logs(
    vault,  # noqa: F811
    monkeypatch,
    caplog,
):
    seam = _start(monkeypatch, vault.store)
    writer = asyncio.create_task(vault.ingestion.recompute_pipeline(vault.new))
    async with asyncio.timeout(LIMIT):
        await seam.reached.wait()

    async def unreachable(*_args, **_kwargs):
        raise ConnectionError("the store is gone")

    with monkeypatch.context() as broken, caplog.at_level("ERROR"):
        broken.setattr(vault.store, "get_document", unreachable)
        writer.cancel()
        assert isinstance(await outcome(writer), asyncio.CancelledError)
    assert not vault.ingestion._inflight
    [record] = [r for r in caplog.records if vault.new in r.getMessage()]
    assert isinstance(record.exc_info[1], ConnectionError)
    assert await vault.ingestion.recover_incomplete_documents() == 1
    await _processed(vault.store, vault.ingestion, vault.new)


@pytest.mark.parametrize("holder", ["sole holder, inside its resume write", "shared claim"])
async def test_a_cancelled_inline_ingest_that_resumed_after_an_edit_finishes_the_document(
    shipped, monkeypatch, holder
):
    ingestion, store = shipped.ingestion, shipped.graph_store
    held, release, edited = asyncio.Event(), asyncio.Event(), asyncio.Event()
    other = None

    async def generating(call):
        if other is not None and not held.is_set():
            held.set()
            await release.wait()
        elif target and not edited.is_set():
            edited.set()
            await _retitle(shipped, target[0], "Edited")

    target = []
    if holder == "shared claim":
        target.append(await _queue(shipped))
        await _processed(store, ingestion, target[0])
        _when_generating(shipped, generating)
        (shipped.root / "sources" / "b.md").write_bytes(b"# Other\n\nAnother body.\n")
        other = await ingestion.ingest(
            IngestRequest(source="b.md", source_type=SourceType.MARKDOWN), wait_for_pipeline=False
        )
        async with asyncio.timeout(LIMIT):
            await held.wait()
        await ingestion.reabstract(target[0])
        seam = Seam(monkeypatch, ingestion, "_run_job_work")
        call = ingestion.ingest(_force("a.md"), wait_for_pipeline=True)
    else:

        async def edit(call):
            if call == 1:
                target.append(await _id_in(store, "a.md"))
                edited.set()
                await _retitle(shipped, target[0], "Edited")

        _when_generating(shipped, edit)
        seam = Seam(
            monkeypatch,
            store,
            "update_document",
            when=lambda *args, **kwargs: (
                edited.is_set() and kwargs.get("processing_stage") is not None
            ),
            after=True,
        )
        call = _queue(shipped, inline=True)
    await _cancel_at(seam, call)
    release.set()
    assert edited.is_set(), "control: the edit must land during processing"
    await _processed(store, ingestion, target[0])
    assert target[0] not in ingestion._inflight


async def _id_in(store, name):
    documents, _ = await store.query_documents(limit=10)
    [document_id] = [d.id for d in documents if d.source_path.endswith(name)]
    return document_id


# --- Steps an ingest had left when it was cancelled ---------------------------


async def test_an_ingest_cancelled_before_its_stored_source_record_still_finishes(
    vault,  # noqa: F811
    monkeypatch,
):
    seam = Seam(
        monkeypatch,
        vault.content,
        "publish_processing",
        when=lambda _document_id, _attempt, dimensions, *args, **kwargs: (
            "source_retention" in dimensions
        ),
    )
    await _cancel_at(seam, vault.ingestion.ingest(_new(vault), wait_for_pipeline=False))
    document_id = await _id_of(vault, "fresh.md")
    await _processed(vault.store, vault.ingestion, document_id)


async def test_a_forced_reingest_cancelled_before_its_supersession_still_finishes(
    vault,  # noqa: F811
    monkeypatch,
):
    seam = Seam(monkeypatch, vault.ingestion._lifecycle_service, "_set_lifecycle")
    request = _force(predecessor_id=vault.old)
    await _cancel_at(seam, vault.ingestion.ingest(request, wait_for_pipeline=False))
    await _processed(vault.store, vault.ingestion, vault.new)


async def test_an_edit_survives_a_cancelled_recompute_of_an_unfinished_document(
    vault,  # noqa: F811
    monkeypatch,
):
    """The edit moves the stored attempt, so the call's own write cannot be told apart.

    It lands while the call reads the source; the call then holds the document's
    lock until its write is done.
    """
    await _interrupt(vault)
    reading = Seam(monkeypatch, ingestion_module, "_run_inspected_projection")
    writer = asyncio.create_task(vault.ingestion.recompute_pipeline(vault.new))
    async with asyncio.timeout(LIMIT):
        await reading.reached.wait()
    await vault.metadata._update_metadata(vault.new, UpdateMetadataRequest(title="Edited"))
    seam = _start(monkeypatch, vault.store, after=False)
    reading.release.set()
    async with asyncio.timeout(LIMIT):
        await seam.reached.wait()
    writer.cancel()
    assert isinstance(await outcome(writer), asyncio.CancelledError)
    await await_pipeline_idle(
        vault.store,
        vault.new,
        service=vault.ingestion,
        accept=TERMINAL_PIPELINE_STATES | {"abstraction_interrupted"},
    )
    stored = await vault.store.get_document(vault.new)
    assert (stored.title, vault.ingestion._inflight) == ("Edited", {})


async def test_a_tidied_up_document_whose_source_is_gone_ends_as_failed(vault, monkeypatch):  # noqa: F811
    seam = _start(monkeypatch, vault.store)
    writer = asyncio.create_task(vault.ingestion.recompute_pipeline(vault.new))
    async with asyncio.timeout(LIMIT):
        await seam.reached.wait()
    [source] = vault.root.rglob("new.md")
    source.unlink()
    await vault.content.remove_document(vault.new)
    writer.cancel()
    assert isinstance(await outcome(writer), asyncio.CancelledError)
    await await_pipeline_idle(vault.store, vault.new, service=vault.ingestion)
    stored = await vault.store.get_document(vault.new)
    assert stored.pipeline_status == "failed" and stored.pipeline_error


@pytest.mark.parametrize("operation", ["forced", "reabstract"])
async def test_a_call_cancelled_at_its_write_leaves_an_unfinished_document(
    vault,  # noqa: F811
    monkeypatch,
    queued,
    operation,
):
    before = await _interrupt(vault)
    seam = _start(monkeypatch, vault.store, after=False)
    ingestion = vault.ingestion
    call = ingestion.ingest(_force()) if operation == "forced" else ingestion.reabstract(vault.new)
    await _cancel_at(seam, call)
    assert (await _state(vault, vault.new), queued, ingestion._inflight) == (before, [], {})


async def test_an_ingest_cancelled_after_an_edit_interrupted_it_still_finishes(shipped):
    entered, release = asyncio.Event(), asyncio.Event()

    async def embedding():
        if not entered.is_set():
            entered.set()
            await release.wait()

    shipped.embedder.during_embed = embedding
    writer = asyncio.create_task(_queue(shipped, inline=True))
    async with asyncio.timeout(LIMIT):
        await entered.wait()
    [document] = (await shipped.graph_store.query_documents(limit=10))[0]
    await _retitle(shipped, document.id, "Edited")
    edited = await shipped.graph_store.get_document(document.id)
    assert edited.pipeline_status == "abstraction_interrupted"
    writer.cancel()
    assert isinstance(await outcome(writer), asyncio.CancelledError)
    release.set()
    await _processed(shipped.graph_store, shipped.ingestion, document.id)


# --- A cancellation delivered again and again, as a request's scope does -----


@contextlib.asynccontextmanager
async def _slow_commit(pool, value, column="pipeline_status"):
    """Make the commit that gives a document's ``column`` this ``value`` take a while.

    Yields a wait for it.
    """
    async with pool.connection() as conn:
        await conn.execute(
            f"""
            CREATE FUNCTION slow_commit() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
              IF NEW.{column} = '{value}' AND
                 (TG_OP = 'INSERT' OR OLD.{column} IS DISTINCT FROM NEW.{column})
              THEN PERFORM pg_sleep(0.5); END IF;
              RETURN NULL;
            END $$;
            CREATE CONSTRAINT TRIGGER slow_commit AFTER INSERT OR UPDATE ON documents
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION slow_commit()
            """
        )

    async def committing(expected=True):
        async with asyncio.timeout(LIMIT), pool.connection() as observer:
            while True:
                row = await observer.execute(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                    "AND query ILIKE 'commit%' AND wait_event = 'PgSleep'"
                )
                if bool((await row.fetchone())[0]) is expected:
                    return
                # The view does not change within a transaction.
                await observer.rollback()
                await asyncio.sleep(0.01)

    try:
        yield committing
    finally:
        await committing(False)
        async with pool.connection() as conn:
            await conn.execute("DROP TRIGGER slow_commit ON documents; DROP FUNCTION slow_commit()")


async def _cancel_in_a_scope(call, reached):
    scope = anyio.CancelScope()

    async def request():
        with scope:
            await call

    writer = asyncio.create_task(request())
    reaching = asyncio.ensure_future(reached())
    await asyncio.wait({writer, reaching}, return_when=asyncio.FIRST_COMPLETED)
    if writer.done():
        reaching.cancel()
        await writer
        pytest.fail("the call ended before it was cancelled")
    await reaching
    scope.cancel()
    async with asyncio.timeout(LIMIT):
        await writer
    assert scope.cancelled_caught


@pytest.mark.parametrize(
    ("operation", "status"),
    [
        ("recompute_pipeline", "projection_complete"),
        ("reabstract", "abstraction_in_progress"),
        ("ingest", "projection_complete"),
    ],
)
async def test_a_start_still_committing_when_its_call_is_cancelled_is_not_stranded(
    vault,  # noqa: F811
    operation,
    status,
):
    ingestion = vault.ingestion
    call = (
        ingestion.ingest(_new(vault), wait_for_pipeline=False)
        if operation == "ingest"
        else getattr(ingestion, operation)(vault.new)
    )
    async with _slow_commit(vault.store._pool, status) as committing:
        await _cancel_in_a_scope(call, committing)
        await committing(False)
    documents, _ = await vault.store.query_documents(limit=10)
    for document in documents:
        await _processed(vault.store, ingestion, document.id)
    assert not ingestion._inflight


@pytest.mark.parametrize(
    "status", ["indexing_in_progress", "indexing_complete", "abstraction_in_progress"]
)
async def test_a_stage_still_committing_when_its_ingest_is_cancelled_is_not_stranded(
    shipped, status
):
    async with _slow_commit(shipped.store._pool, status) as committing:
        await _cancel_in_a_scope(_queue(shipped, inline=True), committing)
        await committing(False)
    [document] = (await shipped.graph_store.query_documents(limit=10))[0]
    await _processed(shipped.graph_store, shipped.ingestion, document.id)


async def test_a_repeated_cancellation_reaches_an_operation_once():
    started, seen = asyncio.Event(), []

    async def operation():
        try:
            started.set()
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            seen.append("cancelled")
            for _ in range(5):
                await asyncio.sleep(0)
            seen.append("ended")
            raise

    await _cancel_in_a_scope(cancelled_once(operation)(), started.wait)
    assert seen == ["cancelled", "ended"]


async def test_an_operation_left_alone_returns_or_raises_as_itself():
    @cancelled_once
    async def divide(a, *, by):
        return a / by

    assert await divide(6, by=3) == 2
    with pytest.raises(ZeroDivisionError):
        await divide(6, by=0)


async def test_an_operation_that_fails_while_stopping_is_logged_and_stays_cancelled(caplog):
    started = asyncio.Event()

    @cancelled_once
    async def operation():
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            raise ValueError("while stopping")

    writer = asyncio.create_task(operation())
    await started.wait()
    writer.cancel()
    assert isinstance(await outcome(writer), asyncio.CancelledError)
    assert "while stopping" in caplog.text

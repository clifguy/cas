"""What a cancelled call leaves of the in-flight claim, and who settles a shared one."""

import asyncio

import pytest

from sage.api.errors import (
    DocumentNotFoundError,
    NoProjectionError,
    ReabstractDocumentAlreadyInFlightError,
    RecomputePipelineAlreadyInFlightError,
)
from sage.models.enums import SourceType
from sage.models.schemas import IngestRequest
from sage.services.ingestion import _AbstractionJob
from tests.helpers.pipeline_wait import await_pipeline_idle
from tests.helpers.writer_schedules import LIMIT, Seam, outcome
from tests.sage.test_abstraction_queue import _GatedAbstractionProvider
from tests.sage.test_embedding_resend import _idle, _queue, _retitle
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

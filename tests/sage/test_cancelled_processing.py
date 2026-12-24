"""What a cancelled call leaves of the in-flight claim, and who settles a shared one."""

import asyncio

import pytest

from sage.services.ingestion import _AbstractionJob
from tests.helpers.writer_schedules import LIMIT, Seam, outcome
from tests.sage.test_abstraction_queue import _GatedAbstractionProvider
from tests.sage.test_writer_reuse import _force, _processed, vault  # noqa: F401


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

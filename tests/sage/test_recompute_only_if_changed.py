"""Admission, preservation and lost races for conditional recomputation."""

import pytest

from sage.api.errors import (
    ProcessingAllowanceUnavailableError,
    RecomputePipelineAlreadyInFlightError,
)
from sage.models.enums import SourceType
from tests.helpers.pipeline_wait import await_pipeline_idle
from tests.sage.test_processing_allowance import (
    TEXT,
    _forget_allowance,
    _ledgers,
    _spend_calls,
    _state,
)
from tests.sage.test_processing_allowance import shipped as shipped
from tests.sage.test_processing_allowance import vault as vault


async def seed(vault):
    return await vault.ingest("test.md", TEXT, SourceType.MARKDOWN)


async def run(vault, d, reason="reader upgrade"):
    return await vault.ingestion.recompute_pipeline(
        d, only_if_changed=True, reprocessing_decision=reason
    )


async def idle(vault, d):
    return await await_pipeline_idle(vault.graph_store, d, service=vault.ingestion)


async def test_no_recorded_attempt_is_zero(vault, shipped, pg_pool):
    d = await seed(vault)
    await _forget_allowance(pg_pool, d)
    auth = vault.store.authorize_reprocessing
    assert await auth(d, 0, "first")
    assert not await auth(d, 1, "stale")
    assert await auth(d, None, "ordinary")


async def test_existing_call_regenerates(vault, shipped):
    d = await seed(vault)
    before = vault.abstraction.calls
    await vault.ingestion.recompute_pipeline(d, reprocessing_decision="ordinary")
    await idle(vault, d)
    assert vault.abstraction.calls > before


async def test_an_unchanged_document_is_only_stamped(vault, shipped, pg_pool):
    d = await seed(vault)
    svc = vault.ingestion
    adapter = svc.registered_adapters[SourceType.MARKDOWN]
    await vault.graph_store.update_document(d, {"adapter_version": "0.0.1"})

    async def snapshot():
        doc, chunks, stage = await _state(vault, d)
        return (
            doc.model_dump(exclude={"adapter_version"}),
            chunks,
            stage,
            await vault.store.read_embedding_vectors(d, list(range(len(chunks)))),
            await _ledgers(pg_pool, d),
            vault.abstraction.calls,
            list(vault.embedder.embedded),
        )

    before = await snapshot()
    adapter.projected.clear()
    assert (await run(vault, d))["status"] == "unchanged"
    assert (await vault.graph_store.get_document(d)).adapter_version == adapter.VERSION
    assert await snapshot() == before
    assert len(adapter.projected) == 1
    assert not svc.is_processing(d)
    assert (await run(vault, d))["status"] == "unchanged"


@pytest.mark.parametrize(
    "change", ["text", "new gap", "removed gap", "failed", "skipped", "no chunks"]
)
async def test_full_work_only_when_needed(vault, shipped, monkeypatch, change):
    d = await seed(vault)
    svc = vault.ingestion
    adapter = svc.registered_adapters[SourceType.MARKDOWN]
    original = adapter.project

    async def project(*args, **kwargs):
        p = await original(*args, **kwargs)
        if change == "new gap":
            p.projection_complete = False
            p.projection_limitations = ["unread page"]
        return p

    monkeypatch.setattr(adapter, "project", project)
    if change == "text":
        async with vault.store._pool.connection() as conn:
            await conn.execute(
                "UPDATE chunks SET content='previous reading' WHERE document_id=%s", (d,)
            )
    if change == "no chunks":
        await vault.store.remove_document(d)
    if change in ("failed", "skipped"):
        await vault.graph_store.update_document(
            d, {"pipeline_status": "failed" if change == "failed" else "abstraction_skipped"}
        )
    if change == "removed gap":
        async with vault.store._pool.connection() as conn:
            await conn.execute(
                """UPDATE documents SET processing_coverage=jsonb_set(
                processing_coverage,'{projection,limitations}',
                '["adapter_projection_limited"]') WHERE id=%s""",
                (d,),
            )
    adapter.projected.clear()
    before = vault.abstraction.calls
    result = await run(vault, d)
    assert len(adapter.projected) == 1
    if change == "removed gap":
        assert result["status"] == "unchanged"
    else:
        assert result["status"] == "recompute_pipeline_started"
        assert (await idle(vault, d)).pipeline_status == "abstraction_complete"
        assert vault.abstraction.calls > before


@pytest.mark.parametrize("changed", [True, False])
@pytest.mark.parametrize("when", ["projection", "status", "admission", "authorization", "attempt"])
async def test_other_process_wins(vault, shipped, monkeypatch, changed, when, pg_pool):
    d = await seed(vault)
    svc = vault.ingestion
    g = vault.graph_store
    if changed:
        await g.update_document(d, {"pipeline_status": "failed"})
    original = g.update_document

    prior = await _ledgers(pg_pool, d)
    winner_status = (
        ("failed" if changed else "abstraction_complete")
        if when in ("attempt", "projection", "authorization")
        else "projection_complete"
    )

    async def win(advance=True):
        await original(
            d,
            {"pipeline_status": winner_status, "adapter_version": "winner"},
            processing_stage="indexing" if advance else None,
        )

    compare = svc.compare_passages

    async def during_compare(*args, **kwargs):
        result = await compare(*args, **kwargs)
        if when in ("projection", "status"):
            await win(when == "projection")
        return "different" if changed else result

    monkeypatch.setattr(svc, "compare_passages", during_compare)

    async def at_update(*args, **kwargs):
        if when in ("admission", "attempt") or (not changed and when == "authorization"):
            await win(when != "admission")
        return await original(*args, **kwargs)

    monkeypatch.setattr(g, "update_document", at_update)
    authorize = vault.store.authorize_reprocessing

    async def at_auth(*args, **kwargs):
        if when == "authorization":
            await win()
        if when in ("projection", "status"):
            pytest.fail("opened after losing race")
        return await authorize(*args, **kwargs)

    monkeypatch.setattr(vault.store, "authorize_reprocessing", at_auth)
    with pytest.raises(RecomputePipelineAlreadyInFlightError):
        await run(vault, d)
    winner = await g.get_document(d)
    assert winner.adapter_version == "winner" and winner.pipeline_status == winner_status
    if when in ("projection", "status", "authorization"):
        assert await _ledgers(pg_pool, d) == prior


@pytest.mark.parametrize("served", [False, True])
async def test_exhausted_reason_never_queues(vault, shipped, pg_pool, served):
    d = await seed(vault)
    await vault.store.authorize_reprocessing(d, None, "again")
    await vault.ingestion.recompute_pipeline(d, reprocessing_decision="again")
    await idle(vault, d)
    await _spend_calls(pg_pool, d)
    update = {"pipeline_status": "failed"}
    if not served:
        update["semantic_abstract"] = None
    await vault.graph_store.update_document(d, update)
    with pytest.raises(ProcessingAllowanceUnavailableError) as exc:
        await run(vault, d, "again")
    assert exc.value.detail["reason"] == "spent"
    assert (await vault.graph_store.get_document(d)).pipeline_status == "failed"
    assert not vault.ingestion.is_processing(d)


@pytest.mark.parametrize("conditional_winner", [False, True])
async def test_overlapping_authorizations_keep_winners_decision(
    vault, shipped, monkeypatch, pg_pool, conditional_winner
):
    """Both services see the same attempt before either completes admission."""
    import asyncio

    from sage.adapters.content_store_postgres import PostgresContentStore
    from sage.services.ingestion import IngestionService
    from sage.storage.locks import DocumentLockManager

    d = await seed(vault)
    winner = vault.ingestion
    before = await vault.graph_store.update_document(
        d, {"pipeline_status": "failed", "adapter_version": "0.1.0"}
    )
    competitor = IngestionService(
        graph_store=vault.graph_store,
        lock_manager=DocumentLockManager(),
        content_store=PostgresContentStore(pg_pool),
        embedding_provider=vault.embedder,
        abstraction_provider=vault.abstraction,
        config=vault.config,
        source_adapters=winner.registered_adapters,
    )
    first_ready = asyncio.Event()
    second_ready = asyncio.Event()
    admitted = asyncio.Event()
    first_open = winner._open_allowances
    second_open = competitor._open_allowances

    async def first(*args, **kwargs):
        await first_open(*args, **kwargs)
        first_ready.set()
        await second_ready.wait()

    async def second(*args, **kwargs):
        try:
            await second_open(*args, **kwargs)
        finally:
            second_ready.set()
        await admitted.wait()

    monkeypatch.setattr(winner, "_open_allowances", first)
    monkeypatch.setattr(competitor, "_open_allowances", second)

    async def competing():
        await first_ready.wait()
        try:
            with pytest.raises(RecomputePipelineAlreadyInFlightError):
                await competitor.recompute_pipeline(
                    d, only_if_changed=True, reprocessing_decision="loser"
                )
        finally:
            second_ready.set()

    calls = vault.abstraction.calls
    try:
        async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
            tasks.create_task(competing())
            try:
                await winner.recompute_pipeline(
                    d, only_if_changed=conditional_winner, reprocessing_decision="winner"
                )
            finally:
                admitted.set()
        doc = await idle(vault, d)
        assert doc.pipeline_status == "abstraction_complete"
        assert doc.adapter_version == winner.registered_adapters[SourceType.MARKDOWN].VERSION
        assert doc.processing_coverage.attempt == before.processing_coverage.attempt + 1
        abstract, embedding = await _ledgers(pg_pool, d)
        assert abstract["calls"] == 1 and vault.abstraction.calls == calls + 1
        assert [ledger["authorization"]["decision"] for ledger in (abstract, embedding)] == [
            "winner",
            "winner",
        ]
    finally:
        await competitor.stop_worker()


@pytest.mark.parametrize("point", ["after opening", "after checks", "after update"])
async def test_recompute_rollback_preserves_served_attempt(
    vault, shipped, pg_pool, monkeypatch, point
):
    d = await seed(vault)
    await vault.graph_store.update_document(d, {"pipeline_status": "failed"})
    before = await _state(vault, d), await _ledgers(pg_pool, d)
    obj, method = {
        "after opening": (vault.ingestion, "_open_allowances"),
        "after checks": (vault.ingestion, "_refuse_uncovered_indexing"),
        "after update": (vault.graph_store, "update_document"),
    }[point]
    original = getattr(obj, method)

    async def interrupt(*args, **kwargs):
        await original(*args, **kwargs)
        raise OSError("disconnected")

    monkeypatch.setattr(obj, method, interrupt)
    with pytest.raises(OSError, match="disconnected"):
        await run(vault, d)
    assert (await _state(vault, d), await _ledgers(pg_pool, d)) == before
    assert not vault.ingestion.is_processing(d)


async def test_accounting_change_alone_overtakes_admission(vault, shipped, pg_pool, monkeypatch):
    from sage.adapters.content_store_postgres import PostgresContentStore

    d = await seed(vault)
    before = await vault.graph_store.update_document(d, {"pipeline_status": "failed"})
    check = vault.ingestion._refuse_uncovered_indexing

    async def compete(*args, **kwargs):
        await check(*args, **kwargs)
        assert await PostgresContentStore(pg_pool).authorize_reprocessing(d, None, "contender")

    monkeypatch.setattr(vault.ingestion, "_refuse_uncovered_indexing", compete)
    with pytest.raises(RecomputePipelineAlreadyInFlightError):
        await run(vault, d)
    assert await vault.graph_store.get_document(d) == before
    assert all(x["authorization"]["decision"] == "contender" for x in await _ledgers(pg_pool, d))
    assert not vault.ingestion.is_processing(d)


async def test_stub_admission_is_private_until_success(vault, shipped):
    import asyncio

    from sage.adapters.stubs import StubContentStore, StubGraphStore

    d = await seed(vault)
    doc = await vault.graph_store.get_document(d)
    graph = StubGraphStore()
    graph._docs[d] = doc
    store = StubContentStore()
    store.bind_processing_store(graph)
    attempt = doc.processing_coverage.attempt
    with pytest.raises(asyncio.CancelledError):
        async with store.recompute_admission(graph, d):
            assert await store.authorize_reprocessing(d, attempt, "temporary")
            assert d not in store._embedding_accounting and d not in store._abstraction_state
            assert await graph.update_document(
                d,
                {"pipeline_status": "projection_complete"},
                processing_stage="indexing",
                expected_processing_attempt=attempt,
                expected_pipeline_status=doc.pipeline_status,
            )
            raise asyncio.CancelledError
    assert await graph.get_document(d) == doc
    assert await graph.get_processing_stage(d) is None
    assert d not in store._embedding_accounting and d not in store._abstraction_state


@pytest.mark.parametrize("cause", ["spent", "lost"])
async def test_same_text_with_unfinished_work_is_not_unchanged(vault, shipped, cause):
    d = await seed(vault)
    dimension, limitation = {
        "spent": ("abstraction_evidence", "abstract_not_regenerated_allowance_spent"),
        "lost": ("passage_embeddings", "embedding_failed"),
    }[cause]
    async with vault.store._pool.connection() as conn:
        await conn.execute(
            "UPDATE documents SET processing_coverage=jsonb_set(processing_coverage,"
            "ARRAY[%s,'limitations'],%s::jsonb) WHERE id=%s",
            (dimension, f'["{limitation}"]', d),
        )
    assert (await run(vault, d))["status"] == "recompute_pipeline_started"
    await idle(vault, d)


async def test_a_document_with_no_attempt_can_be_admitted(vault, shipped, pg_pool):
    d = await seed(vault)
    await _forget_allowance(pg_pool, d)
    async with vault.store.recompute_admission(vault.graph_store, d):
        assert not await vault.store.authorize_reprocessing(d, 1, "stale")
        assert await vault.store.authorize_reprocessing(d, 0, "first")

"""Overlapping writers of one document settle without a deadlock.

A supersession, an update, a purge, an embedding step and the filter copy each
lock the documents row before any dependent row. An ordinary edge does not: its
foreign keys take a light lock on both documents after the edge row is written.
"""

import asyncio
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from psycopg import AsyncConnection

from sage.adapters.content_store_postgres import PostgresContentStore
from sage.adapters.interfaces import Chunk, NaturalKeyConflict
from sage.models.coverage import CoverageDimension
from sage.models.schemas import BulkLinkRequest, SetLifecycleRequest
from tests.helpers.writer_schedules import Seam, blocked_on, outcome
from tests.sage.conftest import stored_test_edge
from tests.sage.test_supersede_atomicity import _make_doc


@pytest.fixture
async def endpoints(graph_store):
    source = _make_doc("0000000a_source")
    target = _make_doc("0000000b_target").model_copy(update={"tags": ["original"]})
    await graph_store.insert_document(source)
    await graph_store.insert_document(target)
    return source, target


def edge_between(endpoints, edge_type):
    source, target = endpoints
    return stored_test_edge(
        id=str(uuid4()),
        created_at=datetime.now(timezone.utc),
        source_id=source.id,
        target_id=target.id,
        edge_type=edge_type,
    )


async def _tag_rows(store, document_id):
    async with store._pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT tag FROM document_tags WHERE document_id = %s", (document_id,)
        )
        return [row[0] for row in await cursor.fetchall()]


async def test_direct_supersedes_commit_preserves_existing_edge(
    graph_store, endpoints, monkeypatch
):
    """A compound supersede that waited out the same edge changes nothing."""
    winner = edge_between(endpoints, "supersedes")
    competitor = winner.model_copy(update={"id": str(uuid4())})
    seam = Seam(monkeypatch, graph_store, "_exec_insert_edge", after=True)
    async with seam.holding(graph_store.insert_edge(winner)) as writer:
        contender = asyncio.create_task(
            graph_store.supersede_atomic(
                winner.target_id, {"lifecycle_status": "archived"}, competitor
            )
        )
        await blocked_on(graph_store, seam.backend_pid, contender)
    assert await writer == (winner, True)
    with pytest.raises(NaturalKeyConflict):
        await contender
    assert (await graph_store.get_document(winner.target_id)).lifecycle_status == "active"
    assert await graph_store.get_edges_by_source(winner.source_id, "supersedes") == [winner]


@pytest.mark.parametrize("reference_first", [False, True])
async def test_reference_and_compound_supersede_do_not_wait_for_each_other(
    graph_store, endpoints, monkeypatch, reference_first
):
    supersedes = edge_between(endpoints, "supersedes")
    reference = edge_between(endpoints, "references")
    archive = graph_store.supersede_atomic(
        supersedes.target_id, {"lifecycle_status": "archived"}, supersedes
    )
    link = graph_store.insert_edge(reference)
    held = "_exec_insert_edge" if reference_first else "_exec_update_document"
    leading, following = (link, archive) if reference_first else (archive, link)
    # The second writer completes while the first still holds its locks.
    async with Seam(monkeypatch, graph_store, held, after=True).holding(leading) as writer:
        await following
    await writer
    assert await graph_store.get_edge(reference.id) == reference
    assert await graph_store.get_edge(supersedes.id) == supersedes
    assert (await graph_store.get_document(supersedes.target_id)).lifecycle_status == "archived"


async def test_tagged_purge_cascades_after_committed_retag(graph_store, endpoints, monkeypatch):
    source, target = endpoints
    reference = edge_between(endpoints, "references")
    await graph_store.insert_edge(reference)
    seam = Seam(monkeypatch, graph_store, "_exec_update_document", after=True)
    retag = graph_store.update_document(target.id, {"tags": ["replacement"]})
    async with seam.holding(retag) as writer:
        purge = asyncio.create_task(graph_store.remove_document(target.id))
        await blocked_on(graph_store, seam.backend_pid, purge)
    assert (await writer).tags == ["replacement"]
    await purge
    assert await graph_store.get_document(source.id) == source
    assert await graph_store.get_document(target.id) is None
    assert await graph_store.get_edge(reference.id) is None
    assert await _tag_rows(graph_store, target.id) == []


def _edge(source, target, edge_type):
    return stored_test_edge(
        id=str(uuid4()),
        created_at=datetime.now(timezone.utc),
        source_id=source.id,
        target_id=target.id,
        edge_type=edge_type,
    )


def _statement(prefix, *, after=False):
    return dict(
        when=lambda conn, sql, *args, **kwargs: isinstance(sql, str) and sql.startswith(prefix),
        after=after,
    )


def _refuse_deadlock(*results):
    assert "40P01" not in [getattr(result, "sqlstate", None) for result in results], results


# -- supersedes edge and compound supersede ---------------------------------


@pytest.mark.parametrize("on_conflict", ["noop", "raise"])
async def test_direct_supersedes_edge_waits_out_the_same_supersession(
    graph_store,
    endpoints,
    monkeypatch,
    on_conflict,
):
    edge = edge_between(endpoints, "supersedes")
    competitor = edge.model_copy(update={"id": str(uuid4())})
    seam = Seam(monkeypatch, graph_store, "_exec_update_document", after=True)
    compound = graph_store.supersede_atomic(edge.target_id, {"lifecycle_status": "archived"}, edge)
    async with seam.holding(compound) as writer:
        direct = asyncio.create_task(graph_store.insert_edge(competitor, on_conflict=on_conflict))
        await blocked_on(graph_store, seam.backend_pid, direct)
    superseded, linked = await outcome(writer), await outcome(direct)
    _refuse_deadlock(superseded, linked)
    assert superseded.lifecycle_status == "archived"
    if on_conflict == "noop":
        assert linked == (edge, False)
    else:
        assert isinstance(linked, NaturalKeyConflict)
    assert await graph_store.get_edges_by_target(edge.target_id, "supersedes") == [edge]


@pytest.mark.parametrize("overlap", [False, True])
async def test_link_and_lifecycle_supersede_both_settle(
    graph_store,
    endpoints,
    graph_ops_service,
    lifecycle_service,
    monkeypatch,
    overlap,
):
    """The same supersession asked for through both services; the batch finishes."""
    source, target = endpoints
    pair = {"source_id": source.id, "target_id": target.id}
    anchors = {"source_valid_from_version": source.id, "target_valid_from_version": target.id}
    links = BulkLinkRequest(
        items=[
            {**pair, "edge_type": "supersedes"},
            {**pair, **anchors, "edge_type": "references"},
        ]
    )
    transition = lifecycle_service._set_lifecycle(
        target.id, SetLifecycleRequest(action="supersede", successor_id=source.id)
    )
    if overlap:
        seam = Seam(monkeypatch, graph_store, "_exec_update_document", after=True)
        async with seam.holding(transition) as writer:
            linking = asyncio.create_task(graph_ops_service.create_edges(links))
            await blocked_on(graph_store, seam.backend_pid, linking)
        superseded, linked = await outcome(writer), await outcome(linking)
    else:
        superseded = await outcome(transition)
        linked = await outcome(graph_ops_service.create_edges(links))
    assert not isinstance(superseded, Exception), repr(superseded)
    assert not isinstance(linked, Exception), repr(linked)
    assert linked.success_count == 2
    assert (await graph_store.get_document(target.id)).lifecycle_status == "archived"
    assert len(await graph_store.get_edges_by_target(target.id)) == 2


async def test_reference_does_not_wait_for_a_direct_supersedes_edge(
    graph_store,
    endpoints,
    monkeypatch,
):
    supersedes = edge_between(endpoints, "supersedes")
    reference = edge_between(endpoints, "references")
    seam = Seam(monkeypatch, graph_store, "_exec_insert_edge", after=True)
    async with seam.holding(graph_store.insert_edge(supersedes)) as writer:
        await graph_store.insert_edge(reference)
    assert await writer == (supersedes, True)
    assert await graph_store.get_edge(reference.id) == reference


async def test_crossing_supersedes_edges_do_not_deadlock(
    graph_store,
    endpoints,
    monkeypatch,
):
    """Each names the other's locked target. Only the absence of a deadlock is claimed."""
    source, target = endpoints
    seam = Seam(monkeypatch, AsyncConnection, "execute", **_statement("INSERT INTO edges"))
    async with seam.holding(graph_store.insert_edge(_edge(source, target, "supersedes"))) as one:
        two = asyncio.create_task(graph_store.insert_edge(_edge(target, source, "supersedes")))
        await asyncio.wait({two}, timeout=1)
    _refuse_deadlock(await outcome(one), await outcome(two))


# -- purge ------------------------------------------------------------------


async def test_retag_that_waits_on_a_purge_finds_the_document_gone(
    graph_store,
    endpoints,
    monkeypatch,
):
    _, target = endpoints
    seam = Seam(
        monkeypatch,
        AsyncConnection,
        "execute",
        **_statement("DELETE FROM document_tags", after=True),
    )
    async with seam.holding(graph_store.remove_document(target.id)) as purge:
        retag = asyncio.create_task(
            graph_store.update_document(target.id, {"tags": ["replacement"]})
        )
        await blocked_on(graph_store, seam.backend_pid, retag)
    assert (await outcome(purge), await outcome(retag)) == (None, None)
    assert await graph_store.get_document(target.id) is None
    assert await _tag_rows(graph_store, target.id) == []


async def test_purge_takes_a_reference_that_lands_first(
    graph_store,
    endpoints,
    monkeypatch,
):
    """The purge waits for the uncommitted edge, then removes it with the rest."""
    source, target = endpoints
    reference = edge_between(endpoints, "references")
    seam = Seam(monkeypatch, graph_store, "_exec_insert_edge", after=True)
    async with seam.holding(graph_store.insert_edge(reference)) as writer:
        purge = asyncio.create_task(graph_store.remove_document(target.id))
        await blocked_on(graph_store, seam.backend_pid, purge)
    assert await writer == (reference, True)
    assert await outcome(purge) is None
    assert await graph_store.get_document(target.id) is None
    assert await graph_store.get_edge(reference.id) is None
    assert await graph_store.get_document(source.id) == source


async def test_purge_takes_the_link_of_a_new_version_that_lands_first(
    graph_store,
    endpoints,
    monkeypatch,
):
    """As if the purge had started just after the ingest: the new version stays."""
    _, target = endpoints
    newer = _make_doc("0000000c_newer")
    ingest = graph_store.insert_with_supersede_atomic(
        newer, target.id, {"lifecycle_status": "archived"}, _edge(newer, target, "supersedes")
    )
    seam = Seam(monkeypatch, graph_store, "_exec_insert_edge", after=True)
    async with seam.holding(ingest) as writer:
        purge = asyncio.create_task(graph_store.remove_document(target.id))
        await blocked_on(graph_store, seam.backend_pid, purge)
    inserted, _ = await writer
    assert await outcome(purge) is None
    assert await graph_store.get_document(target.id) is None
    assert await graph_store.get_document(newer.id) == inserted
    assert await graph_store.get_edges_by_source(newer.id) == []
    assert await graph_store.get_supersedes_lineage(newer.id) == [newer.id]


@pytest.mark.parametrize("purge_first", [False, True])
async def test_merge_and_purge_of_the_retired_document(
    graph_store,
    endpoints,
    monkeypatch,
    purge_first,
):
    survivor, retired = endpoints
    other = _make_doc("0000000c_other")
    await graph_store.insert_document(other)
    old = _edge(other, retired, "references")
    await graph_store.insert_edge(old)
    merged = _edge(survivor, retired, "merged_from")
    merge = graph_store.merge_atomic(merged, [old.id], retired.id)
    purge = graph_store.remove_document(retired.id)
    if purge_first:
        seam = Seam(monkeypatch, AsyncConnection, "execute", **_statement("DELETE FROM documents"))
        leading, following = purge, merge
    else:
        seam = Seam(monkeypatch, graph_store, "_exec_insert_edge", after=True)
        leading, following = merge, purge
    async with seam.holding(leading) as first:
        second = asyncio.create_task(following)
        await blocked_on(graph_store, seam.backend_pid, second)
    one, two = await outcome(first), await outcome(second)
    _refuse_deadlock(one, two)
    # Whichever ran first, the document is gone and nothing names it. A merge
    # that waited out the purge fails; the kind of error is not asserted here.
    assert one is None
    assert isinstance(two, Exception) is purge_first
    assert await graph_store.get_document(retired.id) is None
    assert await graph_store.get_edges_by_target(retired.id) == []


# -- filter columns on passages ---------------------------------------------


async def test_filter_sync_and_embedding_increment_do_not_deadlock(
    graph_store,
    endpoints,
    monkeypatch,
):
    """Reclaimed space can store a passage after its successors; written so here."""
    _, doc = endpoints
    content = PostgresContentStore(graph_store._pool)
    attempt = await content.begin_processing_attempt(doc.id)
    chunks = [
        Chunk(document_id=doc.id, heading_path=f"H{i}", content=f"text {i}", chunk_index=i)
        for i in (1, 2, 0)
    ]
    dims = {
        name: CoverageDimension()
        for name in ("projection", "keyword_indexing", "passage_embeddings")
    }
    assert await content.publish_processing(
        doc.id, attempt, dims, chunks=chunks, indexing_complete=False
    )
    vector = [0.1] * 768
    async with graph_store._pool.connection() as conn:
        rows = await conn.execute(
            "SELECT chunk_index FROM chunks WHERE document_id = %s ORDER BY ctid", (doc.id,)
        )
        order = [row[0] for row in await rows.fetchall()]
    assert order.index(1) < order.index(0), "the layout this schedule needs is absent"

    seam = Seam(
        monkeypatch, AsyncConnection, "execute", **_statement("UPDATE chunks SET emb", after=True)
    )
    increment = content.publish_embedding_increment(
        doc.id, attempt, {0: vector, 1: vector}, CoverageDimension()
    )
    async with seam.holding(increment) as embedding:
        sync = asyncio.create_task(
            content.update_chunk_metadata(doc.id, {"lifecycle_status": "archived"})
        )
        await blocked_on(graph_store, seam.backend_pid, sync)
    published, synced = await outcome(embedding), await outcome(sync)
    _refuse_deadlock(published, synced)
    assert (published, synced) == (True, None)
    stored = await content.get_all_chunks(doc.id)
    assert {chunk.lifecycle_status for chunk in stored} == {"archived"}


async def test_reference_does_not_wait_for_a_filter_sync(
    graph_store,
    endpoints,
    monkeypatch,
):
    _, target = endpoints
    reference = edge_between(endpoints, "references")
    content = PostgresContentStore(graph_store._pool)
    seam = Seam(
        monkeypatch, AsyncConnection, "execute", **_statement("UPDATE chunks SET", after=True)
    )
    sync = content.update_chunk_metadata(target.id, {"lifecycle_status": "archived"})
    async with seam.holding(sync) as writer:
        await graph_store.insert_edge(reference)
    assert await outcome(writer) is None
    assert await graph_store.get_edge(reference.id) == reference

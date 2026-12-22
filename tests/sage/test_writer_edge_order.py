"""Postgres concurrency controls for edge and document writes."""

import asyncio
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from psycopg.errors import ForeignKeyViolation

from sage.adapters.interfaces import NaturalKeyConflict
from tests.helpers.writer_schedules import Seam, blocked_on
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


async def test_purge_rolls_back_whole_when_a_reference_lands_first(
    graph_store, endpoints, monkeypatch
):
    """The edge commits, and the purge fails rather than orphaning it."""
    _, target = endpoints
    reference = edge_between(endpoints, "references")
    seam = Seam(monkeypatch, graph_store, "_exec_insert_edge", after=True)
    async with seam.holding(graph_store.insert_edge(reference)) as writer:
        purge = asyncio.create_task(graph_store.remove_document(target.id))
        await blocked_on(graph_store, seam.backend_pid, purge)
    assert await writer == (reference, True)
    with pytest.raises(ForeignKeyViolation):
        await purge
    assert await graph_store.get_document(target.id) == target
    assert await _tag_rows(graph_store, target.id) == ["original"]
    assert await graph_store.get_edge(reference.id) == reference

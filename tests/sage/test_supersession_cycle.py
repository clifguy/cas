"""No request, and no pair of overlapping requests, makes a supersession chain loop.

``supersedes`` points from the newer document to the older one. A chain has a
newest document only while following those edges never leads back to its start.
"""

import asyncio
from unittest.mock import AsyncMock

import pytest
from psycopg import AsyncConnection
from psycopg.errors import UniqueViolation

from sage.adapters.content_store_postgres import PostgresContentStore
from sage.adapters.interfaces import ContentAlreadyHeld, SupersessionCycle
from sage.models.schemas import (
    BulkLifecycleRequest,
    BulkLinkRequest,
    LinkRequest,
    SetLifecycleRequest,
)
from sage.storage.postgres.graph_store import PostgresGraphStore
from sage.storage.postgres.pool import pool_from_conninfo
from tests.helpers.writer_schedules import LIMIT, Seam, assert_refused, blocked_on, outcome
from tests.sage.conftest import store_unchecked_supersession
from tests.sage.test_supersede_atomicity import _make_doc
from tests.sage.test_writer_edge_order import (  # noqa: F401
    _edge,
    _refuse_deadlock,
    _statement,
    endpoints,
)

CODE = "supersession_cycle"
ROUTES = ["lifecycle", "link"]


@pytest.fixture
async def documents(graph_store):
    """Five documents in id order, none superseding another."""
    docs = [_make_doc(f"0000000{letter}_{letter}") for letter in "abcde"]
    for doc in docs:
        await graph_store.insert_document(doc)
    return docs


@pytest.fixture
def supersede(graph_ops_service, lifecycle_service):
    """Ask for one supersession through a service; return its result or its refusal."""

    async def ask(route, successor, predecessor):
        if route == "lifecycle":
            request = SetLifecycleRequest(action="supersede", successor_id=successor.id)
            return await outcome(lifecycle_service._set_lifecycle(predecessor.id, request))
        request = LinkRequest(
            source_id=successor.id, target_id=predecessor.id, edge_type="supersedes"
        )
        return await outcome(graph_ops_service._create_edge(request))

    return ask


async def _snapshot(store, docs):
    ids = [doc.id for doc in docs]
    edges = [e for i in ids for e in await store.get_edges_by_source(i)]
    async with store._pool.connection() as conn:
        rows = await conn.execute(
            "SELECT id, is_chain_head FROM documents WHERE id = ANY(%s) ORDER BY id", (ids,)
        )
        heads = await rows.fetchall()
    return [await store.get_document(i) for i in ids], sorted(edges, key=lambda e: e.id), heads


async def _looping(store, docs):
    """The documents from which following supersedes edges leads back to the start."""
    return [
        doc.id
        for doc in docs
        for step in await store.get_edges_by_source(doc.id, "supersedes")
        if doc.id in await store.get_supersedes_lineage(step.target_id)
    ]


# --- One request after another ---------------------------------------------


@pytest.mark.parametrize("route", ROUTES)
async def test_reverse_supersession_is_refused(
    graph_store,
    endpoints,  # noqa: F811
    graph_ops_service,
    lifecycle_service,
    route,
):
    source, target = (document.id for document in endpoints)

    async def supersede(successor, predecessor):
        if route == "lifecycle":
            request = SetLifecycleRequest(action="supersede", successor_id=successor)
            return await outcome(lifecycle_service._set_lifecycle(predecessor, request))
        item = {"source_id": successor, "target_id": predecessor, "edge_type": "supersedes"}
        return await outcome(graph_ops_service.create_edges(BulkLinkRequest(items=[item])))

    await supersede(source, target)
    await supersede(target, source)
    edges = [
        bool(await graph_store.find_edge_by_natural_key(a, b, "supersedes"))
        for a, b in ((source, target), (target, source))
    ]
    assert edges == [True, False]


@pytest.mark.parametrize("length", [2, 3, 4])
@pytest.mark.parametrize("route", ROUTES)
async def test_refused_supersession_names_both_documents_and_changes_nothing(
    graph_store, documents, supersede, route, length
):
    chain = documents[:length]
    for newer, older in zip(chain, chain[1:]):
        assert not isinstance(await supersede("lifecycle", newer, older), Exception)
    before = await _snapshot(graph_store, documents)
    result = await supersede(route, chain[-1], chain[0])
    assert_refused(result, CODE, 409, predecessor_id=chain[0].id, successor_id=chain[-1].id)
    assert await _snapshot(graph_store, documents) == before


@pytest.mark.parametrize("route", ROUTES)
async def test_bulk_refusal_is_one_items_error(
    graph_store, documents, graph_ops_service, lifecycle_service, route
):
    a, b, c, d, _ = (doc.id for doc in documents)
    pairs = [(a, b), (b, a), (c, d)]
    if route == "link":
        items = [{"source_id": s, "target_id": t, "edge_type": "supersedes"} for s, t in pairs]
        result = await graph_ops_service.create_edges(BulkLinkRequest(items=items))
    else:
        # b supersedes a would find a still active, so only the loop refuses it.
        items = [{"document_id": t, "action": "supersede", "successor_id": s} for s, t in pairs]
        result = await lifecycle_service.bulk_set_lifecycle(BulkLifecycleRequest(items=items))
    assert [item.status for item in result.results] == ["success", "error", "success"]
    assert result.results[1].error["error"] == CODE


# --- Dry runs ---------------------------------------------------------------


@pytest.fixture
def preview(graph_ops_service, lifecycle_service):
    async def ask(route, pairs, dry_run=True):
        if route == "lifecycle":
            items = [{"document_id": t, "action": "supersede", "successor_id": s} for s, t in pairs]
            request = BulkLifecycleRequest(items=items, dry_run=dry_run)
            return (await lifecycle_service.bulk_set_lifecycle(request)).results
        items = [{"source_id": s, "target_id": t, "edge_type": "supersedes"} for s, t in pairs]
        request = BulkLinkRequest(items=items, dry_run=dry_run)
        return (await graph_ops_service.create_edges(request)).results

    return ask


@pytest.mark.parametrize("length", [2, 3])
@pytest.mark.parametrize("route", ROUTES)
async def test_dry_run_refuses_what_the_real_call_refuses(
    graph_store, documents, supersede, preview, route, length
):
    chain = documents[:length]
    for newer, older in zip(chain, chain[1:]):
        await supersede("lifecycle", newer, older)
    before = await _snapshot(graph_store, documents)
    pairs = [(chain[-1].id, chain[0].id), (documents[3].id, documents[4].id)]
    dry = await preview(route, pairs)
    assert await _snapshot(graph_store, documents) == before
    real = await preview(route, pairs, dry_run=False)
    assert [r.status for r in dry] == [r.status for r in real] == ["error", "success"]
    assert dry[0].error == real[0].error
    assert dry[0].error["error"] == CODE


async def test_dry_run_link_of_a_stored_edge_inside_a_loop_previews_it(
    graph_store, documents, preview
):
    a, b = (doc.id for doc in documents[:2])
    await store_unchecked_supersession(graph_store, a, b)
    await store_unchecked_supersession(graph_store, b, a)
    stored = await graph_store.find_edge_by_natural_key(b, a, "supersedes")
    [result] = await preview("link", [(b, a)])
    assert result.status == "success", result
    assert stored.id in result.model_dump_json()


@pytest.mark.parametrize("route", ROUTES)
async def test_dry_run_of_a_new_version_onto_a_chain_still_previews(
    documents, supersede, preview, route
):
    a, b, c, *_ = documents
    await supersede("lifecycle", a, b)
    [result] = await preview(route, [(c.id, a.id)])
    assert result.status == "success", result


# --- Overlapping requests --------------------------------------------------


async def _overlap(monkeypatch, store, first, second):
    """Run ``second`` against ``first`` held just before its edge is written."""
    seam = Seam(monkeypatch, AsyncConnection, "execute", **_statement("INSERT INTO edges"))
    async with seam.holding(first) as leading:
        following = asyncio.create_task(second)
        await blocked_on(store, seam.backend_pid, following)
    return await outcome(leading), await outcome(following)


async def test_crossing_supersessions_on_the_same_two_documents(
    graph_store, documents, monkeypatch
):
    a, b = documents[:2]
    results = await _overlap(
        monkeypatch,
        graph_store,
        graph_store.insert_edge(_edge(a, b, "supersedes")),
        graph_store.supersede_atomic(
            a.id, {"lifecycle_status": "archived"}, _edge(b, a, "supersedes")
        ),
    )
    _refuse_deadlock(*results)
    assert await _looping(graph_store, documents) == []
    assert isinstance(results[1], SupersessionCycle)
    assert (await graph_store.get_document(a.id)).lifecycle_status == "active"


async def test_crossing_supersessions_with_no_document_in_common(
    graph_store, documents, supersede, monkeypatch
):
    a_new, a_old, b_new, b_old, _ = documents
    await supersede("link", a_new, a_old)
    await supersede("link", b_new, b_old)
    results = await _overlap(
        monkeypatch,
        graph_store,
        supersede("lifecycle", a_old, b_new),
        supersede("lifecycle", b_old, a_new),
    )
    assert await _looping(graph_store, documents) == []
    assert not isinstance(results[0], Exception)
    assert_refused(results[1], CODE, 409, predecessor_id=a_new.id, successor_id=b_old.id)


@pytest.fixture
async def other_store(graph_store, pg_dsn, pg_schema):
    """A second store on its own pool over the same schema, as another process has."""
    pool = pool_from_conninfo(pg_dsn, search_path=f"{pg_schema},public")
    await pool.open()
    store = PostgresGraphStore(pool)
    await store.initialize()
    try:
        yield store
    finally:
        await store.close()
        await pool.close()


async def test_crossing_supersessions_from_two_store_instances(
    graph_store, other_store, documents, monkeypatch
):
    a, b = documents[:2]
    results = await _overlap(
        monkeypatch,
        graph_store,
        graph_store.insert_edge(_edge(a, b, "supersedes")),
        other_store.insert_edge(_edge(b, a, "supersedes")),
    )
    assert await _looping(graph_store, documents) == []
    assert isinstance(results[1], SupersessionCycle)


async def test_overlap_in_a_bulk_link_call_is_that_items_error(
    graph_store, documents, graph_ops_service, monkeypatch
):
    a, b, c, d, _ = documents
    items = [
        {"source_id": s.id, "target_id": t.id, "edge_type": "supersedes"}
        for s, t in ((b, a), (c, d))
    ]
    results = await _overlap(
        monkeypatch,
        graph_store,
        graph_store.insert_edge(_edge(a, b, "supersedes")),
        graph_ops_service.create_edges(BulkLinkRequest(items=items)),
    )
    assert not isinstance(results[1], Exception), results[1]
    assert [item.status for item in results[1].results] == ["error", "success"]
    assert results[1].results[0].error["error"] == CODE


@pytest.mark.parametrize("second", ["another successor", "a stored link again"])
async def test_supersession_on_a_chain_that_just_grew_does_not_deadlock(
    graph_store, documents, monkeypatch, second
):
    """The first holds its documents when it finds an older one the second has locked."""
    older, named, first_new, second_new, _ = documents
    grew = _edge(named, older, "supersedes")
    walk = "_exec_supersedes_lineage"
    before_locks = Seam(monkeypatch, graph_store, walk, after=True)
    under_locks = Seam(
        monkeypatch,
        graph_store,
        walk,
        when=lambda conn, *args: (
            before_locks.release.is_set() and conn.info.backend_pid == before_locks.backend_pid
        ),
    )
    async with asyncio.timeout(10):
        one = asyncio.create_task(graph_store.insert_edge(_edge(first_new, named, "supersedes")))
        await before_locks.reached.wait()
        await graph_store.insert_edge(grew)
        before_locks.release.set()
        await under_locks.reached.wait()
        other = (
            _edge(second_new, named, "supersedes")
            if second == "another successor"
            else _edge(named, older, "supersedes")
        )
        two = asyncio.create_task(graph_store.insert_edge(other, on_conflict="noop"))
        await blocked_on(graph_store, under_locks.backend_pid, two)
        under_locks.release.set()
        results = [await outcome(one), await outcome(two)]
    _refuse_deadlock(*results)
    assert [created for _, created in results] == [True, second == "another successor"]


async def test_two_requests_that_cross_while_both_chains_grow_do_not_loop(
    graph_store, documents, monkeypatch
):
    """Neither request saw, before it waited, the document the other starts from."""
    a, b, c, d, _ = documents
    walks = [
        Seam(
            monkeypatch,
            graph_store,
            "_exec_supersedes_lineage",
            when=lambda conn, start, *rest, wanted=wanted: start == wanted,
            after=True,
        )
        for wanted in (b.id, d.id)
    ]
    async with asyncio.timeout(10):
        one = asyncio.create_task(graph_store.insert_edge(_edge(a, b, "supersedes")))
        two = asyncio.create_task(graph_store.insert_edge(_edge(c, d, "supersedes")))
        for walk in walks:
            await walk.reached.wait()
        for newer, older in ((b, c), (d, a)):
            await graph_store.insert_edge(_edge(newer, older, "supersedes"))
        for walk in walks:
            walk.release.set()
        results = [await outcome(one), await outcome(two)]
    assert await _looping(graph_store, documents) == []
    _refuse_deadlock(*results)
    assert [isinstance(r, SupersessionCycle) for r in results].count(True) == 1


async def test_reference_edge_does_not_wait_for_a_chain_lock(graph_store, documents, monkeypatch):
    newest, middle, oldest, other, _ = documents
    await graph_store.insert_edge(_edge(middle, oldest, "supersedes"))
    seam = Seam(monkeypatch, graph_store, "_exec_insert_edge", after=True)
    async with seam.holding(graph_store.insert_edge(_edge(newest, middle, "supersedes"))) as writer:
        await graph_store.insert_edge(_edge(other, oldest, "references"))
    assert (await writer)[1]


async def test_new_versions_that_share_content_end_beside_a_supersession_of_their_chain(
    graph_store, other_store, documents, monkeypatch
):
    """One waits for a version's row holding its content's lock, the next for that lock."""
    newest, middle, oldest, first, second = documents
    await graph_store.insert_edge(_edge(middle, oldest, "supersedes"))
    seam = Seam(monkeypatch, graph_store, "_exec_insert_edge", after=True)

    def arrive(predecessor):
        new = _make_doc(f"1{predecessor.id[1:8]}_new").model_copy(
            update={"source_content_hash": first.source_content_hash[::-1]}
        )
        return asyncio.create_task(
            outcome(
                other_store.insert_with_supersede_atomic(
                    new,
                    predecessor.id,
                    {"lifecycle_status": "archived"},
                    _edge(new, predecessor, "supersedes"),
                    refuse_duplicate=True,
                )
            )
        )

    async with seam.holding(graph_store.insert_edge(_edge(newest, middle, "supersedes"))) as writer:
        one = arrive(oldest)
        one_pid = await _waiter(graph_store, seam.backend_pid)
        two = arrive(second)
        await blocked_on(graph_store, one_pid, two)
    assert (await writer)[1]
    async with asyncio.timeout(LIMIT):
        results = [await one, await two]
    _refuse_deadlock(*results)
    assert not isinstance(results[0], Exception), results[0]
    assert isinstance(results[1], ContentAlreadyHeld)
    assert (await graph_store.get_document(second.id)).lifecycle_status == "active"


async def test_a_supersession_cancelled_while_it_waits_for_the_chain_leaves_nothing(
    graph_store, documents, lifecycle_service, monkeypatch
):
    newest, middle, oldest, other, _ = documents
    await graph_store.insert_edge(_edge(middle, oldest, "supersedes"))
    seam = Seam(monkeypatch, graph_store, "_exec_insert_edge", after=True)
    item = {"document_id": middle.id, "action": "supersede", "successor_id": other.id}
    request = BulkLifecycleRequest(items=[item])
    async with seam.holding(graph_store.insert_edge(_edge(newest, oldest, "supersedes"))) as writer:
        waiting = asyncio.create_task(lifecycle_service.bulk_set_lifecycle(request))
        await blocked_on(graph_store, seam.backend_pid, waiting)
        waiting.cancel()
        assert isinstance(await outcome(waiting), asyncio.CancelledError)
        assert await graph_store.get_edges_by_source(other.id) == []
        assert (await graph_store.get_document(middle.id)).lifecycle_status == "active"
    assert (await writer)[1]
    result = await lifecycle_service.bulk_set_lifecycle(request)
    assert [item.status for item in result.results] == ["success"]


async def _waiter(store, backend_pid):
    """The backend of the session that waits for ``backend_pid``, once there is one."""
    async with asyncio.timeout(LIMIT), store._pool.connection() as observer:
        while True:
            found = await observer.execute(
                "SELECT pid FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))",
                (backend_pid,),
            )
            if row := await found.fetchone():
                return row[0]
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("step", ["old errors", "passage structure", "keyword vector"])
async def test_a_migration_step_on_the_whole_vault_does_not_deadlock_a_supersession(
    graph_store, other_store, monkeypatch, step
):
    """Whichever version the step waits for, it holds none that a supersession needs first."""
    content = PostgresContentStore(other_store._pool)
    if step == "keyword vector":
        monkeypatch.setattr(content, "_vector_is_current", AsyncMock(return_value=False))

    async def migrate(versions):
        if step == "old errors":
            return await other_store.clear_pipeline_error_for_statuses(
                [versions[0].pipeline_status]
            )
        return await content.migrate_indexed_structure([(doc.id, "h", "s") for doc in versions])

    for held in range(1, 7):
        # Written newest first, so that the stored order is not the id order.
        *versions, new = [_make_doc(f"{held}000000{n}_v") for n in range(9)]
        for doc in (new, *reversed(versions)):
            await graph_store.insert_document(doc.model_copy(update={"pipeline_error": "old"}))
        for newer, older in reversed(list(zip(versions[1:], versions))):
            await graph_store.insert_edge(_edge(newer, older, "supersedes"))
        async with graph_store._pool.connection() as conn:
            await conn.execute("DELETE FROM chunks")
            for doc in reversed(versions):
                await conn.execute(
                    "INSERT INTO chunks (document_id, heading_path, content, chunk_index)"
                    " VALUES (%s, 'h', 't', 0)",
                    (doc.id,),
                )
            await conn.execute("ANALYZE chunks")  # a planner without figures sorts anyway
        async with graph_store._pool.connection() as conn, conn.transaction():
            await conn.execute(
                "SELECT 1 FROM documents WHERE id = %s FOR UPDATE", (versions[held].id,)
            )
            migrating = asyncio.create_task(outcome(migrate(versions)))
            step_pid = await _waiter(graph_store, conn.info.backend_pid)
            link = graph_store.insert_edge(_edge(new, versions[-1], "supersedes"))
            linking = asyncio.create_task(outcome(link))
            await blocked_on(graph_store, step_pid, linking)
        async with asyncio.timeout(LIMIT):
            results = [await migrating, await linking]
        _refuse_deadlock(*results)
        assert results[0] == len(versions) + (step == "old errors")
        assert results[1][1], results[1]


async def test_clearing_old_errors_changes_no_row_while_it_waits_for_another(
    graph_store, other_store
):
    """An edit of the row it waits for can meet a unique value of a row it holds."""
    await graph_store.ensure_tier3_unique_index("note", "ref")
    first, second = (_make_doc(f"0000000{n}_n") for n in "12")
    for doc, ref in ((first, "one"), (second, "two")):
        await graph_store.insert_document(
            doc.model_copy(
                update={
                    "doc_type": "note",
                    "tier3_metadata": {"ref": ref},
                    "pipeline_error": "old",
                }
            )
        )
    async with graph_store._pool.connection() as conn:
        with pytest.raises(UniqueViolation):
            async with conn.transaction():
                await conn.execute(
                    "SELECT 1 FROM documents WHERE id = %s FOR NO KEY UPDATE", (second.id,)
                )
                clearing = asyncio.create_task(
                    other_store.clear_pipeline_error_for_statuses([first.pipeline_status])
                )
                await blocked_on(graph_store, conn.info.backend_pid, clearing)
                await conn.execute(
                    'UPDATE documents SET tier3_metadata = tier3_metadata || \'{"ref": "one"}\''
                    " WHERE id = %s",
                    (second.id,),
                )
    assert await clearing == 2


# --- What must not change --------------------------------------------------


async def test_relinking_a_stored_edge_inside_a_stored_loop_returns_it(
    graph_store, documents, supersede
):
    a, b = documents[:2]
    await store_unchecked_supersession(graph_store, a.id, b.id)
    await store_unchecked_supersession(graph_store, b.id, a.id)
    stored = await graph_store.find_edge_by_natural_key(b.id, a.id, "supersedes")
    assert await supersede("link", b, a) == (stored, False)


@pytest.mark.parametrize("route", ROUTES)
async def test_a_document_outside_a_stored_loop_can_supersede_one_inside(
    graph_store, documents, supersede, route
):
    a, b, c, *_ = documents
    await store_unchecked_supersession(graph_store, a.id, b.id)
    await store_unchecked_supersession(graph_store, b.id, a.id)
    async with asyncio.timeout(5):
        result = await supersede(route, c, a)
    assert not isinstance(result, Exception), result


async def test_a_second_successor_is_still_accepted(documents, supersede):
    a, b, c, *_ = documents
    await supersede("lifecycle", a, b)
    assert not isinstance(await supersede("link", c, b), Exception)
    assert not isinstance(await supersede("link", a, c), Exception)


@pytest.mark.parametrize("write", ["insert_edge", "supersede_atomic"])
async def test_only_the_loop_closing_replaced_edge_is_deleted(graph_store, documents, write):
    a, b, c, *_ = documents
    closing, beside = _edge(b, a, "supersedes"), _edge(b, c, "supersedes")
    for stored in (closing, beside):
        await graph_store.insert_edge(stored)
    new, replacing = _edge(a, b, "supersedes"), [closing.id, beside.id]
    if write == "insert_edge":
        await graph_store.insert_edge(new, replacing=replacing)
    else:
        await graph_store.supersede_atomic(
            b.id, {"lifecycle_status": "archived"}, new, replacing=replacing
        )
    assert await graph_store.get_edge(closing.id) is None
    assert await graph_store.get_edge(beside.id) == beside


async def test_a_loop_left_by_no_replaced_edge_is_refused_and_deletes_nothing(
    graph_store, documents
):
    a, b, c, *_ = documents
    stored = [_edge(b, a, "supersedes"), _edge(b, c, "supersedes"), _edge(c, a, "supersedes")]
    for edge in stored:
        await graph_store.insert_edge(edge)
    result = await outcome(
        graph_store.insert_edge(_edge(a, b, "supersedes"), replacing=[stored[0].id])
    )
    assert isinstance(result, SupersessionCycle)
    assert [await graph_store.get_edge(edge.id) for edge in stored] == stored


async def test_store_transactions_are_read_committed(graph_store):
    async with graph_store._pool.connection() as conn:
        row = await (await conn.execute("SHOW transaction_isolation")).fetchone()
    assert row[0] == "read committed"

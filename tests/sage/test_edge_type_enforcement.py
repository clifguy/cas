"""Database-enforced vault edge definitions (CAS-ADR-063)."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from sage.adapters.stubs import StubGraphStore
from sage.models.edge_registry import EdgeTypeRegistry
from sage.models.enums import ResolutionPolicy
from sage.models.schemas import BulkLinkRequest, Edge, StagingEdge
from sage.services.graph_ops import GraphOpsService
from sage.storage.postgres.graph_store import PostgresGraphStore
from sage.storage.postgres.pool import pool_from_conninfo
from sage.storage.postgres.schema import bootstrap_schema
from tests.sage.test_traverse_anchors import _id, _seed_docs
from tests.sage.test_vault_config_postgres import connection as postgres_connection

connection = postgres_connection


async def query(conn, text, params=()):
    return await (await conn.execute(text, params)).fetchall()


async def auxiliary(conn, schema, *, writable=True):
    await conn.execute(
        sql.SQL(
            "INSERT INTO {} VALUES ('covers', 'transitive_both', 'auxiliary', %s, 'Coverage')"
        ).format(sql.Identifier(schema, "edge_type_definitions")),
        (writable,),
    )


def edge(name="covers", *, policy="transitive_both"):
    return Edge(
        id=str(uuid4()),
        source_id=_id("source"),
        target_id=_id("target"),
        edge_type=name,
        resolution_policy=policy,
        source_valid_from_version=_id("source") if policy == "transitive_both" else None,
        target_valid_from_version=_id("target") if policy == "transitive_both" else None,
        created_at=datetime.now(timezone.utc),
    )


def staging(name="covers"):
    return StagingEdge(
        id=str(uuid4()),
        source_id=_id("source"),
        target_id=_id("target"),
        edge_type=name,
        inference_evidence="test",
        created_at=datetime.now(timezone.utc),
    )


@pytest.fixture
async def definitions_schema(connection, pg_dsn):
    name = "b4_enforce_" + uuid4().hex[:16]
    await bootstrap_schema(connection, schema=name)
    async with pool_from_conninfo(pg_dsn, search_path=f"{name},public") as pool:
        store = PostgresGraphStore(pool)
        await _seed_docs(store, _id("source"), _id("target"))
        yield name, store
    await connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))


async def definitions(conn, name):
    return await query(
        conn,
        sql.SQL("SELECT * FROM {} ORDER BY name").format(
            sql.Identifier(name, "edge_type_definitions")
        ),
    )


async def test_bootstrap_twice_is_a_noop_and_seeds_eight_rows(connection, definitions_schema):
    name, _ = definitions_schema
    expected = sorted(
        (d.edge_type, d.resolution_policy.value, d.origin, d.writable, d.description)
        for d in EdgeTypeRegistry.default().entries()
        if d.origin != "auxiliary"
    )
    assert len(expected) == 8
    before = await definitions(connection, name)
    assert before == expected
    await bootstrap_schema(connection, schema=name)
    assert await definitions(connection, name) == before


@pytest.mark.parametrize(
    "assignment", ["name = 'other'", "resolution_policy = 'none'", "origin = 'standard'"]
)
async def test_trigger_refuses_update_of_name_policy_or_origin(
    connection, definitions_schema, assignment
):
    name, _ = definitions_schema
    await auxiliary(connection, name)
    table = sql.Identifier(name, "edge_type_definitions")
    with pytest.raises(psycopg.errors.CheckViolation) as exc:
        await connection.execute(
            sql.SQL("UPDATE {} SET {} WHERE name = 'covers'").format(table, sql.SQL(assignment))
        )
    assert exc.value.diag.constraint_name == "edge_type_definitions_immutable"
    for built_in in ("supersedes", "sync_target"):
        with pytest.raises(psycopg.errors.CheckViolation) as exc:
            await connection.execute(
                sql.SQL("DELETE FROM {} WHERE name = %s").format(table), (built_in,)
            )
        assert exc.value.diag.constraint_name == "edge_type_definitions_builtin_kept"
    await connection.execute(
        sql.SQL(
            "UPDATE {} SET description = 'Updated', writable = false WHERE name = 'covers'"
        ).format(table)
    )
    assert ("covers", "transitive_both", "auxiliary", False, "Updated") in await definitions(
        connection, name
    )


async def test_not_writable_name_is_refused_on_both_tables(
    connection, definitions_schema, minimal_config
):
    name, store = definitions_schema
    await auxiliary(connection, name, writable=False)
    for write, item in ((store.insert_edge, edge()), (store.insert_staging_edge, staging())):
        with pytest.raises(Exception, match="writ") as error:
            await write(item)
        assert type(error.value).__name__ == "EdgeTypeNotWritable"
    rows = await store.list_edge_type_definitions()
    ops = GraphOpsService(store, minimal_config, EdgeTypeRegistry.from_definitions(rows))
    result = await ops.create_edges(bulk("covers"))
    assert result.results[0].error["error"] == "retired_edge_type"


async def insert_raw_edge(conn, target_schema):
    await conn.execute(
        sql.SQL(
            "INSERT INTO {} (id, source_id, target_id, edge_type, resolution_policy, created_at)"
            " VALUES (%s, %s, %s, 'covers', 'transitive_both', %s)"
        ).format(sql.Identifier(target_schema, "edges")),
        (str(uuid4()), _id("source"), _id("target"), datetime.now(timezone.utc).isoformat()),
    )


async def delete_definition(conn, name):
    await conn.execute(
        sql.SQL("DELETE FROM {} WHERE name = 'covers'").format(
            sql.Identifier(name, "edge_type_definitions")
        )
    )


async def test_definition_delete_waits_on_uncommitted_edge_insert_then_is_refused(
    connection, definitions_schema, pg_dsn
):
    name, _ = definitions_schema
    await auxiliary(connection, name)
    async with (
        await psycopg.AsyncConnection.connect(pg_dsn, autocommit=True) as first,
        await psycopg.AsyncConnection.connect(pg_dsn, autocommit=True) as second,
    ):
        async with first.transaction():
            await insert_raw_edge(first, name)
            deletion = asyncio.create_task(delete_definition(second, name))
            try:
                async with asyncio.timeout(5):
                    while not deletion.done():
                        (blockers,) = await query(
                            connection, "SELECT pg_blocking_pids(%s)", (second.info.backend_pid,)
                        )
                        if blockers[0]:
                            assert blockers[0] == [first.info.backend_pid]
                            break
                        await asyncio.sleep(0.01)
                    else:
                        await deletion
                        pytest.fail("definition delete completed before edge insertion committed")
            except BaseException:
                deletion.cancel()
                await asyncio.gather(deletion, return_exceptions=True)
                raise
        with pytest.raises(psycopg.errors.ForeignKeyViolation) as exc:
            await asyncio.wait_for(deletion, timeout=5)
        assert exc.value.diag.constraint_name in {
            "edges_edge_type_fkey",
            "edges_edge_type_policy_fkey",
        }


async def test_staged_candidate_blocks_definition_delete(connection, definitions_schema):
    name, store = definitions_schema
    await auxiliary(connection, name)
    await store.insert_staging_edge(staging())
    with pytest.raises(psycopg.errors.ForeignKeyViolation) as exc:
        await delete_definition(connection, name)
    assert exc.value.diag.constraint_name == "staging_edges_edge_type_fkey"


def bulk(*names):
    return BulkLinkRequest(
        items=[
            {
                "source_id": _id("source"),
                "target_id": _id("target"),
                "edge_type": name,
                "source_valid_from_version": _id("source"),
                "target_valid_from_version": _id("target"),
            }
            for name in names
        ]
    )


async def test_create_edges_item_isolation_after_key_violation(definitions_schema, minimal_config):
    _, store = definitions_schema
    # The default registry still knows covers, so only the database can refuse it.
    ops = GraphOpsService(store, minimal_config)
    result = await ops.create_edges(bulk("covers", "references", "references"))
    invalid, created, existing = result.results
    assert invalid.error is not None and invalid.error["error"] == "undeclared_edge_type"
    assert created.created and existing.created is False
    assert created.edge.id == existing.edge.id
    assert await store.get_total_edge_count() == 1


async def test_key_violation_is_translated_not_raised_raw(
    connection, definitions_schema, minimal_config
):
    name, store = definitions_schema
    await auxiliary(connection, name)
    # This service's default registry agrees with the initial table entry.
    ops = GraphOpsService(store, minimal_config)
    await delete_definition(connection, name)
    for write, item in ((store.insert_edge, edge()), (store.insert_staging_edge, staging())):
        with pytest.raises(Exception, match="covers") as error:
            await write(item)
        assert type(error.value).__name__ == "EdgeTypeNotDefined"
    result = await ops.create_edges(bulk("covers"))
    assert result.results[0].error["error"] == "undeclared_edge_type"


async def test_seed_name_clash_keeps_existing_row_and_is_reported(
    connection, definitions_schema, caplog
):
    name, _ = definitions_schema
    async with connection.transaction():
        await connection.execute(
            sql.SQL("SET LOCAL search_path TO {}, public").format(sql.Identifier(name))
        )
        await connection.execute(
            "ALTER TABLE edge_type_definitions DISABLE TRIGGER trg_edge_type_definition_guard"
        )
        await connection.execute(
            "UPDATE edge_type_definitions SET origin = 'auxiliary' WHERE name = 'references'"
        )
        await connection.execute(
            "ALTER TABLE edge_type_definitions ENABLE TRIGGER trg_edge_type_definition_guard"
        )
    before = await definitions(connection, name)
    for _ in range(2):
        caplog.clear()
        await bootstrap_schema(connection, schema=name)
        assert await definitions(connection, name) == before
        assert (
            len([r for r in caplog.records if r.levelname == "ERROR" and "references" in r.message])
            == 1
        )


@pytest.mark.parametrize("backend", ["stub", "postgres"])
@pytest.mark.parametrize(
    ("item", "refusal"),
    [
        (lambda: edge(), "EdgeTypeNotDefined"),
        (lambda: staging(), "EdgeTypeNotDefined"),
        (lambda: edge("sync_target", policy="TBD"), "EdgeTypeNotWritable"),
        (lambda: staging("sync_target"), "EdgeTypeNotWritable"),
        (lambda: edge("references", policy="none"), "EdgeTypeNotDefined"),
    ],
    ids=[
        "undefined-edge",
        "undefined-staging",
        "reserved-edge",
        "reserved-staging",
        "wrong-policy",
    ],
)
async def test_stub_and_postgres_stores_refuse_the_same_writes(
    backend, item, refusal, definitions_schema
):
    _, store = definitions_schema
    if backend == "stub":
        store = StubGraphStore()
        await _seed_docs(store, _id("source"), _id("target"))
    value = item()
    write = store.insert_staging_edge if isinstance(value, StagingEdge) else store.insert_edge
    with pytest.raises(Exception) as error:
        await write(value)
    assert type(error.value).__name__ == refusal


async def test_enforcement_holds_from_a_second_pool(connection, definitions_schema, pg_dsn):
    name, _ = definitions_schema
    await auxiliary(connection, name, writable=False)
    async with pool_from_conninfo(pg_dsn, search_path=f"{name},public") as pool:
        async with pool.connection() as other:
            with pytest.raises(psycopg.errors.CheckViolation) as error:
                await insert_raw_edge(other, name)
            assert error.value.diag.constraint_name == "edges_edge_type_writable"
        async with pool.connection() as other:
            with pytest.raises(psycopg.errors.CheckViolation) as error:
                await other.execute(
                    "INSERT INTO staging_edges "
                    "(id, source_id, target_id, edge_type, inference_evidence, created_at) "
                    "VALUES (%s, %s, %s, 'covers', 'test', %s)",
                    (
                        str(uuid4()),
                        _id("source"),
                        _id("target"),
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
            assert error.value.diag.constraint_name == "staging_edges_edge_type_writable"


async def test_two_concurrent_bootstraps_do_not_deadlock(connection, pg_dsn):
    from sage.storage.postgres.graph_store import _CHAIN_HEAD_FN_DDL

    for _ in range(5):
        name = "b4_race_" + uuid4().hex[:16]
        ready_bootstrap = asyncio.Barrier(2)
        ready_graph = asyncio.Barrier(2)
        graph_pids = {}

        async def open_vault(slot):
            async with await psycopg.AsyncConnection.connect(pg_dsn, autocommit=True) as conn:
                graph_pids[slot] = conn.info.backend_pid
                await ready_bootstrap.wait()
                try:
                    await bootstrap_schema(conn, schema=name, create_extensions=False)
                except BaseException:
                    await ready_graph.abort()
                    raise
                await ready_graph.wait()

                class ObserveGraph:
                    @asynccontextmanager
                    async def connection(self):
                        yield self

                    def transaction(self):
                        return conn.transaction()

                    async def execute(self, statement):
                        result = await conn.execute(statement)
                        if statement == _CHAIN_HEAD_FN_DDL:
                            # Let the peer reach its first blocked statement while the
                            # first transaction still owns the newly written function.
                            async with asyncio.timeout(2):
                                while True:
                                    rows = await query(
                                        connection,
                                        "SELECT pg_blocking_pids(%s)",
                                        (graph_pids[1 - slot],),
                                    )
                                    if conn.info.backend_pid in rows[0][0]:
                                        break
                                    # The peer can already have committed when this
                                    # is the second initializer to reach the pause.
                                    if (
                                        await query(
                                            connection,
                                            "SELECT state FROM pg_stat_activity WHERE pid = %s",
                                            (graph_pids[1 - slot],),
                                        )
                                    ) == []:
                                        break
                                    await asyncio.sleep(0.01)
                        return result

                await PostgresGraphStore(ObserveGraph()).initialize()

        try:
            results = await asyncio.wait_for(
                asyncio.gather(open_vault(0), open_vault(1), return_exceptions=True), timeout=8
            )
            assert results == [None, None]
        finally:
            await connection.execute(
                sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(name))
            )


async def test_every_write_path_stamps_its_definitions_policy(
    connection, definitions_schema, minimal_config
):
    from sage.models.schemas import LinkRequest
    from sage.services.staging_edges import StagingEdgesService
    from tests.sage.test_traverse_anchors import _make_doc

    name, store = definitions_schema
    await auxiliary(connection, name)
    await _seed_docs(store, *[_id(n) for n in ("a", "b", "c", "d", "e", "f", "g", "h")])
    ops = GraphOpsService(
        store,
        minimal_config,
        EdgeTypeRegistry.from_definitions(await store.list_edge_type_definitions()),
    )
    candidate, _ = await store.insert_staging_edge(staging())
    confirmed = await StagingEdgesService(store, minimal_config, ops).confirm_staging_edge(
        candidate.id
    )
    written = await ops.create_edges(bulk("references"))
    direct, _ = await ops._create_edge(
        LinkRequest(
            source_id=_id("a"),
            target_id=_id("b"),
            edge_type="derived_from",
            source_valid_from_version=_id("a"),
        )
    )
    merged, _ = await ops._create_edge(
        LinkRequest(source_id=_id("c"), target_id=_id("d"), edge_type="merged_from")
    )
    supersedes = edge("supersedes", policy="none").model_copy(
        update={"source_id": _id("e"), "target_id": _id("f")}
    )
    await store.supersede_atomic(_id("f"), {"lifecycle_status": "archived"}, supersedes)
    ingest = edge("supersedes", policy="none").model_copy(
        update={"source_id": _id("inserted"), "target_id": _id("g")}
    )
    await store.insert_with_supersede_atomic(
        _make_doc(_id("inserted")), _id("g"), {"lifecycle_status": "archived"}, ingest
    )
    expected = {
        confirmed.production_edge_id: ResolutionPolicy.TRANSITIVE_BOTH,
        written.results[0].edge.id: ResolutionPolicy.TRANSITIVE_BOTH,
        direct.id: ResolutionPolicy.TRANSITIVE_SOURCE,
        merged.id: ResolutionPolicy.NONE,
        supersedes.id: ResolutionPolicy.NONE,
        ingest.id: ResolutionPolicy.NONE,
    }
    assert {eid: (await store.get_edge(eid)).resolution_policy for eid in expected} == expected

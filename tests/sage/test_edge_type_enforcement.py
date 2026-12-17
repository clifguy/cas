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
from tests.sage.test_vault_config_postgres import config as config_fixture
from tests.sage.test_vault_config_postgres import connection as postgres_connection

config = config_fixture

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
    reserved = (
        "Reserved name. No direction or resolution policy is settled, "
        "and no edge of this type can be created."
    )
    expected = [
        ("authoritative_for", "TBD", "reserved", False, reserved),
        (
            "depends_on",
            "transitive_both",
            "standard",
            True,
            "The source requires the target to satisfy the vault's dependency rules.",
        ),
        (
            "derived_from",
            "transitive_source",
            "standard",
            True,
            "The source derives from a specific version of the target.",
        ),
        ("merged_from", "none", "standard", True, "The source chain absorbs the target chain."),
        ("references", "transitive_both", "standard", True, "The source refers to the target."),
        (
            "retracts",
            "none",
            "standard",
            True,
            "The source chain disclaims the edge named by retracted_edge_id, "
            "from the anchored source version forward. A retraction has no target document.",
        ),
        (
            "supersedes",
            "none",
            "standard",
            True,
            "The source version immediately replaces the target version.",
        ),
        ("sync_target", "TBD", "reserved", False, reserved),
    ]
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
    graph_store,
    optional_edge_types,
    minimal_config,
    lifecycle_service,
    ingestion_service,
    lock_manager,
    tmp_vault_dir,
):
    from types import SimpleNamespace

    from sage.models.enums import EdgeType, SourceType
    from sage.models.schemas import IngestRequest, SetLifecycleRequest
    from sage.services.batch_inference import EdgePlan, PlannedEdge, resolve_and_execute
    from sage.services.identifier_mention_inference import (
        infer_identifier_mentions_for_document,
        plan_identifier_mention_edges,
    )
    from sage.services.staging_edges import StagingEdgesService
    from scripts.backfill_references_mentions import _create_planned_edge

    pairs = {
        name: (_id(f"{name}_source"), _id(f"{name}_target"))
        for name in (
            "lifecycle",
            "batch_chain",
            "batch_tier1",
            "batch_tier2",
            "mention",
            "backfill",
            "merge",
        )
    }
    await _seed_docs(
        graph_store, _id("source"), _id("target"), *(doc for pair in pairs.values() for doc in pair)
    )
    ops = GraphOpsService(graph_store, minimal_config, optional_edge_types)

    async def assert_stored(pair, edge_type, policy):
        source, target = pair
        assert [
            (item.target_id, item.resolution_policy)
            for item in await graph_store.get_edges_by_source(source, edge_type)
        ] == [(target, policy)]

    endpoints = (_id("source"), _id("target"))
    written = await ops.create_edges(bulk("references"))
    assert written.results[0].created
    await assert_stored(endpoints, "references", ResolutionPolicy.TRANSITIVE_BOTH)

    source, target = pairs["merge"]
    merged = await ops.create_edges(
        BulkLinkRequest(items=[dict(source_id=source, target_id=target, edge_type="merged_from")])
    )
    assert merged.results[0].created
    await assert_stored((source, target), "merged_from", ResolutionPolicy.NONE)

    successor, predecessor = pairs["lifecycle"]
    await lifecycle_service._set_lifecycle(
        predecessor, SetLifecycleRequest(action="supersede", successor_id=successor)
    )
    await assert_stored((successor, predecessor), "supersedes", ResolutionPolicy.NONE)

    sources = tmp_vault_dir / "sources"
    (sources / "first.md").write_text("# First\n\nOriginal document.")
    (sources / "second.md").write_text("# Second\n\nRevised document.")
    prior = await ingestion_service.ingest(
        IngestRequest(source="first.md", source_type=SourceType.MARKDOWN)
    )
    current = await ingestion_service.ingest(
        IngestRequest(
            source="second.md", source_type=SourceType.MARKDOWN, predecessor_id=prior.document.id
        )
    )
    await assert_stored(
        (current.document.id, prior.document.id), "supersedes", ResolutionPolicy.NONE
    )

    source, target = pairs["batch_tier1"]
    planned = EdgePlan(
        edges=[
            PlannedEdge(*pairs["batch_chain"], EdgeType.SUPERSEDES, 1, "version_chain", "v2"),
            PlannedEdge(
                source,
                target,
                EdgeType.DERIVED_FROM,
                1,
                "test",
                "derivation",
                source_valid_from_version=source,
            ),
            PlannedEdge(*pairs["batch_tier2"], EdgeType.COVERS, 2, "test", "coverage"),
        ]
    )
    result = await resolve_and_execute(
        planned, {}, graph_store, ops, lifecycle_service, lock_manager
    )
    assert result.edges_dropped == 0
    await assert_stored(pairs["batch_chain"], "supersedes", ResolutionPolicy.NONE)
    await assert_stored(pairs["batch_tier1"], "derived_from", ResolutionPolicy.TRANSITIVE_SOURCE)

    (candidate,) = await graph_store.list_staging_edges()
    assert (candidate.source_id, candidate.target_id, candidate.edge_type) == (
        *pairs["batch_tier2"],
        EdgeType.COVERS,
    )
    await StagingEdgesService(graph_store, minimal_config, ops).confirm_staging_edge(candidate.id)
    await assert_stored(pairs["batch_tier2"], "covers", ResolutionPolicy.TRANSITIVE_BOTH)

    mention_config = {
        "tier_assignments": [
            {
                "edge_type": "references",
                "tier": 1,
                "inference_rules": [
                    {"method": "identifier_mention", "patterns": [{"regex": "DOC-42"}]}
                ],
            }
        ]
    }

    def mention_args(pair):
        source, target = pair
        return dict(
            source_doc_id=source,
            body_text="See DOC-42.",
            edge_inference_config=mention_config,
            graph_store=graph_store,
            resolution_states=frozenset({"active"}),
            resolution_cache={("DOC-42", "DOC-42", (), (), None): target},
        )

    result = await infer_identifier_mentions_for_document(
        **mention_args(pairs["mention"]), graph_ops_service=ops
    )
    assert result.edges_created == 1
    await assert_stored(pairs["mention"], "references", ResolutionPolicy.TRANSITIVE_BOTH)

    (plan,) = await plan_identifier_mention_edges(
        **mention_args(pairs["backfill"]), registry=optional_edge_types
    )
    await _create_planned_edge(
        SimpleNamespace(graph_ops_service=ops, graph_store=graph_store), plan
    )
    await assert_stored(pairs["backfill"], "references", ResolutionPolicy.TRANSITIVE_BOTH)


async def test_live_bulk_dry_run_refuses_undefined_and_retired_edge_types(
    connection, config, tmp_path
):
    from sage.mcp_server import _vaults
    from tests.sage.test_vault_config_postgres import VAULT, create, serving

    async with serving(tmp_path) as client:
        await create(client, config)
    await auxiliary(connection, VAULT, writable=False)

    async with serving(tmp_path) as client:
        store = _vaults[VAULT].graph_store
        await _seed_docs(store, _id("source"), _id("target"))
        request = bulk("covers", "bundles_with", "references").model_copy(update={"dry_run": True})
        response = await client.post(
            f"/sage_vaults/{VAULT}/edges", json=request.model_dump(mode="json")
        )
        assert response.status_code == 200, response.text
        retired, undefined, valid = response.json()["results"]
        assert retired["error"]["error"] == "retired_edge_type"
        assert undefined["error"]["error"] == "undeclared_edge_type"
        assert valid["status"] == "success" and valid["created"]
        assert await store.get_total_edge_count() == 0

"""Whole-vault conversion coverage for CAS-ADR-063."""

import asyncio
import json
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from sage import mcp_init
from sage.config import VaultConfig
from sage.models.schemas import LinkRequest, TraverseRequest
from sage.services.graph_ops import GraphOpsService
from sage.storage.postgres.graph_store import PostgresGraphStore
from sage.storage.postgres.pool import pool_from_conninfo
from sage.storage.postgres.schema import bootstrap_schema, vault_config_table_ddl
from tests.sage.test_traverse_anchors import _id, _seed_docs
from tests.sage.test_vault_config_postgres import (
    VAULT,
    create,
    legacy_file,
    serving,
)
from tests.sage.test_vault_config_postgres import (
    config as config_fixture,
)
from tests.sage.test_vault_config_postgres import (
    connection as postgres_connection,
)

config = config_fixture
connection = postgres_connection
MAIN_DDL = Path(__file__).with_name("fixtures").joinpath("adr063_main_schema.sql")
LEGACY = "b4_legacy"
FRESH = "b4_fresh"
NOW = datetime(2026, 12, 14, tzinfo=timezone.utc)


async def sql_rows(conn, query, params=()):
    cursor = await conn.execute(query, params)
    return await cursor.fetchall()


async def seed_legacy_schema(conn, name, *, config=None):
    await conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
    async with conn.transaction():
        await conn.execute(
            sql.SQL("SET LOCAL search_path TO {}, public").format(sql.Identifier(name))
        )
        await conn.execute(MAIN_DDL.read_text())
    if config is not None:
        await conn.execute(vault_config_table_ddl(name))
        provisioner = mcp_init.resolve_stack_storage_provisioner(mcp_init.get_stack_config())
        await provisioner.insert_vault_config(name, VaultConfig.model_validate(config))


async def materialize_edges(
    pg_dsn, root, *, include_optional=True, representative_retraction=False
):
    async with pool_from_conninfo(pg_dsn, search_path=f"{LEGACY},public") as pool:
        store = PostgresGraphStore(pool)
        old, new, target, spare = [_id(n) for n in ("old", "new", "target", "spare")]
        await _seed_docs(store, old, new, target, spare)
        unstamped = [
            (str(uuid4()), new, old, "supersedes", None, None, None),
            (str(uuid4()), old, spare, "derived_from", None, None, None),
            (str(uuid4()), old, target, "references", None, None, None),
            (str(uuid4()), new, target, "references", None, None, None),
        ]
        recorded = (str(uuid4()), spare, target, "references", "transitive_both", spare, target)
        async with pool.connection() as conn:
            for row in [*unstamped, recorded]:
                await conn.execute(
                    "INSERT INTO edges (id, source_id, target_id, edge_type, resolution_policy, "
                    "source_valid_from_version, target_valid_from_version, created_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                    (*row, NOW.isoformat()),
                )
            await conn.execute(
                "INSERT INTO staging_edges "
                "(id, source_id, target_id, edge_type, inference_evidence, created_at) "
                "VALUES (%s, %s, %s, %s, 'test candidate', %s)",
                (
                    str(uuid4()),
                    new,
                    spare,
                    "covers" if include_optional else "references",
                    NOW.isoformat(),
                ),
            )
        if representative_retraction:
            ops = GraphOpsService(store, VaultConfig.model_validate(root))
            before = await ops.traverse(
                TraverseRequest(start_id=new, edge_type="references", direction="outbound", depth=1)
            )
            assert len(before.nodes) == 1
            assert before.nodes[0].edge_counts == {"references": 2}
            retracted = before.nodes[0].edge.id
            edge, created = await ops._create_edge(
                LinkRequest(
                    source_id=new,
                    edge_type="retracts",
                    source_valid_from_version=new,
                    retracted_edge_id=retracted,
                )
            )
            assert created
            return unstamped, recorded, (edge.id, retracted)
        return unstamped, recorded, None


@pytest.fixture
async def legacy(connection, pg_dsn, config, tmp_path):
    config["vault"]["id"] = LEGACY
    await seed_legacy_schema(connection, LEGACY)
    path = legacy_file(tmp_path, config, LEGACY)
    yield path


async def invoke(path, *, apply=False, define=()):
    from sage.maintenance.convert_vault import convert_vault

    provisioner = mcp_init.resolve_stack_storage_provisioner(mcp_init.get_stack_config())
    options = {"define": define} if define else {}
    return await convert_vault(
        provisioner, LEGACY, path.read_bytes, source=str(path), apply=apply, **options
    )


async def columns(conn, schema, table):
    return await sql_rows(
        conn,
        """
        SELECT column_name, data_type, is_nullable, column_default
          FROM information_schema.columns
         WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position
        """,
        (schema, table),
    )


async def shape(conn, schema):
    parts = await sql_rows(
        conn,
        """
        SELECT 'constraint', conname, pg_get_constraintdef(c.oid)
          FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace
         WHERE n.nspname = %(schema)s
        UNION ALL
        SELECT 'index', indexname, indexdef FROM pg_indexes WHERE schemaname = %(schema)s
        UNION ALL
        SELECT 'trigger', tgname, pg_get_triggerdef(t.oid)
          FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
               JOIN pg_namespace n ON c.relnamespace = n.oid
         WHERE n.nspname = %(schema)s AND NOT tgisinternal
        UNION ALL
        SELECT 'function', proname, pg_get_functiondef(p.oid)
          FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
         WHERE n.nspname = %(schema)s
        ORDER BY 1, 2, 3
        """,
        {"schema": schema},
    )
    return [
        (kind, name, definition.replace(schema, "<schema>")) for kind, name, definition in parts
    ]


async def durable_snapshot(conn):
    return (
        await shape(conn, LEGACY),
        await columns(conn, LEGACY, "edges"),
        await columns(conn, LEGACY, "edge_type_definitions"),
        await sql_rows(conn, "SELECT * FROM b4_legacy.edges ORDER BY id"),
        await sql_rows(conn, "SELECT * FROM b4_legacy.staging_edges ORDER BY id"),
        await sql_rows(conn, "SELECT to_regclass('b4_legacy.vault_config')::text"),
    )


async def test_migrated_schema_equals_fresh_schema(connection, pg_dsn, config, legacy):
    await materialize_edges(pg_dsn, config, include_optional=False)
    await invoke(legacy, apply=True)
    await bootstrap_schema(connection, schema=FRESH)
    await connection.execute("SET search_path TO public")
    for table in ("edges", "staging_edges", "edge_type_definitions", "vault_config"):
        assert await columns(connection, LEGACY, table) == await columns(connection, FRESH, table)
    assert await shape(connection, LEGACY) == await shape(connection, FRESH)
    assert await sql_rows(
        connection, "SELECT * FROM b4_legacy.edge_type_definitions ORDER BY name"
    ) == await sql_rows(connection, "SELECT * FROM b4_fresh.edge_type_definitions ORDER BY name")


async def test_migration_stamps_endpoint_anchors(connection, pg_dsn, config, legacy):
    unstamped, recorded, _ = await materialize_edges(pg_dsn, config)
    await invoke(legacy, apply=True)
    edges = await sql_rows(
        connection,
        "SELECT id, source_id, target_id, edge_type, resolution_policy, "
        "source_valid_from_version, target_valid_from_version FROM b4_legacy.edges",
    )
    assert recorded in edges
    policies = {
        "supersedes": "none",
        "references": "transitive_both",
        "derived_from": "transitive_source",
    }
    for eid, source, target, name, *_ in unstamped:
        policy = policies[name]
        assert (
            eid,
            source,
            target,
            name,
            policy,
            source if policy != "none" else None,
            target if policy == "transitive_both" else None,
        ) in edges


async def refusal(connection, legacy, code, row_id):
    from sage.maintenance.convert_vault import ConversionReport, convert_vault

    provisioner = mcp_init.resolve_stack_storage_provisioner(mcp_init.get_stack_config())
    report = ConversionReport(LEGACY, provisioner.postgres_config.database, "apply")
    before = await durable_snapshot(connection)
    with pytest.raises(ValueError):
        await convert_vault(
            provisioner, LEGACY, legacy.read_bytes, source=str(legacy), apply=True, report=report
        )
    assert code in report.refusals
    assert row_id in json.dumps(report.refusals[code])
    assert await durable_snapshot(connection) == before


async def test_migration_refuses_policy_disagreement(connection, pg_dsn, config, legacy):
    _, recorded, _ = await materialize_edges(pg_dsn, config)
    await connection.execute(
        "UPDATE b4_legacy.edges SET resolution_policy = 'none' WHERE id = %s", (recorded[0],)
    )
    await refusal(connection, legacy, "R3", recorded[0])


@pytest.mark.parametrize("code", ["R1", "R2", "R4", "R5"])
async def test_migration_refuses_each_listed_condition(
    connection, pg_dsn, config, legacy, code, tmp_path
):
    unstamped, _, _ = await materialize_edges(pg_dsn, config)
    row_id = unstamped[1][0]
    if code == "R1":
        await connection.execute(
            "UPDATE b4_legacy.edges SET edge_type = 'old_name' WHERE id = %s", (row_id,)
        )
    elif code == "R2":
        await connection.execute(
            "UPDATE b4_legacy.edges SET edge_type = 'sync_target' WHERE id = %s", (row_id,)
        )
    elif code == "R4":
        await connection.execute(
            "UPDATE b4_legacy.edges SET source_valid_from_version = source_id WHERE id = %s",
            (row_id,),
        )
    else:
        row_id = "old_name"
        config["lifecycle"]["transitions"][0]["creates_edge"] = row_id
        legacy_file(tmp_path, config, LEGACY)
    await refusal(connection, legacy, code, row_id)


@pytest.mark.parametrize(
    "usage",
    [
        pytest.param("mixed", id="True"),
        pytest.param("unused", id="False"),
        "stored_edge",
        "tier_assignment",
    ],
)
async def test_migration_defines_only_optional_names_in_use(
    connection, pg_dsn, config, legacy, tmp_path, usage
):
    unstamped, _, _ = await materialize_edges(pg_dsn, config, include_optional=usage == "mixed")
    expected = {}
    if usage == "mixed":
        config["lifecycle"]["transitions"][0]["creates_edge"] = "instantiated_from"
        legacy_file(tmp_path, config, LEGACY)
        expected = {
            "bundles_with": ["--define"],
            "covers": ["staged candidate"],
            "instantiated_from": ["config reference"],
        }
    elif usage == "stored_edge":
        await connection.execute(
            "UPDATE b4_legacy.edges SET edge_type = 'covers' WHERE id = %s", (unstamped[2][0],)
        )
        expected = {"covers": ["edge"]}
    elif usage == "tier_assignment":
        config.setdefault("edge_inference", {}).setdefault("tier_assignments", []).append(
            {"edge_type": "bundles_with", "tier": 2, "inference_rules": []}
        )
        legacy_file(tmp_path, config, LEGACY)
        expected = {"bundles_with": ["config reference"]}

    report = await invoke(legacy, apply=True, define=("bundles_with",) if usage == "mixed" else ())
    result = await sql_rows(
        connection,
        "SELECT name FROM b4_legacy.edge_type_definitions WHERE origin = 'auxiliary' ORDER BY name",
    )
    assert result == [(name,) for name in sorted(expected)]
    assert {
        name: reasons
        for name, reasons in report.definitions_created.items()
        if reasons != ["built-in"]
    } == expected
    count = await sql_rows(connection, "SELECT count(*) FROM b4_legacy.edge_type_definitions")
    assert count == [(8 + len(expected),)]


async def test_conversion_locks_schema_and_edge_tables_before_ddl(legacy, monkeypatch):
    from sage.storage_binding import PostgresVaultStorageProvisioner

    statements = []
    plain_connection = PostgresVaultStorageProvisioner._plain_connection

    class ObserveTransaction:
        def __init__(self, connection):
            self.connection = connection
            self.in_transaction = False

        @asynccontextmanager
        async def transaction(self):
            async with self.connection.transaction() as transaction:
                self.in_transaction = True
                try:
                    yield transaction
                finally:
                    self.in_transaction = False

        async def execute(self, statement, params=None):
            if self.in_transaction:
                rendered = (
                    statement
                    if isinstance(statement, str)
                    else statement.as_string(self.connection)
                )
                statements.append((rendered, params))
            return await self.connection.execute(statement, params)

    @asynccontextmanager
    async def observe(provisioner):
        async with plain_connection(provisioner) as connection:
            yield ObserveTransaction(connection)

    monkeypatch.setattr(PostgresVaultStorageProvisioner, "_plain_connection", observe)
    await invoke(legacy)
    assert statements[:3] == [
        ("SELECT pg_advisory_xact_lock(hashtext(%s))", ("sage.schema_bootstrap:b4_legacy",)),
        ('SET LOCAL search_path TO "b4_legacy", public', None),
        ("LOCK TABLE edges, staging_edges IN ACCESS EXCLUSIVE MODE", None),
    ]


async def test_migration_dry_run_changes_nothing(connection, pg_dsn, config, legacy):
    await materialize_edges(pg_dsn, config)
    before = await durable_snapshot(connection)
    report = await invoke(legacy)
    assert report.config_action == "would store"
    assert report.definitions_created
    assert report.rows_stamped
    assert await durable_snapshot(connection) == before


async def test_migration_twice_reports_no_change(connection, pg_dsn, config, legacy):
    await materialize_edges(pg_dsn, config)
    await invoke(legacy, apply=True)
    before = await durable_snapshot(connection)
    replay = await invoke(legacy, apply=True)
    assert replay.config_action == "already stored"
    assert replay.schema_action == "already migrated"
    assert not replay.samples
    assert replay.definitions_created == {}
    assert replay.rows_stamped == {}
    assert replay.objects_added == []
    assert await durable_snapshot(connection) == before


@pytest.mark.parametrize("fault", ["none", "unexpected", "truncated", "unknown-and-reserved"])
async def test_migration_report_lists_counts_and_retractions_taking_effect(
    fault, connection, pg_dsn, config, legacy, monkeypatch
):
    _, _, pair = await materialize_edges(pg_dsn, config, representative_retraction=True)
    original = GraphOpsService._resolve_edge_rows
    calls = []

    async def observe(service, request, cache, recorder=None, row_cap=None):
        calls.append(request.edge_type)
        rows, truncated = await original(service, request, cache, recorder, row_cap)
        stamped = rows and all(row["resolution_policy"] is not None for row in rows)
        if stamp_changed := (stamped and request.edge_type == "references"):
            if fault == "unexpected":
                rows = []
            if fault == "truncated":
                truncated = True
        assert stamp_changed or not truncated
        return rows, truncated

    monkeypatch.setattr(GraphOpsService, "_resolve_edge_rows", observe)
    if fault == "unknown-and-reserved":
        await connection.execute(
            "UPDATE b4_legacy.edges SET edge_type = CASE "
            "WHEN edge_type = 'references' THEN 'sync_target' ELSE 'old_name' END "
            "WHERE edge_type IN ('references', 'derived_from')"
        )
        from sage.maintenance.convert_vault import ConversionReport, convert_vault

        provisioner = mcp_init.resolve_stack_storage_provisioner(mcp_init.get_stack_config())
        report = ConversionReport(LEGACY, provisioner.postgres_config.database, "apply")
        with pytest.raises(ValueError):
            await convert_vault(
                provisioner,
                LEGACY,
                legacy.read_bytes,
                source=str(legacy),
                apply=True,
                report=report,
            )
        assert {"R1", "R2"} <= report.refusals.keys()
        assert {"old_name", "sync_target"}.isdisjoint(calls)
        return
    if fault == "unexpected":
        with pytest.raises(ValueError, match="travers"):
            await invoke(legacy, apply=True)
        return
    report = await invoke(legacy, apply=True)
    assert "references" in calls
    assert report.edge_counts_before["references"]["null"] == 2
    assert report.edge_counts_after["references"]["transitive_both"] == 3
    assert report.rows_stamped["references"] == 2
    assert all(eid in json.dumps(report.retractions) for eid in pair)
    assert any(sample["status"] == "not compared" for sample in report.samples) == (
        fault == "truncated"
    )


async def test_legacy_auxiliary_retraction_applies_only_after_policy_is_stamped(
    connection, pg_dsn, config, legacy
):
    from sage.maintenance.convert_vault import _sample_traversals

    _, _, (retraction_id, edge_id) = await materialize_edges(
        pg_dsn, config, representative_retraction=True
    )
    await connection.execute(
        "UPDATE b4_legacy.edges SET edge_type = 'covers' WHERE id = %s", (edge_id,)
    )
    provisioner = mcp_init.resolve_stack_storage_provisioner(mcp_init.get_stack_config())
    vault_config = VaultConfig.model_validate(config)
    requests = [
        TraverseRequest(start_id=_id("new"), edge_type="covers", direction="outbound", depth=1),
        TraverseRequest(start_id=_id("target"), edge_type="covers", direction="inbound", depth=1),
    ]

    retracting, other = await _sample_traversals(
        provisioner, LEGACY, vault_config, requests, migrated=False
    )
    assert retracting.visible == other.visible == {edge_id}
    assert retracting.retractions == other.retractions == set()

    report = await invoke(legacy, apply=True)
    assert [(item["retracted_edge_id"], item["retraction_id"]) for item in report.retractions] == [
        (edge_id, retraction_id)
    ]
    retracting, other = await _sample_traversals(
        provisioner, LEGACY, vault_config, requests, migrated=True
    )
    assert retracting.visible == set()
    assert retracting.retractions == {(edge_id, retraction_id)}
    assert other.visible == {edge_id}
    assert other.retractions == set()


async def test_migration_rolls_back_whole_on_failure(connection, pg_dsn, config, legacy):
    await materialize_edges(pg_dsn, config)
    await connection.execute(
        "CREATE FUNCTION b4_legacy.trg_fn_edge_type_writable() RETURNS integer "
        "LANGUAGE sql AS 'SELECT 1'"
    )
    before = await durable_snapshot(connection)
    with pytest.raises(psycopg.errors.InvalidFunctionDefinition, match="return type"):
        await invoke(legacy, apply=True)
    assert await durable_snapshot(connection) == before


async def test_startup_skips_a_schema_without_edge_keys(connection, config, tmp_path, caplog):
    config["vault"]["id"] = LEGACY
    await seed_legacy_schema(connection, LEGACY, config=config)
    caplog.clear()
    async with serving(tmp_path) as client:
        response = await client.get("/sage_vaults")
        assert response.status_code == 200
        assert LEGACY not in json.dumps(response.json())
    assert any(
        LEGACY in record.message and "unmigrated" in record.message for record in caplog.records
    )
    before = await durable_snapshot(connection)
    with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState):
        await bootstrap_schema(connection, schema=LEGACY)
    assert await durable_snapshot(connection) == before


async def test_reproject_default_run_discovers_a_stored_vault(
    connection, config, tmp_path, monkeypatch
):
    from scripts import reproject_active_documents as command

    async with serving(tmp_path) as client:
        await create(client, config)
    assert not list(tmp_path.rglob("vault_config.yaml"))
    monkeypatch.setenv("SAGE_VAULT_ROOT", str(tmp_path))
    legacy_file(tmp_path, config, LEGACY)
    assert await asyncio.to_thread(command.discover_vault_ids) == [VAULT]
    seen = []

    async def reproject_all(vault_ids, **_options):
        seen.extend(vault_ids)
        return 0

    monkeypatch.setattr(command, "reproject_all", reproject_all)
    monkeypatch.setattr(sys, "argv", ["reproject_active_documents"])
    with pytest.raises(SystemExit) as result:
        await asyncio.to_thread(command.main)
    assert result.value.code == 0
    assert seen == [VAULT]


@pytest.mark.parametrize("explicit_vault", [False, True])
async def test_reproject_opens_storage_in_the_configured_database(
    connection, config, tmp_path, monkeypatch, explicit_vault
):
    from sage.storage_binding import PostgresVaultStorageProvisioner
    from scripts import reproject_active_documents as command

    async with serving(tmp_path) as client:
        await create(client, config)
    postgres = mcp_init.get_stack_config().postgres
    opened = []

    async def inspect_storage(provisioner, vault_id, *_args, **_kwargs):
        address = provisioner.postgres_config
        opened.append((vault_id, address.host, address.port, address.database))
        raise RuntimeError("stop before opening storage")

    monkeypatch.setattr(PostgresVaultStorageProvisioner, "open_vault_storage", inspect_storage)
    monkeypatch.setattr(mcp_init, "_stack_config", None)
    monkeypatch.setattr(
        sys, "argv", ["reproject_active_documents", *(["--vault", VAULT] if explicit_vault else [])]
    )
    with pytest.raises(SystemExit) as result:
        await asyncio.to_thread(command.main)
    assert result.value.code == 1
    assert opened == [(VAULT, postgres.host, postgres.port, postgres.database)]

"""Postgres startup and reproject coverage for CAS-ADR-063."""

import asyncio
import sys
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

from sage import mcp_init
from sage.config import VaultConfig
from sage.storage.postgres.schema import bootstrap_schema, vault_config_table_ddl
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


async def test_startup_skips_a_schema_without_edge_keys(connection, config, tmp_path, caplog):
    config["vault"]["id"] = LEGACY
    await seed_legacy_schema(connection, LEGACY, config=config)
    caplog.clear()
    async with serving(tmp_path) as client:
        response = await client.get("/sage_vaults")
        assert response.status_code == 200
        listing = response.json()
        assert LEGACY not in {vault["id"] for vault in listing["vaults"]}
        assert listing["unavailable_vaults"] == [{"id": LEGACY, "reason": "storage_outdated"}]
    assert any(
        LEGACY in record.message and "missing required tables or edge keys" in record.message
        for record in caplog.records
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
    await seed_legacy_schema(connection, LEGACY)
    file_only_id = "b4_file_only"
    legacy_file(
        tmp_path,
        {
            **config,
            "vault": {
                **config["vault"],
                "id": file_only_id,
                "storage_root": str(tmp_path / file_only_id / "sources"),
                "brain_root": str(tmp_path / file_only_id / "brain"),
            },
        },
        file_only_id,
    )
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

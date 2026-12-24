"""Opening a vault that is up to date does not lock out the work inside it."""

import asyncio
import copy
import hashlib
import re
import uuid
from contextlib import asynccontextmanager

import psycopg
import pytest
from psycopg import AsyncConnection

from sage.adapters.content_store_postgres import PostgresContentStore
from sage.adapters.interfaces import Chunk
from sage.config import VaultConfig
from sage.storage.postgres import graph_store as graph_store_module
from sage.storage.postgres import schema as schema_module
from sage.storage.postgres.graph_store import PostgresGraphStore
from sage.storage.postgres.pool import pool_from_conninfo
from sage.storage.postgres.schema import assert_disposable_target, bootstrap_schema
from sage.storage_binding import PostgresVaultStorageProvisioner
from tests.helpers.writer_schedules import Seam
from tests.sage.test_supersede_atomicity import _make_doc

# Long enough for an open that waits for nothing, short enough to end one that
# waits for a lock nobody is going to release.
BOUND = 5

EXTENSIONS = ["vector", "pgstattuple"]


async def _bootstrap(dsn: str, schema: str) -> None:
    async with await AsyncConnection.connect(dsn, autocommit=True) as conn:
        await bootstrap_schema(conn, schema=schema, extensions=EXTENSIONS)


async def _open(dsn: str, schema: str) -> None:
    """Both transactions of a vault open, in order."""
    await _bootstrap(dsn, schema)
    pool = pool_from_conninfo(dsn, search_path=f"{schema},public")
    await pool.open()
    try:
        await PostgresGraphStore(pool).initialize()
    finally:
        await pool.close()


@asynccontextmanager
async def _private_schema(dsn: str):
    """A provisioned vault schema of the test's own, dropped at the end."""
    schema = assert_disposable_target("sage_test_open_" + uuid.uuid4().hex[:8])
    try:
        await _open(dsn, schema)
        yield schema
    finally:
        async with await AsyncConnection.connect(dsn, autocommit=True) as conn:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


@asynccontextmanager
async def _write_transaction_open(dsn: str, schema: str):
    """Hold, on every table of the vault, the lock an ordinary write takes."""
    async with await AsyncConnection.connect(dsn) as conn:
        cursor = await conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = %s", (schema,)
        )
        tables = [name for (name,) in await cursor.fetchall()]
        assert {"documents", "edges", "chunks", "vault_config"} <= set(tables)
        for name in tables:
            await conn.execute(f'LOCK TABLE "{schema}"."{name}" IN ROW EXCLUSIVE MODE')
        yield
        await conn.rollback()


async def test_reopen_finishes_while_a_search_is_running(
    graph_store, pg_dsn, pg_schema, monkeypatch
):
    content = PostgresContentStore(graph_store._pool)
    doc = _make_doc("00000001_doc")
    await graph_store.insert_document(doc)
    chunk = Chunk(
        document_id=doc.id,
        heading_path="H",
        content="quagga",
        chunk_index=0,
        lifecycle_status="active",
    )
    await content.index_chunks(doc.id, [chunk])

    async def reopen():
        async with await psycopg.AsyncConnection.connect(pg_dsn, autocommit=True) as conn:
            await bootstrap_schema(conn, schema=pg_schema, extensions=["vector", "pgstattuple"])

    # Hold the search after it has read passages and before it reads documents.
    seam = Seam(
        monkeypatch,
        AsyncConnection,
        "execute",
        when=lambda c, sql, *a, **k: (
            isinstance(sql, str)
            and sql.startswith("SELECT id, processing_coverage, semantic_abstract FROM documents")
        ),
    )
    async with seam.holding(content.search_bm25("quagga", 5)) as search:
        await asyncio.wait_for(reopen(), 5)
    assert await search


async def test_reopen_finishes_while_a_write_transaction_is_open(graph_store, pg_dsn, pg_schema):
    """An uncommitted write on every table holds up neither transaction of the open."""
    async with _write_transaction_open(pg_dsn, pg_schema):
        await asyncio.wait_for(_bootstrap(pg_dsn, pg_schema), BOUND)
        await asyncio.wait_for(graph_store.initialize(), BOUND)


_GUARDED = re.compile(
    r"ALTER TABLE|CREATE (UNIQUE )?INDEX|CREATE TABLE|CREATE OR REPLACE TRIGGER", re.IGNORECASE
)


async def test_a_complete_reopen_runs_no_guarded_statement(
    graph_store, pg_dsn, pg_schema, monkeypatch
):
    """No statement that locks a table is sent when every object is already there."""
    executed: list[str] = []
    original = AsyncConnection.execute

    async def recording(self, query, *args, **kwargs):
        executed.append(str(query).lstrip())
        return await original(self, query, *args, **kwargs)

    monkeypatch.setattr(AsyncConnection, "execute", recording)

    await _bootstrap(pg_dsn, pg_schema)
    boundary = len(executed)
    await graph_store.initialize()

    for transaction in (executed[:boundary], executed[boundary:]):
        assert any("pg_advisory_xact_lock" in statement for statement in transaction)
        assert any(s.startswith("CREATE OR REPLACE FUNCTION") for s in transaction)
        assert [s[:80] for s in transaction if _GUARDED.match(s)] == []


async def _has_column(conn, schema: str, table: str, column: str) -> bool:
    cursor = await conn.execute(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = %s AND table_name = %s AND column_name = %s",
        (schema, table, column),
    )
    return await cursor.fetchone() is not None


async def _has_index(conn, schema: str, name: str) -> bool:
    cursor = await conn.execute(
        "SELECT 1 FROM pg_indexes WHERE schemaname = %s AND indexname = %s", (schema, name)
    )
    return await cursor.fetchone() is not None


async def _has_trigger(conn, schema: str, table: str, name: str) -> bool:
    cursor = await conn.execute(
        "SELECT 1 FROM pg_trigger WHERE tgname = %s AND tgrelid = to_regclass(%s)",
        (name, f'"{schema}"."{table}"'),
    )
    return await cursor.fetchone() is not None


async def _has_table(conn, schema: str, table: str) -> bool:
    cursor = await conn.execute("SELECT to_regclass(%s)", (f'"{schema}"."{table}"',))
    return (await cursor.fetchone())[0] is not None


@pytest.mark.parametrize(
    ("drop", "present"),
    [
        pytest.param(
            'ALTER TABLE "{schema}".documents DROP COLUMN relocated_from',
            [(_has_column, "documents", "relocated_from")],
            id="column",
        ),
        pytest.param(
            'DROP INDEX "{schema}".idx_staging_edges_type',
            [(_has_index, "idx_staging_edges_type")],
            id="index",
        ),
        pytest.param(
            'DROP TRIGGER trg_edges_edge_type_writable ON "{schema}".edges',
            [(_has_trigger, "edges", "trg_edges_edge_type_writable")],
            id="bootstrap-trigger",
        ),
        pytest.param(
            'DROP TABLE "{schema}".chunks',
            [
                (_has_table, "chunks"),
                (_has_column, "chunks", "keyword_indexed"),
                (_has_index, "idx_chunks_tsv_gin"),
            ],
            id="table",
        ),
        pytest.param(
            'DROP TRIGGER trg_tier3_chain_head_on_supersedes ON "{schema}".edges',
            [(_has_trigger, "edges", "trg_tier3_chain_head_on_supersedes")],
            id="chain-head-trigger",
        ),
    ],
)
async def test_reopen_restores_what_was_dropped(graph_store, pg_dsn, drop, present):
    """An object dropped by hand is put back by the next open.

    The session's own schema (``graph_store``) holds every object throughout, so
    an open that looked outside the vault's schema would take the dropped one for
    present. The vault is opened once complete before the drop, so an open that
    remembered what an earlier one saw would do the same.
    """
    async with _private_schema(pg_dsn) as schema:
        await _open(pg_dsn, schema)
        async with await AsyncConnection.connect(pg_dsn, autocommit=True) as conn:
            for probe, *names in present:
                assert await probe(conn, schema, *names)
            await conn.execute(drop.format(schema=schema))
            for probe, *names in present:
                assert not await probe(conn, schema, *names)

            await _open(pg_dsn, schema)

            for probe, *names in present:
                assert await probe(conn, schema, *names), names


# A trigger is matched by name when a vault opens, so an edit under the same
# name never reaches a vault that already has it. A changed trigger takes a new
# name, and this table then gains a line instead of a new hash.
_TRIGGER_TEXTS = {
    "trg_edge_type_definition_guard": (
        "1dd9639507e2993062e25096a9d709cee3a67acb20b7051f0f89c3e937ac7156"
    ),
    "trg_edges_edge_type_writable": (
        "2e8a6722852695950f8ae09c87dbf0ce850764b25997efee6b3dd2c03f532802"
    ),
    "trg_staging_edges_edge_type_writable": (
        "2044c3ed18ef6df85cca4aaa3de8473d1e5f4a2db31438ebb41a8ace06861125"
    ),
    "trg_tier3_chain_head_on_supersedes": (
        "982551a67aac38c4d42489a1ed476fffecd129edb4e988b5f16d36f9e3b7cc66"
    ),
}


def test_a_trigger_keeps_its_text_or_takes_a_new_name():
    statements = [
        statement
        for statement in (
            *schema_module.EDGE_TYPE_FUNCTIONS_AND_TRIGGERS,
            graph_store_module._CHAIN_HEAD_TRIGGER_DDL,
        )
        if statement.lstrip().startswith("CREATE OR REPLACE TRIGGER")
    ]
    texts = {
        re.search(r"TRIGGER\s+(\w+)", statement).group(1): hashlib.sha256(
            statement.encode()
        ).hexdigest()
        for statement in statements
    }
    assert texts == _TRIGGER_TEXTS


async def test_a_provisioner_open_finishes_under_a_held_write(
    pg_dsn, monkeypatch, tmp_vault_dir, minimal_vault_config_dict
):
    """The open the server runs, index reconciliation included, waits for no writer."""
    from tests.sage.conftest import stack_postgres_config_from_dsn

    provisioner = PostgresVaultStorageProvisioner(
        stack_postgres_config_from_dsn(pg_dsn, monkeypatch)
    )

    async def open_and_close(vault_id: str) -> None:
        handle = await provisioner.open_vault_storage(
            vault_id, tmp_vault_dir / "brain", need_graph=True, need_content=True, migrate=True
        )
        await handle.graph_store.close()
        await handle.close()

    async with _private_schema(pg_dsn) as vault_id:
        raw = copy.deepcopy(minimal_vault_config_dict)
        raw["vault"]["id"] = vault_id
        generation = await provisioner.insert_vault_config(
            vault_id, VaultConfig.model_validate(raw)
        )
        async with _write_transaction_open(pg_dsn, vault_id):
            await asyncio.wait_for(open_and_close(vault_id), BOUND)
            result = await asyncio.wait_for(
                provisioner.reconcile_unique_indexes(vault_id, generation, []), BOUND
            )
        assert result.applied

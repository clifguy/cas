"""Removing the vector indexes that exact-distance ranking does not read.

A vault an earlier release provisioned still carries both. Opening it leaves
them alone; ``migrate_vault`` is what drops them. The session schema a test runs
in has neither, so ``indexed_vault`` builds them and asserts they are there --
without that, every "is gone" assertion below would hold before the migration
ran.
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone

import psycopg
import pytest

from sage.adapters import content_store_postgres
from sage.adapters.content_store_postgres import PostgresContentStore
from sage.api.errors import statement_timeout_error
from sage.models.enums import PipelineStatus, SourceType
from sage.models.schemas import Document
from sage.services.maintenance import (
    BACKFILL_STALE_PIPELINE_ERROR,
    DROP_UNREAD_VECTOR_INDEXES,
    MaintenanceService,
)
from sage.storage.postgres.pool import pool_from_conninfo
from sage.storage.postgres.schema import assert_disposable_target, bootstrap_schema, drop_schema
from tests.helpers.vector_indexes import LEGACY_VECTOR_INDEXES

pytestmark = pytest.mark.asyncio


async def _indexes(pool) -> set[str]:
    """Every index on the two embedding-bearing tables of the vault's own schema."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()"
            " AND tablename IN ('chunks', 'document_surface')"
        )
        return {row[0] for row in await cur.fetchall()}


@pytest.fixture
async def bare_indexes(pg_pool):
    """The current schema's indexes, restored after the test.

    The schema outlives the test, so a legacy index a failing test left behind
    would reach every later test on the same worker.
    """
    present = await _indexes(pg_pool)
    assert not present & set(LEGACY_VECTOR_INDEXES), "a current schema must carry neither index"
    yield present
    async with pg_pool.connection() as conn:
        for name in LEGACY_VECTOR_INDEXES:
            await conn.execute(f"DROP INDEX IF EXISTS {name}")


@pytest.fixture
async def indexed_vault(pg_pool, bare_indexes):
    """A vault as an earlier release left it, carrying both vector indexes."""
    async with pg_pool.connection() as conn:
        for ddl in LEGACY_VECTOR_INDEXES.values():
            await conn.execute(ddl)
    assert await _indexes(pg_pool) == bare_indexes | set(LEGACY_VECTOR_INDEXES)
    return pg_pool


def _maintenance(graph_store, pool, config, vault_dir) -> MaintenanceService:
    return MaintenanceService(
        vault_id=config.vault.id,
        graph_store=graph_store,
        config=config,
        registry_service=None,
        content_store=PostgresContentStore(pool),
        vault_dir=vault_dir,
    )


async def test_opening_a_vault_neither_creates_nor_drops_the_vector_indexes(pg_dsn):
    """The bootstrap runs on every open, over vaults in either state.

    The object ids are compared, so an open that dropped an index and built it
    again would fail even though the names match.
    """

    async def vector_indexes() -> dict[str, int]:
        cur = await conn.execute(
            "SELECT c.relname, c.oid FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
            " WHERE n.nspname = %s AND c.relkind = 'i' AND c.relname LIKE '%%hnsw%%'",
            (schema,),
        )
        return dict(await cur.fetchall())

    schema = assert_disposable_target("sage_test_open_" + os.urandom(3).hex())
    async with await psycopg.AsyncConnection.connect(pg_dsn, autocommit=True) as conn:
        try:
            await bootstrap_schema(conn, schema=schema, extensions=["vector", "pgstattuple"])
            assert await vector_indexes() == {}

            for ddl in LEGACY_VECTOR_INDEXES.values():
                await conn.execute(ddl)
            before = await vector_indexes()
            assert set(before) == set(LEGACY_VECTOR_INDEXES)

            await bootstrap_schema(conn, schema=schema, extensions=["vector", "pgstattuple"])
            assert await vector_indexes() == before
        finally:
            await drop_schema(conn, schema)


async def test_migrate_vault_drops_both_vector_indexes_once(
    postgres_graph_store, indexed_vault, bare_indexes, minimal_config, tmp_vault_dir
):
    """Both go, every other index on the two tables stays, and a re-run is quiet."""
    maintenance = _maintenance(postgres_graph_store, indexed_vault, minimal_config, tmp_vault_dir)

    first = await maintenance.migrate_vault()

    assert first.backfills_applied == [DROP_UNREAD_VECTOR_INDEXES]
    assert await _indexes(indexed_vault) == bare_indexes
    assert (await maintenance.migrate_vault()).backfills_applied == []


@pytest.mark.parametrize("remaining", sorted(LEGACY_VECTOR_INDEXES))
async def test_migrate_vault_drops_the_index_an_earlier_run_left(
    postgres_graph_store, bare_indexes, pg_pool, minimal_config, tmp_vault_dir, remaining
):
    """A run that stopped between the two tables is finished by the next one."""
    async with pg_pool.connection() as conn:
        await conn.execute(LEGACY_VECTOR_INDEXES[remaining])
    assert remaining in await _indexes(pg_pool)
    maintenance = _maintenance(postgres_graph_store, pg_pool, minimal_config, tmp_vault_dir)

    report = await maintenance.migrate_vault()

    assert report.backfills_applied == [DROP_UNREAD_VECTOR_INDEXES]
    assert await _indexes(pg_pool) == bare_indexes


async def test_migrate_vault_leaves_a_same_named_index_outside_the_vault_schema(
    postgres_graph_store, bare_indexes, pg_pool, minimal_config, tmp_vault_dir
):
    """The drop reaches only the vault's own schema.

    A vault connection's search path falls through to ``public``, so with the
    vault's own indexes absent a drop by bare name would find these.
    """

    async def foreign_present() -> list[bool]:
        async with pg_pool.connection() as conn:
            found = []
            for name in LEGACY_VECTOR_INDEXES:
                cur = await conn.execute("SELECT to_regclass(%s) IS NOT NULL", (name,))
                found.append((await cur.fetchone())[0])
            return found

    maintenance = _maintenance(postgres_graph_store, pg_pool, minimal_config, tmp_vault_dir)
    try:
        async with pg_pool.connection() as conn:
            await conn.execute("CREATE TABLE public.index_decoy (id integer)")
            for name in LEGACY_VECTOR_INDEXES:
                await conn.execute(f"CREATE INDEX {name} ON public.index_decoy (id)")
        assert await foreign_present() == [True, True], "a bare name must resolve to the decoys"

        report = await maintenance.migrate_vault()

        assert report.backfills_applied == []
        assert await foreign_present() == [True, True]
    finally:
        async with pg_pool.connection() as conn:
            await conn.execute("DROP TABLE IF EXISTS public.index_decoy")


async def test_a_missing_vault_schema_does_not_redirect_the_drop_to_public(pg_pool, pg_dsn):
    """With the vault's schema gone, the search path's next schema is ``public``.

    Nothing there belongs to a vault, so the drop finds nothing to do.
    """
    absent = assert_disposable_target("sage_test_absent_" + os.urandom(3).hex())
    pool = pool_from_conninfo(pg_dsn, search_path=f"{absent},public", min_size=1, max_size=1)
    await pool.open()
    try:
        async with pool.connection() as conn:
            await conn.execute("CREATE TABLE public.index_decoy (id integer)")
            for name in LEGACY_VECTOR_INDEXES:
                await conn.execute(f"CREATE INDEX {name} ON public.index_decoy (id)")
            cur = await conn.execute("SELECT current_schema()")
            assert (await cur.fetchone())[0] == "public", "the path must fall through"

        assert await PostgresContentStore(pool).drop_unread_vector_indexes() is False

        async with pool.connection() as conn:
            cur = await conn.execute(
                "SELECT indexname FROM pg_indexes WHERE tablename = 'index_decoy'"
            )
            assert {row[0] for row in await cur.fetchall()} == set(LEGACY_VECTOR_INDEXES)
    finally:
        await pool.close()
        async with pg_pool.connection() as conn:
            await conn.execute("DROP TABLE IF EXISTS public.index_decoy")


@pytest.mark.parametrize("table", ["chunks", "document_surface"])
async def test_migrate_vault_gives_up_a_drop_it_cannot_lock_and_finishes_later(
    postgres_graph_store,
    indexed_vault,
    bare_indexes,
    pg_dsn,
    pg_schema,
    minimal_config,
    tmp_vault_dir,
    monkeypatch,
    table,
):
    """A reader holding a table bounds the drop's wait rather than stalling behind it.

    While the drop waits for its exclusive lock every later search queues behind
    it, so the wait is cut short and reported as the published, retryable
    timeout. It is the first step, so a run that stops there has changed nothing
    else: the stale error the next step clears is still recorded.
    """
    monkeypatch.setattr(content_store_postgres, "_VECTOR_INDEX_DROP_TIMEOUT", "200ms")
    now = datetime.now(timezone.utc)
    await postgres_graph_store.insert_document(
        Document(
            id="00000001_recovered",
            title="Recovered",
            source_type=SourceType.MARKDOWN,
            source_path="imports/recovered.md",
            lifecycle_status="active",
            source_content_hash=f"sha256:{0:064x}",
            adapter_version="1",
            created_by="t",
            created_at=now,
            last_modified_by="t",
            updated_at=now,
            pipeline_status=PipelineStatus.ABSTRACTION_COMPLETE,
            pipeline_error="a failure since repaired",
        )
    )
    maintenance = _maintenance(postgres_graph_store, indexed_vault, minimal_config, tmp_vault_dir)

    async with await psycopg.AsyncConnection.connect(
        pg_dsn, options=f"-c search_path={pg_schema},public"
    ) as reader:
        await reader.execute(f"LOCK TABLE {table} IN ACCESS SHARE MODE")
        # An unbounded wait would never return: the lock is held until this block ends.
        with pytest.raises(psycopg.errors.QueryCanceled) as refused:
            async with asyncio.timeout(20):
                await maintenance.migrate_vault()
        # Each drop commits on its own: the passage index goes first, and stays
        # gone when the wait for the other table is the one that ran out.
        kept = set(LEGACY_VECTOR_INDEXES)
        if table == "document_surface":
            kept.discard("idx_chunks_embedding_hnsw")
        assert await _indexes(indexed_vault) == bare_indexes | kept

    assert statement_timeout_error(refused.value) is not None
    stored = await postgres_graph_store.get_document("00000001_recovered")
    assert stored.pipeline_error == "a failure since repaired"

    report = await maintenance.migrate_vault()

    assert report.backfills_applied == [DROP_UNREAD_VECTOR_INDEXES, BACKFILL_STALE_PIPELINE_ERROR]
    assert await _indexes(indexed_vault) == bare_indexes


async def test_two_concurrent_drops_of_one_index_both_succeed(
    bare_indexes, pg_pool, pg_dsn, pg_schema, monkeypatch
):
    """Two processes migrating one vault: one reports the drop, the other nothing.

    Only one process's migrations exclude each other. A reader holds the table
    until both drops are waiting for it, so both have already seen the index.
    """
    monkeypatch.setattr(content_store_postgres, "_VECTOR_INDEX_DROP_TIMEOUT", "60s")
    name = "idx_chunks_embedding_hnsw"
    async with pg_pool.connection() as conn:
        await conn.execute(LEGACY_VECTOR_INDEXES[name])
    store = PostgresContentStore(pg_pool)

    async def waiting() -> int:
        cur = await reader.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
            " AND wait_event_type = 'Lock' AND query LIKE %s",
            (f"DROP INDEX%{pg_schema}%{name}%",),
        )
        return (await cur.fetchone())[0]

    async with await psycopg.AsyncConnection.connect(
        pg_dsn, options=f"-c search_path={pg_schema},public"
    ) as reader:
        await reader.execute("LOCK TABLE chunks IN ACCESS SHARE MODE")
        drops = [asyncio.create_task(store.drop_unread_vector_indexes()) for _ in range(2)]
        async with asyncio.timeout(30):
            while await waiting() < 2:
                await reader.execute("SELECT pg_stat_clear_snapshot()")
                await asyncio.sleep(0.02)
        await reader.rollback()
        results = await asyncio.gather(*drops)

    assert sorted(results) == [False, True]
    assert await _indexes(pg_pool) == bare_indexes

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
from sage.storage.postgres.schema import (
    SchemaLockUnavailableError,
    assert_disposable_target,
    bootstrap_schema,
)
from sage.storage_binding import PostgresVaultStorageProvisioner
from tests.helpers.writer_schedules import Seam
from tests.sage.test_storage_binding import _RecordingBootstrapConn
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


def _record_statements(monkeypatch) -> list[str]:
    """Every statement any connection executes from here on, in order."""
    executed: list[str] = []
    original = AsyncConnection.execute

    async def recording(self, query, *args, **kwargs):
        executed.append(str(query).lstrip())
        return await original(self, query, *args, **kwargs)

    monkeypatch.setattr(AsyncConnection, "execute", recording)
    return executed


async def test_a_complete_reopen_runs_no_guarded_statement(
    graph_store, pg_dsn, pg_schema, monkeypatch
):
    """No statement that locks a table is sent when every object is already there."""
    executed = _record_statements(monkeypatch)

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
            'DROP TRIGGER trg_documents_named_write_time ON "{schema}".documents; '
            'DROP TRIGGER trg_documents_keep_named_write_time ON "{schema}".documents',
            [
                (_has_trigger, "documents", "trg_documents_named_write_time"),
                (_has_trigger, "documents", "trg_documents_keep_named_write_time"),
            ],
            id="named-write-time-triggers",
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
    "trg_documents_named_write_time": (
        "4cf8fb4873a1d6509443d2c94bd4a7b7d1e4d5979043188faadf4e3f9d929744"
    ),
    "trg_documents_keep_named_write_time": (
        "ad655049c4babb92ed8627b0e0a68888b9eecab9cd402c56bbad2a626e514647"
    ),
}


def test_a_trigger_keeps_its_text_or_takes_a_new_name():
    statements = [
        statement
        for statement in (
            *schema_module.EDGE_TYPE_FUNCTIONS_AND_TRIGGERS,
            *schema_module.NAMED_WRITE_TIME_FUNCTIONS_AND_TRIGGERS,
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


def _lock_waits(monkeypatch, *, timeout_ms: int, attempts: int, pause: float = 0.01) -> None:
    for name, value in (
        ("SCHEMA_LOCK_TIMEOUT_MS", timeout_ms),
        ("SCHEMA_LOCK_ATTEMPTS", attempts),
        ("SCHEMA_LOCK_PAUSE_SECONDS", pause),
    ):
        monkeypatch.setattr(schema_module, name, value)


DROP_COLUMN = 'ALTER TABLE "{schema}".documents DROP COLUMN relocated_from'


@asynccontextmanager
async def _needing(dsn: str, drop: str):
    """A vault schema that an open must add something to."""
    async with _private_schema(dsn) as schema:
        async with await AsyncConnection.connect(dsn, autocommit=True) as conn:
            await conn.execute(drop.format(schema=schema))
        yield schema


@asynccontextmanager
async def _held(dsn: str, schema: str, table: str, mode: str):
    """Another transaction holding ``mode`` on one table; yields its connection."""
    async with await AsyncConnection.connect(dsn) as holder:
        await holder.execute(f'LOCK TABLE "{schema}"."{table}" IN {mode} MODE')
        try:
            yield holder
        finally:
            await holder.rollback()


async def _lock_request_pending(conn, schema: str, table: str) -> None:
    """Return once some session is waiting for a lock on the table."""
    async with asyncio.timeout(BOUND):
        while True:
            cursor = await conn.execute(
                "SELECT 1 FROM pg_locks WHERE NOT granted AND relation = to_regclass(%s)",
                (f'"{schema}"."{table}"',),
            )
            if await cursor.fetchone():
                return
            await asyncio.sleep(0.005)


async def _ended(task: asyncio.Task) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def _failure(opening) -> BaseException | None:
    """The error an open ends in, or None; an open that never ends fails the bound."""
    try:
        await asyncio.wait_for(opening, BOUND)
    except TimeoutError:
        pytest.fail("the open waited for its lock past the bound")
    except Exception as exc:
        return exc
    return None


async def test_an_open_that_must_add_something_gives_way(pg_dsn, monkeypatch):
    _lock_waits(monkeypatch, timeout_ms=50, attempts=3)
    async with (
        _needing(pg_dsn, DROP_COLUMN) as schema,
        _held(pg_dsn, schema, "documents", "ACCESS SHARE"),
    ):
        executed = _record_statements(monkeypatch)
        failure = await _failure(_bootstrap(pg_dsn, schema))

    assert isinstance(failure, SchemaLockUnavailableError), repr(failure)
    assert (failure.schema, failure.attempts, failure.sqlstate) == (schema, 3, "55P03")
    assert sum("pg_advisory_xact_lock" in statement for statement in executed) == 3


async def test_readers_are_not_queued_behind_a_waiting_open(pg_dsn, monkeypatch):
    """A read that arrives behind the open's lock request waits out one try at most."""
    _lock_waits(monkeypatch, timeout_ms=200, attempts=1000, pause=0.05)
    async with (
        _needing(pg_dsn, DROP_COLUMN) as schema,
        _held(pg_dsn, schema, "documents", "ACCESS SHARE"),
        await AsyncConnection.connect(pg_dsn, autocommit=True) as reader,
    ):
        opening = asyncio.create_task(_bootstrap(pg_dsn, schema))
        try:
            await _lock_request_pending(reader, schema, "documents")
            read = f'SELECT count(*) FROM "{schema}".documents'  # noqa: S608
            await asyncio.wait_for(reader.execute(read), 1.0)
            assert not opening.done()
        finally:
            await _ended(opening)


async def test_the_open_succeeds_once_the_vault_is_free(pg_dsn, monkeypatch):
    _lock_waits(monkeypatch, timeout_ms=100, attempts=1000)
    async with (
        _needing(pg_dsn, DROP_COLUMN) as schema,
        await AsyncConnection.connect(pg_dsn, autocommit=True) as conn,
    ):
        async with _held(pg_dsn, schema, "documents", "ACCESS SHARE"):
            opening = asyncio.create_task(_bootstrap(pg_dsn, schema))
            await _lock_request_pending(conn, schema, "documents")
            # Long enough for the first try to have run out.
            await asyncio.sleep(0.5)
        await asyncio.wait_for(opening, BOUND)
        assert await _has_column(conn, schema, "documents", "relocated_from")


async def test_initialize_gives_way_when_its_trigger_is_missing(pg_dsn, monkeypatch):
    _lock_waits(monkeypatch, timeout_ms=50, attempts=3)
    drop = 'DROP TRIGGER trg_tier3_chain_head_on_supersedes ON "{schema}".edges'
    async with (
        _needing(pg_dsn, drop) as schema,
        _held(pg_dsn, schema, "edges", "ROW EXCLUSIVE"),
    ):
        pool = pool_from_conninfo(pg_dsn, search_path=f"{schema},public")
        await pool.open()
        try:
            failure = await _failure(PostgresGraphStore(pool).initialize())
        finally:
            await pool.close()

    assert isinstance(failure, SchemaLockUnavailableError), repr(failure)
    assert (failure.schema, failure.attempts, failure.sqlstate) == (None, 3, "55P03")


@pytest.mark.parametrize(
    ("error", "tries"),
    [
        pytest.param(psycopg.errors.DeadlockDetected, 2, id="40P01"),
        pytest.param(psycopg.errors.LockNotAvailable, 2, id="55P03"),
        pytest.param(psycopg.errors.UniqueViolation, 1, id="23505"),
    ],
)
async def test_a_lock_failure_is_retried_and_nothing_else_is(monkeypatch, error, tries):
    _lock_waits(monkeypatch, timeout_ms=50, attempts=5, pause=0)

    class FailsOnce(_RecordingBootstrapConn):
        failed = False

        async def execute(self, statement, params=()):
            await super().execute(statement, params)
            if statement.startswith("CREATE SCHEMA") and not self.failed:
                self.failed = True
                raise error("refused")
            return self

    conn = FailsOnce()
    try:
        await bootstrap_schema(conn, schema="sage_test_retry")
        ended_in = None
    except psycopg.Error as exc:
        ended_in = type(exc)

    assert sum("pg_advisory_xact_lock" in statement for statement in conn.statements) == tries
    assert ended_in is (error if tries == 1 else None)


async def test_a_complete_reopen_sets_no_lock_wait(graph_store, pg_dsn, pg_schema, monkeypatch):
    executed = _record_statements(monkeypatch)
    await _bootstrap(pg_dsn, pg_schema)
    await graph_store.initialize()

    assert sum("pg_advisory_xact_lock" in statement for statement in executed) == 2
    assert [statement for statement in executed if "lock_timeout" in statement] == []


async def test_two_opens_of_a_new_vault_both_succeed_under_a_short_lock_wait(pg_dsn, monkeypatch):
    """The second open waits for the first one's bootstrap, however long that takes."""
    _lock_waits(monkeypatch, timeout_ms=1, attempts=1)
    schema = assert_disposable_target("sage_test_open_" + uuid.uuid4().hex[:8])
    async with await AsyncConnection.connect(pg_dsn, autocommit=True) as conn:
        try:
            await asyncio.gather(_open(pg_dsn, schema), _open(pg_dsn, schema))
            assert await _has_trigger(conn, schema, "edges", "trg_tier3_chain_head_on_supersedes")
        finally:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')

"""Durable-storage binding for the SAGE deployment profiles (CAS-ADR-042).

A deployment profile co-binds the adapter ports as one switch; this module
carries the storage half of that bundle for both profiles. The binding object is
a *provisioner*: it opens a vault's graph and content stores together over one
per-vault connection pool, because the two stores co-vary as one binding. The
two profiles share the same provisioner and differ only in how it
authenticates: the local profile reads a password from the environment (or
peer-authenticates a unix socket), the cloud profile injects a per-connection
managed-identity Entra token (``managed_identity=True``) because its endpoint
has password auth disabled.

This module sits in the wiring layer (alongside the service initializer): it
imports the storage adapters and the stack config, and nothing below
``sage.storage`` / ``sage.adapters`` imports it back.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, overload

from psycopg import Rollback, sql
from psycopg.errors import ForeignKeyViolation, UndefinedTable
from psycopg.types.json import Jsonb

from sage.adapters.interfaces import ContentStore, GraphStore
from sage.config import (
    SageCoreConfig,
    StackPostgresConfig,
    VaultConfig,
    without_null_retired_sections,
)
from sage.instrumentation.timing import NULL_QUERY_TIMER, NullQueryTimer, QueryTimer
from sage.models.edge_registry import AuxiliaryDefinitionChange
from sage.models.schemas import EdgeDefinition
from sage.storage.tier3_uniqueness import (
    Tier3UniqueIndexBlockedError,
    stored_index_name,
    tier3_unique_index_name,
)

if TYPE_CHECKING:
    from psycopg import AsyncConnection

    from sage.storage.postgres.pool import PostgresConnectionParams

# A vault whose Postgres server is reachable opens its pool well inside this
# bound; an unreachable server fails the vault's load loudly at startup
# instead of hanging it.
_POOL_OPEN_TIMEOUT_SECONDS = 10.0


def stored_config_document(config: VaultConfig) -> dict:
    """Serialize a validated configuration for its schema's singleton row."""
    document = without_null_retired_sections(config.model_dump(mode="json"))
    document.pop("edge_type_registry", None)
    return document


async def _holds_rows(conn: AsyncConnection, schema: str, tables: Collection[str]) -> bool:
    """Whether a schema stores a configuration or a document.

    ``tables`` names the tables the schema had when it was read; one dropped
    since holds nothing.
    """
    for table in ("vault_config", "documents"):
        if table in tables:
            query = sql.SQL("SELECT EXISTS (SELECT 1 FROM {})").format(
                sql.Identifier(schema, table)
            )
            try:
                found = await conn.execute(query)
            except UndefinedTable:
                continue
            (present,) = await found.fetchone()
            if present:
                return True
    return False


def _vault_config_table(vault_id: str) -> sql.Identifier:
    from sage.storage.postgres.schema import refuse_reserved_schema

    refuse_reserved_schema(vault_id)
    return sql.Identifier(vault_id, "vault_config")


@dataclass
class VaultStorageHandle:
    """One vault's opened durable-storage pair plus the resource backing it.

    ``graph_store`` / ``content_store`` are ``None`` for the slots the caller
    did not request (it injects its own). :meth:`close` releases the backing
    resource the handle owns — the per-vault connection pool. Idempotent;
    closing the stores themselves remains the service teardown's job so
    injected stores keep their existing lifecycle.
    """

    graph_store: GraphStore | None
    content_store: ContentStore | None
    pool: Any | None = None
    _closed: bool = field(default=False, repr=False)

    async def close(self) -> None:
        """Release the handle's backing resource (idempotent)."""
        if self._closed:
            return
        self._closed = True
        if self.pool is not None:
            await self.pool.close()


class PurgeAuditSink(Protocol):
    """Durable sink for the purge audit record (CAS-ADR-029).

    The out-of-band purge tooling appends one record per removed document,
    *before* the removal — the audit-first invariant. Implementations own the
    record's durable home; callers own its shape.
    """

    async def append(self, record: Mapping[str, Any]) -> None:
        """Persist one audit record. Must complete before any removal runs."""
        ...


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class UniqueIndexChanges:
    build: tuple[tuple[str, str], ...]
    keep: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class UniqueIndexAccount:
    """The two response lists for one committed configuration generation."""

    active: list[tuple[str, str]]
    collisions: list[tuple[str, str, object, list[str]]]


@dataclass(frozen=True)
class UniqueIndexReconciliation:
    applied: bool
    active: list[tuple[str, str]]
    dropped: list[str]


def _index_name(pair: tuple[str, str]) -> str:
    return stored_index_name(tier3_unique_index_name(*pair))


async def _settle_unbuilt_pairs(
    conn: AsyncConnection,
    vault_id: str,
    pairs: Sequence[tuple[str, str]],
    existing: set[str],
) -> list[tuple[str, str, object, list[str]]]:
    """Try missing indexes for earlier declarations without aborting the caller's transaction."""
    from sage.storage.postgres.graph_store import (
        build_tier3_unique_index_on,
        chain_heads_with_tier3_value_on,
    )

    collisions = []
    for pair in pairs:
        if _index_name(pair) in existing:
            continue
        try:
            try:
                async with conn.transaction():
                    groups = await chain_heads_with_tier3_value_on(conn, vault_id, *pair)
                    if not any(len(ids) > 1 for _, ids in groups):
                        await build_tier3_unique_index_on(conn, vault_id, *pair)
                        continue
            except Tier3UniqueIndexBlockedError:
                # A duplicate landed between the scan and the build.
                async with conn.transaction():
                    groups = await chain_heads_with_tier3_value_on(conn, vault_id, *pair)
        except Exception:
            logger.exception(
                "unique_keys %s.%s could not be activated; writes setting it are refused",
                *pair,
            )
            continue
        collisions.extend((*pair, value, sorted(ids)) for value, ids in groups if len(ids) > 1)
    return collisions


class VaultStorageProvisioner(ABC):
    """Port for the durable-storage binding: opens one vault's store pair.

    One provisioner instance serves the whole stack; ``open_vault_storage``
    is called once per vault at service initialization. The ``need_graph`` /
    ``need_content`` flags preserve injection precedence — a slot the caller
    fills itself must not be constructed (nor pay its backing cost) here.
    """

    @abstractmethod
    async def open_vault_storage(
        self,
        vault_id: str,
        brain_root: Path,
        *,
        need_graph: bool,
        need_content: bool,
        storage_timer: QueryTimer | NullQueryTimer = NULL_QUERY_TIMER,
        content_timer: QueryTimer | NullQueryTimer = NULL_QUERY_TIMER,
        migrate: bool = False,
    ) -> VaultStorageHandle:
        """Open the requested stores for one vault and return their handle."""

    @abstractmethod
    async def drop_vault_schema(self, vault_id: str) -> None:
        """Drop one vault's durable schema -- the teardown counterpart of open.

        The irreversible half of the storage port: removes the vault's entire
        schema from the shared database. Reached only from the out-of-band
        vault-teardown CLI, never on the request surface. Idempotent: dropping an
        already-absent schema is a no-op.
        """

    @abstractmethod
    async def schema_exists(self, vault_id: str) -> bool:
        """Whether the vault's durable schema is present in the shared database.

        The read-only companion to :meth:`drop_vault_schema`. Reached only from the
        out-of-band vault-teardown CLI, whose snapshot step consults it to skip a
        schema dump when the schema is already gone (a resume after a partial
        teardown) rather than erroring against an absent schema.
        """

    @abstractmethod
    async def list_vault_schemas(self) -> dict[str, bool | None]:
        """Classify vault schemas by stored configuration and edge constraints.

        A schema is listed if it has a ``documents`` table, or a config table
        with the columns a vault's has. True identifies a candidate with a config table,
        a ``documents`` table and edge keys. None identifies a create that never
        finished: no candidate, an empty config table and no document. False
        identifies any other schema, which cannot be loaded. The caller still
        checks that a candidate has a valid config row.
        """

    @abstractmethod
    async def holds_vault(self, vault_id: str) -> bool:
        """Whether a vault's storage exists under this id, loadable or not.

        A schema with a config table holds a vault once that table has a row or
        a document is stored; with neither, it is a create that never finished.
        A schema without the table holds a vault when it has the tables every
        vault has, so another component's schema with a table of the same name
        as one of them does not count.
        """

    @overload
    async def read_vault_config(
        self, vault_id: str, *, include_definitions: Literal[False] = False
    ) -> tuple[dict, int] | None: ...

    @overload
    async def read_vault_config(
        self, vault_id: str, *, include_definitions: Literal[True]
    ) -> tuple[dict, int, list[EdgeDefinition]] | None: ...

    @abstractmethod
    async def read_vault_config(
        self, vault_id: str, *, include_definitions: bool = False
    ) -> tuple[dict, int] | tuple[dict, int, list[EdgeDefinition]] | None:
        """Read the stored row and optionally its edge definitions from one snapshot."""

    @abstractmethod
    async def count_edge_type_uses(self, vault_id: str, name: str) -> tuple[int, int]:
        """Count edge and staging uses without relying on an installed vault service."""

    @abstractmethod
    async def count_documents_by_type_and_state(
        self, vault_id: str
    ) -> list[tuple[str | None, str | None, int]]:
        """Count documents without relying on the installed services."""

    @abstractmethod
    async def find_unique_key_collisions(
        self, vault_id: str, pairs: Sequence[tuple[str, str]]
    ) -> list[tuple[str, str, object, list[str]]]:
        """Report duplicate chain heads for pairs without an index."""

    @abstractmethod
    async def reconcile_unique_indexes(
        self, vault_id: str, expected_generation: int | None, pairs: Sequence[tuple[str, str]]
    ) -> UniqueIndexReconciliation:
        """Repair only a matching generation, otherwise observe existing indexes."""

    @abstractmethod
    async def insert_vault_config(
        self,
        vault_id: str,
        config: VaultConfig,
        *,
        auxiliary_definitions: Sequence[EdgeDefinition] = (),
        unique_pairs_to_build: Sequence[tuple[str, str]] = (),
    ) -> int:
        """Commit a new singleton config row and return its generation."""

    @abstractmethod
    async def update_vault_config(
        self,
        vault_id: str,
        config: VaultConfig,
        expected_generation: int,
        *,
        definition_changes: Sequence[AuxiliaryDefinitionChange] = (),
        unique_index_changes: UniqueIndexChanges | None = None,
    ) -> tuple[bool, int | None, UniqueIndexAccount | None]:
        """Return commit status, current generation if present and any committed index account."""

    @abstractmethod
    def purge_audit_sink(self, vault_id: str) -> PurgeAuditSink:
        """Build the vault's purge-audit sink (CAS-ADR-029).

        Reached only from the out-of-band purge tooling, which appends its
        audit record through the sink before any removal. Construction is
        cheap and connectionless; the sink authenticates under the profile's
        own connection path on first append.
        """


class PostgresVaultStorageProvisioner(VaultStorageProvisioner):
    """The Postgres binding: both stores over one per-vault connection pool.

    A vault's rows live in a Postgres schema named by its vault id, bound via
    the pool's ``search_path``. Opening a vault validates the id as a schema
    identifier, idempotently bootstraps the schema over a plain connection
    (provisioning must precede the pool: the pool's configure hook registers
    the pgvector type, which requires ``vector`` to be installed in the
    database), then opens the pool and constructs both stores over it. The
    returned handle owns the pool; the database itself must already exist (see
    docs/process/postgres-local-runtime.md).

    ``create_extensions`` controls whether the bootstrap issues the
    ``CREATE EXTENSION`` statements. The default creates them (the local
    runtime's connecting role can, and nothing creates them ahead of it). When
    False, the extensions are an out-of-band administrator precondition the
    bootstrap relies on rather than creates -- the pool's pgvector type
    registration only needs ``vector`` *present* in the database, regardless of
    which role installed it.
    """

    def __init__(
        self,
        postgres_config: StackPostgresConfig,
        *,
        connection_class=None,
        read_env_password: bool = True,
        create_extensions: bool = True,
    ) -> None:
        self.postgres_config = postgres_config
        # The cloud (managed-identity) binding supplies a token-auth connection
        # class and turns off the env password: the Entra-only endpoint rejects a
        # password, and the token is injected per-connection by the connection
        # class instead. The local binding leaves both at their defaults.
        self._connection_class = connection_class
        self._read_env_password = read_env_password
        self._conn_environ = None if read_env_password else {}
        self._create_extensions = create_extensions

    def _connection_params(
        self, search_path: str | None = None, *, request_pool: bool = False
    ) -> PostgresConnectionParams:
        """Connection parameters under the profile's coordinates.

        ``request_pool`` adds the configured statement timeout, which bounds
        the statements on the per-vault pool that request handling and
        background pipeline work share; plain provisioning connections
        (schema bootstrap, drops, audit writes) stay unbounded.
        """
        from sage.storage.postgres.pool import PostgresConnectionParams

        pg = self.postgres_config
        return PostgresConnectionParams(
            host=pg.host,
            port=pg.port,
            database=pg.database,
            user=pg.user,
            sslmode=pg.sslmode,
            search_path=search_path,
            min_pool_size=pg.min_pool_size,
            max_pool_size=pg.max_pool_size,
            statement_timeout_ms=(pg.statement_timeout_seconds * 1000 if request_pool else None),
        )

    @asynccontextmanager
    async def _plain_connection(self) -> AsyncIterator[AsyncConnection]:
        """A schema-neutral connection under the provisioner's profile."""
        import psycopg
        from psycopg.conninfo import make_conninfo

        from sage.storage.postgres.pool import build_conn_kwargs

        conninfo = make_conninfo(**build_conn_kwargs(self._connection_params(), self._conn_environ))
        conn_class = self._connection_class or psycopg.AsyncConnection
        async with await conn_class.connect(conninfo, autocommit=True) as conn:
            yield conn

    async def _bootstrap(self, vault_id: str) -> None:
        """Idempotently provision the vault's schema over a plain connection."""
        from sage.storage.postgres.schema import bootstrap_schema

        async with self._plain_connection() as conn:
            await bootstrap_schema(
                conn,
                schema=vault_id,
                extensions=list(self.postgres_config.extensions),
                create_extensions=self._create_extensions,
            )

    async def open_vault_storage(
        self,
        vault_id: str,
        brain_root: Path,
        *,
        need_graph: bool,
        need_content: bool,
        storage_timer: QueryTimer | NullQueryTimer = NULL_QUERY_TIMER,
        content_timer: QueryTimer | NullQueryTimer = NULL_QUERY_TIMER,
        migrate: bool = False,
    ) -> VaultStorageHandle:
        from sage.storage.postgres.schema import refuse_reserved_schema

        try:
            refuse_reserved_schema(vault_id)
        except ValueError as exc:
            raise ValueError(
                f"vault id {vault_id!r} is not usable as a Postgres schema name "
                f"({exc}); the Postgres binding names each vault's schema by its "
                "vault id. Rename the vault."
            ) from exc

        from sage.storage.postgres.pool import create_pool

        await self._bootstrap(vault_id)
        pool = create_pool(
            self._connection_params(search_path=f"{vault_id},public", request_pool=True),
            connection_class=self._connection_class,
            environ=self._conn_environ,
        )
        await pool.open(wait=True, timeout=_POOL_OPEN_TIMEOUT_SECONDS)
        try:
            graph_store: GraphStore | None = None
            content_store: ContentStore | None = None
            if need_graph:
                from sage.storage.postgres.graph_store import PostgresGraphStore

                graph_store = PostgresGraphStore(pool, query_timer=storage_timer)
                await graph_store.initialize(migrate=migrate)
            if need_content:
                from sage.adapters.content_store_postgres import PostgresContentStore

                content_store = PostgresContentStore(pool, query_timer=content_timer)
        except BaseException:
            await pool.close()
            raise
        return VaultStorageHandle(graph_store=graph_store, content_store=content_store, pool=pool)

    async def drop_vault_schema(self, vault_id: str) -> None:
        """Drop the vault's schema over a plain connection under the profile's auth.

        Reuses the provisioner's own connection path -- the same credentials the
        local (env password) and cloud (managed-identity token) bindings open a
        plain connection with -- so the destructive drop runs under the active
        profile, exactly as :meth:`_bootstrap` provisions under it. The vault id
        is validated as a schema identifier before any connection is opened, so a
        malformed id fails loud without touching the database; the drop itself is
        idempotent (``DROP SCHEMA IF EXISTS ... CASCADE``).
        """
        from sage.storage.postgres.schema import drop_schema, refuse_reserved_schema

        refuse_reserved_schema(vault_id)
        async with self._plain_connection() as conn:
            await drop_schema(conn, vault_id)

    async def schema_exists(self, vault_id: str) -> bool:
        from sage.storage.postgres.schema import schema_exists

        async with self._plain_connection() as conn:
            return await schema_exists(conn, vault_id)

    async def list_vault_schemas(self) -> dict[str, bool | None]:
        async with self._plain_connection() as conn:
            rows = await conn.execute(
                """
                SELECT n.nspname,
                       ARRAY(SELECT c.relname::text FROM pg_class c
                              WHERE c.relnamespace = n.oid AND c.relkind = 'r') AS tables,
                       EXISTS (SELECT 1
                                 FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid
                                WHERE c.relnamespace = n.oid AND c.relname = 'edges'
                                  AND k.conname = 'edges_edge_type_policy_fkey') AS has_edge_keys,
                       (SELECT count(*)
                          FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
                         WHERE c.relnamespace = n.oid AND c.relname = 'vault_config'
                           AND a.attname IN ('config', 'generation')) = 2 AS has_vault_config
                  FROM pg_namespace n
                 WHERE EXISTS (SELECT 1 FROM pg_class c WHERE c.relnamespace = n.oid
                                AND c.relname IN ('documents', 'vault_config')
                                AND c.relkind = 'r')
                 ORDER BY n.nspname
                """
            )
            schemas = {}
            for name, tables, has_edge_keys, has_vault_config in await rows.fetchall():
                if "documents" not in tables and not has_vault_config:
                    continue
                if "vault_config" not in tables:
                    schemas[name] = False
                elif "documents" in tables and has_edge_keys:
                    schemas[name] = True
                else:
                    schemas[name] = False if await _holds_rows(conn, name, tables) else None
            return schemas

    async def holds_vault(self, vault_id: str) -> bool:
        try:
            _vault_config_table(vault_id)
        except ValueError:
            return False
        async with self._plain_connection() as conn:
            rows = await conn.execute(
                """
                SELECT c.relname
                  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                 WHERE n.nspname = %s AND c.relkind = 'r'
                """,
                (vault_id,),
            )
            tables = {name for (name,) in await rows.fetchall()}
            if "vault_config" not in tables:
                return {"documents", "edges", "staging_edges"} <= tables
            return await _holds_rows(conn, vault_id, tables)

    async def read_vault_config(
        self, vault_id: str, *, include_definitions: bool = False
    ) -> tuple[dict, int] | tuple[dict, int, list[EdgeDefinition]] | None:
        table = _vault_config_table(vault_id)
        if include_definitions:
            # One statement binds the config generation to the vocabulary it declares.
            query = sql.SQL(
                """
                SELECT config, generation,
                       (SELECT coalesce(jsonb_agg(to_jsonb(definition) ORDER BY edge_type), '[]')
                          FROM (SELECT name AS edge_type, resolution_policy, origin, writable,
                                       description FROM {}) AS definition)
                  FROM {}
                """
            ).format(sql.Identifier(vault_id, "edge_type_definitions"), table)
        else:
            query = sql.SQL("SELECT config, generation FROM {}").format(table)

        async with self._plain_connection() as conn:
            try:
                row = await (await conn.execute(query)).fetchone()
            except UndefinedTable:
                return None
        if row is None or not include_definitions:
            return row
        document, generation, definitions = row
        return document, generation, [EdgeDefinition.model_validate(item) for item in definitions]

    async def count_edge_type_uses(self, vault_id: str, name: str) -> tuple[int, int]:
        from sage.storage.postgres.graph_store import count_edge_type_uses_on

        async with self._plain_connection() as conn:
            return await count_edge_type_uses_on(conn, vault_id, name)

    async def count_documents_by_type_and_state(
        self, vault_id: str
    ) -> list[tuple[str | None, str | None, int]]:
        from sage.storage.postgres.graph_store import document_counts_by_type_and_state_on

        async with self._plain_connection() as conn:
            return await document_counts_by_type_and_state_on(conn, vault_id)

    async def find_unique_key_collisions(
        self, vault_id: str, pairs: Sequence[tuple[str, str]]
    ) -> list[tuple[str, str, object, list[str]]]:
        from sage.storage.postgres.graph_store import (
            chain_heads_with_tier3_value_on,
            tier3_unique_index_names_on,
        )

        if not pairs:
            return []
        collisions = []
        async with self._plain_connection() as conn:
            existing = await tier3_unique_index_names_on(conn, vault_id)
            for pair in pairs:
                if _index_name(pair) in existing:
                    continue
                groups = await chain_heads_with_tier3_value_on(conn, vault_id, *pair)
                collisions.extend(
                    (*pair, value, sorted(ids)) for value, ids in groups if len(ids) > 1
                )
        return collisions

    async def reconcile_unique_indexes(
        self, vault_id: str, expected_generation: int | None, pairs: Sequence[tuple[str, str]]
    ) -> UniqueIndexReconciliation:
        from sage.storage.postgres.graph_store import (
            TIER3_INDEX_LOCK_TIMEOUT,
            drop_tier3_unique_index_named_on,
            tier3_unique_index_names_on,
        )

        dropped = []
        applied = False
        async with self._plain_connection() as conn, conn.transaction():
            if expected_generation is not None:
                try:
                    async with conn.transaction():
                        result = await conn.execute(
                            sql.SQL("SELECT generation FROM {} FOR UPDATE").format(
                                _vault_config_table(vault_id)
                            )
                        )
                        row = await result.fetchone()
                        applied = row is not None and row[0] == expected_generation
                except UndefinedTable:
                    pass
            if applied:
                await conn.execute(f"SET LOCAL lock_timeout = '{TIER3_INDEX_LOCK_TIMEOUT}'")
                existing = await tier3_unique_index_names_on(conn, vault_id)
                await _settle_unbuilt_pairs(conn, vault_id, pairs, existing)
                for name in sorted(existing - {_index_name(pair) for pair in pairs}):
                    try:
                        async with conn.transaction():
                            await drop_tier3_unique_index_named_on(conn, vault_id, name)
                    except Exception as exc:
                        logger.warning(
                            "vault %s: could not drop undeclared index %s: %s", vault_id, name, exc
                        )
                    else:
                        dropped.append(name)
            names = await tier3_unique_index_names_on(conn, vault_id)
            active = [pair for pair in pairs if _index_name(pair) in names]
        return UniqueIndexReconciliation(applied, active, dropped)

    async def insert_vault_config(
        self,
        vault_id: str,
        config: VaultConfig,
        *,
        auxiliary_definitions: Sequence[EdgeDefinition] = (),
        unique_pairs_to_build: Sequence[tuple[str, str]] = (),
    ) -> int:
        from sage.storage.postgres.graph_store import (
            TIER3_INDEX_LOCK_TIMEOUT,
            build_tier3_unique_index_on,
            insert_edge_type_definition,
        )

        table = _vault_config_table(vault_id)
        async with self._plain_connection() as conn, conn.transaction():
            result = await conn.execute(
                sql.SQL("INSERT INTO {} (config) VALUES (%s) RETURNING generation").format(table),
                (Jsonb(stored_config_document(config)),),
            )
            (generation,) = await result.fetchone()
            if unique_pairs_to_build:
                await conn.execute(f"SET LOCAL lock_timeout = '{TIER3_INDEX_LOCK_TIMEOUT}'")
                for pair in unique_pairs_to_build:
                    await build_tier3_unique_index_on(conn, vault_id, *pair)
                await conn.execute("SET LOCAL lock_timeout TO DEFAULT")
            for definition in auxiliary_definitions:
                await insert_edge_type_definition(conn, vault_id, definition)
        return generation

    async def update_vault_config(
        self,
        vault_id: str,
        config: VaultConfig,
        expected_generation: int,
        *,
        definition_changes: Sequence[AuxiliaryDefinitionChange] = (),
        unique_index_changes: UniqueIndexChanges | None = None,
    ) -> tuple[bool, int | None, UniqueIndexAccount | None]:
        from sage.storage.postgres.graph_store import (
            TIER3_INDEX_LOCK_TIMEOUT,
            build_tier3_unique_index_on,
            count_edge_type_uses_on,
            delete_edge_type_definition,
            drop_tier3_unique_index_named_on,
            insert_edge_type_definition,
            is_edge_type_use_violation,
            tier3_unique_index_names_on,
            update_edge_type_definition,
        )
        from sage.vault_management import auxiliary_use_refusal

        table = _vault_config_table(vault_id)
        committed = False
        account = None
        deleting: AuxiliaryDefinitionChange | None = None
        async with self._plain_connection() as conn:
            try:
                async with conn.transaction() as transaction:
                    result = await conn.execute(
                        sql.SQL("SELECT generation FROM {} FOR UPDATE").format(table)
                    )
                    row = await result.fetchone()
                    generation = row[0] if row is not None else None
                    if generation != expected_generation:
                        raise Rollback(transaction)
                    # Match bootstrap lock order: documents before edge definitions.
                    if unique_index_changes is not None:
                        await conn.execute(f"SET LOCAL lock_timeout = '{TIER3_INDEX_LOCK_TIMEOUT}'")
                        existing = await tier3_unique_index_names_on(conn, vault_id)
                        keep = {_index_name(pair) for pair in unique_index_changes.keep}
                        for name in sorted(existing - keep):
                            await drop_tier3_unique_index_named_on(conn, vault_id, name)
                        for pair in unique_index_changes.build:
                            if _index_name(pair) not in existing:
                                await build_tier3_unique_index_on(conn, vault_id, *pair)
                        retained = [
                            pair
                            for pair in unique_index_changes.keep
                            if pair not in unique_index_changes.build
                        ]
                        collisions = await _settle_unbuilt_pairs(conn, vault_id, retained, existing)
                        names = await tier3_unique_index_names_on(conn, vault_id)
                        active = [
                            pair for pair in unique_index_changes.keep if _index_name(pair) in names
                        ]
                        # Migration can independently activate an earlier declaration.
                        account = UniqueIndexAccount(
                            active, [row for row in collisions if row[:2] not in active]
                        )
                        await conn.execute("SET LOCAL lock_timeout TO DEFAULT")
                    for change in definition_changes:
                        if change.removes_row:
                            deleting = change
                            await delete_edge_type_definition(conn, vault_id, change.name)
                            deleting = None
                        if change.requested is not None:
                            if change.current is None or change.removes_row:
                                await insert_edge_type_definition(conn, vault_id, change.requested)
                            else:
                                await update_edge_type_definition(conn, vault_id, change.requested)
                    result = await conn.execute(
                        sql.SQL(
                            "UPDATE {} SET config = %s, generation = generation + 1,"
                            " updated_at = now() RETURNING generation"
                        ).format(table),
                        (Jsonb(stored_config_document(config)),),
                    )
                    (generation,) = await result.fetchone()
                    committed = True
            except ForeignKeyViolation as exc:
                if deleting is None or not is_edge_type_use_violation(exc):
                    raise
                # The failed transaction has rolled back, so the connection is readable again.
                # Configuration references have already been checked before the config transaction.
                counts = await count_edge_type_uses_on(conn, vault_id, deleting.name)
                raise auxiliary_use_refusal(deleting, *counts, []) from exc
        return committed, generation, account

    def purge_audit_sink(self, vault_id: str) -> PurgeAuditSink:
        """Build a sink over the vault's own schema, under the profile's auth.

        Reuses the provisioner's connection path -- the same credentials the
        local (env password) and cloud (managed-identity token) bindings open
        plain connections with -- so the audit write runs under the active
        profile, exactly as :meth:`drop_vault_schema` drops under it.
        """
        from sage.storage.postgres.purge_audit import PostgresPurgeAuditSink

        return PostgresPurgeAuditSink(
            self._connection_params(search_path=f"{vault_id},public"),
            schema=vault_id,
            connection_class=self._connection_class,
            environ=self._conn_environ,
        )


def build_stack_storage_provisioner(
    stack_config: SageCoreConfig, *, managed_identity: bool = False
) -> VaultStorageProvisioner:
    """Construct the stack-wide storage provisioner (CAS-ADR-042).

    Postgres is the storage port's sole binding: this always returns a
    ``PostgresVaultStorageProvisioner`` over the stack's ``postgres`` block.

    ``managed_identity`` is the cloud profile's selector: when set, the
    provisioner authenticates with a per-connection managed-identity Entra
    token instead of an env password -- the cloud endpoint has password auth
    disabled -- and it is built with ``create_extensions=False``: the Entra
    endpoint rejects an untrusted ``CREATE EXTENSION`` from any role outside
    ``azure_pg_admin`` (the command-level privilege check is not bypassed by
    ``IF NOT EXISTS`` even when the extension is already present), so the
    per-vault self-bootstrap relies on an administrator having pre-created the
    extensions rather than creating them itself.
    """
    if managed_identity:
        from sage.storage.postgres.managed_identity import (
            get_postgres_credential,
            make_token_auth_connection_class,
        )

        connection_class = make_token_auth_connection_class(get_postgres_credential())
        return PostgresVaultStorageProvisioner(
            stack_config.postgres,
            connection_class=connection_class,
            read_env_password=False,
            create_extensions=False,
        )
    return PostgresVaultStorageProvisioner(stack_config.postgres)

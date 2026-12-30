"""Canonical Postgres schema + bootstrap (CAS-ADR-042).

Pure tests inspect the DDL statements and the identifier/disposable guards with
no server; the PG-touching tests (which skip when SAGE_TEST_PG_DSN is unset)
prove the bootstrap provisions the schema, is idempotent, and yields a schema the
future store adapters can actually use -- graph tables, pgvector nearest-neighbour
search, and ts_rank full-text search together.
"""

from __future__ import annotations

import os

import pytest

from sage.storage.postgres import schema as pgschema

# ---------------------------------------------------------------------------
# Pure: DDL shape + guards
# ---------------------------------------------------------------------------


def test_every_ddl_statement_is_idempotent():
    """Every DDL statement the bootstrap runs can be repeated.

    Anti-coincidental-pass: there ARE both CREATE and ALTER statements (two
    positive controls), and each must be idempotent. Dropping an IF NOT EXISTS
    would make a re-run raise -- and the bootstrap re-runs on every vault open,
    so a non-idempotent statement breaks every existing vault, not just a
    migration. The ALTER control matters on its own: a filter that looked only
    at CREATE statements would wave additive column DDL straight through.
    """
    stmts = pgschema.schema_statements(schema="sage_test_x", extensions=["vector", "pgstattuple"])
    creates = [s for s in stmts if s.strip().upper().startswith("CREATE ")]
    alters = [s for s in stmts if s.strip().upper().startswith("ALTER ")]
    assert creates, "expected CREATE statements in the bootstrap"
    assert alters, "expected ALTER statements in the bootstrap (additive column DDL)"
    for stmt in [*creates, *alters]:
        assert "IF NOT EXISTS" in stmt or stmt.strip().startswith(
            ("CREATE OR REPLACE FUNCTION", "CREATE OR REPLACE TRIGGER")
        ), f"non-idempotent statement: {stmt!r}"


def test_no_bootstrap_statement_is_destructive():
    """The bootstrap contains no DROP or TRUNCATE.

    It runs on every vault open against live vaults, so a destructive statement
    reaching this list would empty a vault on the next process start rather than
    on any deliberate teardown call.
    """
    stmts = pgschema.schema_statements(schema="sage_test_x", extensions=["vector"])
    for stmt in stmts:
        upper = stmt.upper()
        assert "DROP " not in upper, f"destructive statement in the bootstrap: {stmt!r}"
        assert "TRUNCATE" not in upper, f"destructive statement in the bootstrap: {stmt!r}"


def test_schema_statements_creates_extensions_by_default():
    """The default statement list creates the extensions the content store needs.

    Anti-coincidental-pass: the extension CREATEs are a positive control -- a
    bootstrap that omitted them by default (or whose flag inverted) would fail
    here, which is the local/embedded contract (the connecting role creates its
    own extensions, with no admin bootstrap ahead of it).
    """
    stmts = pgschema.schema_statements(schema="sage_test_x", extensions=["vector", "pgstattuple"])
    assert any('CREATE EXTENSION IF NOT EXISTS "vector"' in s for s in stmts)
    assert any('CREATE EXTENSION IF NOT EXISTS "pgstattuple"' in s for s in stmts)


def test_schema_statements_omits_extensions_when_disabled():
    """`create_extensions=False` drops every CREATE EXTENSION but keeps the rest.

    The cloud managed-identity contract: the unprivileged workload role cannot
    issue an untrusted CREATE EXTENSION (Azure enforces the privilege at the
    command level, so IF NOT EXISTS does not bypass it even when the extension is
    already present), so the self-bootstrap relies on the admin-pre-created
    extensions and creates only its schema and tables.

    Anti-coincidental-pass: an implementation that ignored the flag would still
    emit a CREATE EXTENSION and fail the first assert; the positive controls
    (schema, search_path, a table) fail if the flag over-deletes the rest of the
    bootstrap rather than only the extension statements.
    """
    stmts = pgschema.schema_statements(schema="sage_test_x", create_extensions=False)
    assert not any("CREATE EXTENSION" in s for s in stmts)
    assert any(s.startswith('CREATE SCHEMA IF NOT EXISTS "sage_test_x"') for s in stmts)
    assert any("SET search_path" in s for s in stmts)
    assert any("CREATE TABLE IF NOT EXISTS documents" in s for s in stmts)


def test_chunks_table_has_vector_fts_and_indexes():
    """The content chunks table carries the pgvector embedding column and the
    generated tsvector full-text column, with a GIN index over the text and no
    index over the embedding, which ranking by exact distance does not read."""
    assert "vector(768)" in pgschema.CHUNKS_TABLE
    assert "tsvector" in pgschema.CHUNKS_TABLE
    # The generated tsv weaves the passage's structure relative to its document
    # (weight A) with its content (weight D), so keyword search still matches a
    # term appearing only in a heading -- but not a document title the source
    # format happened to make that document's top-level heading (CAS-ADR-049).
    assert "to_tsvector('english', coalesce(indexed_structure, heading_path))" in (
        pgschema.CHUNKS_TABLE
    )
    assert "to_tsvector('english', translate(coalesce(keyword_content, content), '<>', '  '))" in (
        pgschema.CHUNKS_TABLE
    )
    assert "setweight" in pgschema.CHUNKS_TABLE
    content_idx = "\n".join(pgschema.CONTENT_INDEXES)
    assert "USING GIN (tsv)" in content_idx
    assert "embedding" not in content_idx


def test_the_passage_vector_reads_content_with_markup_brackets_replaced():
    """Weight D parses the content with ``<`` and ``>`` replaced, never the raw content.

    The parser reads a ``<...>`` span as one markup tag and the configuration
    indexes none, so parsing raw content drops every attribute value.

    Anti-coincidental-pass: the negative assertion is what makes this a
    replacement. An expression that added the substituted arm beside a raw one
    would still carry the positive substring.
    """
    _, _, weight_d = pgschema.CHUNKS_TSV_EXPRESSION.partition("||")
    assert pgschema.CHUNKS_INDEXED_CONTENT_EXPRESSION in weight_d and "'D'" in weight_d
    assert "to_tsvector('english', content)" not in pgschema.CHUNKS_TSV_EXPRESSION
    for marker in pgschema.CHUNKS_TSV_CURRENT_MARKERS:
        assert marker in pgschema.CHUNKS_TSV_EXPRESSION, marker


def test_the_passage_vector_ranks_structure_rather_than_the_address():
    """Weight A reads the relative structure, and the address is no longer there.

    Anti-coincidental-pass: asserting only that ``indexed_structure`` appears
    somewhere in the expression would pass an implementation that added it at
    weight D beside the content and left ``heading_path`` ranking at 'A'. The
    negative assertion is what makes this a replacement rather than an addition.
    """
    assert pgschema.CHUNKS_INDEXED_STRUCTURE_EXPRESSION in pgschema.CHUNKS_TSV_EXPRESSION
    weight_a, _, weight_d = pgschema.CHUNKS_TSV_EXPRESSION.partition("||")
    assert "indexed_structure" in weight_a and "'A'" in weight_a
    assert "content" in weight_d and "'D'" in weight_d
    assert "to_tsvector('english', heading_path)" not in pgschema.CHUNKS_TSV_EXPRESSION, (
        "the address must no longer be the weight-A argument; only the relative "
        "structure is, reached through the coalesce"
    )


def test_the_indexed_structure_column_is_nullable_with_no_default():
    """``NULL`` has to mean "not yet derived", so nothing may supply a default.

    An empty relative structure is a legitimate value -- the top-level heading's
    own passage carries it -- so ``''`` cannot double as the sentinel. Worse,
    ``DEFAULT ''`` would make the coalesce return the empty string for every row
    of a vault that took the column but not yet the backfill, emptying weight A
    across the whole passage surface.

    Anti-coincidental-pass: both existing bootstrap gates accept
    ``ADD COLUMN IF NOT EXISTS indexed_structure text NOT NULL DEFAULT ''``
    without complaint -- it is idempotent and non-destructive. Nothing else in
    the suite catches the one form that would silently empty the index.
    """
    (statement,) = [s for s in pgschema.ADDITIVE_COLUMNS if "indexed_structure" in s]
    assert "NOT NULL" not in statement.upper()
    assert "DEFAULT" not in statement.upper()


def test_the_vector_rebuild_is_written_to_the_postgres_16_floor():
    """The rebuild drops and re-adds rather than altering the expression.

    ``ALTER COLUMN ... SET EXPRESSION AS`` is PostgreSQL 17. The workstation
    and all but one of the CI service containers run 17, while the deployed
    target is Flexible Server major 16 -- so the 17-only form would pass on
    every 17 surface and fail only at deploy. Both majors are declared in
    ``versions.json``; ``tests/infra/test_shared_version_parity.py`` holds the
    sites that name them to those declarations.

    Anti-coincidental-pass: the deploy-floor CI job runs this tree against the
    floor major, so a 17-only statement that slipped past this static assertion
    would red there. That job is the runtime control; this assertion is what
    catches the same mistake on a workstation, before the push.
    """
    rebuild = "\n".join(pgschema.CHUNKS_TSV_REBUILD)
    assert "SET EXPRESSION" not in rebuild.upper(), (
        "SET EXPRESSION is a PostgreSQL 17 feature and the deploy target is 16"
    )
    assert "DROP COLUMN IF EXISTS tsv" in rebuild
    assert "ADD COLUMN tsv tsvector GENERATED ALWAYS AS" in rebuild
    assert pgschema.CHUNKS_TSV_EXPRESSION in rebuild, (
        "the rebuilt column must carry the same expression a fresh vault gets"
    )


def test_the_vector_rebuild_stays_out_of_the_bootstrap():
    """The rebuild rewrites the table, and the bootstrap runs on every open.

    Anti-coincidental-pass: ``test_no_bootstrap_statement_is_destructive``
    already catches the DROP leaking in, but it reports "destructive statement"
    without naming what leaked. This names it, and it also catches the
    non-destructive ``ADD COLUMN ... GENERATED`` half, which that gate would
    only reach incidentally through its missing ``IF NOT EXISTS``.
    """
    bootstrap = pgschema.schema_statements(schema="sage_test_x", extensions=["vector"])
    for statement in pgschema.CHUNKS_TSV_REBUILD:
        if statement == pgschema.IDX_CHUNKS_TSV_GIN:
            continue  # the index itself is legitimately in both
        assert statement not in bootstrap, f"the rebuild leaked into the bootstrap: {statement!r}"


def test_the_gin_index_over_the_vector_is_defined_once():
    """The bootstrap and the rebuild build the same index, from one string.

    A rebuild that recreated a differently-defined index would leave a vault's
    keyword arm working but differently-shaped from a freshly provisioned one.
    """
    assert pgschema.IDX_CHUNKS_TSV_GIN in pgschema.CONTENT_INDEXES
    assert pgschema.IDX_CHUNKS_TSV_GIN in pgschema.CHUNKS_TSV_REBUILD


def test_graph_tables_present_and_typed():
    """The graph tables exist with their Postgres types and key constraints."""
    ddl = "\n".join(pgschema.ddl_statements())
    for table in ("documents", "edges", "staging_edges", "document_tags"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in ddl
    # The per-vault user registry is retired; a fresh schema carries no table for it.
    assert "CREATE TABLE IF NOT EXISTS users" not in ddl
    assert "tags jsonb" in pgschema.DOCUMENTS_TABLE
    assert "tier3_metadata jsonb" in pgschema.DOCUMENTS_TABLE
    nat = "\n".join(pgschema.UNIQUE_NATURAL_KEY_INDEXES)
    assert "idx_edges_uniq_natural_key" in nat
    assert "idx_staging_edges_uniq_natural_key" in nat


def test_identifier_guards_reject_injection():
    """Schema and extension identifier guards accept safe names and reject any
    name carrying a quote, semicolon, space, or leading digit."""
    assert pgschema.validate_schema_name("sage_test_abc") == "sage_test_abc"
    assert pgschema.validate_extension("pg_repack") == "pg_repack"
    for bad in ('public"; DROP TABLE x', "sage; DROP", "Sage", "1abc", "has space"):
        with pytest.raises(ValueError):
            pgschema.validate_schema_name(bad)
    with pytest.raises(ValueError):
        pgschema.validate_extension("vector; DROP")


def test_schema_statements_requires_an_explicit_schema():
    """Provisioning-by-omission is impossible: ``schema`` carries no default.

    Anti-coincidental: a restored ``schema="public"`` default would make this
    zero-argument call succeed (and target the shared schema), so the TypeError
    assertion fails exactly that regression.
    """
    with pytest.raises(TypeError):
        pgschema.schema_statements()  # type: ignore[call-arg]


def test_schema_statements_refuses_the_public_schema():
    """'public' is never a provisioning target: it carries extension objects
    only, not SAGE tables (CAS-ADR-042). A SAGE table in 'public' would sit
    behind every per-vault search_path, so a dropped vault schema's unqualified
    queries would silently resolve there instead of raising -- the assembly
    point fails loud instead of permitting that."""
    with pytest.raises(ValueError, match="public"):
        pgschema.schema_statements(schema="public")


async def test_bootstrap_schema_refuses_the_public_schema():
    """The refusal reaches the bootstrap entry point too, and fires before the
    connection is touched (the sentinel object would raise on any attribute
    access, so a pass proves no statement was attempted)."""
    with pytest.raises(ValueError, match="public"):
        await pgschema.bootstrap_schema(object(), schema="public")


@pytest.mark.parametrize(
    ("version", "meets"),
    [
        ("0.8.0", True),
        ("0.8.2", True),
        ("0.10.0", True),
        ("1.0.0", True),
        ("0.8", True),
        ("0.8.1-dev", True),
        ("0.7.9", False),
        ("0.7.4", False),
        ("0.7", False),
    ],
)
def test_vector_floor_compares_versions_numerically(version, meets):
    """The floor is compared component by component as numbers.

    ``0.10.0`` sorts below ``0.8.0`` as a string, so a lexical comparison
    refuses a newer library; ``0.7.9`` carries a later component above the
    floor's, so a comparison letting a later component outweigh an earlier one
    admits an older library. A missing component reads as zero, so ``0.8``
    meets a floor of ``0.8.0``; a suffix on a component is ignored.
    """
    assert pgschema.vector_extension_meets_floor(version) is meets


class _VersionReportingConnection:
    """A connection whose only answer is the vector library's installed version.

    Records every statement, so a test can tell a bootstrap that asked for the
    version from one that never did.
    """

    def __init__(self, version: str | None) -> None:
        self.version = version
        self.statements: list[str] = []

    def transaction(self):
        connection = self

        class _Transaction:
            async def __aenter__(self):
                return connection

            async def __aexit__(self, *exc):
                return False

        return _Transaction()

    async def execute(self, statement, params=None):
        self.statements.append(statement)
        version = self.version

        class _Cursor:
            async def fetchall(self):
                return []

            async def fetchone(self):
                if "pg_available_extensions" not in statement:
                    return None
                return None if version is None else (version,)

        return _Cursor()


async def test_bootstrap_refuses_a_vector_library_below_the_scan_floor():
    """A library older than the floor stops the vault from opening, and says why.

    No older library is supported or tested, so a server offering one is turned
    away before it holds a vault. The control shows the same bootstrap asks the
    same question and proceeds when the answer clears.
    """
    old = _VersionReportingConnection("0.7.4")
    with pytest.raises(RuntimeError, match=r"0\.7\.4.*0\.8\.0"):
        await pgschema.bootstrap_schema(old, schema="sage_test_x", extensions=["vector"])
    assert not any(s.lstrip().upper().startswith("CREATE") for s in old.statements), (
        "the refusal must come before anything is created"
    )

    current = _VersionReportingConnection("0.8.2")
    await pgschema.bootstrap_schema(current, schema="sage_test_x", extensions=["vector"])
    assert any("pg_available_extensions" in s for s in current.statements), (
        "control: the bootstrap that proceeded must have asked for the version"
    )


async def test_bootstrap_checks_the_library_whatever_extensions_are_listed():
    """The floor is checked even when ``vector`` is not among the extensions.

    The list names what the bootstrap creates, and on a profile where an
    administrator creates extensions it may omit ``vector`` entirely; the
    content store's embedding column needs the library either way.
    """
    old = _VersionReportingConnection("0.7.4")
    with pytest.raises(RuntimeError, match=r"0\.7\.4"):
        await pgschema.bootstrap_schema(
            old, schema="sage_test_x", extensions=["pgstattuple"], create_extensions=False
        )


async def test_bootstrap_refuses_when_the_vector_library_is_not_installed():
    """No installed library is below every floor, not a pass by default."""
    missing = _VersionReportingConnection(None)
    with pytest.raises(RuntimeError, match="not installed"):
        await pgschema.bootstrap_schema(
            missing, schema="sage_test_x", extensions=["vector"], create_extensions=False
        )


def test_disposable_target_guard():
    """The disposable-target guard accepts sage_test_* schemas and refuses
    'public' and any non-prefixed name -- the 'never the dev DB' rule."""
    assert pgschema.assert_disposable_target("sage_test_abcd") == "sage_test_abcd"
    for bad in ("public", "sage", "scratch"):
        with pytest.raises(ValueError):
            pgschema.assert_disposable_target(bad)


def test_drop_schema_statement_is_schema_scoped():
    """`drop_schema_statement` emits exactly one schema-scoped DROP ... CASCADE.

    Anti-coincidental-pass: the exact string is asserted, so any change to the
    verb (a DROP DATABASE in particular), the target, or the CASCADE/IF EXISTS
    clauses fails here. The statement is structurally incapable of dropping the
    database -- there is no code path in the module that emits DROP DATABASE.
    """
    assert pgschema.drop_schema_statement("myvault") == 'DROP SCHEMA IF EXISTS "myvault" CASCADE'


def test_drop_schema_statement_rejects_bad_id():
    """`drop_schema_statement` validates the schema name before interpolating it.

    Anti-coincidental-pass: a safe name is the positive control (it returns a
    statement); each bad name -- quote/semicolon injection, a space, mixed case,
    empty, leading digit -- must raise, proving the guard runs before the
    identifier reaches SQL.
    """
    assert pgschema.drop_schema_statement("sage_test_abc").endswith('"sage_test_abc" CASCADE')
    for bad in ('v"; DROP DATABASE sage', "has space", "Mixed", "", "1abc"):
        with pytest.raises(ValueError):
            pgschema.drop_schema_statement(bad)


# ---------------------------------------------------------------------------
# PG-touching (skip without SAGE_TEST_PG_DSN)
# ---------------------------------------------------------------------------

_EXPECTED_TABLES = {
    "documents",
    "edges",
    "staging_edges",
    "document_tags",
    "chunks",
    "document_surface",
    "vault_config",
    "source_removals",
    "edge_type_definitions",
}


async def test_bootstrap_provisions_schema(pg_dsn):
    """Bootstrapping a fresh schema creates every table, the vector extension,
    and the GIN content index, and no index over an embedding."""
    import psycopg

    from sage.storage.postgres.schema import assert_disposable_target, bootstrap_schema

    schema = assert_disposable_target("sage_test_prov_" + os.urandom(3).hex())
    async with await psycopg.AsyncConnection.connect(pg_dsn, autocommit=True) as conn:
        try:
            await bootstrap_schema(conn, schema=schema, extensions=["vector", "pgstattuple"])

            cur = await conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = %s",
                (schema,),
            )
            tables = {r[0] for r in await cur.fetchall()}
            assert _EXPECTED_TABLES <= tables

            cur = await conn.execute("SELECT 1 FROM pg_extension WHERE extname = 'vector'")
            assert await cur.fetchone() is not None

            cur = await conn.execute(
                "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = %s", (schema,)
            )
            indexes = dict(await cur.fetchall())
            assert "idx_chunks_tsv_gin" in indexes
            assert [name for name, ddl in indexes.items() if "(embedding" in ddl] == []
        finally:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')  # noqa: S608


async def test_bootstrap_indexes_the_retained_copy_digest(pg_dsn):
    """The retained copy's digest is indexed alongside the delivered one.

    Every bytes-already-held lookup matches either digest, so without this
    index the stored-digest arm of that lookup scans the documents table.
    """
    import psycopg

    from sage.storage.postgres.schema import assert_disposable_target, bootstrap_schema

    schema = assert_disposable_target("sage_test_stored_hash_idx_" + os.urandom(3).hex())
    async with await psycopg.AsyncConnection.connect(pg_dsn, autocommit=True) as conn:
        try:
            await bootstrap_schema(conn, schema=schema, extensions=["vector", "pgstattuple"])
            cur = await conn.execute(
                "SELECT indexdef FROM pg_indexes WHERE schemaname = %s AND indexname = %s",
                (schema, "idx_documents_stored_hash"),
            )
            row = await cur.fetchone()
            assert row is not None
            assert "(stored_content_hash)" in row[0]
        finally:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')  # noqa: S608


async def test_bootstrap_is_idempotent(pg_dsn):
    """Running the bootstrap twice on one schema raises nothing and leaves the
    same tables -- the headline idempotency acceptance criterion."""
    import psycopg

    from sage.storage.postgres.schema import assert_disposable_target, bootstrap_schema

    schema = assert_disposable_target("sage_test_idem_" + os.urandom(3).hex())
    async with await psycopg.AsyncConnection.connect(pg_dsn, autocommit=True) as conn:
        try:
            await bootstrap_schema(conn, schema=schema, extensions=["vector", "pgstattuple"])
            await bootstrap_schema(conn, schema=schema, extensions=["vector", "pgstattuple"])

            cur = await conn.execute(
                "SELECT count(*) FROM information_schema.tables WHERE table_schema = %s",
                (schema,),
            )
            assert (await cur.fetchone())[0] == len(_EXPECTED_TABLES)
        finally:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')  # noqa: S608


@pytest.mark.parametrize(
    "column,declaration",
    [
        ("stored_content_hash", "text"),
        ("adapter_config", "jsonb"),
        ("reprojection_skipped", "jsonb"),
        ("retained_package", "jsonb"),
        ("passage_division_examined", "text"),
        ("created_by_name", "text"),
        ("last_modified_by_name", "text"),
        ("created_client", "text"),
        ("created_agent", "jsonb"),
        ("last_modified_client", "text"),
        ("last_modified_agent", "jsonb"),
        ("last_modified_at", "text"),
    ],
)
async def test_bootstrap_adds_a_new_column_to_an_already_provisioned_schema(
    pg_dsn, column, declaration
):
    """A vault provisioned before an additive column existed gains it on the next
    bootstrap -- i.e. on its next open, with no operator step.

    Stands in for a deployed vault by creating ``documents`` from the table DDL
    with the column stripped out, exactly as an older release would have left it,
    then running the current bootstrap over it.

    Anti-coincidental-pass: the column's *absence* is asserted first. ``CREATE
    TABLE IF NOT EXISTS`` is a no-op against an existing table, so without the
    additive ALTER the second assertion fails -- and if the pre-state assertion
    were dropped, a run where the table was created fresh (with the column) would
    pass while proving nothing about migration.
    """
    import psycopg

    from sage.storage.postgres import schema as pg
    from sage.storage.postgres.schema import (
        assert_disposable_target,
        bootstrap_schema,
    )

    schema = assert_disposable_target("sage_test_addcol_" + os.urandom(3).hex())
    legacy_documents = pg.DOCUMENTS_TABLE.replace(f"    {column} {declaration},\n", "")
    assert column not in legacy_documents

    async def _columns(conn) -> set[str]:
        cur = await conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = 'documents'",
            (schema,),
        )
        return {r[0] for r in await cur.fetchall()}

    async with await psycopg.AsyncConnection.connect(pg_dsn, autocommit=True) as conn:
        try:
            await conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')  # noqa: S608
            await conn.execute(f'SET search_path TO "{schema}", public')  # noqa: S608
            await conn.execute(pg.vault_config_table_ddl(schema))
            await conn.execute(legacy_documents)

            before = await _columns(conn)
            assert "source_content_hash" in before, "the stand-in table must exist"
            assert column not in before, (
                "pre-state must lack the column, or this proves nothing about migration"
            )

            await bootstrap_schema(conn, schema=schema, extensions=["vector", "pgstattuple"])

            assert column in await _columns(conn)
        finally:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')  # noqa: S608


async def test_a_document_written_before_the_version_token_existed_is_at_version_one(pg_dsn):
    """An existing row reads the first version once the column lands.

    Anti-coincidental-pass: the row is written while the column is absent, so
    its value can only come from the additive statement's default; a column
    added without one would leave the bootstrap failing on the NOT NULL.
    """
    import psycopg

    from sage.storage.postgres import schema as pg
    from sage.storage.postgres.schema import assert_disposable_target, bootstrap_schema

    schema = assert_disposable_target("sage_test_vertok_" + os.urandom(3).hex())
    legacy_documents = pg.DOCUMENTS_TABLE.replace(
        ",\n    version_token bigint NOT NULL DEFAULT 1", ""
    )
    assert "version_token" not in legacy_documents

    async with await psycopg.AsyncConnection.connect(pg_dsn, autocommit=True) as conn:
        try:
            await conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')  # noqa: S608
            await conn.execute(f'SET search_path TO "{schema}", public')  # noqa: S608
            await conn.execute(pg.vault_config_table_ddl(schema))
            await conn.execute(legacy_documents)
            await conn.execute(
                "INSERT INTO documents (id, title, source_type, source_path, "
                "source_content_hash, adapter_version, created_by, created_at, "
                "last_modified_by, updated_at) VALUES ('d1', 't', 'markdown', 'a.md', "
                "'sha256:0', '1', 'owner', '2026-01-01T00:00:00+00:00', 'owner', "
                "'2026-01-01T00:00:00+00:00')"
            )

            await bootstrap_schema(conn, schema=schema, extensions=["vector", "pgstattuple"])

            cur = await conn.execute("SELECT version_token FROM documents WHERE id = 'd1'")
            assert (await cur.fetchone())[0] == 1
        finally:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')  # noqa: S608


@pytest.mark.parametrize(
    "column,declaration",
    [
        ("created_by", "text"),
        ("created_by_name", "text"),
        ("created_client", "text"),
        ("created_agent", "jsonb"),
    ],
)
async def test_bootstrap_adds_a_new_edges_column_to_an_already_provisioned_schema(
    pg_dsn, column, declaration
):
    """The ``edges`` counterpart of the documents additive-column test.

    ``edges`` is stood in for the same way: created from the table DDL with the
    column stripped, beside a current ``documents`` its foreign keys need, and
    the column's absence is asserted before the bootstrap runs.
    """
    import psycopg

    from sage.storage.postgres import schema as pg
    from sage.storage.postgres.schema import (
        assert_disposable_target,
        bootstrap_schema,
    )

    schema = assert_disposable_target("sage_test_addedgecol_" + os.urandom(3).hex())
    legacy_edges = pg.EDGES_TABLE.replace(f"    {column} {declaration},\n", "")
    assert f"{column} " not in legacy_edges

    async def _columns(conn) -> set[str]:
        cur = await conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = 'edges'",
            (schema,),
        )
        return {r[0] for r in await cur.fetchall()}

    async with await psycopg.AsyncConnection.connect(pg_dsn, autocommit=True) as conn:
        try:
            await conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')  # noqa: S608
            await conn.execute(f'SET search_path TO "{schema}", public')  # noqa: S608
            await conn.execute(pg.vault_config_table_ddl(schema))
            await conn.execute(pg.DOCUMENTS_TABLE)
            await conn.execute(pg.EDGE_TYPE_DEFINITIONS_TABLE)
            await conn.execute(legacy_edges)

            before = await _columns(conn)
            assert "edge_type" in before, "the stand-in table must exist"
            assert column not in before, (
                "pre-state must lack the column, or this proves nothing about migration"
            )

            await bootstrap_schema(conn, schema=schema, extensions=["vector", "pgstattuple"])

            assert column in await _columns(conn)
        finally:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')  # noqa: S608


async def test_schema_is_usable_end_to_end(pg_pool):
    """The provisioned schema supports the operations the future adapters need:
    a graph edge round-trips, ts_rank full-text search finds a chunk, and a
    pgvector nearest-neighbour query returns it."""
    insert_doc = (
        "INSERT INTO documents (id, title, source_type, source_path, source_content_hash, "
        "adapter_version, created_by, created_at, last_modified_by, updated_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
    )
    async with pg_pool.connection() as conn:
        await conn.execute(
            insert_doc,
            ("doc1", "Title", "markdown", "imports/d.md", "sha256:x", "1", "c", "t", "c", "t"),
        )
        await conn.execute(
            insert_doc,
            ("doc2", "Other", "markdown", "imports/e.md", "sha256:y", "1", "c", "t", "c", "t"),
        )
        await conn.execute(
            "INSERT INTO edges (id, source_id, target_id, edge_type, created_at, "
            "resolution_policy, "
            "source_valid_from_version, target_valid_from_version) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            ("e1", "doc1", "doc2", "references", "t", "transitive_both", "doc1", "doc2"),
        )
        embedding = [0.1] * 768
        await conn.execute(
            "INSERT INTO chunks (document_id, heading_path, content, chunk_index, embedding) "
            "VALUES (%s, %s, %s, %s, %s)",
            ("doc1", "Root", "alpha beta gamma keyword", 0, embedding),
        )

        cur = await conn.execute("SELECT target_id FROM edges WHERE source_id = %s", ("doc1",))
        assert (await cur.fetchone())[0] == "doc2"

        cur = await conn.execute(
            "SELECT document_id FROM chunks WHERE tsv @@ websearch_to_tsquery('english', %s)",
            ("keyword",),
        )
        assert (await cur.fetchone())[0] == "doc1"

        # The weighted tsv covers heading_path (weight A): a term that appears
        # only in a heading is still findable via ts_rank. A distinct embedding
        # keeps doc1 the unique nearest neighbour for the vector query below.
        far_embedding = [1.0] + [0.0] * 767
        await conn.execute(
            "INSERT INTO chunks (document_id, heading_path, content, chunk_index, embedding) "
            "VALUES (%s, %s, %s, %s, %s)",
            ("doc2", "Section > headingonlyterm notes", "no body match present", 0, far_embedding),
        )
        cur = await conn.execute(
            "SELECT document_id FROM chunks WHERE tsv @@ websearch_to_tsquery('english', %s)",
            ("headingonlyterm",),
        )
        assert (await cur.fetchone())[0] == "doc2"

        cur = await conn.execute(
            "SELECT document_id FROM chunks ORDER BY embedding <=> %s::vector LIMIT 1",
            (embedding,),
        )
        assert (await cur.fetchone())[0] == "doc1"


async def test_natural_key_uniqueness_enforced(pg_pool):
    """A duplicate (source_id, target_id, edge_type) edge is rejected by the
    natural-key unique index -- the constraint the adapters rely on for atomic
    upsert/dedup."""
    import psycopg

    insert_doc = (
        "INSERT INTO documents (id, title, source_type, source_path, source_content_hash, "
        "adapter_version, created_by, created_at, last_modified_by, updated_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
    )
    insert_edge = (
        "INSERT INTO edges (id, source_id, target_id, edge_type, created_at, "
        "resolution_policy, "
        "source_valid_from_version, target_valid_from_version) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
    )
    async with pg_pool.connection() as conn:
        for did in ("d1", "d2"):
            await conn.execute(
                insert_doc,
                (did, "T", "markdown", "imports/" + did, "sha256:x", "1", "c", "t", "c", "t"),
            )
        await conn.execute(
            insert_edge, ("e1", "d1", "d2", "references", "t", "transitive_both", "d1", "d2")
        )
        with pytest.raises(psycopg.errors.UniqueViolation):
            await conn.execute(
                insert_edge, ("e2", "d1", "d2", "references", "t", "transitive_both", "d1", "d2")
            )


async def test_drop_schema_removes_a_provisioned_schema(pg_dsn):
    """After bootstrap, `drop_schema` removes the schema entirely: its tables and
    the schema row itself are gone from the catalog. The pre-drop existence probe
    is the positive control proving the drop, not a never-created schema, is why
    the post-drop probe is empty."""
    import psycopg

    from sage.storage.postgres.schema import (
        assert_disposable_target,
        bootstrap_schema,
        drop_schema,
    )

    schema = assert_disposable_target("sage_test_drop_" + os.urandom(3).hex())
    async with await psycopg.AsyncConnection.connect(pg_dsn, autocommit=True) as conn:
        await bootstrap_schema(conn, schema=schema, extensions=["vector", "pgstattuple"])
        cur = await conn.execute(
            "SELECT 1 FROM information_schema.schemata WHERE schema_name = %s", (schema,)
        )
        assert await cur.fetchone() is not None

        await drop_schema(conn, schema)

        cur = await conn.execute(
            "SELECT 1 FROM information_schema.schemata WHERE schema_name = %s", (schema,)
        )
        assert await cur.fetchone() is None
        cur = await conn.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_schema = %s", (schema,)
        )
        assert (await cur.fetchone())[0] == 0


async def test_drop_schema_is_idempotent(pg_dsn):
    """Dropping an already-absent schema is a silent no-op (IF EXISTS): neither
    the first nor a repeat drop raises."""
    import psycopg

    from sage.storage.postgres.schema import drop_schema

    schema = "sage_test_absent_" + os.urandom(3).hex()
    async with await psycopg.AsyncConnection.connect(pg_dsn, autocommit=True) as conn:
        await drop_schema(conn, schema)
        await drop_schema(conn, schema)


async def test_schema_exists_reflects_bootstrap_and_drop(pg_dsn):
    """`schema_exists` is False before bootstrap, True after, and False after drop.

    Anti-coincidental-pass: the False->True->False transition across bootstrap and
    drop is the whole predicate; a schema_exists hard-wired to a constant would fail
    one of the three probes.
    """
    import psycopg

    from sage.storage.postgres.schema import (
        assert_disposable_target,
        bootstrap_schema,
        drop_schema,
        schema_exists,
    )

    schema = assert_disposable_target("sage_test_exists_" + os.urandom(3).hex())
    async with await psycopg.AsyncConnection.connect(pg_dsn, autocommit=True) as conn:
        assert await schema_exists(conn, schema) is False
        await bootstrap_schema(conn, schema=schema, extensions=["vector", "pgstattuple"])
        try:
            assert await schema_exists(conn, schema) is True
        finally:
            await drop_schema(conn, schema)
        assert await schema_exists(conn, schema) is False


# ---------------------------------------------------------------------------
# Document surface (CAS-ADR-049)
# ---------------------------------------------------------------------------


def test_document_surface_table_carries_both_generated_vectors():
    """The document surface has a match vector and a rank vector.

    The two are what make provenance structural: only ``matchable`` reaches
    ``tsv_match``, while ``tsv_rank`` weaves both. Asserted on the DDL text
    here; the behaviour that actually matters is pinned against a live
    backend by ``test_document_surface_match_vector_excludes_derived_text``.
    """
    ddl = pgschema.DOCUMENT_SURFACE_TABLE
    assert "vector(768)" in ddl
    assert "tsv_match" in ddl and "tsv_rank" in ddl
    for column in ("doc_type", "lifecycle_status", "project"):
        assert column in ddl, f"filter column {column} must mirror chunks"
    idx = "\n".join(pgschema.CONTENT_INDEXES)
    assert "idx_document_surface_tsv_match_gin" in idx
    assert "idx_document_surface_tsv_rank_gin" in idx
    assert "embedding" not in idx


def test_the_document_surface_vectors_read_text_with_markup_brackets_replaced():
    """Both surface vectors parse their text with ``<`` and ``>`` replaced.

    Anti-coincidental-pass: the negative assertions are what make this a
    replacement. An expression that added the substituted arm beside a raw one
    would still carry every positive substring.
    """
    match = pgschema.DOCUMENT_SURFACE_TSV_MATCH_EXPRESSION
    rank = pgschema.DOCUMENT_SURFACE_TSV_RANK_EXPRESSION
    assert pgschema.DOCUMENT_SURFACE_MATCHABLE_EXPRESSION in match
    assert pgschema.DOCUMENT_SURFACE_MATCHABLE_EXPRESSION in rank
    assert pgschema.DOCUMENT_SURFACE_ORIENTING_EXPRESSION in rank
    for expression in (match, rank):
        assert "to_tsvector('english', matchable)" not in expression
        assert "to_tsvector('english', orienting)" not in expression
    assert match in pgschema.DOCUMENT_SURFACE_TABLE
    assert rank in pgschema.DOCUMENT_SURFACE_TABLE
    for column, markers in pgschema.DOCUMENT_SURFACE_TSV_CURRENT_MARKERS.items():
        expression = match if column == "tsv_match" else rank
        for marker in markers:
            assert marker in expression, (column, marker)


def test_the_document_surface_match_vector_never_reads_derived_text():
    """``orienting`` is derived text and reaches the rank vector only."""
    assert "orienting" not in pgschema.DOCUMENT_SURFACE_TSV_MATCH_EXPRESSION
    assert "orienting" in pgschema.DOCUMENT_SURFACE_TSV_RANK_EXPRESSION


def test_the_document_surface_rebuild_is_written_to_the_deploy_floor():
    """The rebuild drops and re-adds both vectors rather than setting their
    expressions, which only the newer server major supports, and recreates
    the indexes the drop takes with it, from the strings the bootstrap uses."""
    rebuild = "\n".join(pgschema.DOCUMENT_SURFACE_TSV_REBUILD)
    assert "SET EXPRESSION" not in rebuild.upper()
    (adding,) = [s for s in pgschema.DOCUMENT_SURFACE_TSV_REBUILD if "ADD COLUMN" in s]
    assert "tsv_match" in adding and "tsv_rank" in adding, (
        "both vectors are added in one statement, so the table is rewritten once"
    )
    for column in ("tsv_match", "tsv_rank"):
        assert f"DROP COLUMN IF EXISTS {column}" in rebuild
        assert f"ADD COLUMN {column} tsvector GENERATED ALWAYS AS" in rebuild
    assert pgschema.DOCUMENT_SURFACE_TSV_MATCH_EXPRESSION in rebuild
    assert pgschema.DOCUMENT_SURFACE_TSV_RANK_EXPRESSION in rebuild
    for index in (
        pgschema.IDX_DOCUMENT_SURFACE_TSV_MATCH_GIN,
        pgschema.IDX_DOCUMENT_SURFACE_TSV_RANK_GIN,
    ):
        assert index in pgschema.CONTENT_INDEXES
        assert index in pgschema.DOCUMENT_SURFACE_TSV_REBUILD


def test_the_document_surface_rebuild_stays_out_of_the_bootstrap():
    """The rebuild rewrites the table, and the bootstrap runs on every open."""
    bootstrap = pgschema.schema_statements(schema="sage_test_x", extensions=["vector"])
    indexes = {
        pgschema.IDX_DOCUMENT_SURFACE_TSV_MATCH_GIN,
        pgschema.IDX_DOCUMENT_SURFACE_TSV_RANK_GIN,
    }
    for statement in pgschema.DOCUMENT_SURFACE_TSV_REBUILD:
        if statement in indexes:
            continue
        assert statement not in bootstrap, f"the rebuild leaked into the bootstrap: {statement!r}"


@pytest.mark.asyncio
async def test_document_surface_match_vector_excludes_derived_text(pg_pool):
    """Derived text reaches ranking and never matching.

    This is the structural expression of CAS-ADR-049's provenance rule. A term
    written only to ``orienting`` must be absent from ``tsv_match`` and present
    in ``tsv_rank``; a term in ``matchable`` must be in both. Verified by
    querying the generated columns directly, so it holds regardless of what any
    search binding later does with them.
    """
    async with pg_pool.connection() as conn:
        await conn.execute(
            "INSERT INTO document_surface"
            " (document_id, matchable, orienting, doc_type,"
            "  lifecycle_status, project)"
            " VALUES (%s, %s, %s, %s, %s, %s)",
            ("d1", "alphaword", "betaword", "adr", "active", "CAS"),
        )
        row = await (
            await conn.execute(
                "SELECT tsv_match @@ to_tsquery('english', 'alphaword'),"
                "       tsv_match @@ to_tsquery('english', 'betaword'),"
                "       tsv_rank  @@ to_tsquery('english', 'alphaword'),"
                "       tsv_rank  @@ to_tsquery('english', 'betaword')"
                " FROM document_surface WHERE document_id = %s",
                ("d1",),
            )
        ).fetchone()

    authored_matches, derived_matches, authored_ranks, derived_ranks = row
    assert authored_matches is True, "authored text must satisfy a match"
    assert derived_matches is False, (
        "derived text reached tsv_match -- the provenance rule is not structural"
    )
    assert authored_ranks is True and derived_ranks is True, (
        "both kinds of text must remain available to ranking"
    )


async def test_existing_documents_gain_retained_package(pg_pool):
    async with pg_pool.connection() as conn, conn.transaction():
        await conn.execute("ALTER TABLE documents DROP COLUMN IF EXISTS retained_package")
        for statement in pgschema.ADDITIVE_COLUMNS:
            if "retained_package" in statement:
                await conn.execute(statement)
        cur = await conn.execute(
            "SELECT data_type, is_nullable FROM information_schema.columns "
            "WHERE table_schema=current_schema() AND table_name='documents' "
            "AND column_name='retained_package'"
        )
        assert await cur.fetchone() == ("jsonb", "YES")

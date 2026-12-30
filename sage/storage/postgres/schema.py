"""Canonical Postgres schema for the SAGE storage engine (CAS-ADR-042).

The single source of DDL both deployment targets -- the on-box local runtime and
the managed hosted endpoint -- provision from. Postgres is the sole storage
backend. The graph tables use jsonb columns, native booleans, server-enforced
foreign keys, and ``->>`` expression indexes; the content ``chunks`` table carries
the pgvector embedding column and a generated ``tsvector`` full-text column with
a GIN index, the keyword-arm shape the relevance evaluation settled on.

This module is dependency-light: it holds the DDL as plain strings and operates
on a caller-supplied async connection, so it imports no database driver and stays
importable without one. Two behavioral concerns are deliberately out of scope
here and belong to the graph-store implementation: the chain-head maintenance
trigger and the per-vault tier3 uniqueness indexes. The ``is_chain_head`` column
ships; the trigger that maintains it does not.

An open looks before it changes anything: :func:`bootstrap_schema` reads the
catalog once and leaves out each statement whose table, column, index or trigger
is already there, because Postgres takes that statement's table lock before it
finds there is nothing to do. A trigger is therefore matched by name, and a
changed trigger takes a new one.

An open that does have something to add gives way to the work inside the vault:
it waits a short time for each lock, rolls back when one does not come, and
starts over a fixed number of times (:func:`retry_schema_locks`).
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Iterable

from sage.models.edge_registry import EdgeTypeRegistry
from sage.storage.tier3_uniqueness import MAX_STORED_INDEX_NAME_BYTES

logger = logging.getLogger(__name__)

# nomic-embed-text embedding width; the content store's vector column dimension.
# The fixed vector dimension must agree with the embedding model's output.
EMBEDDING_DIM = 768

# Postgres text-search configuration backing the generated full-text column and
# the keyword search arm.
TEXT_SEARCH_CONFIG = "english"

# Extensions the bootstrap enables by default. ``vector`` (pgvector) is required
# for the content store's embedding column; ``pgstattuple`` backs bloat
# measurement. ``pg_repack`` is intentionally excluded -- it is enabled in the
# local runbook but is not in every target's managed allowlist.
DEFAULT_EXTENSIONS: tuple[str, ...] = ("vector", "pgstattuple")

# The oldest pgvector library the content store runs on. Semantic search ranks by
# exact distance and needs nothing this release added, but the floor stays: no
# older library is tested, and a rollback can put an earlier SAGE release, which
# searches through the HNSW iterative scan added in 0.8.0, on the same database.
VECTOR_LIBRARY_FLOOR: tuple[int, ...] = (0, 8, 0)

# How an open that must change a vault in use takes its locks. While the open waits
# for a table, every later read and write of that table queues behind it, so each
# wait is short and the whole transaction is rolled back between tries. The wait
# is below Postgres's default deadlock check (one second), so the open gives way
# before that check ends either side.
SCHEMA_LOCK_TIMEOUT_MS = 500
SCHEMA_LOCK_ATTEMPTS = 10
SCHEMA_LOCK_PAUSE_SECONDS = 0.25

# SQLSTATEs for lock_not_available and deadlock_detected.
_SCHEMA_LOCK_FAILURES = frozenset({"55P03", "40P01"})

# Disposable test schemas carry this prefix; the harness guard refuses to
# provision or drop anything that does not.
DISPOSABLE_SCHEMA_PREFIX = "sage_test_"

_IDENTIFIER_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


# ---------------------------------------------------------------------------
# Identifier guards
#
# Schema and extension names are interpolated into DDL as identifiers (they
# cannot be bind parameters), so each is validated against a strict lowercase
# allowlist before it reaches the SQL.
# ---------------------------------------------------------------------------


def _validate_identifier(name: str, kind: str) -> str:
    if not isinstance(name, str) or not _IDENTIFIER_RE.fullmatch(name):
        raise ValueError(f"{kind} {name!r} is not a safe lowercase identifier")
    return name


def validate_schema_name(name: str) -> str:
    """Return ``name`` if it is a safe schema identifier, else raise."""
    return _validate_identifier(name, "schema name")


# Schemas a vault may never be named after: the database's own namespaces, the
# shared extension schema, and the schemas other components of this system own
# in the same database (the BFF's session store, the migration bookkeeping).
RESERVED_SCHEMA_NAMES: frozenset[str] = frozenset(
    {"public", "information_schema", "cas_bff", "_cas_migration"}
)
RESERVED_SCHEMA_PREFIX = "pg_"


def refuse_reserved_schema(name: str) -> str:
    """Return ``name`` if it is a safe schema identifier a vault may use, else raise.

    The guard on every path that provisions or drops a vault's schema, which
    is named by the vault id. Kept apart from :func:`validate_schema_name`,
    which the components owning a reserved schema use to validate their own.
    """
    validate_schema_name(name)
    if len(name.encode("utf-8")) > MAX_STORED_INDEX_NAME_BYTES:
        raise ValueError(
            f"schema name {name!r} is longer than {MAX_STORED_INDEX_NAME_BYTES} bytes "
            "and Postgres would store it truncated"
        )
    if name in RESERVED_SCHEMA_NAMES or name.startswith(RESERVED_SCHEMA_PREFIX):
        raise ValueError(f"schema name {name!r} is reserved and cannot name a vault")
    return name


def validate_extension(name: str) -> str:
    """Return ``name`` if it is a safe extension identifier, else raise."""
    return _validate_identifier(name, "extension")


def assert_disposable_target(schema: str) -> str:
    """Return ``schema`` if it is a disposable test schema, else raise.

    The storage test harness provisions and drops schemas; this guard makes it
    impossible to point it at the live working database. A target is disposable
    only when it is a validated identifier carrying the ``sage_test_`` prefix and
    is not the shared ``public`` schema.
    """
    validate_schema_name(schema)
    if schema == "public" or not schema.startswith(DISPOSABLE_SCHEMA_PREFIX):
        raise ValueError(
            f"refusing to treat schema {schema!r} as disposable: a disposable "
            f"target must carry the {DISPOSABLE_SCHEMA_PREFIX!r} prefix and must "
            "not be 'public'"
        )
    return schema


# ---------------------------------------------------------------------------
# Graph tables
# ---------------------------------------------------------------------------

DOCUMENTS_TABLE = """\
CREATE TABLE IF NOT EXISTS documents (
    id text PRIMARY KEY,
    title text NOT NULL,
    source_type text NOT NULL,
    source_path text NOT NULL,
    lifecycle_status text NOT NULL DEFAULT 'active',
    version_label text,
    project text,
    tags jsonb,
    authority_scope text,
    doc_type text,
    source_content_hash text NOT NULL,
    stored_content_hash text,
    adapter_version text NOT NULL,
    created_by text NOT NULL,
    created_by_name text,
    created_at text NOT NULL,
    last_modified_by text NOT NULL,
    last_modified_by_name text,
    created_client text,
    created_agent jsonb,
    last_modified_client text,
    last_modified_agent jsonb,
    updated_at text NOT NULL,
    last_modified_at text,
    projected_at text,
    indexed_at text,
    source_modified_at text,
    document_date text,
    semantic_abstract text,
    pipeline_status text NOT NULL DEFAULT 'projection_complete',
    pipeline_error text,
    tier3_metadata jsonb,
    adapter_config jsonb,
    retained_package jsonb,
    reprojection_skipped jsonb,
    passage_division_examined text,
    metadata_confirmed boolean NOT NULL DEFAULT false,
    is_chain_head boolean NOT NULL DEFAULT true,
    relocated_from jsonb,
    relocated_to jsonb,
    processing_coverage jsonb,
    media_properties jsonb,
    embedding_accounting jsonb,
    abstraction_state jsonb,
    processing_resume_stage text CHECK (processing_resume_stage IN ('indexing', 'abstraction')),
    version_token bigint NOT NULL DEFAULT 1
);
"""

# The documents column names, read from the DDL above so the two cannot
# drift. Writers that compose a column list from caller keys check it here.
DOCUMENT_COLUMNS: frozenset[str] = frozenset(
    re.findall(r"^    ([a-z_][a-z0-9_]*) ", DOCUMENTS_TABLE, flags=re.MULTILINE)
)

EDGE_TYPE_DEFINITIONS_TABLE = """\
CREATE TABLE IF NOT EXISTS edge_type_definitions (
    name text PRIMARY KEY,
    resolution_policy text NOT NULL,
    origin text NOT NULL,
    writable boolean NOT NULL,
    description text NOT NULL,
    CONSTRAINT edge_type_definitions_name_policy_key UNIQUE (name, resolution_policy),
    CONSTRAINT edge_type_definitions_policy_valid CHECK (resolution_policy IN
        ('none', 'transitive_source', 'transitive_target', 'transitive_both', 'TBD')),
    CONSTRAINT edge_type_definitions_origin_valid
        CHECK (origin IN ('standard', 'auxiliary', 'reserved')),
    CONSTRAINT edge_type_definitions_reserved_policy
        CHECK ((origin = 'reserved') = (resolution_policy = 'TBD')),
    CONSTRAINT edge_type_definitions_reserved_not_writable
        CHECK (origin <> 'reserved' OR NOT writable),
    CONSTRAINT edge_type_definitions_standard_writable
        CHECK (origin <> 'standard' OR writable),
    CONSTRAINT edge_type_definitions_description_not_blank
        CHECK (btrim(description) <> '')
);
"""

EDGES_EDGE_TYPE_FKEY = """\
CONSTRAINT edges_edge_type_fkey FOREIGN KEY (edge_type)
        REFERENCES edge_type_definitions (name)"""

EDGES_EDGE_TYPE_POLICY_FKEY = """\
CONSTRAINT edges_edge_type_policy_fkey FOREIGN KEY (edge_type, resolution_policy)
        REFERENCES edge_type_definitions (name, resolution_policy)"""

STAGING_EDGES_EDGE_TYPE_FKEY = """\
CONSTRAINT staging_edges_edge_type_fkey FOREIGN KEY (edge_type)
        REFERENCES edge_type_definitions (name)"""

STAGING_EDGES_TYPE_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_staging_edges_type ON staging_edges(edge_type);"
)

# A trigger is matched by name when a vault opens, so a vault that has one keeps
# it as it is. A changed definition must take a new name; the trigger under the
# old name stays on existing vaults until a migration drops it, because an open
# destroys nothing. A function is replaced at every open, so a change to a
# function body reaches every vault under the same name.
EDGE_TYPE_FUNCTIONS_AND_TRIGGERS = (
    """\
CREATE OR REPLACE FUNCTION trg_fn_edge_type_definition_guard() RETURNS trigger
LANGUAGE plpgsql AS $fn$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF NEW.name IS DISTINCT FROM OLD.name
           OR NEW.resolution_policy IS DISTINCT FROM OLD.resolution_policy
           OR NEW.origin IS DISTINCT FROM OLD.origin THEN
            RAISE EXCEPTION
                'edge type definition "%": name, resolution_policy and origin cannot be updated',
                OLD.name
                USING ERRCODE = 'check_violation',
                      CONSTRAINT = 'edge_type_definitions_immutable';
        END IF;
        RETURN NEW;
    END IF;
    IF OLD.origin <> 'auxiliary' THEN
        RAISE EXCEPTION 'edge type definition "%" has origin % and cannot be removed',
            OLD.name, OLD.origin
            USING ERRCODE = 'check_violation',
                  CONSTRAINT = 'edge_type_definitions_builtin_kept';
    END IF;
    RETURN OLD;
END;
$fn$;
""",
    """\
CREATE OR REPLACE FUNCTION trg_fn_edge_type_writable() RETURNS trigger
LANGUAGE plpgsql AS $fn$
DECLARE
    is_writable boolean;
BEGIN
    EXECUTE format(
        'SELECT d.writable FROM %I.edge_type_definitions d WHERE d.name = $1',
        TG_TABLE_SCHEMA)
       INTO is_writable USING NEW.edge_type;
    IF is_writable IS NOT NULL AND NOT is_writable THEN
        RAISE EXCEPTION 'edge type "%" is not writable', NEW.edge_type
            USING ERRCODE = 'check_violation',
                  CONSTRAINT = TG_TABLE_NAME || '_edge_type_writable';
    END IF;
    RETURN NULL;
END;
$fn$;
""",
    """\
CREATE OR REPLACE TRIGGER trg_edge_type_definition_guard
    BEFORE UPDATE OR DELETE ON edge_type_definitions
    FOR EACH ROW EXECUTE FUNCTION trg_fn_edge_type_definition_guard();
""",
    """\
CREATE OR REPLACE TRIGGER trg_edges_edge_type_writable
    AFTER INSERT OR UPDATE OF edge_type ON edges
    FOR EACH ROW EXECUTE FUNCTION trg_fn_edge_type_writable();
""",
    """\
CREATE OR REPLACE TRIGGER trg_staging_edges_edge_type_writable
    AFTER INSERT OR UPDATE OF edge_type ON staging_edges
    FOR EACH ROW EXECUTE FUNCTION trg_fn_edge_type_writable();
""",
)

# When ``last_modified_by`` last wrote a document. ``updated_at`` cannot say,
# because processing moves it without naming a writer. The two agree until
# processing first moves ``updated_at``, so null means "still ``updated_at``":
# a new row needs nothing here, and neither does a row from before the column.
#
# Triggers keep it rather than each statement that writes a document, so a write
# added later, or one from an older server on the same vault, is covered too.
# A column trigger fires on being assigned, not on changing, so a second write
# by the same person counts. Either trigger may fire first: the named write
# always sets the time, and the other only fills in a missing one.
NAMED_WRITE_TIME_FUNCTIONS_AND_TRIGGERS = (
    """\
CREATE OR REPLACE FUNCTION trg_fn_documents_named_write_time() RETURNS trigger
LANGUAGE plpgsql AS $fn$
BEGIN
    NEW.last_modified_at := NEW.updated_at;
    RETURN NEW;
END;
$fn$;
""",
    """\
CREATE OR REPLACE FUNCTION trg_fn_documents_keep_named_write_time() RETURNS trigger
LANGUAGE plpgsql AS $fn$
BEGIN
    NEW.last_modified_at := OLD.updated_at;
    RETURN NEW;
END;
$fn$;
""",
    """\
CREATE OR REPLACE TRIGGER trg_documents_named_write_time
    BEFORE UPDATE OF last_modified_by ON documents
    FOR EACH ROW EXECUTE FUNCTION trg_fn_documents_named_write_time();
""",
    """\
CREATE OR REPLACE TRIGGER trg_documents_keep_named_write_time
    BEFORE UPDATE OF updated_at ON documents
    FOR EACH ROW WHEN (NEW.last_modified_at IS NULL)
    EXECUTE FUNCTION trg_fn_documents_keep_named_write_time();
""",
)

EDGES_TABLE = f"""\
CREATE TABLE IF NOT EXISTS edges (
    id text PRIMARY KEY,
    source_id text NOT NULL,
    target_id text,
    edge_type text NOT NULL,
    resolution_policy text NOT NULL,
    source_valid_from_version text,
    target_valid_from_version text,
    valid_until_version text,
    retracted_edge_id text,
    created_at text NOT NULL,
    notes text,
    rationale text,
    rationale_kind text NOT NULL DEFAULT 'manual',
    synced_from_version text,
    synced_from_content_hash text,
    created_by text,
    created_by_name text,
    created_client text,
    created_agent jsonb,
    FOREIGN KEY (source_id) REFERENCES documents(id),
    FOREIGN KEY (target_id) REFERENCES documents(id),
    {EDGES_EDGE_TYPE_FKEY},
    {EDGES_EDGE_TYPE_POLICY_FKEY}
);
"""

STAGING_EDGES_TABLE = f"""\
CREATE TABLE IF NOT EXISTS staging_edges (
    id text PRIMARY KEY,
    source_id text NOT NULL,
    target_id text NOT NULL,
    edge_type text NOT NULL,
    inference_evidence text NOT NULL,
    confidence_tier integer NOT NULL DEFAULT 2,
    created_at text NOT NULL,
    FOREIGN KEY (source_id) REFERENCES documents(id),
    FOREIGN KEY (target_id) REFERENCES documents(id),
    {STAGING_EDGES_EDGE_TYPE_FKEY}
);
"""

DOCUMENT_TAGS_TABLE = """\
CREATE TABLE IF NOT EXISTS document_tags (
    document_id text NOT NULL,
    tag text NOT NULL,
    PRIMARY KEY (document_id, tag),
    FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE
);
"""

# ---------------------------------------------------------------------------
# Content table: chunks with a pgvector embedding column and a generated
# tsvector full-text column
# ---------------------------------------------------------------------------

# CAS-ADR-049 Decision 3 separates a passage's *address* -- ``heading_path``,
# unchanged, what enumeration returns and a section read accepts -- from its
# *indexed structure*, that path relative to the document. Only the second
# reaches the top ranking weight, so a title that a source format made its
# top-level heading stops being indexed into every passage of its document.
#
# ``coalesce`` is a compatibility clause rather than a shorthand.
# ``indexed_structure`` reaches an existing vault through ADDITIVE_COLUMNS on
# its next open and is filled by the migration; between those two moments every
# row is NULL and this expression reproduces the pre-decision behaviour exactly.
# That window is not hypothetical -- it is every vault, from the first open
# after deploy until an operator runs the migration.
#
# The column is nullable with no default because an empty relative structure is
# a legitimate value: it is what the top-level heading's own passage carries.
# ``NULL`` therefore has to be what "not yet derived" means. ``DEFAULT ''``
# would make ``coalesce`` return the empty string for every unmigrated row and
# index nothing at all at weight A.
CHUNKS_INDEXED_STRUCTURE_EXPRESSION = "coalesce(indexed_structure, heading_path)"

# The text-search parser reads everything from ``<`` to the matching ``>`` as
# one markup tag, and the configuration indexes no tag, so markup and every
# attribute value inside it would be invisible to keyword search. Replacing the
# angle brackets with spaces before parsing lets the words inside be read as
# words. The stored content is unchanged; only the vector is built from the
# substituted text.
CHUNKS_INDEXED_CONTENT_EXPRESSION = "translate(coalesce(keyword_content, content), '<>', '  ')"

CHUNKS_TSV_EXPRESSION = (
    "CASE WHEN keyword_indexed THEN "
    f"setweight(to_tsvector('{TEXT_SEARCH_CONFIG}', "
    f"{CHUNKS_INDEXED_STRUCTURE_EXPRESSION}), 'A')"
    f" || setweight(to_tsvector('{TEXT_SEARCH_CONFIG}', "
    f"{CHUNKS_INDEXED_CONTENT_EXPRESSION}), 'D')"
    " ELSE ''::tsvector END"
)

CHUNKS_TABLE = f"""\
CREATE TABLE IF NOT EXISTS chunks (
    document_id text NOT NULL,
    heading_path text NOT NULL,
    indexed_structure text,
    content text NOT NULL,
    chunk_index integer NOT NULL,
    section_index integer,
    keyword_indexed boolean NOT NULL DEFAULT true,
    keyword_content text,
    embedding vector({EMBEDDING_DIM}),
    doc_type text,
    lifecycle_status text,
    project text,
    tsv tsvector GENERATED ALWAYS AS ({CHUNKS_TSV_EXPRESSION}) STORED
);
"""

# ---------------------------------------------------------------------------
# Document surface (CAS-ADR-049): document-level text as its own retrieval
# surface, one row per document, carrying the same filter columns as chunks so
# a caller's predicates apply identically to both.
# ---------------------------------------------------------------------------
# Provenance is expressed as two generated columns rather than as a convention
# each consumer must remember. ``matchable`` holds authored text -- the title
# and tags, plus their normalized renderings -- and is the only column the
# match arm may read, so derived text cannot satisfy a caller's term.
# ``orienting`` holds derived text -- the generated abstract, the source
# filename stem, and that stem's expansion -- and reaches only ``tsv_rank``, so
# it still ranks and orients. A consumer added later cannot forget the rule:
# the match arm has no column to read derived text from.

#
# Both columns are parsed with their angle brackets replaced, for the reason
# CHUNKS_INDEXED_CONTENT_EXPRESSION gives: the parser reads a ``<...>`` span as
# one markup tag and indexes none of it, so a title or tag carrying one would be
# unmatchable on any term inside it (CAS-ADR-049 Decision 9). The stored text is
# unchanged; only the vectors are built from the substituted text.
DOCUMENT_SURFACE_MATCHABLE_EXPRESSION = "translate(matchable, '<>', '  ')"
DOCUMENT_SURFACE_ORIENTING_EXPRESSION = "translate(orienting, '<>', '  ')"

DOCUMENT_SURFACE_TSV_MATCH_EXPRESSION = (
    f"setweight(to_tsvector('{TEXT_SEARCH_CONFIG}', {DOCUMENT_SURFACE_MATCHABLE_EXPRESSION}), 'A')"
)

DOCUMENT_SURFACE_TSV_RANK_EXPRESSION = (
    f"{DOCUMENT_SURFACE_TSV_MATCH_EXPRESSION}"
    f" || setweight(to_tsvector('{TEXT_SEARCH_CONFIG}', "
    f"{DOCUMENT_SURFACE_ORIENTING_EXPRESSION}), 'D')"
)

DOCUMENT_SURFACE_TABLE = f"""\
CREATE TABLE IF NOT EXISTS document_surface (
    document_id text NOT NULL,
    matchable text NOT NULL,
    orienting text NOT NULL,
    embedding vector({EMBEDDING_DIM}),
    authored_embedding boolean NOT NULL DEFAULT false,
    doc_type text,
    lifecycle_status text,
    project text,
    tsv_match tsvector GENERATED ALWAYS AS ({DOCUMENT_SURFACE_TSV_MATCH_EXPRESSION}) STORED,
    tsv_rank tsvector GENERATED ALWAYS AS ({DOCUMENT_SURFACE_TSV_RANK_EXPRESSION}) STORED
);
"""

# ---------------------------------------------------------------------------
# Indexes
# ---------------------------------------------------------------------------

GRAPH_INDEXES: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_documents_source_path ON documents(source_path);",
    "CREATE INDEX IF NOT EXISTS idx_documents_source_hash ON documents(source_content_hash);",
    "CREATE INDEX IF NOT EXISTS idx_documents_stored_hash ON documents(stored_content_hash);",
    "CREATE INDEX IF NOT EXISTS idx_documents_lifecycle ON documents(lifecycle_status);",
    "CREATE INDEX IF NOT EXISTS idx_documents_pipeline ON documents(pipeline_status);",
    "CREATE INDEX IF NOT EXISTS idx_documents_metadata_confirmed ON documents(metadata_confirmed);",
    "CREATE INDEX IF NOT EXISTS idx_documents_doc_type ON documents(doc_type);",
    "CREATE INDEX IF NOT EXISTS idx_documents_project ON documents(project);",
    "CREATE INDEX IF NOT EXISTS idx_documents_doc_type_lifecycle "
    "ON documents(doc_type, lifecycle_status);",
    "CREATE INDEX IF NOT EXISTS idx_edges_source_type ON edges(source_id, edge_type);",
    "CREATE INDEX IF NOT EXISTS idx_edges_target_type ON edges(target_id, edge_type);",
    "CREATE INDEX IF NOT EXISTS idx_edges_type ON edges(edge_type);",
    "CREATE INDEX IF NOT EXISTS idx_edges_rationale_kind ON edges(rationale_kind);",
    "CREATE INDEX IF NOT EXISTS idx_edges_synced_from_content_hash "
    "ON edges(synced_from_content_hash);",
    "CREATE INDEX IF NOT EXISTS idx_staging_edges_source ON staging_edges(source_id);",
    "CREATE INDEX IF NOT EXISTS idx_staging_edges_target ON staging_edges(target_id);",
    STAGING_EDGES_TYPE_INDEX,
    # Tier3 expression indexes use the jsonb ``->>`` text accessor to index
    # selected metadata fields without expanding them into separate columns.
    "CREATE INDEX IF NOT EXISTS idx_tier3_ticket_id ON documents((tier3_metadata->>'ticket_id'));",
    "CREATE INDEX IF NOT EXISTS idx_tier3_failure_id "
    "ON documents((tier3_metadata->>'failure_id'));",
    "CREATE INDEX IF NOT EXISTS idx_tier3_tool_name ON documents((tier3_metadata->>'tool_name'));",
    "CREATE INDEX IF NOT EXISTS idx_document_tags_tag ON document_tags(tag);",
    "CREATE INDEX IF NOT EXISTS idx_document_tags_tag_doc ON document_tags(tag, document_id);",
)

# Natural-key uniqueness on production and staging edges. Postgres treats NULLs
# as distinct in a unique index by default, so multiple ``retracts`` edges with
# target_id NULL on one source remain legal.
UNIQUE_NATURAL_KEY_INDEXES: tuple[str, ...] = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_edges_uniq_natural_key "
    "ON edges(source_id, target_id, edge_type);",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_staging_edges_uniq_natural_key "
    "ON staging_edges(source_id, target_id, edge_type);",
)

# Hoisted because the generated-column rebuild has to recreate this index: a
# dropped column takes its indexes with it. One string, so a rebuilt index
# cannot be defined differently from the one the bootstrap builds.
IDX_CHUNKS_TSV_GIN = "CREATE INDEX IF NOT EXISTS idx_chunks_tsv_gin ON chunks USING GIN (tsv);"
IDX_DOCUMENT_SURFACE_TSV_MATCH_GIN = (
    "CREATE INDEX IF NOT EXISTS idx_document_surface_tsv_match_gin "
    "ON document_surface USING GIN (tsv_match);"
)
IDX_DOCUMENT_SURFACE_TSV_RANK_GIN = (
    "CREATE INDEX IF NOT EXISTS idx_document_surface_tsv_rank_gin "
    "ON document_surface USING GIN (tsv_rank);"
)

# No index over either embedding: semantic search ranks by exact distance, which
# an approximate vector index cannot answer, and maintaining one slows every write.
CONTENT_INDEXES: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_chunks_document_id ON chunks(document_id);",
    IDX_CHUNKS_TSV_GIN,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_document_surface_document_id "
    "ON document_surface(document_id);",
    IDX_DOCUMENT_SURFACE_TSV_MATCH_GIN,
    IDX_DOCUMENT_SURFACE_TSV_RANK_GIN,
)

# The vector indexes earlier releases built, which nothing reads. A vault one of
# those releases provisioned keeps them until it is migrated: dropping them is not
# bootstrap work, because the bootstrap runs on every vault open and must destroy
# nothing. An earlier release recreates whichever is missing when it opens a vault.
UNREAD_VECTOR_INDEXES: tuple[str, ...] = (
    "idx_chunks_embedding_hnsw",
    "idx_document_surface_embedding_hnsw",
)

# A failed ingest may lose its session while an external removal is still
# in flight. A committed row fences that name across connection loss.
SOURCE_REMOVALS_TABLE = """
CREATE TABLE IF NOT EXISTS source_removals (
    path_key text PRIMARY KEY,
    source_path text NOT NULL,
    version text NOT NULL
)
"""

_TABLES: tuple[str, ...] = (
    SOURCE_REMOVALS_TABLE,
    DOCUMENTS_TABLE,
    EDGE_TYPE_DEFINITIONS_TABLE,
    EDGES_TABLE,
    STAGING_EDGES_TABLE,
    DOCUMENT_TAGS_TABLE,
    CHUNKS_TABLE,
    DOCUMENT_SURFACE_TABLE,
)

# Columns added to a table after its first release. ``CREATE TABLE IF NOT
# EXISTS`` is a no-op against an already-provisioned vault, so a column added to
# a table definition above reaches a new vault and no existing one; the matching
# ``ADD COLUMN IF NOT EXISTS`` here is what carries it to a vault provisioned
# before the column existed. The bootstrap runs on every vault open, so an
# existing vault picks the column up on its next open with no operator step, and
# a vault that already has it is unaffected. Every statement must be idempotent,
# like the table and index DDL it runs alongside.
ADDITIVE_COLUMNS: tuple[str, ...] = (
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS stored_content_hash text;",
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS processing_coverage jsonb;",
    # Intrinsic properties of a media recording (CAS-ADR-061). Nullable with no
    # default: null is what every non-media document, and every document
    # written before the column existed, carries.
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS media_properties jsonb;",
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS embedding_accounting jsonb;",
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS abstraction_state jsonb;",
    "ALTER TABLE chunks ADD COLUMN IF NOT EXISTS keyword_indexed boolean NOT NULL DEFAULT true;",
    "ALTER TABLE document_surface ADD COLUMN IF NOT EXISTS "
    "authored_embedding boolean NOT NULL DEFAULT false;",
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS processing_resume_stage text "
    "CHECK (processing_resume_stage IN ('indexing', 'abstraction'));",
    # Nullable with no default, deliberately: NULL is what "not yet derived"
    # means, and it is the value CHUNKS_TSV_EXPRESSION's coalesce reads to keep
    # an unmigrated vault on the pre-decision behaviour. A default of '' would
    # empty the top ranking weight for every row it touched. Adding a nullable
    # column with no default is catalog-only, so this is safe to run on every
    # vault open even on a table of tens of thousands of passages.
    "ALTER TABLE chunks ADD COLUMN IF NOT EXISTS indexed_structure text;",
    # The section a passage belongs to, where a section too long for the
    # embedder is stored as several passages. Nullable with no default for the
    # same reason as above: NULL is what a passage written before sections were
    # numbered carries, and every read treats such a passage as a section of its
    # own, so an existing vault keeps its behaviour with no backfill.
    "ALTER TABLE chunks ADD COLUMN IF NOT EXISTS section_index integer;",
    # The two halves of a cross-vault relocation pointer (CAS-ADR-050). Both
    # nullable with no default, because null is what "this document has not
    # relocated in that direction" means, and that is every document in a vault
    # where no relocation has happened. Stored as jsonb rather than as flat
    # columns per member so the pointer is present or absent as a unit: a
    # half-written pointer names a document nobody can check.
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS relocated_from jsonb;",
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS relocated_to jsonb;",
    # The adapter configuration an ingest request supplied. Nullable with no
    # default: null is what "the request supplied none" means, and a document
    # ingested before the column existed is read exactly that way, so its
    # re-projection keeps using the vault's defaults alone, as it always has.
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS adapter_config jsonb;",
    # Why a re-projection could not repair a document -- bring its passages
    # current, or establish that its projection holds no readable text -- and
    # the version of the adapter that tried (null when none was registered).
    # Nullable with no default: null is what "never found unrepairable" means,
    # which is every document until a re-projection is refused, so an existing
    # vault needs no backfill. Kept apart from ``adapter_version``, which states
    # whose output the passages are and so cannot record a failed attempt.
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS reprojection_skipped jsonb;",
    # The fingerprint of an Office document's retained copy and the stored hash
    # it was taken for, so a copy the document store rewrote can be told from a
    # damaged one. Nullable with no default: null is what "no fingerprint
    # recorded" means, and such a copy is judged by its hash alone.
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS retained_package jsonb;",
    # The embedder identity, division rule and content hash under which a
    # document's stored passages were last examined for division under the
    # embedder's input bound.
    # Nullable with no default: null is what "never examined" means, so an
    # existing vault needs no backfill -- the next division pass examines each
    # candidate once and records it.
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS passage_division_examined text;",
    "ALTER TABLE chunks ADD COLUMN IF NOT EXISTS keyword_content text;",
    # Who a write came through and which agent asserted it made it, recorded
    # beside the principal (CAS-ADR-056). Nullable with no default: null is
    # what "not recorded" means, which is every document and edge written
    # before these were recorded, so an existing vault needs no backfill. The
    # agent is jsonb so its trust marker and source travel with the name.
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS created_client text;",
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS created_agent jsonb;",
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS last_modified_client text;",
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS last_modified_agent jsonb;",
    "ALTER TABLE edges ADD COLUMN IF NOT EXISTS created_by text;",
    "ALTER TABLE edges ADD COLUMN IF NOT EXISTS created_client text;",
    "ALTER TABLE edges ADD COLUMN IF NOT EXISTS created_agent jsonb;",
    # The principal's display name, recorded beside its stable key as a
    # snapshot at write time (CAS-ADR-056). Null where no name was recorded,
    # which is every row written before it was, so no backfill is needed.
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS created_by_name text;",
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS last_modified_by_name text;",
    "ALTER TABLE edges ADD COLUMN IF NOT EXISTS created_by_name text;",
    # The optimistic-concurrency token (CAS-ADR-038). Unlike the columns above
    # it is never null: every document has a current version, so a document
    # written before the column existed is at its first version, which the
    # default records. A constant default is catalog-only, so this is safe on
    # every vault open whatever the table's size.
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS version_token bigint NOT NULL DEFAULT 1;",
    # The time of the last named write, where processing has moved ``updated_at``
    # since. Nullable with no default: null is what "``updated_at`` still is that
    # time" means, so an existing vault needs no backfill.
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS last_modified_at text;",
)


# The generated-column rebuild. Deliberately NOT in ``ddl_statements()``: the
# drop is destructive and the add is not idempotent, so both bootstrap gates
# would reject them -- correctly, since the bootstrap runs on every vault open
# and this rewrites the table. It runs once per vault, from the migration.
#
# Drop-and-re-add rather than ``ALTER COLUMN tsv SET EXPRESSION AS (...)``,
# which is a PostgreSQL 17 feature. The workstation and all but one of the CI
# service containers run 17, while the deployed target is Flexible Server 16;
# the exception is the deploy-floor CI job, which exists to run the storage
# tests on that lower major. Both majors are declared in `versions.json`. The
# 17-only form would therefore pass on every 17 surface and fail only at
# deploy. Nothing here can catch that at runtime; the DDL is written to the
# floor and a static test pins it.
#
# Dropping the column drops the GIN index over it, so the index is recreated in
# the same statement list.
CHUNKS_TSV_REBUILD: tuple[str, ...] = (
    "ALTER TABLE chunks DROP COLUMN IF EXISTS tsv;",
    "ALTER TABLE chunks ADD COLUMN tsv tsvector GENERATED ALWAYS AS "
    f"({CHUNKS_TSV_EXPRESSION}) STORED;",
    IDX_CHUNKS_TSV_GIN,
)

# Whether a vault's passage vector is built from the current expression.
#
# The test is whether the stored expression *carries each marker*, not whether it
# equals CHUNKS_TSV_EXPRESSION: Postgres stores its own normalization of a
# generated expression -- `'english'::regconfig`, `'A'::"char"`, `'<>'::text`,
# added parentheses -- so a whole-string comparison would report "not yet
# migrated" forever and rewrite the table on every migration call. Each marker is
# the minimal discriminator for one property that survives that normalization:
# weight A reads the relative structure rather than the address, and the content
# is read with its markup brackets replaced.
CHUNKS_TSV_CURRENT_MARKERS: tuple[str, ...] = (
    "indexed_structure",
    "keyword_content",
    "translate(",
    "keyword_indexed",
)

CHUNKS_TSV_GENERATION_EXPRESSION_PROBE = (
    "SELECT generation_expression FROM information_schema.columns"
    " WHERE table_schema = current_schema()"
    " AND table_name = 'chunks' AND column_name = 'tsv'"
)

# The document surface's counterpart of the passage-vector rebuild, for the
# same reasons and under the same constraints: not in the bootstrap, written to
# the deploy floor, and recreating the indexes the dropped columns take along.
# Both columns are added in one statement because each stored generated column
# added rewrites the table and every index over it; the drops are catalog-only.
DOCUMENT_SURFACE_TSV_REBUILD: tuple[str, ...] = (
    "ALTER TABLE document_surface DROP COLUMN IF EXISTS tsv_match;",
    "ALTER TABLE document_surface DROP COLUMN IF EXISTS tsv_rank;",
    "ALTER TABLE document_surface"
    " ADD COLUMN tsv_match tsvector GENERATED ALWAYS AS "
    f"({DOCUMENT_SURFACE_TSV_MATCH_EXPRESSION}) STORED,"
    " ADD COLUMN tsv_rank tsvector GENERATED ALWAYS AS "
    f"({DOCUMENT_SURFACE_TSV_RANK_EXPRESSION}) STORED;",
    IDX_DOCUMENT_SURFACE_TSV_MATCH_GIN,
    IDX_DOCUMENT_SURFACE_TSV_RANK_GIN,
)

# Whether each surface vector is built from the current expression, read as for
# the passage vector: each marker survives Postgres's normalization of the stored
# expression, where a whole-string comparison would not. The match vector must
# read the substituted authored text; the rank vector must read both halves
# substituted.
DOCUMENT_SURFACE_TSV_CURRENT_MARKERS: dict[str, tuple[str, ...]] = {
    "tsv_match": ("translate(matchable",),
    "tsv_rank": ("translate(matchable", "translate(orienting"),
}

DOCUMENT_SURFACE_TSV_GENERATION_EXPRESSION_PROBE = (
    "SELECT column_name, generation_expression FROM information_schema.columns"
    " WHERE table_schema = current_schema()"
    " AND table_name = 'document_surface' AND column_name IN ('tsv_match', 'tsv_rank')"
)


# ---------------------------------------------------------------------------
# Statement assembly + bootstrap
# ---------------------------------------------------------------------------


def _ordered_extensions(extensions: Iterable[str]) -> list[str]:
    """Validated extension list with ``vector`` guaranteed first.

    ``vector`` underpins the content store's embedding column, so it is always
    created regardless of the caller-supplied list; the remainder follow in order
    with duplicates dropped.
    """
    ordered = ["vector"]
    seen = {"vector"}
    for ext in extensions:
        validate_extension(ext)
        if ext not in seen:
            seen.add(ext)
            ordered.append(ext)
    return ordered


def ddl_statements() -> list[str]:
    """The schema-internal table and index DDL, in dependency order.

    Additive column DDL follows the table creates and precedes the indexes, so a
    vault provisioned before a column existed gains it before any index that
    might reference it is built.
    """
    return [
        *_TABLES,
        *ADDITIVE_COLUMNS,
        *GRAPH_INDEXES,
        *UNIQUE_NATURAL_KEY_INDEXES,
        *CONTENT_INDEXES,
    ]


def vault_config_table_ddl(schema: str) -> str:
    """Create the per-schema configuration row's table (CAS-ADR-064)."""
    refuse_reserved_schema(schema)
    return f"""
CREATE TABLE IF NOT EXISTS "{schema}".vault_config (
    singleton boolean PRIMARY KEY DEFAULT true,
    config jsonb NOT NULL,
    generation bigint NOT NULL DEFAULT 1,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT vault_config_singleton CHECK (singleton),
    CONSTRAINT vault_config_generation_positive CHECK (generation >= 1),
    CONSTRAINT vault_config_is_object CHECK (jsonb_typeof(config) = 'object'),
    CONSTRAINT vault_config_id_matches_schema
        CHECK ((config #>> '{{vault,id}}') IS NOT DISTINCT FROM '{schema}'),
    CONSTRAINT vault_config_no_edge_definitions CHECK (NOT (config ? 'edge_type_registry'))
)
"""


def _require_edge_keys_ddl(schema: str) -> str:
    refuse_reserved_schema(schema)
    return """
DO $guard$
BEGIN
    IF to_regclass('"__SCHEMA__".edges') IS NOT NULL
       AND NOT EXISTS (SELECT 1 FROM pg_constraint
                        WHERE conrelid = to_regclass('"__SCHEMA__".edges')
                          AND conname = 'edges_edge_type_policy_fkey') THEN
        RAISE EXCEPTION 'schema "__SCHEMA__" holds a vault that has not been migrated'
            USING ERRCODE = 'object_not_in_prerequisite_state';
    END IF;
END
$guard$;
""".replace("__SCHEMA__", schema)


def schema_statements(
    schema: str,
    extensions: Iterable[str] = DEFAULT_EXTENSIONS,
    *,
    create_extensions: bool = True,
) -> list[str]:
    """The full ordered statement list :func:`bootstrap_schema` executes.

    Extensions are created before the search_path is narrowed so they land in
    the database-global ``public`` schema (shared across disposable schemas);
    tables are then created in ``schema``. Exposed for inspection so the
    idempotency of every DDL statement is unit-testable without a server.

    ``schema`` is required and must not be ``public``: storage tenancy is one
    schema per vault (CAS-ADR-042), and ``public`` carries extension objects
    only, never SAGE tables. Because ``public`` trails every per-vault
    search_path, a SAGE table there would silently absorb the unqualified
    queries of any vault whose own schema was dropped out of band -- masking
    the error those queries are expected to raise.

    ``create_extensions`` gates the ``CREATE EXTENSION`` statements. The default
    creates them, which the local runtime requires (the connecting role can
    create extensions and no separate bootstrap runs ahead of it). When False,
    the extensions are assumed to be an already-established precondition and the
    statement list creates only the schema and tables: a managed endpoint may
    enforce extension creation as a privileged operation the connecting role
    lacks, so the workload must rely on an out-of-band administrator having
    created them (CAS-ADR-042).
    """
    # Tenancy is one schema per vault (CAS-ADR-042). 'public' carries extension
    # objects only -- a SAGE table there would mask a dropped vault schema behind
    # the per-vault search_path fallback -- and the other reserved schemas belong
    # to the database or to other components.
    refuse_reserved_schema(schema)
    statements = [f'CREATE SCHEMA IF NOT EXISTS "{schema}"']  # noqa: S608
    if create_extensions:
        statements += [
            f'CREATE EXTENSION IF NOT EXISTS "{ext}"'  # noqa: S608
            for ext in _ordered_extensions(extensions)
        ]
    statements.append(f'SET search_path TO "{schema}", public')  # noqa: S608
    statements.append(_require_edge_keys_ddl(schema))
    statements.append(vault_config_table_ddl(schema))
    statements += ddl_statements()
    statements.extend(EDGE_TYPE_FUNCTIONS_AND_TRIGGERS)
    statements.extend(NAMED_WRITE_TIME_FUNCTIONS_AND_TRIGGERS)
    return statements


# The statements that lock a table, each with the kind of object it creates. The
# groups name the object the way ``present_objects`` reports it.
_GUARDED_DDL: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "table",
        re.compile(r'CREATE TABLE IF NOT EXISTS (?:"[^"]+"\.)?(?P<table>\w+)'),
    ),
    (
        "column",
        re.compile(r"ALTER TABLE (?P<table>\w+) ADD COLUMN IF NOT EXISTS (?P<name>\w+)"),
    ),
    (
        "index",
        re.compile(r"CREATE (?:UNIQUE )?INDEX IF NOT EXISTS (?P<name>\w+)\s+ON (?P<table>\w+)"),
    ),
    (
        "trigger",
        re.compile(r"CREATE OR REPLACE TRIGGER (?P<name>\w+)\s.*?\sON (?P<table>\w+)", re.DOTALL),
    ),
)

SchemaObject = tuple[str, str, str]


def _guarded_object(statement: str) -> SchemaObject | None:
    """The object a statement would create, or None for one that always runs."""
    for kind, pattern in _GUARDED_DDL:
        match = pattern.match(statement.lstrip())
        if match is not None:
            return kind, match["table"], match.groupdict().get("name") or ""
    return None


async def present_objects(conn, schema: str) -> set[SchemaObject]:
    """What a schema already holds, as ``(kind, table, name)``.

    ``kind`` is ``table``, ``column``, ``index`` or ``trigger``; ``name`` is
    empty for a table. The query reads the catalog and names no vault table, so
    it locks none. A schema that does not exist yields the empty set.
    """
    cursor = await conn.execute(
        """
        WITH vault_table AS (
            SELECT c.oid, c.relname::text AS name
              FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = %s AND c.relkind = 'r'
        )
        SELECT 'table', name, '' FROM vault_table
        UNION ALL
        SELECT 'column', t.name, a.attname::text
          FROM vault_table t JOIN pg_attribute a ON a.attrelid = t.oid
         WHERE a.attnum > 0 AND NOT a.attisdropped
        UNION ALL
        SELECT 'index', t.name, c.relname::text
          FROM vault_table t
          JOIN pg_index i ON i.indrelid = t.oid
          JOIN pg_class c ON c.oid = i.indexrelid
        UNION ALL
        SELECT 'trigger', t.name, g.tgname::text
          FROM vault_table t JOIN pg_trigger g ON g.tgrelid = t.oid
         WHERE NOT g.tgisinternal
        """,
        (schema,),
    )
    return {(kind, table, name) for kind, table, name in await cursor.fetchall()}


class SchemaLockUnavailableError(RuntimeError):
    """A vault's schema needed a change that could not take its locks.

    ``schema`` is None where the caller does not know the name. Every try was
    rolled back, so the schema is as it was.
    """

    def __init__(self, schema: str | None, attempts: int, sqlstate: str) -> None:
        self.schema = schema
        self.attempts = attempts
        self.sqlstate = sqlstate
        subject = f"Schema {schema!r}" if schema else "The vault's schema"
        super().__init__(
            f"{subject} needs a change that could not take its locks "
            f"in {attempts} tries (SQLSTATE {sqlstate})."
        )


def is_schema_lock_failure(exc: BaseException) -> bool:
    """Whether ``exc`` is a lock wait that ran out or a deadlock Postgres ended."""
    return getattr(exc, "sqlstate", None) in _SCHEMA_LOCK_FAILURES


def schema_lock_timeout() -> str:
    """The statement bounding each lock wait for the rest of the transaction."""
    return f"SET LOCAL lock_timeout = {SCHEMA_LOCK_TIMEOUT_MS}"


async def retry_schema_locks(
    attempt: Callable[[], Awaitable[None]], *, schema: str | None = None
) -> None:
    """Run ``attempt``, one whole transaction, again while its locks are taken.

    Only a lock failure is tried again, after a pause and at most
    :data:`SCHEMA_LOCK_ATTEMPTS` times in all; the last one is raised as
    :class:`SchemaLockUnavailableError`. Any other error passes through at once.
    """
    tries = 1
    while True:
        try:
            return await attempt()
        except Exception as exc:
            if not is_schema_lock_failure(exc):
                raise
            if tries >= SCHEMA_LOCK_ATTEMPTS:
                raise SchemaLockUnavailableError(schema, tries, exc.sqlstate) from exc
        await asyncio.sleep(SCHEMA_LOCK_PAUSE_SECONDS)
        tries += 1


async def bootstrap_schema(
    conn,
    *,
    schema: str,
    extensions: Iterable[str] = DEFAULT_EXTENSIONS,
    create_extensions: bool = True,
) -> None:
    """Idempotently create the SAGE schema on a Postgres connection.

    ``conn`` is an open async psycopg connection. The whole statement list runs
    in one transaction so a partial failure leaves nothing behind. A statement
    whose table, column, index or trigger is already present is left out, so
    opening a complete schema takes no lock that a search, a read or a write
    waits for; one that is missing, dropped by hand included, is added. The
    set is read at every open and never kept. Functions are replaced at every
    open; a trigger that is present is not, so a changed trigger takes a new
    name. Seeding preserves existing definition rows. Repeating bootstrap
    leaves the same logical schema. Pass a non-public ``schema`` (see
    :func:`schema_statements`).

    When something is missing, each lock is waited for no longer than
    :data:`SCHEMA_LOCK_TIMEOUT_MS` and the transaction is tried again as
    :func:`retry_schema_locks` describes, reading the catalog afresh each time;
    :class:`SchemaLockUnavailableError` means the tries ran out.

    ``create_extensions`` is threaded to :func:`schema_statements`: pass False
    when the extensions are an out-of-band precondition the connecting role may
    not create itself (see :func:`schema_statements`).

    The installed pgvector library is checked against
    :data:`VECTOR_LIBRARY_FLOOR` before anything is created, whatever
    ``extensions`` lists and whichever way ``create_extensions`` is set: the
    content store's embedding column needs the library regardless, and the check
    guards what the server can load, not what this role may create.
    """
    statements = schema_statements(schema, extensions, create_extensions=create_extensions)
    await _assert_vector_library_floor(conn)
    await retry_schema_locks(lambda: _bootstrap_once(conn, schema, statements), schema=schema)


async def _bootstrap_once(conn, schema: str, statements: list[str]) -> None:
    """One try at :func:`bootstrap_schema`'s transaction."""
    async with conn.transaction():
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))",
            (f"sage.schema_bootstrap:{schema}",),
        )
        present = await present_objects(conn, schema)
        guarded = {_guarded_object(stmt) for stmt in statements} - {None}
        if not guarded <= present:
            # After the advisory lock, whose wait this would bound too: a second
            # open of a new vault has to wait out the first one's whole bootstrap.
            await conn.execute(schema_lock_timeout())
        for stmt in statements:
            if _guarded_object(stmt) not in present:
                await conn.execute(stmt)
        await seed_edge_type_definitions(conn)
        for name, origin in await (
            await conn.execute("SELECT name, origin FROM edge_type_definitions ORDER BY name")
        ).fetchall():
            expected = _BUILTIN_ORIGINS.get(name)
            if expected is not None and origin != expected:
                logger.error(
                    "Vault %s has edge definition %s with origin %s (expected %s)",
                    schema,
                    name,
                    origin,
                    expected,
                )


_BUILTIN_ORIGINS = {
    entry.edge_type: entry.origin
    for entry in EdgeTypeRegistry.default().entries()
    if entry.origin != "auxiliary"
}


async def seed_edge_type_definitions(conn, optional: Iterable[str] = ()) -> list[str]:
    """Insert the agreed built-ins and selected optional names (CAS-ADR-063)."""
    optional = set(optional)
    inserted = []
    for entry in EdgeTypeRegistry.default().entries():
        if entry.origin == "auxiliary" and entry.edge_type not in optional:
            continue
        cursor = await conn.execute(
            "INSERT INTO edge_type_definitions "
            "(name, resolution_policy, origin, writable, description) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (name) DO NOTHING RETURNING name",
            (
                entry.edge_type,
                entry.resolution_policy.value,
                entry.origin,
                entry.writable,
                entry.description,
            ),
        )
        row = await cursor.fetchone()
        if row is not None:
            inserted.append(row[0])
    return inserted


def vector_extension_meets_floor(version: str) -> bool:
    """Whether a pgvector version string is at or above the library floor.

    Compared component by component as integers: as strings ``0.10.0`` sorts
    below ``0.8.0``. A missing component reads as zero and a non-numeric suffix
    on a component is ignored, so ``0.8`` and ``0.8.0-dev`` both meet ``0.8.0``.
    """
    components = [int(re.match(r"\d*", part).group() or 0) for part in version.split(".")]
    components += [0] * (len(VECTOR_LIBRARY_FLOOR) - len(components))
    return tuple(components) >= VECTOR_LIBRARY_FLOOR


async def _assert_vector_library_floor(conn) -> None:
    """Refuse a server whose pgvector library predates the floor.

    Reads the version the server can load (``pg_available_extensions``) rather
    than the version recorded against the database (``pg_extension``): what the
    floor governs is the library the server loads, and a database whose extension
    objects were never updated after a library upgrade still runs on the new one.
    """
    cursor = await conn.execute(
        "SELECT default_version FROM pg_available_extensions WHERE name = 'vector'"
    )
    row = await cursor.fetchone()
    floor = ".".join(str(part) for part in VECTOR_LIBRARY_FLOOR)
    if row is None or row[0] is None:
        raise RuntimeError(
            f"the pgvector library is not installed on this server; the content "
            f"store needs pgvector {floor} or later"
        )
    if not vector_extension_meets_floor(row[0]):
        raise RuntimeError(
            f"the server's pgvector library is {row[0]}, below the {floor} the "
            f"content store supports; upgrade pgvector on the server and reopen "
            f"the vault"
        )


def drop_schema_statement(schema: str) -> str:
    """The single ``DROP SCHEMA IF EXISTS "<schema>" CASCADE`` statement.

    The teardown counterpart of :func:`schema_statements`. ``schema`` is
    validated as a lowercase identifier (storage tenancy is one schema per vault,
    named by the vault id) and interpolated as a quoted identifier -- it cannot be
    a bind parameter. ``IF EXISTS`` makes the drop idempotent; ``CASCADE`` removes
    the vault's tables, indexes, and generated columns in one statement. The
    statement is schema-scoped by construction: there is no code path here that
    can emit ``DROP DATABASE``, which would destroy every vault's schema in the
    shared database (CAS-ADR-042).
    """
    refuse_reserved_schema(schema)
    return f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'  # noqa: S608


async def drop_schema(conn, schema: str) -> None:
    """Idempotently drop one vault's schema on a Postgres connection.

    ``conn`` is an open async psycopg connection. Runs the single
    :func:`drop_schema_statement`; re-running against an already-absent schema is
    a no-op (``IF EXISTS``). The caller owns the connection's transaction mode --
    the teardown path opens an autocommit connection, mirroring
    :meth:`PostgresVaultStorageProvisioner._bootstrap`.
    """
    await conn.execute(drop_schema_statement(schema))


async def schema_exists(conn, schema: str) -> bool:
    """Whether ``schema`` is present in the shared database (CAS-ADR-042).

    The read-only companion to :func:`drop_schema`: probes ``information_schema``
    for the named schema. ``conn`` is an open async psycopg connection. The schema
    name is a bind parameter (data, not an interpolated identifier), so no
    identifier validation is required. Used by the out-of-band teardown's snapshot
    step to skip a schema dump when the schema is already gone (a resume after a
    partial teardown), rather than erroring on ``pg_dump`` against an absent schema.
    """
    cur = await conn.execute(
        "SELECT 1 FROM information_schema.schemata WHERE schema_name = %s", (schema,)
    )
    return await cur.fetchone() is not None

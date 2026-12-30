"""PostgreSQL graph store for SAGE documents and edges (CAS-ADR-042).

A native async psycopg3 store over a connection pool. Postgres is the sole
storage backend; concurrent operations borrow pooled connections and Postgres
coordinates concurrent writes. SQL uses ``%s`` placeholders, ``jsonb`` columns
wrapped on write and read back as Python objects, the ``->>`` text accessor,
native booleans, and ``ILIKE`` for case-insensitive matching.

The bare schema (tables, indexes, natural-key UNIQUE indexes) is provisioned out
of band by :mod:`sage.storage.postgres.schema`; this module owns the two
behavioral pieces that schema deliberately leaves to the graph-store
implementation: the chain-head maintenance trigger (created in
:meth:`PostgresGraphStore.initialize`) and the per-vault tier3 partial-unique
indexes (created on demand by :meth:`ensure_tier3_unique_index`).

Recursive-CTE note: Postgres permits at most one reference to a recursive CTE
inside its own recursive term. The bidirectional
walks (``traverse`` with ``direction="both"``, ``chain_walk``,
``head_with_hash_for_chain``) are therefore expressed with a single self-join
whose ``ON`` matches either endpoint and whose ``CASE`` follows the other,
covering both directions while satisfying the one-reference rule.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any, Final

from psycopg import AsyncConnection, Rollback
from psycopg import errors as pg_errors
from psycopg import sql as pg_sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from sage.adapters.interfaces import (
    ALL_FACET_FIELDS,
    DOCUMENT_FACET_FIELDS,
    NON_CANONICAL_SOURCE_PATH_PATTERN,
    TIER3_FIELD_PREFIX,
    ContentAlreadyHeld,
    EdgeEndpointMissing,
    EdgeTypeNotDefined,
    EdgeTypeNotWritable,
    FacetFieldCounts,
    GraphStore,
    NaturalKeyConflict,
    SourcePathHolder,
    SourcePathResolver,
    SourceRemovalPending,
    SourceReservation,
    StorageQueryError,
    SupersessionCycle,
    Tier3FacetSpec,
    Tier3InstantMatch,
    Tier3ListPredicate,
    Tier3RangePredicate,
    refuse_path_held,
    source_path_key,
)
from sage.instrumentation.performance import observed_context
from sage.instrumentation.timing import NULL_QUERY_TIMER, NullQueryTimer, QueryTimer
from sage.models.coverage import ProcessingCoverage
from sage.models.enums import (
    EdgeType,
    PipelineStatus,
    RationaleKind,
    ResolutionPolicy,
    SourceType,
)
from sage.models.graph_rows import EdgeQueryRow, LinkReadContext, OnConflict
from sage.models.schemas import (
    AssertedAgent,
    Document,
    Edge,
    EdgeDefinition,
    LinkRequest,
    MediaProperties,
    RelocationPointer,
    StagingEdge,
)
from sage.storage.postgres.schema import (
    DOCUMENT_COLUMNS,
    retry_schema_locks,
    schema_lock_timeout,
)
from sage.storage.tier3_uniqueness import (
    TIER3_UNIQUE_INDEX_PREFIX,
    Tier3UniqueIndexBlockedError,
    Tier3UniqueViolation,
    stored_index_name,
    tier3_unique_index_name,
)
from sage.temporal import PATTERNS, TemporalFormat
from sage.utils.sql_patterns import escape_like

# Names of the natural-key UNIQUE indexes (provisioned by the schema module).
# Postgres reports a unique-index violation with ``diag.constraint_name`` set to
# the index name, so matching on these names keeps a natural-key collision
# distinct from a tier3 collision or a primary-key collision.
_EDGES_UNIQ_INDEX = "idx_edges_uniq_natural_key"
_STAGING_EDGES_UNIQ_INDEX = "idx_staging_edges_uniq_natural_key"


# Defense-in-depth fence for tier3 keys interpolated into a ``->>`` accessor or
# an expression-index DDL. The service layer validates the same keys against the
# doc_type's metadata_schema; this is the last-line guarantee no caller string
# can break out of the path.
_TIER3_KEY_FORMAT = re.compile(r"^[A-Za-z0-9_]+$")
_DOC_TYPE_FORMAT = re.compile(r"^[a-z][a-z0-9_]*$")
_TIER3_INDEX_NAME_FORMAT = re.compile(r"^idx_tier3_unique_[A-Za-z0-9_]+$")
# The name a concurrent duplicate CREATE INDEX trips: pg_class's own unique
# index on (relname, relnamespace), reported as a UniqueViolation.
_PG_CATALOG_RELNAME_CONSTRAINT = "pg_class_relname_nsp_index"
# Upper bound on waiting for the SHARE lock a tier3 unique index build takes.
TIER3_INDEX_LOCK_TIMEOUT = "15s"


def _media_properties_to_jsonb(
    properties: MediaProperties | dict | None,
) -> Jsonb | None:
    """Adapt a media-properties record to its column form, or NULL.

    Serialized in JSON mode so ``capture_time`` lands as an ISO-8601 string.
    Unset optional properties are omitted rather than stored as nulls, and an
    empty track list is omitted like them.
    """
    if properties is None:
        return None
    record = MediaProperties.model_validate(properties)
    stored = record.model_dump(mode="json", exclude_none=True)
    if not stored.get("tracks"):
        stored.pop("tracks", None)
    return Jsonb(stored)


def _pointer_to_jsonb(pointer: RelocationPointer | None) -> Jsonb | None:
    """Adapt a relocation pointer to its column form, or NULL.

    Serialized in JSON mode so the timestamp lands as an ISO-8601 string
    rather than a datetime the JSON encoder would refuse. A null pointer
    stores as SQL NULL rather than as a jsonb ``null``: unlike
    ``tier3_metadata`` there is no empty-but-present form to preserve,
    since a pointer is either whole or absent.
    """
    if pointer is None:
        return None
    return Jsonb(pointer.model_dump(mode="json"))


def _agent_to_jsonb(agent: AssertedAgent | dict | None) -> Jsonb | None:
    """Adapt an asserted agent to its column form, or NULL when none was named."""
    if agent is None:
        return None
    if isinstance(agent, dict):
        agent = AssertedAgent.model_validate(agent)
    return Jsonb(agent.model_dump(mode="json"))


def _agent_from_stored(raw: dict | None) -> AssertedAgent | None:
    """Read an asserted agent back from its column, validating it on the way out."""
    if raw is None:
        return None
    return AssertedAgent.model_validate(raw)


# The SQL each write-provenance filter key compares; an agent compares by name.
# A key outside this map is refused by the request model before it reaches here.
_PROVENANCE_FILTER_COLUMNS: dict[str, str] = {
    "created_by": "created_by",
    "created_client": "created_client",
    "created_agent": "created_agent->>'name'",
    "last_modified_by": "last_modified_by",
    "last_modified_client": "last_modified_client",
    "last_modified_agent": "last_modified_agent->>'name'",
}

# Columns safe to interpolate into ORDER BY; the allowlist prevents SQL injection.
_SORTABLE_COLUMNS: frozenset[str] = frozenset(
    {"title", "doc_type", "document_date", "lifecycle_status"}
)

# Final sort term making an enumeration's ordering total. ``id`` is the primary
# key of each table it is appended for -- documents and staging edges alike --
# so appending it breaks every tie the sort columns leave without disturbing the
# primary sort a caller asked for. The direction is arbitrary: what the
# consumers need is that the order is the same one twice, not which of two tied
# rows comes first.
#
# It is applied where it is applied, and this names no more than that: the
# catalog clause built below, and the enumerations keyed on ``created_at``,
# which one batch can write identically. Other orderings here remain partial --
# the metadata search ranks on two tiers and takes a limit, so which rows
# survive its cut is not fixed -- and appending this term to one of them is a
# change of its own, not something to infer from its presence here.
_ORDER_TIEBREAK: Final[str] = ", id ASC"

# The default document enumeration order: active documents first, then the most
# recently dated, with undated documents last. This is a browsing order -- it
# arranges rows for a reader, and enumeration has no notion of a better row, so
# what it owes is a sensible arrangement and (with the tiebreak) a repeatable
# one. An undated document sorts last here rather than being given a substitute
# date, which keeps the documents that carry an authored date in one unbroken
# sequence.
_SALIENCE_ORDER: Final[str] = (
    "CASE WHEN lifecycle_status = 'active' THEN 0 ELSE 1 END, "
    "CASE WHEN document_date IS NULL THEN 1 ELSE 0 END, "
    "document_date DESC"
)

# The order the two boost helpers rank their match set by before truncating it.
# Deliberately not ``_SALIENCE_ORDER``: the two answer different questions, and
# the lifecycle key and the date fallback below are where that shows.
#
# This one arranges matches that are otherwise equally good, and the preference
# is for the newer one: a reader who names a title or a tag several documents
# share most often wants the latest of them. The caller scores title and tag
# matches by their place in this order, so it is the one place a date affects
# ranking. A document's date here is ``document_date``, falling back to
# ``source_modified_at``, so an undated but recently modified document is not
# cut as though it were old. Both columns hold ISO-8601 text, so truncating the
# timestamp to its date leaves a value that compares lexically against
# ``document_date``. A document with neither sorts last.
#
# The lifecycle key follows the retrieval layer's own final sort, because a cut
# taken before that sort runs should not spend its places on documents the sort
# would put last. That sort demotes only the documents something else now
# stands in for, which is the vault's to declare, so the caller names the
# demoted states and this key binds them as the one parameter it takes; every
# other state competes on the date that follows. A browsing order has no such
# caller, and keeps putting active first.
#
# The divergence is the point rather than an oversight: a browsing order should
# not invent a date for a document that has none, while a cut has to choose, and
# the modification date is the best evidence it has.
_BOOST_CUT_DATE: Final[str] = "COALESCE(document_date, LEFT(source_modified_at, 10))"
_BOOST_CUT_ORDER: Final[str] = (
    "CASE WHEN lifecycle_status = ANY(%s) THEN 1 ELSE 0 END, "
    f"CASE WHEN {_BOOST_CUT_DATE} IS NULL THEN 1 ELSE 0 END, "
    f"{_BOOST_CUT_DATE} DESC"
)

# Single-direction recursive walk (source=newer -> target=older); one
# self-reference, legal in Postgres. UNION (not UNION ALL) terminates on cycles
# and dedupes diamonds. The last parameter names edges not to follow.
_SUPERSEDES_LINEAGE_SQL: Final[str] = (
    "WITH RECURSIVE lineage(doc_id) AS ("
    "  SELECT %s::text"
    "  UNION"
    "  SELECT e.target_id "
    "  FROM edges e "
    "  INNER JOIN lineage l ON e.source_id = l.doc_id "
    "  WHERE e.edge_type = %s AND e.id <> ALL(%s::text[])"
    ") "
    "SELECT doc_id FROM lineage"
)

# Chain-head maintenance trigger DDL (CAS-ADR-031 supersession-lineage rule).
# A supersedes edge insertion flips the target's ``is_chain_head`` to false, so
# the partial tier3 unique index never fires against a superseded predecessor.
_CHAIN_HEAD_FN_DDL = """
CREATE OR REPLACE FUNCTION trg_fn_chain_head_on_supersedes() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    UPDATE documents SET is_chain_head = false WHERE id = NEW.target_id;
    RETURN NEW;
END;
$$;
"""

# Matched by name when a vault opens: a trigger that is present is left as it is.
# A changed definition must take a new name; the trigger under the old name stays
# on existing vaults until a migration drops it, because an open destroys nothing.
_CHAIN_HEAD_TRIGGER_DDL = """
CREATE OR REPLACE TRIGGER trg_tier3_chain_head_on_supersedes
AFTER INSERT ON edges
FOR EACH ROW
WHEN (NEW.edge_type = 'supersedes' AND NEW.target_id IS NOT NULL)
EXECUTE FUNCTION trg_fn_chain_head_on_supersedes();
"""

# Reads the catalog only, so asking takes no lock on ``edges``.
_CHAIN_HEAD_TRIGGER_PRESENT = """
SELECT 1
  FROM pg_trigger g
  JOIN pg_class c ON c.oid = g.tgrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname = current_schema()
   AND c.relname = 'edges'
   AND g.tgname = 'trg_tier3_chain_head_on_supersedes'
"""


def _tier3_equality_predicate(key: str, value: object) -> tuple[str, list[object]]:
    """Build an equality predicate for one tier3 field, routed by value type.

    ``tier3_metadata->>'<key>'`` extracts the member as ``text``. A Python
    ``int``, ``bool``, or ``float`` bound as a parameter adapts to a native
    Postgres type, and ``text = integer`` has no operator -- so a typed
    filter value could not be compared at all through the text accessor.

    Three branches, each load-bearing:

    * ``None`` keeps ``->> IS NULL``, which matches a stored JSON null and
      an absent key alike.
    * ``str`` keeps the text accessor. The canonical string keys are backed
      by expression indexes built on ``(tier3_metadata->>'<field>')``, and
      jsonb containment could not use them. It also preserves the string
      spelling of a typed field, which containment would reject as a type
      mismatch.
    * Every other value compares as jsonb through the ``->`` accessor,
      which yields the member itself rather than its text rendering.
      jsonb equality is typed and, for numbers, numeric: a stored ``1.0``
      renders as ``"1.0"`` and would not match a filter of ``1`` under
      text equality, but does here. It is equality and not containment
      (``@>``) on purpose -- containment is a subset test, so an array
      filter of ``[1, 2]`` would match a stored ``[1, 2, 3]``, which is
      not the exact-equality semantics this filter documents.

    ``key`` must already have passed ``_TIER3_KEY_FORMAT``; it is
    interpolated into the accessor on every branch.
    """
    if value is None:
        return f"tier3_metadata->>'{key}' IS NULL", []
    if isinstance(value, str):
        return f"tier3_metadata->>'{key}' = %s", [value]
    return f"tier3_metadata->'{key}' = %s::jsonb", [Jsonb(value)]


def _tier3_list_predicate(key: str, predicate: Tier3ListPredicate) -> tuple[str, list[object]]:
    """Build a membership predicate on a tier3 list-of-scalars field.

    Each value is tested by jsonb containment of a one-element array,
    ``tier3_metadata->'<key>' @> '[v]'``, which is order-insensitive and
    typed for every scalar -- unlike ``?|``, which tests string elements
    only. ``all`` and ``contains`` contain the whole value list at once;
    ``any`` ORs the per-value tests; ``none`` negates ``any``, with a
    document lacking the field (or holding a non-array) counting as
    holding none of them. Every arm first requires the document's doc_type
    to be one that declares the field as a list of scalars, so a doc_type that
    stores a scalar under the same key never matches.

    ``key`` must already have passed ``_TIER3_KEY_FORMAT``.
    """
    accessor = f"tier3_metadata->'{key}'"
    is_array = f"jsonb_typeof({accessor}) = 'array'"
    scope = "doc_type = ANY(%s)"
    params: list[object] = [list(predicate.doc_types)]
    if predicate.operator in ("contains", "all"):
        params.append(Jsonb(list(predicate.values)))
        return f"({scope} AND {is_array} AND {accessor} @> %s::jsonb)", params
    any_sql = " OR ".join(f"{accessor} @> %s::jsonb" for _ in predicate.values)
    any_params = [Jsonb([value]) for value in predicate.values]
    if predicate.operator == "any":
        return f"({scope} AND {is_array} AND ({any_sql}))", [*params, *any_params]
    if predicate.operator == "none":
        return (
            f"({scope} AND NOT COALESCE({is_array} AND ({any_sql}), FALSE))",
            [*params, *any_params],
        )
    raise ValueError(f"Unknown tier3 list operator: {predicate.operator!r}")


def tier3_temporal_key_sql(value_sql: str, fmt: str) -> str:
    """SQL ordering a declared temporal value by the moment it names, else NULL.

    ``value_sql`` is a trusted text expression, read several times. A
    ``date`` yields a ``date``; a ``date-time`` yields its instant as numeric
    seconds since the epoch, exact at any admitted fraction -- ``timestamptz``
    would round to microseconds and refuse offsets the grammar admits.

    Text outside the grammar yields NULL rather than an error, so a value
    stored before the format was enforced cannot fail a query. The casts sit
    in the ``THEN`` arm, which is evaluated only for rows its guard admits.
    """
    if fmt not in PATTERNS:
        raise ValueError(f"Unknown temporal format: {fmt!r}")
    day = f"substr({value_sql}, 1, 10)"
    guard = f"{value_sql} ~ '^{PATTERNS[fmt]}$' AND pg_input_is_valid({day}, 'date')"
    if fmt == "date":
        return f"CASE WHEN {guard} THEN {day}::date END"
    local = f"extract(epoch FROM ({day} || ' ' || substr({value_sql}, 12, 8))::timestamp)"
    fraction = f"COALESCE(substring({value_sql} FROM '[.][0-9]+')::numeric, 0)"
    offset = (
        f"CASE WHEN upper(right({value_sql}, 1)) = 'Z' THEN 0 "
        f"ELSE substr(right({value_sql}, 6), 1, 3)::int * 3600 "
        f"+ (substr(right({value_sql}, 6), 1, 1) || right({value_sql}, 2))::int * 60 END"
    )
    return f"CASE WHEN {guard} THEN {local} + {fraction} - ({offset}) END"


def _tier3_instant_predicate(key: str, match: Tier3InstantMatch) -> tuple[str, list[object]]:
    """Build the equality a ``date-time`` literal has: by instant where declared so.

    ``key`` must already have passed ``_TIER3_KEY_FORMAT``.
    """
    accessor = f"tier3_metadata->>'{key}'"
    stored = tier3_temporal_key_sql(f"({accessor})", "date-time")
    return (
        f"CASE WHEN doc_type = ANY(%s) THEN {stored} = {_temporal_operand('date-time')} "
        f"ELSE {accessor} = %s END",
        [list(match.doc_types), match.value, match.value],
    )


_RANGE_SQL_OPERATORS: Final = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}


def _tier3_range_predicate(key: str, predicate: Tier3RangePredicate) -> tuple[str, list[object]]:
    """Build the bounds test on a field declared as a date or date-time.

    ``key`` must already have passed ``_TIER3_KEY_FORMAT``.
    """
    stored = tier3_temporal_key_sql(f"(tier3_metadata->>'{key}')", predicate.format)
    operand = _temporal_operand(predicate.format)
    tests = [
        f"({stored}) {_RANGE_SQL_OPERATORS[operator]} {operand}" for operator, _ in predicate.bounds
    ]
    return (
        f"({' AND '.join(['doc_type = ANY(%s)', *tests])})",
        [list(predicate.doc_types), *(bound for _, bound in predicate.bounds)],
    )


def _temporal_operand(fmt: str) -> str:
    """A subquery binding one parameter and yielding its temporal key."""
    key_sql = tier3_temporal_key_sql("operand.v", fmt)
    return f"(SELECT {key_sql} FROM (SELECT %s::text AS v) operand)"  # noqa: S608 -- builder-trusted


def _tier3_sort_key(sort_by: str) -> str | None:
    """The tier3 field a ``tier3:<field>`` sort key names, or None."""
    if not sort_by.startswith(TIER3_FIELD_PREFIX):
        return None
    key = sort_by[len(TIER3_FIELD_PREFIX) :]
    if not _TIER3_KEY_FORMAT.fullmatch(key):
        raise ValueError(f"tier3 sort key {key!r} is not safe for SQL interpolation")
    return key


def _validate_tier3_identifier(doc_type: str, field: str) -> None:
    """Fence the tier3 identifiers interpolated into ``->>`` and index DDL."""
    if not _DOC_TYPE_FORMAT.fullmatch(doc_type):
        raise ValueError(f"Invalid doc_type identifier for tier3 index DDL: {doc_type!r}")
    if not _TIER3_KEY_FORMAT.fullmatch(field):
        raise ValueError(f"Invalid tier3 field identifier for index DDL: {field!r}")


def tier3_unique_index_ddl_pg(doc_type: str, field: str, schema: str | None = None) -> str:
    """Postgres DDL for the partial UNIQUE expression index on (doc_type, field).

    The ``tier3_metadata->>'<field>'`` jsonb text accessor is the filter
    predicate; the boolean filter has no ``= 1`` comparison. Uniqueness is
    global within ``doc_type`` across all lifecycle statuses, excluding
    non-chain-heads (the supersession-lineage exception) and null values
    (so optional fields do not collide on null).
    """
    name = tier3_unique_index_name(doc_type, field)
    table = (
        pg_sql.Identifier(schema, "documents").as_string() if schema is not None else "documents"
    )
    return (
        f"CREATE UNIQUE INDEX IF NOT EXISTS {name} "
        f"ON {table} ((tier3_metadata->>'{field}')) "
        f"WHERE doc_type = '{doc_type}' "
        f"  AND is_chain_head "
        f"  AND (tier3_metadata->>'{field}') IS NOT NULL"
    )


def tier3_unique_index_drop_ddl_pg(doc_type: str, field: str) -> str:
    """DROP INDEX statement for the (doc_type, field) partial UNIQUE index."""
    return f"DROP INDEX IF EXISTS {tier3_unique_index_name(doc_type, field)}"


async def tier3_unique_index_names_on(conn: AsyncConnection, schema: str) -> set[str]:
    rows = await conn.execute(
        "SELECT indexname FROM pg_indexes WHERE schemaname = %s AND indexname LIKE %s",
        (schema, TIER3_UNIQUE_INDEX_PREFIX.replace("_", r"\_") + "%"),
    )
    return {name for (name,) in await rows.fetchall() if _TIER3_INDEX_NAME_FORMAT.fullmatch(name)}


async def build_tier3_unique_index_on(
    conn: AsyncConnection, schema: str, doc_type: str, field: str
) -> None:
    _validate_tier3_identifier(doc_type, field)
    try:
        await conn.execute(tier3_unique_index_ddl_pg(doc_type, field, schema))
    except pg_errors.UniqueViolation as exc:
        if exc.diag.constraint_name == _PG_CATALOG_RELNAME_CONSTRAINT:
            raise
        raise Tier3UniqueIndexBlockedError(doc_type, field, str(exc)) from exc


async def drop_tier3_unique_index_named_on(conn: AsyncConnection, schema: str, name: str) -> None:
    await conn.execute(
        pg_sql.SQL("DROP INDEX IF EXISTS {}").format(pg_sql.Identifier(schema, name))
    )


def _chain_heads_query(doc_type: str, field: str, schema: str | None = None) -> str:
    _validate_tier3_identifier(doc_type, field)
    table = (
        pg_sql.Identifier(schema, "documents").as_string() if schema is not None else "documents"
    )
    return (
        f"SELECT id, tier3_metadata->>'{field}' AS value "  # noqa: S608 -- field validated
        f"FROM {table} "
        f"WHERE doc_type = %s AND is_chain_head "
        f"  AND tier3_metadata->>'{field}' IS NOT NULL"
    )


async def chain_heads_with_tier3_value_on(
    conn: AsyncConnection, schema: str, doc_type: str, field: str
) -> list[tuple[object, list[str]]]:
    rows = await conn.execute(_chain_heads_query(doc_type, field, schema), (doc_type,))
    grouped: dict[object, list[str]] = {}
    for document_id, value in await rows.fetchall():
        grouped.setdefault(value, []).append(document_id)
    return list(grouped.items())


async def document_counts_by_type_and_state_on(
    conn: AsyncConnection, schema: str
) -> list[tuple[str | None, str | None, int]]:
    rows = await conn.execute(
        pg_sql.SQL(
            "SELECT doc_type, lifecycle_status, count(*) FROM {} "
            "GROUP BY doc_type, lifecycle_status"
        ).format(pg_sql.Identifier(schema, "documents"))
    )
    return await rows.fetchall()


def _type_uses_query(schema: str) -> pg_sql.Composed:
    def table(name: str) -> pg_sql.Identifier:
        return pg_sql.Identifier(schema, name)

    return pg_sql.SQL(
        "SELECT (SELECT count(*) FROM {} WHERE edge_type = %s) AS edge_count, "
        "(SELECT count(*) FROM {} WHERE edge_type = %s) AS staged_count"
    ).format(table("edges"), table("staging_edges"))


async def count_edge_type_uses_on(conn: AsyncConnection, schema: str, name: str) -> tuple[int, int]:
    row = await (await conn.execute(_type_uses_query(schema), (name, name))).fetchone()
    return row[0], row[1]


async def insert_edge_type_definition(
    conn: AsyncConnection, schema: str, definition: EdgeDefinition
) -> None:
    await conn.execute(
        pg_sql.SQL(
            "INSERT INTO {} (name, resolution_policy, origin, writable, description) "
            "VALUES (%s, %s, 'auxiliary', %s, %s)"
        ).format(pg_sql.Identifier(schema, "edge_type_definitions")),
        (
            definition.edge_type,
            definition.resolution_policy,
            definition.writable,
            definition.description,
        ),
    )


async def update_edge_type_definition(
    conn: AsyncConnection, schema: str, definition: EdgeDefinition
) -> None:
    await conn.execute(
        pg_sql.SQL("UPDATE {} SET description = %s, writable = %s WHERE name = %s").format(
            pg_sql.Identifier(schema, "edge_type_definitions")
        ),
        (definition.description, definition.writable, definition.edge_type),
    )


async def delete_edge_type_definition(conn: AsyncConnection, schema: str, name: str) -> None:
    await conn.execute(
        pg_sql.SQL("DELETE FROM {} WHERE name = %s").format(
            pg_sql.Identifier(schema, "edge_type_definitions")
        ),
        (name,),
    )


_EDGE_TYPE_FOREIGN_KEYS = frozenset(
    {
        "edges_edge_type_fkey",
        "staging_edges_edge_type_fkey",
        "edges_edge_type_policy_fkey",
    }
)


#: The documents foreign keys of both edge tables, by the endpoint each holds.
_EDGE_ENDPOINT_FOREIGN_KEYS = {
    f"{table}_{endpoint}_fkey": endpoint
    for table in ("edges", "staging_edges")
    for endpoint in ("source_id", "target_id")
}


def is_edge_type_use_violation(exc: pg_errors.ForeignKeyViolation) -> bool:
    return exc.diag.constraint_name in _EDGE_TYPE_FOREIGN_KEYS


@dataclass
class RecomputeAdmission:
    """A proposal private to one task until the guarded document update."""

    graph: GraphStore
    content: object
    document_id: str
    connection: AsyncConnection
    task: asyncio.Task
    original: tuple | None = None
    proposed: tuple | None = None
    source_hash: str | None = None


RECOMPUTE_ADMISSION: ContextVar[RecomputeAdmission | None] = ContextVar(
    "recompute_admission", default=None
)


def pending_admission(store: object, document_id: str) -> RecomputeAdmission | None:
    pending = RECOMPUTE_ADMISSION.get()
    if (
        pending
        and pending.document_id == document_id
        and pending.task is asyncio.current_task()
        and (pending.graph is store or pending.content is store)
    ):
        return pending
    return None


class PostgresGraphStore(GraphStore):
    """Async psycopg3 + connection-pool implementation of the GraphStore port.

    Constructed over an already-open ``AsyncConnectionPool`` (the caller owns the
    pool's lifecycle; ``close()`` marks the store closed but does not close an
    injected pool). Every operation acquires a pooled connection for its span, so
    independent writers run concurrently with no serialization.
    """

    def __init__(
        self,
        pool: Any,
        *,
        query_timer: QueryTimer | NullQueryTimer = NULL_QUERY_TIMER,
    ) -> None:
        self._pool = pool
        self._retention_slots = asyncio.Semaphore(max(2, getattr(pool, "max_size", 2)))
        self._query_timer = query_timer
        self._closed = False

    # ------------------------------------------------------------------
    # Lifecycle + barrier
    # ------------------------------------------------------------------

    def _check_open(self) -> None:
        """Barrier check (CAS-ADR-036): once closed, every op raises."""
        if self._closed:
            raise RuntimeError("PostgresGraphStore is closed")

    async def initialize(self, migrate: bool = False) -> None:
        """Ensure the chain-head maintenance trigger exists.

        The bare schema (tables, indexes) is provisioned out of band by the
        schema module against the connection's search_path; this method
        idempotently installs the trigger that schema deliberately omits.
        ``migrate`` is accepted for port symmetry; the Postgres schema is
        provisioned externally and the flag does not change behavior.

        The function is replaced at every open. The trigger is added only when
        no trigger of its name is there: replacing one locks ``edges`` against
        every write, so opening a complete vault leaves it alone. Adding it
        gives way to the vault's writers as
        :func:`~sage.storage.postgres.schema.retry_schema_locks` describes.
        """
        with self._query_timer.measure("initialize"):
            self._check_open()
            await retry_schema_locks(self._initialize_once)

    async def _initialize_once(self) -> None:
        """One try at :meth:`initialize`'s transaction."""
        async with observed_context(
            self._pool.connection(), "graph.pool", "graph.return", "graph.return_failed"
        ) as conn:
            async with observed_context(
                conn.transaction(), "graph.begin", "graph.commit", "graph.rollback"
            ):
                await conn.execute(
                    "SELECT pg_advisory_xact_lock("
                    "hashtext('sage.schema_bootstrap:' || current_schema()))"
                )
                await conn.execute(_CHAIN_HEAD_FN_DDL)
                cursor = await conn.execute(_CHAIN_HEAD_TRIGGER_PRESENT)
                if not await cursor.fetchall():
                    await conn.execute(schema_lock_timeout())
                    await conn.execute(_CHAIN_HEAD_TRIGGER_DDL)

    async def close(self) -> None:
        """Mark the store closed (idempotent). Does not close an injected pool."""
        self._closed = True

    # ------------------------------------------------------------------
    # Low-level helpers
    # ------------------------------------------------------------------

    async def _fetch_rows(self, sql: str, params: Any = ()) -> list[dict]:
        self._check_open()
        async with observed_context(
            self._pool.connection(), "graph.pool", "graph.return", "graph.return_failed"
        ) as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(sql, params)
                return await cur.fetchall()

    async def _fetch_one(self, sql: str | pg_sql.Composed, params: Any = ()) -> dict | None:
        self._check_open()
        async with observed_context(
            self._pool.connection(), "graph.pool", "graph.return", "graph.return_failed"
        ) as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(sql, params)
                return await cur.fetchone()

    async def _fetch_scalar(self, sql: str, params: Any = ()) -> Any:
        self._check_open()
        async with observed_context(
            self._pool.connection(), "graph.pool", "graph.return", "graph.return_failed"
        ) as conn:
            cur = await conn.execute(sql, params)
            row = await cur.fetchone()
            return row[0] if row is not None else None

    async def _fetch_tuples(self, sql: str, params: Any = ()) -> list[tuple]:
        self._check_open()
        async with observed_context(
            self._pool.connection(), "graph.pool", "graph.return", "graph.return_failed"
        ) as conn:
            cur = await conn.execute(sql, params)
            return await cur.fetchall()

    async def _execute(self, sql: str, params: Any = ()) -> int:
        self._check_open()
        async with observed_context(
            self._pool.connection(), "graph.pool", "graph.return", "graph.return_failed"
        ) as conn:
            async with observed_context(
                conn.transaction(), "graph.begin", "graph.commit", "graph.rollback"
            ):
                cur = await conn.execute(sql, params)
                return cur.rowcount

    # ------------------------------------------------------------------
    # Document operations
    # ------------------------------------------------------------------

    async def _refuse_held_content(self, conn: Any, new_doc: Document) -> None:
        """Raise ``ContentAlreadyHeld`` if a document holds what ``new_doc`` delivers.

        Runs inside the caller's insert transaction. The advisory locks make
        every other insert that asks about the same content wait until this
        transaction ends, and the statement after them sees the row of any
        insert that was waited for. Both digests are locked because either may
        match: an original and the copy a store rewrote share only the second
        one. The sorted order keeps two inserts that share both from waiting on
        each other. The key carries the schema because an advisory key covers
        the whole database, and a vault is a schema.
        """
        digests = {new_doc.source_content_hash, new_doc.stored_content_hash} - {None}
        for digest in sorted(digests):
            await conn.execute(
                "SELECT pg_advisory_xact_lock("
                "hashtextextended('sage.content:' || current_schema() || ':' || %s, 0))",
                (digest,),
            )
        cursor = await conn.execute(
            "SELECT id, source_content_hash = %(digest)s FROM documents "
            "WHERE source_content_hash = %(digest)s OR stored_content_hash = %(digest)s LIMIT 1",
            {"digest": new_doc.source_content_hash},
        )
        holder = await cursor.fetchone()
        if holder is not None:
            raise ContentAlreadyHeld(
                new_doc.source_content_hash,
                holder[0],
                "source_content_hash" if holder[1] else "stored_content_hash",
            )

    async def _refuse_held_path(
        self,
        conn: Any,
        document_id: str,
        source_path: str,
        content_hash: str,
        confirm_source: SourceReservation | None = None,
    ) -> None:
        """Raise ``SourcePathHeld`` if a document of other bytes names ``source_path``.

        Runs inside the caller's write transaction, on the terms of
        ``_refuse_held_content``: the lock makes every other write that asks
        about the path wait, and the read after it sees what they committed.
        Taken after the content locks and before any row lock.
        """
        resolve = confirm_source.resolve if confirm_source is not None else None
        holders = await self._registered_names(conn, source_path, resolve)
        refuse_path_held(document_id, source_path, content_hash, holders)
        if confirm_source is not None:
            await confirm_source.confirm()

    async def _registered_names(
        self, conn: Any, source_path: str, resolve: SourcePathResolver | None
    ) -> dict[str, list[SourcePathHolder]]:
        if resolve is None:
            return await self._locked_path_holders(conn, source_path)
        # Keep the ordinary registration lock and take its physical counterpart
        # in a stable order. Older documents may name a third directory alias.
        location = (await resolve([source_path]))[source_path]
        for name in sorted({source_path, location}, key=source_path_key):
            await self._locked_path_holders(conn, name)
        return await self._local_path_holders(conn, [source_path], resolve)

    async def _locked_path_holders(
        self, conn: Any, source_path: str
    ) -> dict[str, list[SourcePathHolder]]:
        await conn.execute(
            "SELECT pg_advisory_xact_lock("
            "hashtextextended('sage.path:' || current_schema() || ':' || %s, 0))",
            (source_path_key(source_path),),
        )
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(*self._path_holders_query([source_path]))
            return self._group_path_holders([source_path], await cur.fetchall())

    @asynccontextmanager
    async def _retention_session(self) -> AsyncIterator[AsyncConnection]:
        # A separate, bounded connection budget leaves the regular pool free
        # for the writes these reservations protect. Use its connection
        # factory, including managed identity and search_path.
        pool = self._pool
        async with self._retention_slots:
            conn = await pool.connection_class.connect(pool.conninfo, **(pool.kwargs or {}))
            try:
                await conn.set_autocommit(True)
                yield conn
            finally:
                await conn.close()

    @asynccontextmanager
    async def reserve_source_names(
        self,
        paths: Collection[str],
        safe_after_removal: Callable[[str, str], Awaitable[bool]],
        resolve: SourcePathResolver | None = None,
    ) -> AsyncIterator[SourceReservation]:
        locations = await resolve(paths) if resolve is not None else {}
        keys = {source_path_key(path) for path in [*paths, *locations.values()]}
        async with self._retention_session() as conn:
            await conn.execute(
                "SELECT pg_advisory_lock_shared("
                "hashtextextended('sage.retain:' || current_schema() || ':' || key, 0)) "
                "FROM unnest(%s::text[]) AS key",
                (sorted(keys),),
            )

            # A row written before directory resolution may carry only the
            # caller's spelling. Check those rows against the current tree too.
            query = "SELECT path_key, source_path, version FROM source_removals"
            if resolve is None:
                pending = await conn.execute(query + " WHERE path_key = ANY(%s)", (list(keys),))
            else:
                pending = await conn.execute(query)
            rows = await pending.fetchall()
            aliases = (
                await resolve([row[1] for row in rows]) if resolve is not None and rows else {}
            )
            for key, path, version in rows:
                if key not in keys and source_path_key(aliases[path]) not in keys:
                    continue
                if not await safe_after_removal(path, version):
                    raise SourceRemovalPending(path)
                # A crashed worker can leave a row behind. Only discount it
                # after the binding proves its delete can no longer hit us.
                await conn.execute(
                    "DELETE FROM source_removals WHERE path_key = %s AND version = %s",
                    (key, version),
                )

            async def confirm() -> None:
                # A lost session released its locks. Confirm while the write
                # holds the registration lock, so cleanup cannot slip between
                # confirmation and commit. Never reconnect here.
                await conn.execute("SELECT 1")
                if resolve is not None and await resolve(paths) != locations:
                    raise OSError("source directory changed during ingest")

            yield SourceReservation(confirm, resolve)

    async def remove_unheld_source(
        self,
        path: str,
        version: str,
        remove: Callable[[], Awaitable[None]],
        resolve: SourcePathResolver | None = None,
    ) -> None:
        # The failing ingest has released its own reservation. Wait for other
        # users before taking the registration lock, never in the reverse order.
        location = (await resolve([path]))[path] if resolve is not None else path
        key = source_path_key(location)
        keys = {source_path_key(path), key}
        async with self._retention_session() as conn:
            async with conn.transaction():
                await conn.execute(
                    "SELECT pg_advisory_lock("
                    "hashtextextended('sage.retain:' || current_schema() || ':' || key, 0)) "
                    "FROM unnest(%s::text[]) AS key",
                    (sorted(keys),),
                )
                if await self._registered_names(conn, path, resolve):
                    return
                await conn.execute(
                    "INSERT INTO source_removals (path_key, source_path, version) "
                    "VALUES (%s, %s, %s)",
                    (key, path, version),
                )
            # The marker must be committed before the external operation.
            # Its lifetime does not depend on this connection staying alive.
            await remove()
            await self._execute(
                "DELETE FROM source_removals WHERE path_key = %s AND version = %s",
                (key, version),
            )

    async def insert_document(
        self,
        doc: Document,
        *,
        processing_stage: str | None = None,
        refuse_duplicate: bool = False,
        refuse_shared_path: bool = False,
        confirm_source: SourceReservation | None = None,
    ) -> None:
        with self._query_timer.measure("insert_document"):
            try:
                async with observed_context(
                    self._pool.connection(), "graph.pool", "graph.return", "graph.return_failed"
                ) as conn:
                    async with observed_context(
                        conn.transaction(), "graph.begin", "graph.commit", "graph.rollback"
                    ):
                        if refuse_duplicate:
                            await self._refuse_held_content(conn, doc)
                        if refuse_shared_path:
                            await self._refuse_held_path(
                                conn,
                                doc.id,
                                doc.source_path,
                                doc.source_content_hash,
                                confirm_source,
                            )
                        await self._exec_insert_document(
                            conn, doc, processing_stage=processing_stage
                        )
            except pg_errors.UniqueViolation as exc:
                await self._maybe_raise_tier3_violation(exc, doc)
                raise

    async def _exec_insert_document(
        self, conn: Any, doc: Document, *, processing_stage: str | None = None
    ) -> None:
        """Issue the INSERT for a Document on ``conn`` without committing."""
        if processing_stage not in (None, "indexing", "abstraction"):
            raise ValueError("invalid processing stage")
        await conn.execute(
            """INSERT INTO documents (
                id, title, source_type, source_path, lifecycle_status,
                version_label, project, tags, authority_scope, doc_type,
                source_content_hash, stored_content_hash, adapter_version,
                created_by, created_at,
                last_modified_by, updated_at, projected_at, indexed_at,
                source_modified_at, document_date,
                semantic_abstract, pipeline_status, pipeline_error, tier3_metadata,
                adapter_config, metadata_confirmed, relocated_from, relocated_to,
                created_client, created_agent, last_modified_client, last_modified_agent,
                created_by_name, last_modified_by_name, version_token, processing_resume_stage,
                processing_coverage, media_properties
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                      %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                      %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (
                doc.id,
                doc.title,
                doc.source_type.value,
                doc.source_path,
                doc.lifecycle_status,
                doc.version_label,
                doc.project,
                Jsonb(doc.tags),
                doc.authority_scope,
                doc.doc_type,
                doc.source_content_hash,
                doc.stored_content_hash,
                doc.adapter_version,
                doc.created_by,
                doc.created_at.isoformat(),
                doc.last_modified_by,
                doc.updated_at.isoformat(),
                doc.projected_at.isoformat() if doc.projected_at else None,
                doc.indexed_at.isoformat() if doc.indexed_at else None,
                doc.source_modified_at.isoformat() if doc.source_modified_at else None,
                doc.document_date,
                doc.semantic_abstract,
                doc.pipeline_status.value,
                doc.pipeline_error,
                Jsonb(doc.tier3_metadata) if doc.tier3_metadata else None,
                Jsonb(doc.adapter_config) if doc.adapter_config else None,
                bool(doc.metadata_confirmed),
                _pointer_to_jsonb(doc.relocated_from),
                _pointer_to_jsonb(doc.relocated_to),
                doc.created_client,
                _agent_to_jsonb(doc.created_agent),
                doc.last_modified_client,
                _agent_to_jsonb(doc.last_modified_agent),
                doc.created_by_name,
                doc.last_modified_by_name,
                int(doc.version_token),
                processing_stage,
                Jsonb({"attempt": 1}) if processing_stage is not None else None,
                _media_properties_to_jsonb(doc.media_properties),
            ),
        )
        await self._sync_document_tags(conn, doc.id, doc.tags)

    async def _maybe_raise_tier3_violation(
        self,
        exc: pg_errors.UniqueViolation,
        doc: Document,
        supersedes_id: str | None = None,
    ) -> None:
        """Raise ``Tier3UniqueViolation`` if ``exc`` is a tier3 partial-unique
        violation; otherwise return and let the caller re-raise.

        Recover (doc_type, field) from the index
        name reported in ``diag.constraint_name``, then look up the existing
        holder via the same predicate the partial index uses. When
        ``supersedes_id`` is supplied, a collision against the designated
        predecessor is the supersession-lineage exception and does not raise.
        """
        index_name = exc.diag.constraint_name
        if not index_name or not index_name.startswith(TIER3_UNIQUE_INDEX_PREFIX):
            return
        if doc.doc_type is None:
            return
        prefix = f"{TIER3_UNIQUE_INDEX_PREFIX}{doc.doc_type}_"
        if not index_name.startswith(prefix):
            return  # a different doc_type's index fired
        field = index_name[len(prefix) :]
        if not _TIER3_KEY_FORMAT.fullmatch(field):
            return
        if not doc.tier3_metadata or field not in doc.tier3_metadata:
            return
        colliding_value = doc.tier3_metadata[field]
        # Same type-routing as the read path: a non-string unique key would
        # otherwise fail the holder lookup with `text = <native type>` while
        # reporting the collision it just caught.
        holder_clause, holder_params = _tier3_equality_predicate(field, colliding_value)
        row = await self._fetch_one(
            f"SELECT id FROM documents "  # noqa: S608 -- field validated by _TIER3_KEY_FORMAT
            f"WHERE doc_type = %s AND is_chain_head "
            f"AND {holder_clause} LIMIT 1",
            (doc.doc_type, *holder_params),
        )
        if row is None:
            return  # holder vanished between the failed write and the lookup
        existing_id = row["id"]
        if supersedes_id is not None and existing_id == supersedes_id:
            return
        raise Tier3UniqueViolation(
            doc_type=doc.doc_type,
            field=field,
            colliding_value=colliding_value,
            existing_document_id=existing_id,
        )

    async def _sync_document_tags(self, conn: Any, doc_id: str, tags: list[str] | None) -> None:
        """Rewrite the document_tags join rows for ``doc_id`` to match ``tags``."""
        await conn.execute("DELETE FROM document_tags WHERE document_id = %s", (doc_id,))
        if tags:
            async with conn.cursor() as cur:
                await cur.executemany(
                    "INSERT INTO document_tags (document_id, tag) VALUES (%s, %s) "
                    "ON CONFLICT DO NOTHING",
                    [(doc_id, t) for t in tags],
                )

    async def get_document(self, doc_id: str) -> Document | None:
        with self._query_timer.measure("get_document"):
            pending = pending_admission(self, doc_id)
            if pending:
                async with pending.connection.cursor(row_factory=dict_row) as cur:
                    await cur.execute("SELECT * FROM documents WHERE id = %s", (doc_id,))
                    row = await cur.fetchone()
            else:
                row = await self._fetch_one("SELECT * FROM documents WHERE id = %s", (doc_id,))
            return self._row_to_document(row) if row is not None else None

    async def update_document(
        self,
        doc_id: str,
        updates: dict,
        *,
        advance_version: bool = True,
        processing_stage: str | None = None,
        advance_processing_attempt: bool = True,
        expected_processing_attempt: int | None = None,
        expected_pipeline_status: str | None = None,
        refuse_shared_path: bool = False,
        confirm_source: SourceReservation | None = None,
    ) -> Document | None:
        if not updates and processing_stage is None:
            return await self.get_document(doc_id)
        try:
            return await self._update_document(
                doc_id,
                updates,
                advance_version=advance_version,
                processing_stage=processing_stage,
                advance_processing_attempt=advance_processing_attempt,
                expected_processing_attempt=expected_processing_attempt,
                expected_pipeline_status=expected_pipeline_status,
                refuse_shared_path=refuse_shared_path,
                confirm_source=confirm_source,
            )
        except pg_errors.UniqueViolation as exc:
            # The update rolled back, so the stored row still carries its
            # previous values; the write's own doc_type and tier3 are
            # overlaid to name the collision it attempted.
            current = await self.get_document(doc_id)
            if current is None:
                return None
            attempted = current.model_copy(
                update={k: updates[k] for k in ("doc_type", "tier3_metadata") if k in updates}
            )
            await self._maybe_raise_tier3_violation(exc, attempted)
            raise

    async def _update_document(
        self,
        doc_id: str,
        updates: dict,
        *,
        advance_version: bool,
        processing_stage: str | None,
        advance_processing_attempt: bool,
        expected_processing_attempt: int | None,
        expected_pipeline_status: str | None,
        refuse_shared_path: bool,
        confirm_source: SourceReservation | None,
    ) -> Document | None:
        """The body of ``update_document``, run in one transaction."""
        pending = (
            pending_admission(self, doc_id)
            if processing_stage == "indexing" and expected_pipeline_status is not None
            else None
        )
        async with observed_context(
            nullcontext(pending.connection) if pending else self._pool.connection(),
            "graph.pool",
            "graph.return",
            "graph.return_failed",
        ) as conn:
            async with observed_context(
                conn.transaction(), "graph.begin", "graph.commit", "graph.rollback"
            ):
                if refuse_shared_path:
                    async with conn.cursor(row_factory=dict_row) as cur:
                        await cur.execute(
                            "SELECT source_path, source_content_hash FROM documents WHERE id = %s",
                            (doc_id,),
                        )
                        row = await cur.fetchone()
                    if row is None:
                        return None
                    written = {**row, **updates}
                    await self._refuse_held_path(
                        conn,
                        doc_id,
                        written["source_path"],
                        written["source_content_hash"],
                        confirm_source,
                    )
                changed = await self._exec_update_document(
                    conn,
                    doc_id,
                    dict(updates),
                    advance_version=advance_version,
                    processing_stage=processing_stage,
                    advance_processing_attempt=advance_processing_attempt,
                    expected_processing_attempt=expected_processing_attempt,
                    expected_pipeline_status=expected_pipeline_status,
                )
                if not changed:
                    return None
                if processing_stage is not None:
                    async with conn.cursor(row_factory=dict_row) as cur:
                        await cur.execute("SELECT * FROM documents WHERE id = %s", (doc_id,))
                        row = await cur.fetchone()
                    return self._row_to_document(row) if row else None
        return await self.get_document(doc_id)

    async def _exec_update_document(
        self,
        conn: Any,
        doc_id: str,
        updates: dict,
        *,
        advance_version: bool = True,
        processing_stage: str | None = None,
        advance_processing_attempt: bool = True,
        expected_processing_attempt: int | None = None,
        expected_pipeline_status: str | None = None,
    ) -> bool:
        """Issue the UPDATE for a document on ``conn`` without committing.

        ``updates`` is a private copy the caller may mutate; collection and
        boolean fields are adapted in place to their Postgres wire forms.
        A key that is not a documents column is refused before any SQL runs,
        since the keys are interpolated into the SET clause.

        ``advance_version`` adds one to ``version_token`` in the same statement,
        so two writes that race past every lock both count. The token is only
        ever advanced this way, never set, so it is refused as an update key.
        """
        if not updates and processing_stage is None:
            return
        if processing_stage not in (None, "indexing", "abstraction"):
            raise ValueError("invalid processing stage")
        unknown = sorted(set(updates) - DOCUMENT_COLUMNS)
        if unknown:
            raise ValueError(f"not a documents column: {', '.join(unknown)}")
        if "processing_resume_stage" in updates:
            raise ValueError("processing stage uses the internal admission seam")
        if "processing_coverage" in updates:
            raise ValueError("coverage is written only through conditional publication")
        if "version_token" in updates:
            raise ValueError("version_token is advanced, never set")
        new_tags: list[str] | None = updates["tags"] if "tags" in updates else None
        if "tags" in updates:
            updates["tags"] = Jsonb(updates["tags"])
        if "tier3_metadata" in updates:
            # Wrap every update value so an empty dict round-trips as {},
            # rather than collapsing to SQL NULL as it does on insert.
            # ``None`` and ``{}`` are stored as jsonb ``null`` / ``{}`` and
            # read back as Python None / {} respectively.
            updates["tier3_metadata"] = Jsonb(updates["tier3_metadata"])
        if "adapter_config" in updates:
            # An empty config configures nothing, so it is stored as the
            # absence it means rather than as an empty object.
            config = updates["adapter_config"]
            updates["adapter_config"] = Jsonb(config) if config else None
        for pointer_field in ("relocated_from", "relocated_to"):
            if pointer_field in updates:
                updates[pointer_field] = _pointer_to_jsonb(updates[pointer_field])
        for agent_field in ("created_agent", "last_modified_agent"):
            if agent_field in updates:
                updates[agent_field] = _agent_to_jsonb(updates[agent_field])
        if "media_properties" in updates:
            updates["media_properties"] = _media_properties_to_jsonb(updates["media_properties"])
        if "metadata_confirmed" in updates:
            updates["metadata_confirmed"] = bool(updates["metadata_confirmed"])
        if "is_chain_head" in updates:
            updates["is_chain_head"] = bool(updates["is_chain_head"])

        if processing_stage is not None:
            updates["processing_resume_stage"] = processing_stage
        set_clause = ", ".join(f"{k} = %s" for k in updates)
        coverage_expression = "COALESCE(processing_coverage, '{}'::jsonb)"
        invalidate_quality = bool({"semantic_abstract", "source_content_hash"} & updates.keys())
        if invalidate_quality:
            coverage_expression = (
                f"({coverage_expression} - 'abstraction_quality' - 'served_abstraction_generation')"
            )
        advance_attempt = processing_stage is not None and advance_processing_attempt
        if advance_attempt:
            coverage_expression = (
                f"jsonb_set({coverage_expression}, '{{attempt}}', "
                "to_jsonb(COALESCE((processing_coverage->>'attempt')::bigint, 0) + 1))"
            )
        if invalidate_quality or advance_attempt:
            set_clause += f", processing_coverage = {coverage_expression}"
        if advance_version:
            set_clause += ", version_token = version_token + 1"
        values = list(updates.values())
        pending = pending_admission(self, doc_id)
        publishing = pending is not None and conn is pending.connection
        if publishing:
            if pending.proposed is None or pending.original is None:
                raise RuntimeError("missing recompute authorization")
            # Never expose a reason on its own, even between two SQL statements.
            set_clause += ", embedding_accounting = %s, abstraction_state = %s"
            values.extend(Jsonb(v) if v is not None else None for v in pending.proposed)
        values.append(doc_id)
        predicate = "id = %s"
        if publishing:
            predicate += (
                " AND embedding_accounting IS NOT DISTINCT FROM %s::jsonb"
                " AND abstraction_state IS NOT DISTINCT FROM %s::jsonb"
                " AND source_content_hash = %s"
            )
            values.extend(Jsonb(v) if v is not None else None for v in pending.original)
            values.append(pending.source_hash)
        if expected_processing_attempt is not None:
            predicate += " AND COALESCE((processing_coverage->>'attempt')::bigint, 0) = %s"
            values.append(expected_processing_attempt)
        if expected_pipeline_status is not None:
            predicate += " AND pipeline_status = %s"
            values.append(expected_pipeline_status)
        cur = await conn.execute(
            f"UPDATE documents SET {set_clause} WHERE {predicate}",  # noqa: S608 -- keys are checked against DOCUMENT_COLUMNS; values are %s params
            values,
        )
        if cur.rowcount and new_tags is not None:
            await self._sync_document_tags(conn, doc_id, new_tags)
        return bool(cur.rowcount)

    async def get_processing_stage(self, doc_id: str) -> str | None:
        row = await self._fetch_one(
            "SELECT processing_resume_stage FROM documents WHERE id = %s", (doc_id,)
        )
        return row["processing_resume_stage"] if row else None

    async def list_all_documents(self) -> list[Document]:
        with self._query_timer.measure("list_all_documents"):
            rows = await self._fetch_rows("SELECT * FROM documents")
            return [self._row_to_document(r) for r in rows]

    async def query_documents(
        self,
        filters: dict[str, object] | None = None,
        limit: int = 100,
        offset: int = 0,
        sort_by: str | None = None,
        sort_order: str | None = None,
        *,
        sort_format: TemporalFormat | None = None,
        default_exclude_failed: bool = True,
    ) -> tuple[list[Document], int]:
        with self._query_timer.measure("query_documents"):
            where_sql, params = self._build_document_where(
                filters, default_exclude_failed=default_exclude_failed
            )

            # The filter predicates are the one part of this statement built
            # from caller input, so a driver rejection here is the caller's to
            # hear about -- but not in the driver's words, which quote the
            # statement and its hint. Scoped to this method rather than the
            # shared _fetch_* helpers: the write path relies on psycopg's
            # UniqueViolation propagating out of those to detect a tier3
            # collision, and a broader wrap would swallow it.
            try:
                total_count = await self._fetch_scalar(
                    f"SELECT COUNT(*) FROM documents WHERE {where_sql}",  # noqa: S608 -- builder-trusted; values are %s
                    params,
                )
                order_sql = self._build_order_clause(sort_by, sort_order, sort_format)
                rows = await self._fetch_rows(
                    f"SELECT * FROM documents WHERE {where_sql} {order_sql} "  # noqa: S608 -- builder-trusted; values are %s
                    f"LIMIT %s OFFSET %s",
                    [*params, limit, offset],
                )
            except pg_errors.QueryCanceled:
                raise  # a timeout, not a refused query; the surfaces type it
            except pg_errors.Error as exc:
                raise StorageQueryError("query_documents", str(exc)) from exc
            return [self._row_to_document(r) for r in rows], total_count

    @staticmethod
    def _build_document_where(
        filters: dict[str, object] | None,
        *,
        default_exclude_failed: bool,
    ) -> tuple[str, list[object]]:
        """Translate a document filter dict into a WHERE clause plus params.

        Shared by ``query_documents``, ``query_document_facets`` and the boost
        helpers' cut, so every surface resolves identical filter semantics.
        Returns ``("TRUE", [])`` when nothing constrains the query. The tag
        predicate is a correlated ``EXISTS`` subquery qualified as
        ``documents.id``, so every consumer must keep the outer ``documents``
        table unaliased.
        """
        where_clauses: list[str] = []
        params: list[object] = []

        if default_exclude_failed and (not filters or "pipeline_status" not in filters):
            where_clauses.append(
                "(pipeline_status != %s OR processing_coverage->'projection'->>'scope' "
                "IN ('limited', 'complete'))"
            )
            params.append("failed")

        if filters:
            for col in (
                "doc_type",
                "project",
                "lifecycle_status",
                "pipeline_status",
                "source_type",
            ):
                if col in filters and filters[col]:
                    where_clauses.append(f"{col} = %s")
                    params.append(filters[col])
            # A rule about the column rather than a value to match, so it
            # cannot travel as an equality the way every key above does. The
            # retrieval layer's authoritative scope reads this column's
            # truthiness, and an empty string is not an authority scope there
            # -- a document carrying one must fail this predicate too, or the
            # cut it survives is spent on a row that cannot survive the gate.
            if filters.get("has_authority_scope"):
                where_clauses.append("authority_scope IS NOT NULL AND authority_scope <> %s")
                params.append("")
            # Also a rule rather than a value, and a negated one: the
            # caller names a population to drop, not one to match. The
            # same predicate the pipeline-status counts use, so a count
            # and the listing that opens it resolve identically. An
            # empty sequence is falsy here and emits nothing, which is
            # the difference between excluding nobody and matching
            # nobody -- `<> ALL` over an empty array is true for every
            # row, but a vault that declares no terminal state should
            # not be paying for a clause at all.
            if filters.get("exclude_lifecycle_statuses"):
                where_clauses.append("lifecycle_status <> ALL(%s)")
                params.append(list(filters["exclude_lifecycle_statuses"]))
            if "document_ids" in filters and filters["document_ids"]:
                placeholders = ",".join("%s" for _ in filters["document_ids"])
                where_clauses.append(f"id IN ({placeholders})")
                params.extend(filters["document_ids"])
            if "tags" in filters and filters["tags"]:
                for tag in filters["tags"]:
                    where_clauses.append(
                        "EXISTS (SELECT 1 FROM document_tags "
                        "WHERE document_id = documents.id AND tag = %s)"
                    )
                    params.append(tag)
            if "tier3_metadata" in filters and filters["tier3_metadata"]:
                tier3_metadata = filters["tier3_metadata"]
                if not isinstance(tier3_metadata, dict):
                    raise ValueError(
                        f"tier3_metadata filter must be a dict, got {type(tier3_metadata).__name__}"
                    )
                for key, value in tier3_metadata.items():
                    if not isinstance(key, str) or not _TIER3_KEY_FORMAT.fullmatch(key):
                        raise ValueError(
                            f"tier3_metadata filter key {key!r} is not safe for "
                            "SQL interpolation; keys must match [A-Za-z0-9_]+"
                        )
                    if isinstance(value, Tier3ListPredicate):
                        value = (value,)
                    if isinstance(value, tuple) and all(
                        isinstance(item, Tier3ListPredicate) for item in value
                    ):
                        for predicate in value:
                            clause, clause_params = _tier3_list_predicate(key, predicate)
                            where_clauses.append(clause)
                            params.extend(clause_params)
                        continue
                    if isinstance(value, Tier3InstantMatch):
                        clause, clause_params = _tier3_instant_predicate(key, value)
                    elif isinstance(value, Tier3RangePredicate):
                        clause, clause_params = _tier3_range_predicate(key, value)
                    else:
                        clause, clause_params = _tier3_equality_predicate(key, value)
                    where_clauses.append(clause)
                    params.extend(clause_params)

            for key, value in (filters.get("provenance") or {}).items():
                column = _PROVENANCE_FILTER_COLUMNS[key]
                if value is None:
                    where_clauses.append(f"{column} IS NULL")
                elif isinstance(value, tuple):
                    # A principal value resolved to a set of keys.
                    where_clauses.append(f"{column} = ANY(%s)")
                    params.append(list(value))
                else:
                    where_clauses.append(f"{column} = %s")
                    params.append(value)

        where_sql = " AND ".join(where_clauses) if where_clauses else "TRUE"
        return where_sql, params

    @classmethod
    def _build_order_clause(
        cls,
        sort_by: str | None,
        sort_order: str | None,
        sort_format: TemporalFormat | None = None,
    ) -> str:
        """Build a safe, total ORDER BY clause (active first, document_date desc default).

        Every branch orders on a column that admits ties -- hundreds of
        documents can share a ``document_date``, and the fallback sorts on
        ``title`` alone -- and Postgres is free to return tied rows in any
        order, and to choose a different one next time. Two things depend on it
        not doing that: ``limit``/``offset`` paging, which skips or repeats a
        row when the two queries disagree on where the page boundary falls, and
        the retrieval layer's budget hint, whose recommendation is measured on
        the premise that a lower limit returns the same rows truncated.

        ``_ORDER_TIEBREAK`` supplies what the sort columns cannot. Each branch
        contributes only its primary sort expression and every one of them
        returns through the single exit below, so a branch added later cannot
        be total-by-oversight -- which is how all three of these came to admit
        ties in the first place.
        """
        tier3_key = _tier3_sort_key(sort_by) if sort_by is not None else None
        if sort_by is None:
            primary = _SALIENCE_ORDER
        elif tier3_key is not None and sort_format is not None:
            direction = "DESC" if sort_order == "desc" else "ASC"
            moment = tier3_temporal_key_sql(f"(tier3_metadata->>'{tier3_key}')", sort_format)
            primary = f"{moment} {direction} NULLS LAST"
        elif tier3_key is not None:
            # Absent and JSON-null values sort last in both directions; the
            # rest order as jsonb, which is numeric for numbers and lexical
            # for strings.
            # A JSON null is folded into SQL NULL in the value term, so an
            # absent field and a null one tie there and fall through to the
            # id tiebreak in the same order whichever direction is asked.
            accessor = f"tier3_metadata->'{tier3_key}'"
            direction = "DESC" if sort_order == "desc" else "ASC"
            primary = (
                f"CASE WHEN {accessor} IS NULL OR {accessor} = 'null'::jsonb "
                f"THEN 1 ELSE 0 END, NULLIF({accessor}, 'null'::jsonb) {direction}"
            )
        elif sort_by not in _SORTABLE_COLUMNS:
            primary = "title"
        else:
            direction = "DESC" if sort_order == "desc" else "ASC"
            nulls_last = (
                "CASE WHEN document_date IS NULL THEN 1 ELSE 0 END, "
                if sort_by == "document_date"
                else ""
            )
            primary = f"{nulls_last}{sort_by} {direction}"
        return f"ORDER BY {primary}{_ORDER_TIEBREAK}"

    async def find_documents_by_title(self, title: str) -> list[Document]:
        with self._query_timer.measure("find_documents_by_title"):
            rows = await self._fetch_rows(
                "SELECT * FROM documents WHERE LOWER(title) = LOWER(%s)", (title,)
            )
            return [self._row_to_document(r) for r in rows]

    async def _boost_cut(
        self,
        operation: str,
        admits_sql: str,
        admits_params: list[object],
        order_sql: str,
        order_params: list[object],
        limit: int,
        filters: dict[str, object] | None,
        demoted_lifecycle_statuses: frozenset[str],
    ) -> list[Document]:
        """Rank and truncate a boost helper's match set over the eligible rows.

        The two helpers differ only in what admits a document and what ranks
        the admitted; everything else about their statements is one shape, and
        the part that had to be got right in both places is the composition
        below. The admitting predicate is parenthesised before the filters are
        conjoined to it, because ``search_metadata`` admits through a
        disjunction: ``a OR b AND f`` binds as ``a OR (b AND f)`` and would
        return every title match whatever the filter said.

        The filter clause comes from the same builder ``query_documents``
        uses, so a filter resolves identically whichever surface a caller
        reaches it through -- including the tag and tier3 predicates, which are
        subqueries rather than column comparisons and are the ones a
        hand-rolled second copy would get wrong or omit.
        """
        with self._query_timer.measure(operation):
            # ``default_exclude_failed`` is not a knob the boosts need: the
            # builder already skips its own exclusion when the filters name a
            # ``pipeline_status``, which is exactly when a boost's caller has
            # asked for failed documents.
            where_sql, where_params = self._build_document_where(
                filters, default_exclude_failed=True
            )
            # The filter predicates are the one part of this statement built
            # from caller input, so a driver rejection is the caller's to hear
            # about rather than the driver's words about a statement it did
            # not write. Scoped as it is on ``query_documents``.
            try:
                rows = await self._fetch_rows(
                    f"SELECT * FROM documents WHERE ({admits_sql}) AND ({where_sql}) "  # noqa: S608 -- builder-trusted; values are %s
                    f"ORDER BY {order_sql}{_BOOST_CUT_ORDER}{_ORDER_TIEBREAK} "
                    "LIMIT %s",
                    [
                        *admits_params,
                        *where_params,
                        *order_params,
                        sorted(demoted_lifecycle_statuses),
                        limit,
                    ],
                )
            except pg_errors.QueryCanceled:
                raise  # a timeout, not a refused query; the surfaces type it
            except pg_errors.Error as exc:
                raise StorageQueryError(operation, str(exc)) from exc
            return [self._row_to_document(r) for r in rows]

    async def search_metadata(
        self,
        query: str,
        limit: int = 20,
        filters: dict[str, object] | None = None,
        *,
        demoted_lifecycle_statuses: frozenset[str],
    ) -> list[Document]:
        """Documents whose authored metadata carries the query as a substring.

        The title and the tags admit a document; the source path does not.
        A filename is incidental to how a document arrived rather than
        something an author wrote, and derived text ranks and orients but never
        satisfies a match (CAS-ADR-049 Decision 4) -- a rule that binds every
        path into a caller's result set, not the retrieval surfaces alone. The
        source path keeps its place in the ordering, where it can only arrange
        documents an authored field has already admitted.

        Beneath those two keys the match set is unranked -- containment either
        holds or does not, so two tag matches are equally good matches -- and
        the caller truncates. ``_BOOST_CUT_ORDER`` decides which of them
        survive and ``_ORDER_TIEBREAK`` makes that decision reproducible: the
        cut takes current documents before displaced ones and newer before
        older, rather than whichever ones the scan reached first. Those keys
        sit behind the match-quality keys, not in front, so a better match
        still outranks a newer one.

        ``filters`` narrows what is ranked, not what is returned from a rank
        already taken -- so a caller constrained to a lifecycle this ordering
        sorts last still receives a full cut of the documents it can use.
        ``demoted_lifecycle_statuses`` names the states that sort last.
        """
        # The query is text to find, not a pattern to apply: a caller's own
        # '%' or '_' would otherwise be read as this operator's wildcards and
        # silently widen the result.
        pattern = f"%{escape_like(query)}%"
        return await self._boost_cut(
            "search_metadata",
            "title ILIKE %s OR tags::text ILIKE %s",
            [pattern, pattern],
            "CASE WHEN title ILIKE %s THEN 0 ELSE 1 END, "
            "CASE WHEN source_path ILIKE %s THEN 0 ELSE 1 END, ",
            [pattern, pattern],
            limit,
            filters,
            demoted_lifecycle_statuses,
        )

    async def search_abstracts(
        self,
        query: str,
        limit: int = 20,
        filters: dict[str, object] | None = None,
        *,
        demoted_lifecycle_statuses: frozenset[str],
    ) -> list[Document]:
        """Documents whose generated abstract carries the query as a substring.

        Ordered on the same grounds as the sibling above and with the same two
        terms, but with nothing ahead of them: containment in an abstract
        admits a document and says nothing about how well it matched, so there
        is no match-quality key to rank the set by first. Without the ordering
        the truncation is a slice of whatever the scan reached, which Postgres
        need not choose the same way twice.

        ``filters`` narrows the ranked set for the reason it does above.
        """
        # Escaped for the same reason the sibling above is: this result feeds
        # the abstract boost, which is another path into a caller's result set,
        # and a caller's own % or _ is text to find.
        pattern = f"%{escape_like(query)}%"
        return await self._boost_cut(
            "search_abstracts",
            "semantic_abstract ILIKE %s",
            [pattern],
            "",
            [],
            limit,
            filters,
            demoted_lifecycle_statuses,
        )

    # ------------------------------------------------------------------
    # Tier3 unique indexes (CAS-ADR-031)
    # ------------------------------------------------------------------

    async def ensure_tier3_unique_index(self, doc_type: str, field: str) -> None:
        _validate_tier3_identifier(doc_type, field)
        try:
            # Building the index scans the whole documents table, which can
            # outlast the pool's statement timeout; lift it for this
            # transaction only.
            # The build takes a SHARE lock on documents; the lock wait is
            # bounded so an open write transaction cannot stall the caller --
            # vault load among them -- indefinitely.
            self._check_open()
            async with self._pool.connection() as conn, conn.transaction():
                await conn.execute("SET LOCAL statement_timeout = 0")
                await conn.execute(f"SET LOCAL lock_timeout = '{TIER3_INDEX_LOCK_TIMEOUT}'")
                await conn.execute(tier3_unique_index_ddl_pg(doc_type, field))
        except pg_errors.UniqueViolation as exc:
            # Two processes building the same index at once: the loser fails
            # on the catalog's own name constraint, not on the data. The index
            # the winner built is the one asked for.
            if exc.diag.constraint_name == _PG_CATALOG_RELNAME_CONSTRAINT or (
                await self.tier3_unique_index_exists(doc_type, field)
            ):
                return
            raise Tier3UniqueIndexBlockedError(
                doc_type=doc_type,
                field=field,
                message=(
                    f"Cannot create tier3 UNIQUE index on "
                    f"({doc_type!r}, {field!r}): the documents table holds "
                    f"chain heads with colliding values. Resolve the "
                    f"collisions (renumber, supersede, or "
                    f"archive-and-recreate) before retrying. "
                    f"Underlying error: {exc}"
                ),
            ) from exc

    async def drop_tier3_unique_index(self, doc_type: str, field: str) -> None:
        _validate_tier3_identifier(doc_type, field)
        await self._execute(tier3_unique_index_drop_ddl_pg(doc_type, field))

    async def tier3_unique_index_exists(self, doc_type: str, field: str) -> bool:
        _validate_tier3_identifier(doc_type, field)
        name = tier3_unique_index_name(doc_type, field)
        # to_regclass resolves the unqualified name through the search_path and
        # returns NULL when no such relation exists.
        result = await self._fetch_scalar("SELECT to_regclass(%s) IS NOT NULL", (name,))
        return bool(result)

    async def drop_tier3_unique_indexes_except(self, keep: set[str]) -> list[str]:
        rows = await self._fetch_rows(
            "SELECT indexname FROM pg_indexes "
            "WHERE schemaname = current_schema() AND indexname LIKE %s",
            (TIER3_UNIQUE_INDEX_PREFIX.replace("_", r"\_") + "%",),
        )
        # The DDL names the index unquoted, so the catalog holds it as Postgres
        # folds an identifier: lowercased, then cut to NAMEDATALEN - 1 bytes.
        # Compare in that form, or a declared index would read as undeclared.
        keep = {stored_index_name(name) for name in keep}
        dropped = []
        for row in rows:
            name = row["indexname"]
            if name in keep or not _TIER3_INDEX_NAME_FORMAT.fullmatch(name):
                continue
            await self._execute(f"DROP INDEX IF EXISTS {name}")
            dropped.append(name)
        return sorted(dropped)

    async def find_chain_heads_with_tier3_value(
        self, doc_type: str, field: str
    ) -> list[tuple[object, list[str]]]:
        rows = await self._fetch_rows(_chain_heads_query(doc_type, field), (doc_type,))
        grouped: dict[object, list[str]] = {}
        for row in rows:
            grouped.setdefault(row["value"], []).append(row["id"])
        return [(v, ids) for v, ids in grouped.items()]

    # ------------------------------------------------------------------
    # Edge operations
    # ------------------------------------------------------------------

    async def list_edge_type_definitions(self) -> list[EdgeDefinition]:
        rows = await self._fetch_rows(
            "SELECT name AS edge_type, resolution_policy, origin, writable, description "
            "FROM edge_type_definitions ORDER BY name"
        )
        return [EdgeDefinition.model_validate(row) for row in rows]

    @staticmethod
    def _raise_edge_refusal(exc: pg_errors.IntegrityError, edge: Edge | StagingEdge) -> None:
        """Raise the port's own signal for a refused edge write, else ``exc``."""
        constraint = exc.diag.constraint_name
        edge_type = edge.edge_type
        endpoint = _EDGE_ENDPOINT_FOREIGN_KEYS.get(constraint or "")
        if endpoint is not None:
            raise EdgeEndpointMissing(getattr(edge, endpoint)) from exc
        if isinstance(exc, pg_errors.ForeignKeyViolation) and is_edge_type_use_violation(exc):
            raise EdgeTypeNotDefined(
                edge_type, policy_mismatch=constraint == "edges_edge_type_policy_fkey"
            ) from exc
        if isinstance(exc, pg_errors.CheckViolation) and constraint in (
            "edges_edge_type_writable",
            "staging_edges_edge_type_writable",
        ):
            raise EdgeTypeNotWritable(edge_type) from exc
        raise exc

    @staticmethod
    async def _exec_supersedes_lineage(
        conn: Any, doc_id: str, ignoring: Collection[str] = ()
    ) -> set[str]:
        """``doc_id`` and all it supersedes, without following edges in ``ignoring``."""
        rows = await conn.execute(
            _SUPERSEDES_LINEAGE_SQL, (doc_id, EdgeType.SUPERSEDES, list(ignoring))
        )
        return {row[0] for row in await rows.fetchall()}

    async def _lock_supersedes_lineage(self, conn: Any, edge: Edge) -> set[str]:
        """Lock the edge's source and every document from its target back.

        Returns the target's lineage as it stands under those locks. A request
        that would close a loop from the other side starts from one of these
        documents, so the later of the two waits here and then sees the
        earlier. The wait may have been for an edge that made the lineage
        longer. The savepoint then gives the locks back, and the longer list is
        locked from its start, so that all locks are always taken in id order.
        NO KEY leaves other edges naming these documents free.
        """
        wanted = await self._exec_supersedes_lineage(conn, edge.target_id) | {edge.source_id}
        while True:
            async with conn.transaction() as savepoint:
                await conn.execute(
                    "SELECT 1 FROM documents WHERE id = ANY(%s) ORDER BY id FOR NO KEY UPDATE",
                    (sorted(wanted),),
                )
                lineage = await self._exec_supersedes_lineage(conn, edge.target_id)
                if lineage <= wanted:
                    return lineage
                wanted |= lineage
                raise Rollback(savepoint)

    async def _keep_chain_acyclic(self, conn: Any, edge: Edge, replacing: Collection[str]) -> None:
        """Refuse a new supersedes edge whose source its target already supersedes.

        Call first in the transaction that writes the edge. An edge named in
        ``replacing`` does not cause a refusal. It is deleted here if the new
        edge would close a loop through it, and is otherwise left alone, so
        that a caller interrupted later never finds the chain cut.
        """
        if edge.source_id not in await self._lock_supersedes_lineage(conn, edge):
            return
        stored = await conn.execute(
            "SELECT 1 FROM edges WHERE source_id = %s AND target_id = %s AND edge_type = %s",
            (edge.source_id, edge.target_id, EdgeType.SUPERSEDES),
        )
        if await stored.fetchone():
            return  # It closes nothing new: the insert reports the duplicate.
        kept = await self._exec_supersedes_lineage(conn, edge.target_id, replacing)
        if edge.source_id in kept:
            raise SupersessionCycle(edge.target_id, edge.source_id)
        replaced = await conn.execute(
            "SELECT id, target_id FROM edges"
            " WHERE id = ANY(%s) AND source_id = ANY(%s) AND edge_type = %s",
            (list(replacing), list(kept), EdgeType.SUPERSEDES),
        )
        for edge_id, target_id in await replaced.fetchall():
            if edge.source_id in await self._exec_supersedes_lineage(conn, target_id):
                await conn.execute("DELETE FROM edges WHERE id = %s", (edge_id,))

    async def insert_edge(
        self,
        edge: Edge,
        on_conflict: OnConflict = "raise",
        *,
        replacing: Collection[str] = (),
    ) -> tuple[Edge, bool]:
        with self._query_timer.measure("insert_edge"):
            try:
                async with observed_context(
                    self._pool.connection(), "graph.pool", "graph.return", "graph.return_failed"
                ) as conn:
                    async with observed_context(
                        conn.transaction(), "graph.begin", "graph.commit", "graph.rollback"
                    ):
                        if edge.edge_type == EdgeType.SUPERSEDES and edge.target_id not in (
                            None,
                            edge.source_id,
                        ):
                            await self._keep_chain_acyclic(conn, edge, replacing)
                        await self._exec_insert_edge(conn, edge)
            except pg_errors.UniqueViolation as exc:
                if exc.diag.constraint_name == _EDGES_UNIQ_INDEX:
                    if on_conflict == "noop":
                        existing = await self.find_edge_by_natural_key(
                            edge.source_id, edge.target_id, edge.edge_type
                        )
                        if existing is not None:
                            return existing, False
                    raise NaturalKeyConflict(
                        edge.source_id, edge.target_id, edge.edge_type
                    ) from exc
                raise
            except pg_errors.IntegrityError as exc:
                self._raise_edge_refusal(exc, edge)
            return edge, True

    async def _exec_insert_edge(self, conn: Any, edge: Edge) -> None:
        """Issue the INSERT for an edge on ``conn`` without committing.

        A ``supersedes`` edge also clears its target's chain-head flag, through
        a trigger. The target's row is locked before the edge is written, so
        every writer of a supersession takes the two in the same order.
        """
        if edge.edge_type == EdgeType.SUPERSEDES and edge.target_id is not None:
            # NO KEY, the strength of the trigger's own UPDATE: a plain FOR
            # UPDATE would hold up every other edge naming this document.
            await conn.execute(
                "SELECT 1 FROM documents WHERE id = %s FOR NO KEY UPDATE", (edge.target_id,)
            )
        await conn.execute(
            """INSERT INTO edges (
                id, source_id, target_id, edge_type, resolution_policy,
                source_valid_from_version, target_valid_from_version,
                valid_until_version, retracted_edge_id,
                created_at, notes, rationale, rationale_kind,
                synced_from_version, synced_from_content_hash,
                created_by, created_client, created_agent, created_by_name
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s)""",
            (
                edge.id,
                edge.source_id,
                edge.target_id,
                edge.edge_type,
                edge.resolution_policy.value if edge.resolution_policy else None,
                edge.source_valid_from_version,
                edge.target_valid_from_version,
                edge.valid_until_version,
                edge.retracted_edge_id,
                edge.created_at.isoformat(),
                edge.notes,
                edge.rationale,
                edge.rationale_kind.value,
                edge.synced_from_version,
                edge.synced_from_content_hash,
                edge.created_by,
                edge.created_client,
                _agent_to_jsonb(edge.created_agent),
                edge.created_by_name,
            ),
        )

    async def find_edge_by_natural_key(
        self, source_id: str, target_id: str | None, edge_type: str
    ) -> Edge | None:
        if target_id is None:
            row = await self._fetch_one(
                "SELECT * FROM edges "
                "WHERE source_id = %s AND target_id IS NULL AND edge_type = %s LIMIT 1",
                (source_id, edge_type),
            )
        else:
            row = await self._fetch_one(
                "SELECT * FROM edges "
                "WHERE source_id = %s AND target_id = %s AND edge_type = %s LIMIT 1",
                (source_id, target_id, edge_type),
            )
        return self._row_to_edge(row) if row else None

    # --- Compound atomic operations ---

    @staticmethod
    def _check_supersede_endpoints(edge: Edge) -> None:
        if edge.source_id == edge.target_id:
            raise ValueError(
                f"supersedes edge endpoints must be different documents: {edge.source_id}"
            )

    async def supersede_atomic(
        self,
        predecessor_id: str,
        predecessor_updates: dict,
        edge: Edge,
        *,
        replacing: Collection[str] = (),
    ) -> Document | None:
        self._check_supersede_endpoints(edge)
        updates_with_chain_head = {**predecessor_updates, "is_chain_head": False}
        try:
            async with observed_context(
                self._pool.connection(), "graph.pool", "graph.return", "graph.return_failed"
            ) as conn:
                async with observed_context(
                    conn.transaction(), "graph.begin", "graph.commit", "graph.rollback"
                ):
                    await self._keep_chain_acyclic(conn, edge, replacing)
                    await self._exec_update_document(conn, predecessor_id, updates_with_chain_head)
                    await self._exec_insert_edge(conn, edge)
        except pg_errors.UniqueViolation as exc:
            if exc.diag.constraint_name == _EDGES_UNIQ_INDEX:
                raise NaturalKeyConflict(edge.source_id, edge.target_id, edge.edge_type) from exc
            raise
        except pg_errors.IntegrityError as exc:
            self._raise_edge_refusal(exc, edge)
        return await self.get_document(predecessor_id)

    async def insert_with_supersede_atomic(
        self,
        new_doc: Document,
        predecessor_id: str,
        predecessor_updates: dict,
        edge: Edge,
        *,
        processing_stage: str | None = None,
        refuse_duplicate: bool = False,
        refuse_shared_path: bool = False,
        confirm_source: SourceReservation | None = None,
    ) -> tuple[Document, Document]:
        self._check_supersede_endpoints(edge)
        updates_with_chain_head = {**predecessor_updates, "is_chain_head": False}
        try:
            async with observed_context(
                self._pool.connection(), "graph.pool", "graph.return", "graph.return_failed"
            ) as conn:
                async with observed_context(
                    conn.transaction(), "graph.begin", "graph.commit", "graph.rollback"
                ):
                    # Ahead of the predecessor's row: the content and path locks
                    # always precede a row lock, in that order, and nothing that
                    # holds a row lock takes one, so they cannot close a ring of
                    # waiters.
                    if refuse_duplicate:
                        await self._refuse_held_content(conn, new_doc)
                    if refuse_shared_path:
                        await self._refuse_held_path(
                            conn,
                            new_doc.id,
                            new_doc.source_path,
                            new_doc.source_content_hash,
                            confirm_source,
                        )
                    await self._exec_update_document(conn, predecessor_id, updates_with_chain_head)
                    await self._exec_insert_document(
                        conn, new_doc, processing_stage=processing_stage
                    )
                    await self._exec_insert_edge(conn, edge)
                    # Return this admission's committed state, including edge
                    # effects, rather than hydrating a later owner's fence.
                    async with conn.cursor(row_factory=dict_row) as cur:
                        await cur.execute("SELECT * FROM documents WHERE id = %s", (new_doc.id,))
                        inserted = self._row_to_document(await cur.fetchone())
                        await cur.execute(
                            "SELECT * FROM documents WHERE id = %s", (predecessor_id,)
                        )
                        updated_pred = self._row_to_document(await cur.fetchone())
        except pg_errors.UniqueViolation as exc:
            await self._maybe_raise_tier3_violation(exc, new_doc, supersedes_id=predecessor_id)
            if exc.diag.constraint_name == _EDGES_UNIQ_INDEX:
                raise NaturalKeyConflict(edge.source_id, edge.target_id, edge.edge_type) from exc
            raise
        except pg_errors.IntegrityError as exc:
            self._raise_edge_refusal(exc, edge)
        return inserted, updated_pred

    async def get_edges_by_source(self, source_id: str, edge_type: str | None = None) -> list[Edge]:
        with self._query_timer.measure("get_edges_by_source"):
            if edge_type:
                rows = await self._fetch_rows(
                    "SELECT * FROM edges WHERE source_id = %s AND edge_type = %s",
                    (source_id, edge_type),
                )
            else:
                rows = await self._fetch_rows(
                    "SELECT * FROM edges WHERE source_id = %s", (source_id,)
                )
            return [self._row_to_edge(r) for r in rows]

    async def get_edges_by_target(self, target_id: str, edge_type: str | None = None) -> list[Edge]:
        with self._query_timer.measure("get_edges_by_target"):
            if edge_type:
                rows = await self._fetch_rows(
                    "SELECT * FROM edges WHERE target_id = %s AND edge_type = %s",
                    (target_id, edge_type),
                )
            else:
                rows = await self._fetch_rows(
                    "SELECT * FROM edges WHERE target_id = %s", (target_id,)
                )
            return [self._row_to_edge(r) for r in rows]

    async def query_edges(
        self,
        *,
        filters: dict[str, object] | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[EdgeQueryRow], int]:
        """Filtered, paginated edge enumeration with retraction state.

        Ordered by ``created_at`` descending, ties broken by edge id: the same
        total-order requirement ``_ORDER_TIEBREAK`` serves on the document
        query, for the same reason. Edges are written a transaction at a time
        and share a ``created_at`` freely, so without the tiebreak a caller
        paging this surface could skip an edge or receive one twice.

        The retraction pick below takes the same tiebreak on the same grounds.
        Nothing stops an edge being retracted twice -- a ``retracts`` edge
        carries a null target, so the natural-key index does not fire across
        two of them -- and the window reports whichever the row number ranks
        first. Ranking on ``created_at`` alone would let two retractions
        written together report either one, on different calls.
        """
        with self._query_timer.measure("query_edges"):
            where_clauses: list[str] = []
            params: list[object] = []
            if filters:
                for col in ("source_id", "target_id", "edge_type"):
                    if col in filters and filters[col]:
                        where_clauses.append(f"e.{col} = %s")
                        params.append(filters[col])
            where_sql = " AND ".join(where_clauses) if where_clauses else "TRUE"

            total_count = await self._fetch_scalar(
                f"SELECT COUNT(*) FROM edges e WHERE {where_sql}",  # noqa: S608 -- builder-trusted; values are %s
                params,
            )
            sql = f"""
                SELECT
                    e.*,
                    r.id AS retracted_by_edge_id,
                    r.created_at AS retracted_at_iso
                FROM edges e
                LEFT JOIN (
                    SELECT
                        retracted_edge_id,
                        id,
                        created_at,
                        ROW_NUMBER() OVER (
                            PARTITION BY retracted_edge_id
                            ORDER BY created_at ASC, id ASC
                        ) AS rn
                    FROM edges
                    WHERE edge_type = 'retracts'
                      AND retracted_edge_id IS NOT NULL
                ) r ON r.retracted_edge_id = e.id AND r.rn = 1
                WHERE {where_sql}
                ORDER BY e.created_at DESC, e.id ASC
                LIMIT %s OFFSET %s
            """  # noqa: S608 -- builder-trusted; values are %s
            rows = await self._fetch_rows(sql, [*params, limit, offset])

            result: list[EdgeQueryRow] = []
            for row in rows:
                edge = self._row_to_edge(row)
                retracted_at_iso = row["retracted_at_iso"]
                result.append(
                    EdgeQueryRow(
                        edge=edge,
                        retracted_at=(
                            datetime.fromisoformat(retracted_at_iso) if retracted_at_iso else None
                        ),
                        retracted_by_edge_id=row["retracted_by_edge_id"],
                    )
                )
            return result, total_count

    async def get_supersedes_lineage(self, doc_id: str) -> list[str]:
        with self._query_timer.measure("get_supersedes_lineage"):
            self._check_open()
            exists = await self._fetch_scalar("SELECT 1 FROM documents WHERE id = %s", (doc_id,))
            if exists is None:
                return []
            rows = await self._fetch_rows(
                _SUPERSEDES_LINEAGE_SQL, (doc_id, EdgeType.SUPERSEDES, [])
            )
            return [r["doc_id"] for r in rows]

    async def has_supersedes_successor(self, doc_id: str) -> bool:
        with self._query_timer.measure("has_supersedes_successor"):
            row = await self._fetch_scalar(
                "SELECT 1 FROM edges WHERE edge_type = %s AND target_id = %s LIMIT 1",
                (EdgeType.SUPERSEDES, doc_id),
            )
            return row is not None

    async def has_supersedes_predecessor(self, doc_id: str) -> bool:
        with self._query_timer.measure("has_supersedes_predecessor"):
            row = await self._fetch_scalar(
                "SELECT 1 FROM edges WHERE edge_type = %s AND source_id = %s LIMIT 1",
                (EdgeType.SUPERSEDES, doc_id),
            )
            return row is not None

    async def find_tombstone_candidates(self, lineage_ids: list[str]) -> list[str]:
        with self._query_timer.measure("find_tombstone_candidates"):
            if not lineage_ids:
                return []
            placeholders = ",".join("%s" for _ in lineage_ids)
            rows = await self._fetch_rows(
                f"SELECT id FROM edges "  # noqa: S608 -- ResolutionPolicy.NONE is an enum constant; ids are %s
                f"WHERE valid_until_version IS NULL "
                f"AND (resolution_policy IS NULL "
                f"     OR resolution_policy != '{ResolutionPolicy.NONE.value}') "
                f"AND (source_id IN ({placeholders}) OR target_id IN ({placeholders}))",
                [*lineage_ids, *lineage_ids],
            )
            return [row["id"] for row in rows]

    async def merge_atomic(
        self,
        merged_from_edge: Edge,
        tombstone_edge_ids: list[str],
        tombstone_version: str,
    ) -> None:
        with self._query_timer.measure("merge_atomic"):
            try:
                async with observed_context(
                    self._pool.connection(), "graph.pool", "graph.return", "graph.return_failed"
                ) as conn:
                    async with observed_context(
                        conn.transaction(), "graph.begin", "graph.commit", "graph.rollback"
                    ):
                        await self._exec_insert_edge(conn, merged_from_edge)
                        if tombstone_edge_ids:
                            placeholders = ",".join("%s" for _ in tombstone_edge_ids)
                            await conn.execute(
                                f"UPDATE edges SET valid_until_version = %s "  # noqa: S608 -- ids are %s
                                f"WHERE id IN ({placeholders})",
                                [tombstone_version, *tombstone_edge_ids],
                            )
            except pg_errors.UniqueViolation as exc:
                if exc.diag.constraint_name == _EDGES_UNIQ_INDEX:
                    raise NaturalKeyConflict(
                        merged_from_edge.source_id,
                        merged_from_edge.target_id,
                        merged_from_edge.edge_type,
                    ) from exc
                raise
            except pg_errors.IntegrityError as exc:
                self._raise_edge_refusal(exc, merged_from_edge)

    async def read_link_context(
        self, request: LinkRequest, policy: ResolutionPolicy
    ) -> LinkReadContext:
        with self._query_timer.measure("read_link_context"):
            source_exists = (
                await self._fetch_scalar(
                    "SELECT 1 FROM documents WHERE id = %s", (request.source_id,)
                )
            ) is not None

            if request.target_id is None:
                target_exists = True
            else:
                target_exists = (
                    await self._fetch_scalar(
                        "SELECT 1 FROM documents WHERE id = %s", (request.target_id,)
                    )
                ) is not None

            retracted_edge: Edge | None = None
            if request.edge_type == EdgeType.RETRACTS and request.retracted_edge_id is not None:
                row = await self._fetch_one(
                    "SELECT * FROM edges WHERE id = %s", (request.retracted_edge_id,)
                )
                if row is not None:
                    retracted_edge = self._row_to_edge(row)

            source_anchor_exists = True
            if request.source_valid_from_version is not None:
                source_anchor_exists = (
                    await self._fetch_scalar(
                        "SELECT 1 FROM documents WHERE id = %s",
                        (request.source_valid_from_version,),
                    )
                ) is not None

            target_anchor_exists = True
            if request.target_valid_from_version is not None:
                target_anchor_exists = (
                    await self._fetch_scalar(
                        "SELECT 1 FROM documents WHERE id = %s",
                        (request.target_valid_from_version,),
                    )
                ) is not None

            source_lineage: frozenset[str] = frozenset()
            if source_exists and request.source_valid_from_version is not None:
                source_lineage = frozenset(await self.get_supersedes_lineage(request.source_id))

            target_lineage: frozenset[str] = frozenset()
            need_target_lineage = False
            if (
                policy in (ResolutionPolicy.TRANSITIVE_TARGET, ResolutionPolicy.TRANSITIVE_BOTH)
                and request.target_valid_from_version is not None
                and request.target_id is not None
            ):
                need_target_lineage = True
            if request.edge_type == EdgeType.MERGED_FROM and request.target_id is not None:
                need_target_lineage = True
            if need_target_lineage and target_exists:
                target_lineage = frozenset(await self.get_supersedes_lineage(request.target_id))

            has_sup_predecessor = False
            has_sup_successor = False
            tombstone_candidates: tuple[str, ...] = ()
            if request.edge_type == EdgeType.MERGED_FROM:
                has_sup_predecessor = (
                    await self._fetch_scalar(
                        "SELECT 1 FROM edges WHERE edge_type = %s AND source_id = %s LIMIT 1",
                        (EdgeType.SUPERSEDES, request.source_id),
                    )
                ) is not None
                if request.target_id is not None:
                    has_sup_successor = (
                        await self._fetch_scalar(
                            "SELECT 1 FROM edges WHERE edge_type = %s AND target_id = %s LIMIT 1",
                            (EdgeType.SUPERSEDES, request.target_id),
                        )
                    ) is not None
                if target_lineage:
                    tombstone_candidates = tuple(
                        await self.find_tombstone_candidates(list(target_lineage))
                    )

            return LinkReadContext(
                source_exists=source_exists,
                target_exists=target_exists,
                retracted_edge=retracted_edge,
                source_lineage=source_lineage,
                target_lineage=target_lineage,
                source_anchor_exists=source_anchor_exists,
                target_anchor_exists=target_anchor_exists,
                has_sup_predecessor=has_sup_predecessor,
                has_sup_successor=has_sup_successor,
                tombstone_candidates=tombstone_candidates,
            )

    async def get_retracts_for_edges(self, edge_ids: list[str]) -> dict[str, list[Edge]]:
        with self._query_timer.measure("get_retracts_for_edges"):
            if not edge_ids:
                return {}
            placeholders = ",".join("%s" for _ in edge_ids)
            rows = await self._fetch_rows(
                f"SELECT * FROM edges "  # noqa: S608 -- ids are %s
                f"WHERE edge_type = %s AND retracted_edge_id IN ({placeholders})",
                [EdgeType.RETRACTS, *edge_ids],
            )
            grouped: dict[str, list[Edge]] = {}
            for row in rows:
                edge = self._row_to_edge(row)
                grouped.setdefault(edge.retracted_edge_id, []).append(edge)
            return grouped

    async def get_edge(self, edge_id: str) -> Edge | None:
        with self._query_timer.measure("get_edge"):
            row = await self._fetch_one("SELECT * FROM edges WHERE id = %s", (edge_id,))
            return self._row_to_edge(row) if row else None

    async def delete_edge(self, edge_id: str) -> bool:
        rowcount = await self._execute("DELETE FROM edges WHERE id = %s", (edge_id,))
        return rowcount > 0

    async def find_documents_by_hashes(
        self, hashes: list[str], *, prefer_lifecycle_statuses: frozenset[str]
    ) -> dict[str, str]:
        with self._query_timer.measure("find_documents_by_hashes"):
            if not hashes:
                return {}
            # DISTINCT ON collapses the several-documents-one-hash case to a
            # single representative row, and the ORDER BY says which one, so
            # the answer does not depend on scan order. The preference is a
            # rank and not a predicate: a hash carried only by retired
            # documents still answers, with the lowest id among them.
            #
            # COLLATE "C" orders ids by byte value. Without it the tie-break
            # runs under the server's locale, which orders punctuation
            # differently from a byte comparison -- so the answer would depend
            # on where the database happens to run, and would disagree with
            # the in-memory binding, which compares ids as Python strings.
            #
            # Either digest answers: bytes downloaded from a binding that
            # rewrites its copy at rest hash to the stored digest, not the
            # delivered one (CAS-ADR-043). The two arms are a UNION rather
            # than one OR'd join so each keeps its own index. Within the
            # lifecycle rank a delivered-digest match outranks a stored one,
            # naming the document the bytes were delivered as.
            lifecycle_rank = (
                "CASE WHEN m.lifecycle_status = ANY(%s) THEN 0 ELSE 1 END, "
                if prefer_lifecycle_statuses
                else ""
            )
            # An empty preference is a real choice -- no preference -- and
            # not a clause to pay for, on the same reasoning as an empty
            # exclude_lifecycle_statuses above.
            sql = (
                "SELECT DISTINCT ON (m.hash) m.hash, m.id FROM ("  # noqa: S608 -- the only interpolation is a constant CASE fragment; values are %s
                "SELECT source_content_hash AS hash, id, lifecycle_status, 0 AS match_rank "
                "FROM documents WHERE source_content_hash = ANY(%s) "
                "UNION ALL "
                "SELECT stored_content_hash AS hash, id, lifecycle_status, 1 AS match_rank "
                "FROM documents WHERE stored_content_hash = ANY(%s)"
                ") AS m "
                f'ORDER BY m.hash, {lifecycle_rank}m.match_rank, m.id COLLATE "C"'
            )
            params: list[object] = [hashes, hashes]
            if prefer_lifecycle_statuses:
                params.append(sorted(prefer_lifecycle_statuses))
            rows = await self._fetch_rows(sql, params)
            return {row["hash"]: row["id"] for row in rows}

    async def find_documents_by_source_paths(self, source_paths: list[str]) -> dict[str, str]:
        with self._query_timer.measure("find_documents_by_source_paths"):
            if not source_paths:
                return {}
            # DISTINCT ON collapses the several-documents-one-path case to a
            # single representative row, and the id tie-break makes which one
            # deterministic rather than dependent on scan order. COLLATE "C"
            # orders by byte value, so the tie-break does not depend on the
            # server's locale -- see find_documents_by_hashes above.
            rows = await self._fetch_rows(
                "SELECT DISTINCT ON (source_path) source_path, source_content_hash "
                "FROM documents WHERE source_path = ANY(%s) "
                'ORDER BY source_path, id COLLATE "C"',
                (source_paths,),
            )
            return {row["source_path"]: row["source_content_hash"] for row in rows}

    async def find_document_ids_by_source_paths(
        self, source_paths: list[str]
    ) -> dict[str, list[str]]:
        with self._query_timer.measure("find_document_ids_by_source_paths"):
            if not source_paths:
                return {}
            # No DISTINCT ON here, unlike the method above: every id carrying a
            # path is the answer, and the id ordering makes the list stable.
            # COLLATE "C" for the same reason the two methods above carry it.
            rows = await self._fetch_rows(
                "SELECT id, source_path FROM documents WHERE source_path = ANY(%s) "
                'ORDER BY source_path, id COLLATE "C"',
                (source_paths,),
            )
            found: dict[str, list[str]] = {}
            for row in rows:
                found.setdefault(row["source_path"], []).append(row["id"])
            return found

    @staticmethod
    def _path_holders_query(source_paths: Collection[str]) -> tuple[str, dict[str, object]]:
        """Select every record that may share a key with one of ``source_paths``.

        A superset, which ``_group_path_holders`` narrows. An ASCII path in plain
        form has its key as its lowercase form; any other record is offered.
        """
        return (
            "SELECT id, source_path, source_content_hash, stored_content_hash FROM documents "
            "WHERE lower(source_path) = ANY(%(keys)s) OR source_path ~ %(other_form)s "
            "OR octet_length(source_path) <> char_length(source_path) "
            'ORDER BY id COLLATE "C"',
            {
                "keys": [source_path_key(path) for path in source_paths],
                "other_form": NON_CANONICAL_SOURCE_PATH_PATTERN,
            },
        )

    @staticmethod
    def _group_path_holders(
        source_paths: Collection[str], rows: Sequence[Mapping[str, Any]]
    ) -> dict[str, list[SourcePathHolder]]:
        wanted = {source_path_key(path) for path in source_paths}
        found: dict[str, list[SourcePathHolder]] = {}
        for row in rows:
            if (key := source_path_key(row["source_path"])) in wanted:
                found.setdefault(key, []).append(
                    SourcePathHolder(
                        row["id"], row["source_content_hash"], row["stored_content_hash"]
                    )
                )
        return found

    async def _local_path_holders(
        self, conn: Any, source_paths: Collection[str], resolve: SourcePathResolver
    ) -> dict[str, list[SourcePathHolder]]:
        # Directory aliases cannot change the final name. Offer candidates
        # with the same leaf, plus noncanonical and non-ASCII rows where SQL
        # lower() alone might miss a spelling.
        leaves = {source_path_key(PurePosixPath(path).name) for path in source_paths}
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT id, source_path, source_content_hash, stored_content_hash FROM documents "
                "WHERE lower(regexp_replace(source_path, '^.*/', '')) = ANY(%s) "
                "OR source_path ~ %s OR octet_length(source_path) <> char_length(source_path) "
                'ORDER BY id COLLATE "C"',
                (list(leaves), NON_CANONICAL_SOURCE_PATH_PATTERN),
            )
            rows = await cur.fetchall()
        locations = await resolve([*source_paths, *(row["source_path"] for row in rows)])
        wanted: dict[str, set[str]] = {}
        for path in source_paths:
            wanted.setdefault(source_path_key(locations[path]), set()).add(source_path_key(path))
        found: dict[str, list[SourcePathHolder]] = {}
        for row in rows:
            key = source_path_key(locations[row["source_path"]])
            for name in wanted.get(key, ()):
                found.setdefault(name, []).append(
                    SourcePathHolder(
                        row["id"], row["source_content_hash"], row["stored_content_hash"]
                    )
                )
        return found

    async def find_source_path_holders(
        self,
        source_paths: Collection[str],
        resolve: SourcePathResolver | None = None,
    ) -> dict[str, list[SourcePathHolder]]:
        with self._query_timer.measure("find_source_path_holders"):
            if not source_paths:
                return {}
            if resolve is not None:
                async with self._pool.connection() as conn:
                    return await self._local_path_holders(conn, source_paths, resolve)
            rows = await self._fetch_rows(*self._path_holders_query(source_paths))
            return self._group_path_holders(source_paths, rows)

    async def list_non_canonical_source_paths(self) -> dict[str, str]:
        with self._query_timer.measure("list_non_canonical_source_paths"):
            # Passed as a parameter rather than embedded, so the one pattern the
            # port defines is the one the database matches on.
            rows = await self._fetch_rows(
                "SELECT id, source_path FROM documents WHERE source_path ~ %s",
                (NON_CANONICAL_SOURCE_PATH_PATTERN,),
            )
            return {row["id"]: row["source_path"] for row in rows}

    async def record_retained_package(self, document_id: str, entry: dict) -> bool:
        return bool(
            await self._execute(
                "UPDATE documents SET retained_package = %s WHERE id = %s "
                "AND COALESCE(stored_content_hash, source_content_hash) = %s",
                (Jsonb(entry), document_id, entry["stored_hash"]),
            )
        )

    async def retained_package(self, document_id: str) -> dict | None:
        rows = await self._fetch_rows(
            "SELECT retained_package FROM documents WHERE id = %s", (document_id,)
        )
        return rows[0]["retained_package"] if rows else None

    async def record_reprojection_skip(
        self, document_id: str, adapter_version: str | None, reason: str
    ) -> None:
        with self._query_timer.measure("record_reprojection_skip"):
            await self._execute(
                "UPDATE documents SET reprojection_skipped = %s WHERE id = %s",
                (Jsonb({"adapter_version": adapter_version, "reason": reason}), document_id),
            )

    async def reprojection_skips(self) -> dict[str, str | None]:
        with self._query_timer.measure("reprojection_skips"):
            rows = await self._fetch_rows(
                "SELECT id, reprojection_skipped->>'adapter_version' AS adapter_version "
                "FROM documents WHERE reprojection_skipped IS NOT NULL"
            )
            return {row["id"]: row["adapter_version"] for row in rows}

    async def record_passage_division_examined(self, document_id: str, mark: str) -> None:
        with self._query_timer.measure("record_passage_division_examined"):
            await self._execute(
                "UPDATE documents SET passage_division_examined = %s WHERE id = %s",
                (mark, document_id),
            )

    async def passage_division_examined(self) -> dict[str, str]:
        with self._query_timer.measure("passage_division_examined"):
            rows = await self._fetch_rows(
                "SELECT id, passage_division_examined FROM documents "
                "WHERE passage_division_examined IS NOT NULL"
            )
            return {row["id"]: row["passage_division_examined"] for row in rows}

    async def clear_reprojection_skip(self, document_id: str) -> None:
        with self._query_timer.measure("clear_reprojection_skip"):
            await self._execute(
                "UPDATE documents SET reprojection_skipped = NULL WHERE id = %s",
                (document_id,),
            )

    async def remove_document(self, document_id: str) -> None:
        with self._query_timer.measure("remove_document"):
            async with observed_context(
                self._pool.connection(), "graph.pool", "graph.return", "graph.return_failed"
            ) as conn:
                async with observed_context(
                    conn.transaction(), "graph.begin", "graph.commit", "graph.rollback"
                ):
                    # The documents row is locked before any dependent row, as an
                    # update of the document locks it. FOR UPDATE also waits for
                    # an uncommitted edge naming the document, whose foreign key
                    # holds the row, so the deletes below see that edge.
                    await conn.execute(
                        "SELECT 1 FROM documents WHERE id = %s FOR UPDATE", (document_id,)
                    )
                    # Edges and staging edges reference documents with no ON
                    # DELETE CASCADE, so they must go before the documents row
                    # or the delete is FK-blocked. document_tags cascades, but
                    # is cleared explicitly for parity and independence from the
                    # cascade. All in one transaction: a single coordinated
                    # graph-store removal (CAS-ADR-042 weakest-binding).
                    await conn.execute(
                        "DELETE FROM document_tags WHERE document_id = %s", (document_id,)
                    )
                    await conn.execute(
                        "DELETE FROM edges WHERE source_id = %s OR target_id = %s",
                        (document_id, document_id),
                    )
                    await conn.execute(
                        "DELETE FROM staging_edges WHERE source_id = %s OR target_id = %s",
                        (document_id, document_id),
                    )
                    await conn.execute("DELETE FROM documents WHERE id = %s", (document_id,))

    async def find_documents_ingested_between(
        self, since: datetime, until: datetime | None = None
    ) -> list[Document]:
        with self._query_timer.measure("find_documents_ingested_between"):
            # created_at is stored as ISO-8601 text but compared as an instant.
            # Text order depends on the bound's own offset and, under a locale
            # collation, on whether either side has a fraction of a second.
            rows = await self._fetch_rows(
                "SELECT * FROM documents WHERE created_at::timestamptz >= %s "  # noqa: S608 -- module constant; values are %s
                "AND (%s::timestamptz IS NULL OR created_at::timestamptz < %s) "
                f"ORDER BY created_at::timestamptz{_ORDER_TIEBREAK}",
                (since, until, until),
            )
            return [self._row_to_document(r) for r in rows]

    # ------------------------------------------------------------------
    # Staging edge operations
    # ------------------------------------------------------------------

    async def list_staging_edges(self) -> list[StagingEdge]:
        with self._query_timer.measure("list_staging_edges"):
            rows = await self._fetch_rows(
                f"SELECT * FROM staging_edges ORDER BY created_at{_ORDER_TIEBREAK}"  # noqa: S608 -- module constant; no values
            )
            return [self._row_to_staging_edge(r) for r in rows]

    async def get_staging_edge(self, edge_id: str) -> StagingEdge | None:
        with self._query_timer.measure("get_staging_edge"):
            row = await self._fetch_one("SELECT * FROM staging_edges WHERE id = %s", (edge_id,))
            return self._row_to_staging_edge(row) if row else None

    async def insert_staging_edge(
        self, edge: StagingEdge, on_conflict: OnConflict = "raise"
    ) -> tuple[StagingEdge, bool]:
        with self._query_timer.measure("insert_staging_edge"):
            try:
                async with observed_context(
                    self._pool.connection(), "graph.pool", "graph.return", "graph.return_failed"
                ) as conn:
                    async with observed_context(
                        conn.transaction(), "graph.begin", "graph.commit", "graph.rollback"
                    ):
                        await conn.execute(
                            """INSERT INTO staging_edges
                            (id, source_id, target_id, edge_type, inference_evidence,
                             confidence_tier, created_at)
                            VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                            (
                                edge.id,
                                edge.source_id,
                                edge.target_id,
                                edge.edge_type,
                                edge.inference_evidence,
                                edge.confidence_tier,
                                edge.created_at.isoformat(),
                            ),
                        )
            except pg_errors.UniqueViolation as exc:
                if exc.diag.constraint_name == _STAGING_EDGES_UNIQ_INDEX:
                    if on_conflict == "noop":
                        existing = await self._find_staging_edge_by_natural_key(
                            edge.source_id, edge.target_id, edge.edge_type
                        )
                        if existing is not None:
                            return existing, False
                    raise NaturalKeyConflict(
                        edge.source_id, edge.target_id, edge.edge_type
                    ) from exc
                raise
            except pg_errors.IntegrityError as exc:
                self._raise_edge_refusal(exc, edge)
            return edge, True

    async def _find_staging_edge_by_natural_key(
        self, source_id: str, target_id: str, edge_type: str
    ) -> StagingEdge | None:
        row = await self._fetch_one(
            "SELECT * FROM staging_edges "
            "WHERE source_id = %s AND target_id = %s AND edge_type = %s LIMIT 1",
            (source_id, target_id, edge_type),
        )
        return self._row_to_staging_edge(row) if row else None

    async def delete_staging_edge(self, edge_id: str) -> bool:
        rowcount = await self._execute("DELETE FROM staging_edges WHERE id = %s", (edge_id,))
        return rowcount > 0

    async def count_staging_edges(self) -> int:
        with self._query_timer.measure("count_staging_edges"):
            return await self._fetch_scalar("SELECT COUNT(*) FROM staging_edges")

    # ------------------------------------------------------------------
    # Statistics
    # ------------------------------------------------------------------

    async def query_document_facets(
        self,
        filters: dict[str, object] | None = None,
        *,
        fields: Sequence[str] | None = None,
        value_limit: int | None = None,
        tier3_fields: Sequence[Tier3FacetSpec] = (),
    ) -> tuple[dict[str, FacetFieldCounts], int]:
        with self._query_timer.measure("query_document_facets"):
            # Facets are an enumeration surface: no default failed-pipeline
            # exclusion, matching catalog document enumeration.
            where_sql, params = self._build_document_where(filters, default_exclude_failed=False)

            # Same containment as query_documents: the caller-built filter
            # predicates are what can make the backend refuse, and the
            # driver's wording is not the caller's to receive.
            try:
                facets, total = await self._collect_document_facets(
                    where_sql, params, fields, value_limit
                )
                for spec in tier3_fields:
                    facets[spec.name] = await self._collect_tier3_facet(
                        where_sql, params, spec, value_limit
                    )
                return facets, total
            except pg_errors.QueryCanceled:
                raise  # a timeout, not a refused query; the surfaces type it
            except pg_errors.Error as exc:
                raise StorageQueryError("query_document_facets", str(exc)) from exc

    async def _collect_document_facets(
        self,
        where_sql: str,
        params: list[object],
        fields: Sequence[str] | None,
        value_limit: int | None,
    ) -> tuple[dict[str, FacetFieldCounts], int]:
        """Run the per-field facet counts and the total for one WHERE clause.

        Each per-field aggregation is wrapped as a subquery so a single
        ``COUNT(*) OVER ()`` yields the true distinct-value total: the
        window is computed over every group before the outer ``ORDER BY``
        and ``LIMIT`` apply, so the total is cap-independent. ``LIMIT
        NULL`` is Postgres for "no limit", so one statement shape serves
        the capped and uncapped calls.
        """
        requested = (
            DOCUMENT_FACET_FIELDS
            if fields is None
            else tuple(f for f in ALL_FACET_FIELDS if f in set(fields))
        )
        facets: dict[str, FacetFieldCounts] = {}
        for field in requested:
            if field == "tags":
                # The tag filter predicate inside ``where_sql`` is a
                # correlated EXISTS subquery qualified as
                # ``documents.id``; the ``documents`` table inside this
                # subquery must stay unaliased for that correlation to
                # resolve. The join against ``document_tags`` (one row
                # per (document, tag) primary key) makes COUNT(*) the
                # per-tag distinct-document count.
                inner_sql = (
                    "SELECT document_tags.tag AS value, COUNT(*) AS doc_count "  # noqa: S608 -- builder-trusted; values are %s
                    "FROM document_tags JOIN documents "
                    "ON documents.id = document_tags.document_id "
                    f"WHERE {where_sql} "
                    "GROUP BY document_tags.tag"
                )
            else:
                # A provenance field reads through the same column expression
                # its filter compares, so an agent aggregates by name.
                column = _PROVENANCE_FILTER_COLUMNS.get(field, field)
                inner_sql = (
                    f"SELECT {column} AS value, COUNT(*) AS doc_count "  # noqa: S608 -- column from ALL_FACET_FIELDS
                    "FROM documents "
                    f"WHERE ({where_sql}) AND {column} IS NOT NULL "
                    f"GROUP BY {column}"
                )
            rows = await self._fetch_tuples(
                f"SELECT value, doc_count, COUNT(*) OVER () FROM ({inner_sql}) AS facet_rows "  # noqa: S608 -- composed from builder-trusted parts
                "ORDER BY doc_count DESC, value ASC "
                "LIMIT %s",
                [*params, value_limit],
            )
            facets[field] = FacetFieldCounts(
                values={row[0]: row[1] for row in rows},
                total_distinct=rows[0][2] if rows else 0,
            )

        total = await self._fetch_scalar(
            f"SELECT COUNT(*) FROM documents WHERE {where_sql}",  # noqa: S608 -- builder-trusted; values are %s
            params,
        )
        return facets, total

    async def _collect_tier3_facet(
        self,
        where_sql: str,
        params: list[object],
        spec: Tier3FacetSpec,
        value_limit: int | None,
    ) -> FacetFieldCounts:
        """Aggregate one tier3 field over the slice narrowed to its doc_types.

        Every stored value is read as a list of elements: an array as its
        elements, a scalar as a list of one, and a missing or JSON-null field
        as none. Each distinct element counts its document once --
        ``COUNT(DISTINCT documents.id)``, so a list repeating a value still
        counts its document once, which is how tags count -- and a doc_type
        declaring the field as a scalar contributes its values beside one
        declaring it as a list. Elements group by the text the response
        keys them by -- a number in its shortest decimal form, so ``1`` and
        ``1.0`` are one value ``"1"``, as are the string ``"1"`` and the
        number ``1`` -- and so ``total_distinct`` counts exactly the keys a
        caller can receive. A JSON-null element is not a value.
        ``absent_count`` covers the same population: documents whose field
        is missing or JSON null.
        """
        if not _TIER3_KEY_FORMAT.fullmatch(spec.field):
            raise ValueError(f"tier3 facet field {spec.field!r} is not safe for SQL interpolation")
        accessor = f"tier3_metadata->'{spec.field}'"
        population = f"({where_sql}) AND doc_type = ANY(%s)"
        population_params = [*params, list(spec.doc_types)]
        elements = (
            f"CASE WHEN jsonb_typeof({accessor}) = 'array' THEN {accessor} "
            f"WHEN {accessor} IS NULL OR {accessor} = 'null'::jsonb THEN '[]'::jsonb "
            f"ELSE jsonb_build_array({accessor}) END"
        )
        key = (
            "CASE WHEN jsonb_typeof(element.value) = 'number' "
            "THEN trim_scale((element.value #>> '{}')::numeric)::text "
            "ELSE element.value #>> '{}' END"
        )
        inner_sql = (
            f"SELECT {key} AS value, "  # noqa: S608 -- key fenced above
            "COUNT(DISTINCT documents.id) AS doc_count "
            f"FROM documents CROSS JOIN LATERAL jsonb_array_elements({elements}) "
            "AS element(value) "
            f"WHERE {population} AND jsonb_typeof(element.value) <> 'null' "
            f"GROUP BY {key}"
        )
        rows = await self._fetch_tuples(
            f"SELECT value, doc_count, COUNT(*) OVER () FROM ({inner_sql}) AS facet_rows "  # noqa: S608 -- composed from builder-trusted parts
            "ORDER BY doc_count DESC, value ASC "
            "LIMIT %s",
            [*population_params, value_limit],
        )
        absent = await self._fetch_scalar(
            f"SELECT COUNT(*) FROM documents WHERE {population} "  # noqa: S608 -- key fenced above
            f"AND ({accessor} IS NULL OR {accessor} = 'null'::jsonb)",
            population_params,
        )
        return FacetFieldCounts(
            values={row[0]: row[1] for row in rows},
            total_distinct=rows[0][2] if rows else 0,
            absent_count=absent,
        )

    async def latest_principal_names(self) -> dict[str, str | None]:
        with self._query_timer.measure("latest_principal_names"):
            # One row per key: its named writes first, newest first, so an
            # unnamed later write does not hide an earlier name. Timestamps are
            # stored as ISO text and compared as timestamps, not as strings.
            # A modification counts from its named write: ``updated_at`` also moves
            # when a document is processed, which names no one.
            rows = await self._fetch_tuples(
                "SELECT DISTINCT ON (key) key, name FROM ("
                "SELECT created_by AS key, created_by_name AS name, created_at AS ts "
                "FROM documents "
                "UNION ALL SELECT last_modified_by, last_modified_by_name, "
                "COALESCE(last_modified_at, updated_at) "
                "FROM documents "
                "UNION ALL SELECT created_by, created_by_name, created_at "
                "FROM edges WHERE created_by IS NOT NULL"
                ") AS writes "
                "ORDER BY key, name IS NULL, ts::timestamptz DESC"
            )
            return {row[0]: row[1] for row in rows}

    async def get_document_counts_by_field(self, field: str) -> dict[str, int]:
        with self._query_timer.measure("get_document_counts_by_field"):
            allowed = {"lifecycle_status", "doc_type", "source_type", "pipeline_status", "project"}
            if field not in allowed:
                return {}
            rows = await self._fetch_tuples(
                f"SELECT {field}, COUNT(*) FROM documents "  # noqa: S608 -- field checked against allowlist
                f"WHERE {field} IS NOT NULL GROUP BY {field}"
            )
            return {row[0]: row[1] for row in rows}

    async def get_edge_counts_by_type(self) -> dict[str, int]:
        with self._query_timer.measure("get_edge_counts_by_type"):
            rows = await self._fetch_tuples(
                "SELECT edge_type, COUNT(*) FROM edges GROUP BY edge_type"
            )
            return {row[0]: row[1] for row in rows}

    async def get_total_document_count(self) -> int:
        with self._query_timer.measure("get_total_document_count"):
            return await self._fetch_scalar("SELECT COUNT(*) FROM documents")

    async def get_total_edge_count(self) -> int:
        with self._query_timer.measure("get_total_edge_count"):
            return await self._fetch_scalar("SELECT COUNT(*) FROM edges")

    async def get_last_ingestion_at(self) -> datetime | None:
        with self._query_timer.measure("get_last_ingestion_at"):
            value = await self._fetch_scalar("SELECT MAX(created_at) FROM documents")
            return datetime.fromisoformat(value) if value is not None else None

    async def count_documents_by_pipeline_status(
        self, status: str, exclude_lifecycle_statuses: Sequence[str] = ()
    ) -> int:
        with self._query_timer.measure("count_documents_by_pipeline_status"):
            if not exclude_lifecycle_statuses:
                return await self._fetch_scalar(
                    "SELECT COUNT(*) FROM documents WHERE pipeline_status = %s", (status,)
                )
            return await self._fetch_scalar(
                "SELECT COUNT(*) FROM documents "
                "WHERE pipeline_status = %s AND lifecycle_status <> ALL(%s)",
                (status, list(exclude_lifecycle_statuses)),
            )

    async def clear_pipeline_error_for_statuses(self, statuses: list[str]) -> int:
        if not statuses:
            return 0
        with self._query_timer.measure("clear_pipeline_error_for_statuses"):
            # Every row is locked first, in id order, as a supersession locks its
            # version chain. A plain UPDATE takes the rows as they are stored, and
            # the two could then each hold a row the other waits for.
            return await self._execute(
                "UPDATE documents SET pipeline_error = NULL WHERE id = ANY(ARRAY("
                "SELECT id FROM documents "
                "WHERE pipeline_error IS NOT NULL AND pipeline_status = ANY(%s) "
                "ORDER BY id FOR NO KEY UPDATE))",
                (list(statuses),),
            )

    async def drop_retired_users_table(self) -> bool:
        # Qualified to the vault's own schema: the search path falls through to
        # ``public``, and a bare name would resolve a table this vault never owned.
        self._check_open()
        with self._query_timer.measure("drop_retired_users_table"):
            async with observed_context(
                self._pool.connection(), "graph.pool", "graph.return", "graph.return_failed"
            ) as conn:
                async with observed_context(
                    conn.transaction(), "graph.begin", "graph.commit", "graph.rollback"
                ):
                    cur = await conn.execute(
                        "SELECT current_schema(), "
                        "to_regclass(format('%I.users', current_schema())) IS NOT NULL"
                    )
                    schema, present = await cur.fetchone()
                    if not present:
                        return False
                    await conn.execute(
                        pg_sql.SQL("DROP TABLE {}.users").format(pg_sql.Identifier(schema))
                    )
                    return True

    @staticmethod
    def _pending_metadata_where(
        exclude_lifecycle_statuses: Sequence[str],
    ) -> tuple[str, list[object]]:
        if not exclude_lifecycle_statuses:
            return "metadata_confirmed = false", []
        return (
            "metadata_confirmed = false AND lifecycle_status <> ALL(%s)",
            [list(exclude_lifecycle_statuses)],
        )

    async def list_pending_metadata_documents(
        self,
        exclude_lifecycle_statuses: Sequence[str] = (),
        *,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Document]:
        where_sql, params = self._pending_metadata_where(exclude_lifecycle_statuses)
        with self._query_timer.measure("list_pending_metadata_documents"):
            rows = await self._fetch_rows(
                f"SELECT * FROM documents WHERE {where_sql} ORDER BY id ASC "  # noqa: S608 -- fixed predicate; values are %s
                "LIMIT %s OFFSET %s",
                [*params, limit, offset],
            )
            return [self._row_to_document(r) for r in rows]

    async def count_pending_metadata_documents(
        self, exclude_lifecycle_statuses: Sequence[str] = ()
    ) -> int:
        where_sql, params = self._pending_metadata_where(exclude_lifecycle_statuses)
        with self._query_timer.measure("count_pending_metadata_documents"):
            return await self._fetch_scalar(
                f"SELECT COUNT(*) FROM documents WHERE {where_sql}",  # noqa: S608 -- fixed predicate; values are %s
                params,
            )

    async def measured_byte_size(self) -> int:
        """Live total relation size of the graph tables (heap + indexes + toast).

        Sums documents, edges, staging_edges, document_tags and edge_type_definitions --
        the tables that constitute the graph store. ``chunks`` (the content
        store) is deliberately excluded; that footprint is reported through
        ``ContentStore.measured_byte_size`` instead. ``to_regclass`` resolves
        against the connection's search_path and yields NULL for a table
        that has not been provisioned yet, so an unprovisioned schema sums
        to NULL and COALESCE reports 0 rather than raising.
        """
        with self._query_timer.measure("measured_byte_size"):
            value = await self._fetch_scalar(
                "SELECT COALESCE(SUM(pg_total_relation_size(to_regclass(t.name))), 0) "
                "FROM (VALUES ('documents'), ('edges'), ('staging_edges'), "
                "('document_tags'), ('edge_type_definitions')) AS t(name)"
            )
            return int(value)

    async def storage_present(self, vault_id: str) -> bool:
        """Whether the vault's schema is still present in the shared database.

        The Postgres binding names each vault's schema by its vault id
        (CAS-ADR-042), so an out-of-band ``DROP SCHEMA`` is what this probe
        exists to see. It reads the schema catalog rather than resolving a
        table name: name resolution walks the connection's search_path and can
        fall through to a same-named table in a later entry, so a dropped
        schema could read as present -- the catalog probe cannot be masked
        that way.
        """
        with self._query_timer.measure("storage_present"):
            value = await self._fetch_scalar(
                "SELECT EXISTS(SELECT 1 FROM information_schema.schemata WHERE schema_name = %s)",
                (vault_id,),
            )
            return bool(value)

    # ------------------------------------------------------------------
    # Traversal
    # ------------------------------------------------------------------

    async def traverse(
        self,
        start_id: str,
        edge_type: str | None,
        direction: str,
        depth: int,
        row_limit: int | None = None,
        inherited_types: tuple[str, ...] = (),
    ) -> list[dict]:
        """Walk edges from ``start_id`` up to ``depth`` hops.

        Each row carries the documents on its path. A row whose document is
        already on that path is returned -- the closing edge stays visible --
        but is not extended, so a cycle cannot be walked repeatedly. With
        ``row_limit`` the walk stops after ``row_limit + 1`` rows; the extra
        row tells the caller the walk was cut short. The recursion is
        evaluated level by level, so the rows a limit drops are the deepest.
        For ``inherited_types``, the first hop must have a stored policy
        that follows succession on the near endpoint (CAS-ADR-063).
        """
        with self._query_timer.measure("traverse"):
            self._check_open()
            type_filter = " AND e.edge_type = %(edge_type)s" if edge_type else ""
            edge_cols = (
                "e.id AS edge_id, "
                "e.edge_type, e.created_at AS edge_created_at, "
                "e.notes, e.rationale, e.rationale_kind, e.source_id, e.target_id, "
                "e.resolution_policy, e.source_valid_from_version, "
                "e.target_valid_from_version, e.valid_until_version, "
                "e.retracted_edge_id, "
                "e.synced_from_version, e.synced_from_content_hash, "
                "e.created_by AS edge_created_by, e.created_client AS edge_created_client, "
                "e.created_agent AS edge_created_agent, "
                "e.created_by_name AS edge_created_by_name"
            )
            if direction == "outbound":
                seed_follow = recurse_follow = "e.target_id"
                seed_match, recurse_join = "e.source_id = %(start)s", "e.source_id = t.doc_id"
                near_policy = "e.resolution_policy = 'transitive_source'"
            elif direction == "inbound":
                seed_follow = recurse_follow = "e.source_id"
                seed_match, recurse_join = "e.target_id = %(start)s", "e.target_id = t.doc_id"
                near_policy = "e.resolution_policy = 'transitive_target'"
            else:  # both -- single self-reference; follow the far endpoint
                seed_follow = (
                    "CASE WHEN e.source_id = %(start)s THEN e.target_id ELSE e.source_id END"
                )
                recurse_follow = (
                    "CASE WHEN e.source_id = t.doc_id THEN e.target_id ELSE e.source_id END"
                )
                seed_match = "(e.source_id = %(start)s OR e.target_id = %(start)s)"
                recurse_join = "(e.source_id = t.doc_id OR e.target_id = t.doc_id)"
                near_policy = (
                    "(e.source_id = %(start)s AND e.resolution_policy = 'transitive_source') "
                    "OR (e.target_id = %(start)s AND e.resolution_policy = 'transitive_target')"
                )

            inheritance = ""
            if inherited_types:
                inheritance = (
                    " AND (NOT (e.edge_type = ANY(%(inherited_types)s)) "
                    f"OR e.resolution_policy = 'transitive_both' OR ({near_policy}))"
                )
            seed = (
                f"SELECT {edge_cols}, {seed_follow} AS doc_id, 1 AS depth, "  # noqa: S608 -- trusted builders; values are bound
                f"ARRAY[%(start)s::text, {seed_follow}] AS path, "
                f"{seed_follow} = %(start)s AS closes "
                f"FROM edges e WHERE {seed_match}{type_filter}{inheritance} "
                f"AND {seed_follow} IS NOT NULL"
            )
            recurse = (
                f"SELECT {edge_cols}, {recurse_follow} AS doc_id, t.depth + 1 AS depth, "  # noqa: S608 -- trusted builders; values are bound
                f"t.path || {recurse_follow}, "
                f"{recurse_follow} = ANY(t.path) AS closes "
                f"FROM edges e INNER JOIN traversal t ON {recurse_join} "
                f"WHERE t.depth < %(depth)s AND NOT t.closes{type_filter} "
                f"AND {recurse_follow} IS NOT NULL"
            )
            walked = "traversal"
            if row_limit is not None:
                walked = "(SELECT * FROM traversal LIMIT %(row_limit)s)"
            params = {
                "start": start_id,
                "edge_type": edge_type,
                "depth": depth,
                "row_limit": None if row_limit is None else row_limit + 1,
                "inherited_types": list(inherited_types),
            }

            sql = (
                f"WITH RECURSIVE traversal AS (\n"  # noqa: S608 -- fragments are trusted column/predicate builders; values are bound
                f"  {seed}\n"
                f"  UNION ALL\n"
                f"  {recurse}\n"
                f")\n"
                f"SELECT t.*, "
                f"d.id AS d_id, d.title, d.lifecycle_status, d.source_type, "
                f"d.version_token::text AS d_version_token, "
                f"d.source_path, d.version_label, d.project, d.doc_type, "
                f"d.tags::text AS tags, "
                f"d.document_date AS d_document_date, "
                f"d.source_modified_at AS d_source_modified_at, "
                f"d.processing_coverage AS d_processing_coverage, "
                f"d.media_properties AS d_media_properties, "
                f"d.relocated_from AS d_relocated_from, "
                f"d.relocated_to AS d_relocated_to "
                f"FROM {walked} t "
                f"INNER JOIN documents d ON t.doc_id = d.id"
            )
            rows = await self._fetch_rows(sql, params)
            return [
                {
                    "edge_id": row["edge_id"],
                    "doc_id": row["doc_id"],
                    "edge_type": row["edge_type"],
                    "edge_created_at": row["edge_created_at"],
                    "notes": row["notes"],
                    "rationale": row["rationale"],
                    "rationale_kind": row["rationale_kind"],
                    "retracted_edge_id": row["retracted_edge_id"],
                    "source_id": row["source_id"],
                    "target_id": row["target_id"],
                    "resolution_policy": row["resolution_policy"],
                    "source_valid_from_version": row["source_valid_from_version"],
                    "target_valid_from_version": row["target_valid_from_version"],
                    "valid_until_version": row["valid_until_version"],
                    "synced_from_version": row["synced_from_version"],
                    "synced_from_content_hash": row["synced_from_content_hash"],
                    "edge_created_by": row["edge_created_by"],
                    "edge_created_client": row["edge_created_client"],
                    "edge_created_agent": row["edge_created_agent"],
                    "edge_created_by_name": row["edge_created_by_name"],
                    "depth": row["depth"],
                    "d_processing_coverage": row.get("d_processing_coverage"),
                    "d_media_properties": row.get("d_media_properties"),
                    "d_title": row["title"],
                    "d_lifecycle_status": row["lifecycle_status"],
                    "d_version_token": row["d_version_token"],
                    "d_source_type": row["source_type"],
                    "d_source_path": row["source_path"],
                    "d_version_label": row["version_label"],
                    "d_project": row["project"],
                    "d_doc_type": row["doc_type"],
                    "d_tags": row["tags"],
                    "d_document_date": row["d_document_date"],
                    "d_source_modified_at": row["d_source_modified_at"],
                    "d_relocated_from": row["d_relocated_from"],
                    "d_relocated_to": row["d_relocated_to"],
                }
                for row in rows
            ]

    async def chain_walk(self, start_id: str, edge_type: str) -> list[dict]:
        with self._query_timer.measure("chain_walk"):
            # Single self-reference: match either endpoint, follow the other.
            sql = """
                WITH RECURSIVE chain AS (
                    SELECT %s::text AS doc_id

                    UNION

                    SELECT CASE WHEN e.source_id = c.doc_id THEN e.target_id
                                ELSE e.source_id END AS doc_id
                    FROM edges e
                    INNER JOIN chain c
                        ON (e.source_id = c.doc_id OR e.target_id = c.doc_id)
                    WHERE e.edge_type = %s
                )
                SELECT c.doc_id,
                    d.title, d.lifecycle_status, d.version_label,
                    d.document_date
                FROM chain c
                INNER JOIN documents d ON c.doc_id = d.id
            """
            doc_rows = await self._fetch_rows(sql, (start_id, edge_type))
            documents = [
                {
                    "doc_id": row["doc_id"],
                    "title": row["title"],
                    "lifecycle_status": row["lifecycle_status"],
                    "version_label": row["version_label"],
                    "document_date": row["document_date"],
                }
                for row in doc_rows
            ]
            doc_ids = [d["doc_id"] for d in documents]
            if len(doc_ids) <= 1:
                return {"documents": documents, "edges": []}

            placeholders = ",".join("%s" for _ in doc_ids)
            edge_rows = await self._fetch_rows(
                f"SELECT source_id, target_id FROM edges "  # noqa: S608 -- ids are %s
                f"WHERE edge_type = %s "
                f"AND source_id IN ({placeholders}) "
                f"AND target_id IN ({placeholders})",
                [edge_type, *doc_ids, *doc_ids],
            )
            edges = [
                {"source_id": row["source_id"], "target_id": row["target_id"]} for row in edge_rows
            ]
            return {"documents": documents, "edges": edges}

    async def list_provenance_edges(self, edge_types: list[str]) -> list[dict]:
        with self._query_timer.measure("list_provenance_edges"):
            if not edge_types:
                return []
            placeholders = ",".join("%s" for _ in edge_types)
            rows = await self._fetch_rows(
                f"SELECT id, edge_type, source_id, target_id, "  # noqa: S608 -- types are %s
                f"synced_from_version, synced_from_content_hash "
                f"FROM edges WHERE valid_until_version IS NULL "
                f"AND edge_type IN ({placeholders})",
                edge_types,
            )
            return [
                {
                    "id": r["id"],
                    "edge_type": r["edge_type"],
                    "source_id": r["source_id"],
                    "target_id": r["target_id"],
                    "synced_from_version": r["synced_from_version"],
                    "synced_from_content_hash": r["synced_from_content_hash"],
                }
                for r in rows
            ]

    async def head_with_hash_for_chain(self, target_id: str, edge_type: str = "supersedes") -> dict:
        with self._query_timer.measure("head_with_hash_for_chain"):
            # Recursive term has one self-reference (the OR-join); the head-test
            # NOT EXISTS references the CTE only in the outer query, which is
            # unrestricted.
            sql = """
                WITH RECURSIVE chain AS (
                    SELECT %s::text AS doc_id

                    UNION

                    SELECT CASE WHEN e.source_id = c.doc_id THEN e.target_id
                                ELSE e.source_id END AS doc_id
                    FROM edges e
                    INNER JOIN chain c
                        ON (e.source_id = c.doc_id OR e.target_id = c.doc_id)
                    WHERE e.edge_type = %s
                )
                SELECT d.id AS head_id,
                       d.source_content_hash AS head_content_hash,
                       d.version_label       AS head_version_label
                FROM chain c
                INNER JOIN documents d ON c.doc_id = d.id
                WHERE NOT EXISTS (
                    SELECT 1 FROM edges e
                    INNER JOIN chain c2 ON e.source_id = c2.doc_id
                    WHERE e.edge_type = %s AND e.target_id = d.id
                )
            """
            rows = await self._fetch_rows(sql, (target_id, edge_type, edge_type))
            heads_count = len(rows)
            if heads_count == 1:
                row = rows[0]
                return {
                    "head_id": row["head_id"],
                    "head_content_hash": row["head_content_hash"],
                    "head_version_label": row["head_version_label"],
                    "heads_count": 1,
                    "is_linear": True,
                }
            return {
                "head_id": None,
                "head_content_hash": None,
                "head_version_label": None,
                "heads_count": heads_count,
                "is_linear": False,
            }

    # ------------------------------------------------------------------
    # Row -> model conversions
    #
    # jsonb columns come back already parsed (tags as list, tier3_metadata as
    # dict); booleans as native bool; ISO-text timestamps are parsed with
    # ``datetime.fromisoformat``. Documents use ``model_construct`` to bypass
    # validation so repair workflows can read legacy values that request-side
    # validators reject.
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_document(row: dict) -> Document:
        return Document.model_construct(
            id=row["id"],
            title=row["title"],
            source_type=SourceType(row["source_type"]),
            source_path=row["source_path"],
            lifecycle_status=row["lifecycle_status"],
            version_label=row["version_label"],
            project=row["project"],
            tags=row["tags"] or [],
            authority_scope=row["authority_scope"],
            doc_type=row["doc_type"],
            source_content_hash=row["source_content_hash"],
            # ``.get`` rather than ``[]``: a row selected before the additive
            # column reached this vault's schema carries no such key, and a
            # document predating the column is null there by definition.
            stored_content_hash=row.get("stored_content_hash"),
            adapter_version=row["adapter_version"],
            created_by=row["created_by"],
            created_at=datetime.fromisoformat(row["created_at"]),
            last_modified_by=row["last_modified_by"],
            updated_at=datetime.fromisoformat(row["updated_at"]),
            projected_at=(
                datetime.fromisoformat(row["projected_at"]) if row["projected_at"] else None
            ),
            indexed_at=(datetime.fromisoformat(row["indexed_at"]) if row["indexed_at"] else None),
            source_modified_at=(
                datetime.fromisoformat(row["source_modified_at"])
                if row["source_modified_at"]
                else None
            ),
            document_date=row["document_date"],
            semantic_abstract=row["semantic_abstract"],
            pipeline_status=PipelineStatus(row["pipeline_status"]),
            pipeline_error=row["pipeline_error"],
            processing_coverage=ProcessingCoverage.model_validate(
                row.get("processing_coverage") or {}
            ),
            # ``.get`` for the same reason as ``stored_content_hash`` below.
            media_properties=(
                MediaProperties.model_validate(row["media_properties"])
                if row.get("media_properties")
                else None
            ),
            tier3_metadata=row["tier3_metadata"],
            # ``.get`` for the same reason as ``stored_content_hash`` above.
            adapter_config=row.get("adapter_config"),
            metadata_confirmed=bool(row["metadata_confirmed"]),
            # ``.get`` for the same reason as ``stored_content_hash`` above.
            relocated_from=RelocationPointer.from_stored(row.get("relocated_from")),
            relocated_to=RelocationPointer.from_stored(row.get("relocated_to")),
            # ``.get`` for the same reason as ``stored_content_hash`` above.
            created_by_name=row.get("created_by_name"),
            last_modified_by_name=row.get("last_modified_by_name"),
            created_client=row.get("created_client"),
            created_agent=_agent_from_stored(row.get("created_agent")),
            last_modified_client=row.get("last_modified_client"),
            last_modified_agent=_agent_from_stored(row.get("last_modified_agent")),
            # ``.get`` for the same reason as ``stored_content_hash`` above; a
            # row predating the column is at its first version.
            version_token=str(row.get("version_token") or 1),
        )

    @staticmethod
    def _row_to_edge(row: dict) -> Edge:
        policy_value = row.get("resolution_policy")
        rationale_kind_value = row.get("rationale_kind") or "manual"
        return Edge(
            id=row["id"],
            source_id=row["source_id"],
            target_id=row["target_id"],
            edge_type=row["edge_type"],
            resolution_policy=ResolutionPolicy(policy_value) if policy_value else None,
            source_valid_from_version=row.get("source_valid_from_version"),
            target_valid_from_version=row.get("target_valid_from_version"),
            valid_until_version=row.get("valid_until_version"),
            retracted_edge_id=row.get("retracted_edge_id"),
            created_at=datetime.fromisoformat(row["created_at"]),
            notes=row["notes"],
            rationale=row["rationale"],
            rationale_kind=RationaleKind(rationale_kind_value),
            synced_from_version=row.get("synced_from_version"),
            synced_from_content_hash=row.get("synced_from_content_hash"),
            created_by=row.get("created_by"),
            created_by_name=row.get("created_by_name"),
            created_client=row.get("created_client"),
            created_agent=_agent_from_stored(row.get("created_agent")),
        )

    @staticmethod
    def _row_to_staging_edge(row: dict) -> StagingEdge:
        return StagingEdge(
            id=row["id"],
            source_id=row["source_id"],
            target_id=row["target_id"],
            edge_type=row["edge_type"],
            inference_evidence=row["inference_evidence"],
            confidence_tier=row["confidence_tier"],
            created_at=datetime.fromisoformat(row["created_at"]),
        )

"""Postgres binding for the ContentStore port (CAS-ADR-042).

A ``ContentStore`` implementation on Postgres: semantic search by exact
pgvector cosine distance, keyword search via native ``ts_rank`` over a generated
``tsvector`` column, and filters pushed down to SQL ``WHERE``. The layer above
the port (RRF fusion, salience/abstract/metadata boosts) is binding-invariant,
so it runs on this binding unchanged.

Bloat and size signals are read from real Postgres internals
(``pgstattuple`` for dead-tuple and free-space accounting,
``pg_total_relation_size`` for the on-disk footprint) and ``optimize`` reclaims
via ``VACUUM (FULL, ANALYZE)``, so the dashboard's content-store indicators stay
substrate-agnostic. Both describe the store rather than one of its tables: the
store carries a passage surface and a document-level surface (CAS-ADR-049), and
every reading and the reclamation are summed across the set named once at
``_CONTENT_STORE_SURFACES``.

The store operates on unqualified table names and relies on the pool's
``search_path`` to select the active vault's schema; each vault binds its own
``search_path``-scoped pool. The pool is expected to be pgvector-registered
(``register_vector_async`` runs per connection), so embeddings round-trip as
plain Python lists.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import TYPE_CHECKING

from psycopg import AsyncConnection
from psycopg import sql as pg_sql
from psycopg.errors import ProgramLimitExceeded, UndefinedObject
from psycopg.types.json import Jsonb

from sage.adapters.interfaces import (
    HEADING_PATH_SEPARATOR,
    LEGACY_DOCUMENT_HEADER_CHUNK_INDEX,
    LEGACY_DOCUMENT_HEADER_HEADING_PATH,
    Chunk,
    ContentStore,
    ContentStoreOptimizeSnapshot,
    DocumentSurface,
    KeywordQueryParse,
    ReviewedSourcePublication,
    ReviewedSourceScopeChanged,
    SearchResult,
)
from sage.instrumentation.performance import observed_context, span
from sage.instrumentation.timing import NULL_QUERY_TIMER, NullQueryTimer, QueryTimer
from sage.models.coverage import (
    DIMENSIONS,
    AbstractionQuality,
    CoverageDimension,
    ProcessingCoverage,
    ProcessingIdentity,
    canonical_configuration_hash,
)
from sage.models.discovery import EvidencePackage
from sage.models.enums import TERMINAL_PIPELINE_STATUSES, PipelineStatus
from sage.storage.postgres.schema import (
    CHUNKS_TSV_CURRENT_MARKERS,
    CHUNKS_TSV_GENERATION_EXPRESSION_PROBE,
    CHUNKS_TSV_REBUILD,
    DOCUMENT_SURFACE_TSV_CURRENT_MARKERS,
    DOCUMENT_SURFACE_TSV_GENERATION_EXPRESSION_PROBE,
    DOCUMENT_SURFACE_TSV_REBUILD,
    TEXT_SEARCH_CONFIG,
    UNREAD_VECTOR_INDEXES,
)
from sage.utils.sql_patterns import escape_like
from sage.utils.text_normalization import fold_for_query

if TYPE_CHECKING:  # pragma: no cover - typing only
    from psycopg import AsyncConnection
    from psycopg_pool import AsyncConnectionPool

# The tables that constitute the content store (CAS-ADR-049): a passage surface
# and a document-level surface. Its size, bloat, and reclamation describe the
# store rather than either table, so every accounting statement below is
# rendered from this one set. A reading written against a single table measures
# part of the store and reports the number as though it were the whole -- which
# is what a second surface arriving quietly turned each of these reads into.
_CONTENT_STORE_SURFACES: tuple[str, ...] = ("chunks", "document_surface")

# The surface set as a VALUES list, one placeholder per surface. The names
# travel as *values* into ``to_regclass`` rather than as interpolated
# identifiers, which is what makes the tolerance per-surface: an absent surface
# resolves to NULL and contributes nothing, where a name spelled into the
# statement would raise and take every other surface's reading down with it. A
# vault part-way through provisioning is exactly when that matters, and
# reporting zero for a store that has rows reads as a pristine one.
_SURFACE_VALUES = ", ".join(["(%s)"] * len(_CONTENT_STORE_SURFACES))

# Total relation size across the surfaces. Catalog-only: no heap is read, so
# this stays cheap enough for the dashboard to call on every load.
_SURFACE_SIZE_SQL = f"""
    SELECT COALESCE(SUM(pg_total_relation_size(r.rel)), 0)
    FROM (VALUES {_SURFACE_VALUES}) AS n(name)
    CROSS JOIN LATERAL (SELECT to_regclass(n.name) AS rel) r
"""  # noqa: S608 -- interpolates one fixed constant; the surface names are parameters


def _surface_bloat_sql(*expressions: str) -> str:
    """Sum per-surface ``pgstattuple`` expressions across the content store.

    ``pgstattuple`` is STRICT, so the NULL regclass an absent surface resolves
    to yields NULL columns rather than an error, and ``COALESCE`` floors each
    sum to zero. The tolerance rests on that strictness and on nothing else:
    the ``ON`` predicate shapes the joined row, and a lateral function is
    invoked per outer row before its ``ON`` clause is applied, so substituting
    a non-strict function here raises rather than reading zero.

    Each surface's heap is scanned once per call however many expressions are
    asked for, because the function is joined rather than invoked per column.
    """
    columns = ",\n           ".join(f"COALESCE(SUM({e}), 0)" for e in expressions)
    return f"""
    SELECT {columns}
    FROM (VALUES {_SURFACE_VALUES}) AS n(name)
    CROSS JOIN LATERAL (SELECT to_regclass(n.name) AS rel) r
    LEFT JOIN LATERAL pgstattuple(r.rel) s ON r.rel IS NOT NULL
"""  # noqa: S608 -- interpolates module constants only; the surface names are parameters


# Free space and table length are reported in whole pages, so a tightly packed
# store reads near zero whatever its absolute size.
_PAGES = "current_setting('block_size')::bigint"
_DEAD_TUPLES = "s.dead_tuple_count"
_TABLE_PAGES = f"s.table_len / {_PAGES}"
_FREE_PAGES = f"s.free_space / {_PAGES}"


# Chunk-level columns the port accepts as pre-filter predicates. Filter keys
# outside this allowlist are ignored, and only these fixed identifiers are ever
# interpolated into SQL -- predicate values are always parameterized.
_FILTERABLE_COLUMNS: tuple[str, ...] = ("doc_type", "document_id", "lifecycle_status", "project")

# Backfill batch size. The pairs are distinct (document_id, heading_path), so a
# vault of tens of thousands of passages yields far fewer of them than rows;
# batching keeps one statement's parameter list bounded all the same.
_BACKFILL_BATCH_SIZE = 1000

# Bound on each vector-index drop, the wait for its lock included. The drop itself
# is a catalog change; the wait is what can run long, and every search that arrives
# during it queues behind the exclusive lock being asked for.
_VECTOR_INDEX_DROP_TIMEOUT = "5s"

# Metadata columns update_chunk_metadata may touch (content, hence tsv, is never
# rewritten here).
_METADATA_COLUMNS: tuple[str, ...] = ("doc_type", "lifecycle_status", "project")

_INSERT_COLUMNS = (
    "document_id, heading_path, indexed_structure, content, chunk_index, "
    "embedding, doc_type, lifecycle_status, project, section_index, "
    "keyword_indexed, keyword_content"
)
_INSERT_SQL = (
    f"INSERT INTO chunks ({_INSERT_COLUMNS}) "  # noqa: S608 -- fixed column constant
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)

# ``indexed_structure`` is read back as well as written, because a passage read
# can be the first half of a write: the re-embedding maintenance script reads
# every chunk of a document, replaces the embeddings, and hands the same objects
# back to ``index_chunks``. Omitting the column here would null the derived
# structure on the way through that round-trip, and the generated column's
# coalesce would then quietly index the address again -- a silent reversion to
# the pre-decision behaviour rather than an error.
_SELECT_CHUNK_COLUMNS = (
    "document_id, heading_path, indexed_structure, content, chunk_index, "
    "doc_type, lifecycle_status, project, section_index, keyword_indexed, keyword_content"
)

# A passage's section, for a read that groups or counts by it. A passage written
# before sections were numbered is a section of its own.
_SECTION_KEY = "coalesce(section_index, chunk_index)"


def _passage_rows_only(alias: str = "") -> str:
    """Scope a read to the passage surface, as a ``WHERE`` fragment.

    This is the surface's own definition rather than a per-consumer exclusion of
    some particular row: nothing writes an index at or below the legacy marker's
    any more. It is expressed once, here, and every passage read on this binding
    calls it, so a site added without the scoping is visible as one.

    Why the scoping is kept at all -- the window in which a vault still holds a
    legacy document-level row, and why that window does not close -- is stated at
    ``LEGACY_DOCUMENT_HEADER_CHUNK_INDEX`` in the port, and is not restated here
    or at any call site.

    Rendered as ``>=`` against the first index above the marker rather than as
    ``>`` against the marker itself. The two are identical on an integer column,
    but the second spells the heading-path delimiter between two placeholders,
    which is a form the passage-structure scan reads as a restatement of that
    delimiter -- correctly, since it cannot tell a SQL comparison from a join.

    Args:
        alias: The table alias to qualify the column with, when the surrounding
            statement joins and an unqualified column would be ambiguous.
    """
    column = f"{alias}.chunk_index" if alias else "chunk_index"
    return f"{column} >= {LEGACY_DOCUMENT_HEADER_CHUNK_INDEX + 1}"


# A tsquery renders as quoted lexemes joined by operators: ``&`` conjunction,
# ``|`` alternation, ``<->`` phrase adjacency. ``!`` negates either a single
# lexeme (``!'beta'``) or a parenthesised group (``!( 'a' <-> 'b' )``, which a
# negated phrase produces). Embedded quotes are doubled.
_TSQUERY_LEXEME = re.compile(r"'((?:[^']|'')*)'")

# A quoted span the query excludes. Removed before the required spans are read:
# a span the query asks to avoid imposes no adjacency the caller has to satisfy,
# and leaving it in would let it stand in for a required one.
_EXCLUDED_QUOTED_SPAN = re.compile(r'-"[^"]*"')


def _required_phrase_spans(query: str) -> list[str]:
    """The phrase spans the caller's own text requires, in order.

    Phrases have to be located in the query text rather than in the rendered
    query, because the tokenizer emits adjacency of its own for any compound it
    splits -- so a hyphenated identifier would otherwise read as a phrase the
    caller never wrote. Whether a located span imposes adjacency is then read
    from its own rendering, by ``_span_imposes_adjacency``.

    Quotes are paired sequentially rather than matched by a pattern. A pattern
    looking for a quote, a word, whitespace and a closing quote will happily
    match from one span's *closing* quote to the next span's, so ``"a" "b"``
    reads as the phrase ``" "`` -- two single quoted words reported as one
    phrase. Splitting on the quote character makes the pairing positional and
    cannot make that mistake. A trailing unpaired quote still opens a span,
    which is how ``websearch_to_tsquery`` reads it: ``alpha "beta gamma``
    renders ``'alpha' & 'beta' <-> 'gamma'``, adjacency and all.
    """
    return _EXCLUDED_QUOTED_SPAN.sub("", query).split('"')[1::2]


def _span_imposes_adjacency(quoted: str, bare: str) -> bool:
    """Whether a quoted span's quotes changed what the query requires.

    ``quoted`` and ``bare`` are the span rendered with and without its quotes.
    The question is the one the empty-result advisory asks the caller to act
    on -- would unquoting relax anything -- so it is answered by comparing the
    two renderings rather than by reading the span's words. A span whose
    stopwords left one lexeme renders the same either way, and so does a lone
    hyphenated compound, whose adjacency the tokenizer supplies whether or not
    it is quoted. A distance above one still counts: ``<2>`` is what a dropped
    stopword inside a phrase produces.
    """
    return "<" in quoted and quoted != bare


def _skip_quoted(rendered: str, i: int) -> int:
    """Index just past the quoted lexeme starting at ``i``, doubled quotes included."""
    i += 1
    while i < len(rendered):
        if rendered[i] == "'":
            if rendered[i + 1 : i + 2] == "'":
                i += 2
                continue
            return i + 1
        i += 1
    return i


def _split_branches(rendered: str) -> list[list[str]] | None:
    """A rendered tsquery as branches of AND operands, or None if it has none.

    Each operand becomes one document-id arm of an intersection, and each
    branch's intersection is unioned with the others, so the split has to be
    exact. ``None`` means the query's shape does not admit the decomposition
    and the caller must fall back to evaluating it against a single chunk.

    One shape is refused. A negation asks whether text is *absent*, and absence
    from one chunk is not absence from the document, so the two scopes
    genuinely disagree and no decision governs which one a caller means. It is
    refused before the scan rather than within it, so a query carrying both a
    negation and an alternation is refused whole: the alternation does not
    rescue the shape the negation makes undecidable.

    An alternation is not refused but distributed. ``&`` binds tighter than
    ``|``, so ``a | b & c`` is ``a OR (b AND c)`` and a split that cut it at
    the ``&`` alone would rewrite the query -- but cutting at both, into a
    branch for ``a`` and a branch for ``b & c``, preserves it exactly, and each
    branch is then a conjunction the document scope already knows how to
    evaluate (CAS-ADR-048).

    Only the top level is scanned, and at the top level the rendering is
    already in disjunctive normal form. The text-search configuration has no
    grouping operator: it discards a caller's parentheses rather than honouring
    them, so ``(a or b) c`` renders ``a | b & c`` like every other arrangement
    of those words. Nothing but a negated phrase ever renders a parenthesis, so
    the depth guard below is what keeps a nested group out of the split rather
    than a shape the caller can reach.

    Lexemes are returned as rendered, including their quotes, because they are
    already stemmed: re-parsing them through ``to_tsquery`` would stem them a
    second time, and the English stemmer is not idempotent (``univers``, the
    lexeme for "university", stems again to ``univ`` and matches nothing).
    Casting the rendered text to ``tsquery`` takes it verbatim.
    """
    if "!" in rendered:
        return None
    branches: list[list[str]] = []
    operands: list[str] = []
    depth = 0
    start = 0
    i = 0
    while i < len(rendered):
        char = rendered[i]
        if char == "'":
            i = _skip_quoted(rendered, i)
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif depth == 0 and char in "|&":
            operands.append(rendered[start:i])
            start = i + 1
            if char == "|":
                branches.append(operands)
                operands = []
        i += 1
    operands.append(rendered[start:])
    branches.append(operands)
    trimmed = [[operand.strip() for operand in branch] for branch in branches]
    return trimmed if all(all(branch) for branch in trimmed) else None


def _or_form(terms: tuple[str, ...]) -> str:
    """The query's required lexemes as a tsquery alternation, for ranking.

    Ranking cannot use the query itself: ``ts_rank`` against a conjunction a
    chunk does not satisfy returns a floor value, so every chunk of a document
    that matched across its chunks would tie at effectively zero. Against the
    alternation, a chunk scores by how much of the query it carries, which is
    the signal the ranking wants -- a chunk holding every term outranks one
    holding a subset.
    """
    return " | ".join("'" + term.replace("'", "''") + "'" for term in terms)


def _parse_rendered(
    rendered: str,
    branches: list[list[str]] | None,
    span_renderings: Sequence[tuple[str, str]],
) -> KeywordQueryParse:
    """Read a rendered tsquery, alongside its phrase spans' renderings, as a parse.

    Split out from ``parse_keyword_query`` so the dispatcher can reuse a
    rendering it already has rather than asking the backend for a second one.
    Everything here is pure; the round-trip is the caller's.

    ``span_renderings`` holds, for each phrase span the query requires, that
    span rendered with and without its quotes; adjacency is read from them and
    from nothing else. A caller that never reads ``adjacent`` may pass none,
    and the parse then reports no adjacency.

    ``branches`` is the decomposition ``_split_branches`` returned for this
    same rendering, and is what the reported scope is read from. It is passed
    in rather than recomputed so that the scope reported and the scope used are
    one derivation and not two: a parse deriving the predicate for itself would
    be free to disagree with the dispatch for any shape nobody wrote a case
    for, which is how the report came to claim document scope for a query
    answered within one passage.
    """
    required, excluded = _split_negation(rendered)
    terms = tuple(lexeme.replace("''", "'") for lexeme in _TSQUERY_LEXEME.findall(required))
    return KeywordQueryParse(
        terms=terms,
        excluded=tuple(excluded),
        all_required="|" not in required,
        # The two conditions the dispatch below routes on, read here in the
        # same order and from the same values: a query requiring no lexeme has
        # nothing to intersect on, and one whose shape refused decomposition
        # has nothing to intersect with. Either sends the query to the
        # within-unit path, so either makes this false.
        document_scoped=bool(terms) and branches is not None,
        # Read span by span, never from the whole rendering: the tokenizer
        # emits adjacency for every compound it splits, so an operator in the
        # rendering can belong to an identifier beside the phrase rather than
        # to the phrase itself.
        adjacent=any(_span_imposes_adjacency(q, b) for q, b in span_renderings),
    )


def _split_negation(rendered: str) -> tuple[str, list[str]]:
    """Separate a rendered tsquery into what it requires and what it excludes.

    Scans rather than pattern-matches because a negation's scope can be a
    parenthesised group holding several lexemes. Matching the ``!`` against an
    adjacent quote instead would keep every lexeme of a negated phrase after
    the first, reporting terms the caller explicitly excluded as required.

    Returns the text with negated spans removed, plus the lexemes those spans
    held. The excluded list matters beyond being dropped: a query that renders
    only negations searched for something, which an empty required set alone
    cannot distinguish from a query the backend discarded entirely.
    """
    kept: list[str] = []
    excluded: list[str] = []
    i = 0
    while i < len(rendered):
        if rendered[i] != "!":
            if rendered[i] == "'":
                end = _skip_quoted(rendered, i)
                kept.append(rendered[i:end])
                i = end
                continue
            kept.append(rendered[i])
            i += 1
            continue
        # A negation: consume its whole scope, collecting the lexemes in it.
        i += 1
        while i < len(rendered) and rendered[i].isspace():
            i += 1
        if i < len(rendered) and rendered[i] == "'":
            end = _skip_quoted(rendered, i)
            excluded.append(rendered[i + 1 : end - 1])
            i = end
        elif i < len(rendered) and rendered[i] == "(":
            depth = 0
            while i < len(rendered):
                if rendered[i] == "'":
                    end = _skip_quoted(rendered, i)
                    excluded.append(rendered[i + 1 : end - 1])
                    i = end
                    continue
                if rendered[i] == "(":
                    depth += 1
                elif rendered[i] == ")":
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
                i += 1
    return "".join(kept), [lexeme.replace("''", "'") for lexeme in excluded]


_PROCESSING_READ: ContextVar = ContextVar("processing_read", default=None)
_NON_TERMINAL_PROCESSING = [
    status.value for status in PipelineStatus if status not in TERMINAL_PIPELINE_STATUSES
]


def _processing_read(method) -> object:
    @wraps(method)
    async def wrapped(self, *args, **kwargs) -> list[SearchResult]:
        async with self.processing_snapshot():
            conn = _PROCESSING_READ.get()[1]
            results = await method(self, *args, **kwargs)
            ids = list({r.document_id for r in results})
            if ids:
                cur = await conn.execute(
                    "SELECT id, processing_coverage, semantic_abstract FROM documents "
                    "WHERE id = ANY(%s)",
                    (ids,),
                )
                coverage = {
                    row[0]: (ProcessingCoverage.model_validate(row[1] or {}), row[2])
                    for row in await cur.fetchall()
                }
                for result in results:
                    result.processing_coverage, result.semantic_abstract = coverage.get(
                        result.document_id, (ProcessingCoverage(), None)
                    )
            return results

    return wrapped


class PostgresContentStore(ContentStore):
    """ContentStore backed by Postgres (pgvector + native ts_rank)."""

    def __init__(
        self,
        pool: AsyncConnectionPool,
        *,
        query_timer: QueryTimer | NullQueryTimer = NULL_QUERY_TIMER,
    ) -> None:
        self._pool = pool
        self._query_timer = query_timer

    # -- filter pushdown ----------------------------------------------------

    @staticmethod
    def _build_where(
        filters: dict[str, str | list[str]] | None,
    ) -> tuple[str | None, list[object]]:
        """Translate the filter dict into a parameterized WHERE fragment.

        Returns ``(clause_without_WHERE, params)`` or ``(None, [])`` when no
        recognized predicate is present. A scalar maps to ``col = %s``; a list
        maps to ``col = ANY(%s)``. Column names come from the fixed allowlist,
        so nothing caller-supplied is interpolated.
        """
        if not filters:
            return None, []
        clauses: list[str] = []
        params: list[object] = []
        for col in _FILTERABLE_COLUMNS:
            if col not in filters:
                continue
            value = filters[col]
            if isinstance(value, list):
                clauses.append(f"{col} = ANY(%s)")
                params.append(list(value))
            else:
                clauses.append(f"{col} = %s")
                params.append(value)
        if not clauses:
            return None, []
        return " AND ".join(clauses), params

    # -- write paths --------------------------------------------------------

    @staticmethod
    def _chunk_row(chunk: Chunk) -> tuple[object, ...]:
        embedding = chunk.embedding
        return (
            chunk.document_id,
            chunk.heading_path,
            chunk.indexed_structure,
            chunk.content,
            chunk.chunk_index,
            embedding,
            chunk.doc_type,
            chunk.lifecycle_status,
            chunk.project,
            chunk.section_index,
            chunk.keyword_indexed,
            chunk.keyword_content,
        )

    @asynccontextmanager
    async def processing_snapshot(self) -> AsyncIterator[None]:
        active = _PROCESSING_READ.get()
        if active is not None and active[0] is self:
            yield
            return
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            token = _PROCESSING_READ.set((self, conn))
            try:
                yield
            finally:
                _PROCESSING_READ.reset(token)

    @asynccontextmanager
    async def _read_connection(self) -> AsyncIterator[AsyncConnection]:
        active = _PROCESSING_READ.get()
        if active is not None and active[0] is self:
            yield active[1]
        else:
            async with self._pool.connection() as conn:
                yield conn

    @staticmethod
    async def _invalidate_processing(
        conn: AsyncConnection, document_id: str, dimensions: tuple[str, ...]
    ) -> None:
        present = await conn.execute("SELECT to_regclass('documents')")
        if (await present.fetchone())[0] is None:
            return
        cur = await conn.execute(
            "SELECT processing_coverage FROM documents WHERE id = %s FOR UPDATE", (document_id,)
        )
        row = await cur.fetchone()
        if row is None or row[0] is None:
            return
        current = ProcessingCoverage.model_validate(row[0])
        # A dimension recorded as not applicable stays so: rewriting the
        # document's derived text does not give the source a text dimension.
        dimensions = tuple(
            name for name in dimensions if getattr(current, name).scope != "not_applicable"
        )
        # Unknown scope can still describe a published artifact. Its generation
        # and publication fence must move when maintenance replaces that artifact.
        if not any(
            getattr(current, name).generation is not None
            or getattr(current, name).scope in ("limited", "complete")
            for name in dimensions
        ):
            return
        attempt = current.attempt + 1
        changes = {
            name: CoverageDimension(
                generation=attempt, limitations=["artifact_rewritten_without_coverage_evidence"]
            ).model_dump(mode="json")
            for name in dimensions
        }
        coverage = ProcessingCoverage.model_validate(
            {**current.model_dump(), **changes, "attempt": attempt}
        )
        await conn.execute(
            "UPDATE documents SET processing_coverage = %s, "
            "pipeline_status = CASE WHEN pipeline_status = ANY(%s) "
            "THEN 'abstraction_interrupted' ELSE pipeline_status END, "
            "pipeline_error = CASE WHEN pipeline_status = ANY(%s) "
            "THEN 'processing attempt was superseded by an artifact rewrite' "
            "ELSE pipeline_error END, "
            "updated_at = CASE WHEN pipeline_status = ANY(%s) THEN %s ELSE updated_at END "
            "WHERE id = %s",
            (
                Jsonb(coverage.storage_dump()),
                _NON_TERMINAL_PROCESSING,
                _NON_TERMINAL_PROCESSING,
                _NON_TERMINAL_PROCESSING,
                datetime.now(timezone.utc).isoformat(),
                document_id,
            ),
        )

    async def read_processing_artifacts(
        self, document_id: str
    ) -> tuple[ProcessingCoverage, list[Chunk], str | None]:
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cur = await conn.execute(
                "SELECT processing_coverage, semantic_abstract FROM documents WHERE id = %s",
                (document_id,),
            )
            row = await cur.fetchone()
            coverage = (
                ProcessingCoverage.model_validate(row[0] or {}) if row else ProcessingCoverage()
            )
            cur = await conn.execute(
                f"SELECT {_SELECT_CHUNK_COLUMNS} FROM chunks "  # noqa: S608 -- fixed columns/predicate
                f"WHERE document_id = %s AND {_passage_rows_only()} ORDER BY chunk_index",
                (document_id,),
            )
            return (
                coverage,
                [self._row_to_chunk(r) for r in await cur.fetchall()],
                row[1] if row else None,
            )

    async def update_processing_status(
        self, document_id: str, attempt: int, updates: dict, *, processing_stage: str | None = None
    ) -> bool:
        allowed = {
            "pipeline_status",
            "pipeline_error",
            "updated_at",
            "indexed_at",
            "projected_at",
            "adapter_version",
        }
        if not updates or set(updates) - allowed:
            raise ValueError("invalid processing observation fields")
        if processing_stage not in (None, "indexing", "abstraction"):
            raise ValueError("invalid processing stage")
        if processing_stage is not None:
            updates = {**updates, "processing_resume_stage": processing_stage}
        async with self._pool.connection() as conn:
            assignments = ", ".join(f"{key} = %s" for key in updates)
            cur = await conn.execute(
                f"UPDATE documents SET {assignments} WHERE id = %s "  # noqa: S608 -- fixed allowlist
                "AND COALESCE((processing_coverage->>'attempt')::bigint, 0) = %s",
                (*updates.values(), document_id, attempt),
            )
            return bool(cur.rowcount)

    async def begin_processing_attempt(
        self,
        document_id: str,
        *,
        expected_attempt: int | None = None,
        expected_passage_generations: tuple[int | None, int | None] | None = None,
    ) -> int | None:
        """Allocate a monotonic fence without changing any served artifact evidence."""
        projection, keyword = expected_passage_generations or (None, None)
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE documents SET processing_coverage = "
                "jsonb_set(COALESCE(processing_coverage, '{}'::jsonb), '{attempt}', "
                "to_jsonb(COALESCE((processing_coverage->>'attempt')::bigint, 0) + 1)) "
                "WHERE id = %s AND (%s::bigint IS NULL OR "
                "COALESCE((processing_coverage->>'attempt')::bigint, 0) = %s) "
                "AND (NOT %s OR ("
                "(processing_coverage#>>'{projection,generation}')::bigint IS NOT DISTINCT FROM %s "
                "AND (processing_coverage#>>'{keyword_indexing,generation}')::bigint "
                "IS NOT DISTINCT FROM %s)) "
                "RETURNING (processing_coverage->>'attempt')::bigint",
                (
                    document_id,
                    expected_attempt,
                    expected_attempt,
                    expected_passage_generations is not None,
                    projection,
                    keyword,
                ),
            )
            row = await cur.fetchone()
            if row is None:
                if expected_attempt is not None or expected_passage_generations is not None:
                    return None
                raise ValueError("processing document does not exist")
            return row[0]

    async def save_abstraction_evidence(
        self, document_id: str, attempt: int, package: EvidencePackage
    ) -> bool:
        from sage.models.abstraction_evidence import encode_package

        payload = encode_package(package)
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE documents SET abstraction_state = "
                "jsonb_set(COALESCE(abstraction_state, '{}'::jsonb), '{package}', %s) "
                "WHERE id = %s AND (processing_coverage->>'attempt')::bigint = %s "
                "AND source_content_hash = %s",
                (Jsonb(payload), document_id, attempt, package.identity.source_hash),
            )
            return bool(cur.rowcount)

    async def read_abstraction_evidence(self, document_id: str) -> EvidencePackage | None:
        from sage.models.abstraction_evidence import decode_package

        async with self._pool.connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT abstraction_state->'package', source_content_hash "
                    "FROM documents WHERE id = %s",
                    (document_id,),
                )
            ).fetchone()
        if row is None or row[0] is None:
            return None
        try:
            package = decode_package(row[0])
        except KeyError, TypeError, ValueError:
            return None
        return package if package.identity.source_hash == row[1] else None

    async def admit_abstraction(
        self,
        document_id: str,
        attempt: int,
        identity: ProcessingIdentity,
        input_tokens: int,
        output_tokens: int,
        *,
        max_calls: int,
        max_input: int,
        max_output: int,
        reviewed: bool = False,
    ) -> str:
        from sage.models.abstraction_evidence import reserve_generation

        async with self._pool.connection() as conn, conn.transaction():
            row = await (
                await conn.execute(
                    "SELECT abstraction_state, source_content_hash FROM documents WHERE id = %s "
                    "AND (processing_coverage->>'attempt')::bigint = %s FOR UPDATE",
                    (document_id, attempt),
                )
            ).fetchone()
            if row is None:
                return "stale"
            if row[1] != identity.source_hash:
                return "scope_changed"
            state = row[0] or {}
            if reviewed:
                receipt = await self._active_reviewed_receipt(conn, document_id, attempt)
                if receipt is None:
                    return "stale"
            else:
                receipt = await self._unfinished_reviewed_receipt(conn, document_id, identity)
            if receipt is not None:
                prior = await conn.execute(
                    "SELECT abstraction_accounting FROM source_drift_acceptances "
                    "WHERE acceptance_token = %s",
                    (receipt,),
                )
                (previous,) = await prior.fetchone()
            else:
                previous = state.get("accounting")
            result, ledger = reserve_generation(
                previous,
                identity,
                input_tokens,
                output_tokens,
                max_calls=max_calls,
                max_input=max_input,
                max_output=max_output,
            )
            if result == "admitted":
                if receipt is not None:
                    await conn.execute(
                        "UPDATE source_drift_acceptances SET abstraction_accounting = %s "
                        "WHERE acceptance_token = %s",
                        (Jsonb(ledger), receipt),
                    )
                else:
                    state["accounting"] = ledger
                    await conn.execute(
                        "UPDATE documents SET abstraction_state = %s WHERE id = %s",
                        (Jsonb(state), document_id),
                    )
            return result

    async def admit_embedding(
        self,
        document_id: str,
        attempt: int,
        identity: ProcessingIdentity,
        input_key: str,
        tokens: int,
        *,
        max_inputs: int,
        max_tokens: int,
        retry_unpublished: bool = False,
    ) -> str:
        """Conservatively retain pre-dispatch debits across every attempt of a source."""
        if not 1 <= max_inputs <= 4096 or not 1 <= max_tokens <= 32768 or tokens < 0:
            raise ValueError("invalid embedding allowance")
        key = hashlib.sha256(input_key.encode()).hexdigest()
        identity_key = canonical_configuration_hash(identity.model_dump(mode="json"))
        async with self._pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                "SELECT embedding_accounting, source_content_hash FROM documents WHERE id = %s "
                "AND (processing_coverage->>'attempt')::bigint = %s FOR UPDATE",
                (document_id, attempt),
            )
            row = await cur.fetchone()
            if row is None:
                return "stale"
            if row[1] != identity.source_hash:
                raise ValueError("embedding source identity mismatch")
            if retry_unpublished:
                receipt = await self._active_reviewed_receipt(conn, document_id, attempt)
                if receipt is None:
                    return "stale"
            else:
                receipt = await self._unfinished_reviewed_receipt(conn, document_id, identity)
            if receipt is not None:
                prior = await conn.execute(
                    "SELECT embedding_accounting FROM source_drift_acceptances "
                    "WHERE acceptance_token = %s",
                    (receipt,),
                )
                (ledger_value,) = await prior.fetchone()
            else:
                ledger_value = row[0]
            previous = ledger_value or {}
            if previous.get("source") not in (None, identity.source_hash):
                previous = {
                    "authorization": {
                        "decision": "source_replaced",
                        "attempt": attempt,
                        "previous_source": previous["source"],
                        "previous_tokens": previous.get("tokens", 0),
                    }
                }
            ledger = (
                previous
                if previous.get("identity")
                else {
                    "identity": identity_key,
                    "source": identity.source_hash,
                    "inputs": {},
                    "tokens": 0,
                    "max_inputs": max_inputs,
                    "max_tokens": max_tokens,
                    "authorization": previous.get("authorization"),
                }
            )
            if (
                ledger["identity"] != identity_key
                or ledger["source"] != identity.source_hash
                or ledger["max_inputs"] != max_inputs
                or ledger["max_tokens"] != max_tokens
            ):
                return "scope_changed"
            previous_attempts = ledger.get("reviewed_attempts", {})
            retry = key in ledger["inputs"]
            if retry and (not retry_unpublished or previous_attempts.get(key) == attempt):
                return "consumed"
            retries = ledger.get("reviewed_retries", 0)
            if (
                len(ledger["inputs"]) + retries >= max_inputs
                or ledger["tokens"] + tokens > max_tokens
            ):
                return "limited"
            if retry_unpublished:
                previous_attempts[key] = attempt
                ledger["reviewed_attempts"] = previous_attempts
                if retry:
                    ledger["reviewed_retries"] = retries + 1
            ledger["inputs"][key] = tokens
            ledger["tokens"] += tokens
            if receipt is not None:
                await conn.execute(
                    "UPDATE source_drift_acceptances SET embedding_accounting = %s "
                    "WHERE acceptance_token = %s",
                    (Jsonb(ledger), receipt),
                )
            else:
                await conn.execute(
                    "UPDATE documents SET embedding_accounting = %s WHERE id = %s",
                    (Jsonb(ledger), document_id),
                )
            return "admitted"

    async def _active_reviewed_receipt(
        self, conn: AsyncConnection, document_id: str, attempt: int
    ) -> str | None:
        result = await conn.execute(
            "SELECT a.acceptance_token FROM documents d JOIN source_drift_acceptances a "
            "ON a.document_id = d.id WHERE d.id = %s AND a.attempt = %s "
            "AND (d.processing_coverage->>'attempt')::bigint = a.attempt "
            "AND d.version_token = a.reviewed_version + 1 "
            "AND d.stored_content_hash = a.review->>'observed_content_hash' "
            "AND a.status = 'pending' AND a.lease_until > clock_timestamp() FOR UPDATE OF d",
            (document_id, attempt),
        )
        row = await result.fetchone()
        return row[0] if row else None

    async def _unfinished_reviewed_receipt(
        self, conn: AsyncConnection, document_id: str, identity: ProcessingIdentity
    ) -> str | None:
        """Use the approved digest's allowance while ordinary work inspects those exact bytes."""
        inspected = identity.configuration.get("inspected_source_hash")
        if inspected is None:
            return None
        # Writers already hold the document lock. The latest receipt is the
        # authority for unfinished work, including after metadata-only edits.
        result = await conn.execute(
            "SELECT a.acceptance_token FROM documents d CROSS JOIN LATERAL ("
            "SELECT acceptance_token, status, review FROM source_drift_acceptances "
            "WHERE document_id = d.id ORDER BY reviewed_version DESC LIMIT 1"
            ") a WHERE d.id = %s AND d.stored_content_hash = %s "
            "AND a.status <> 'complete' AND a.review->>'observed_content_hash' = %s "
            "AND a.review->>'source_path' = d.source_path "
            "AND a.review->>'source_content_hash' = d.source_content_hash",
            (document_id, inspected, inspected),
        )
        row = await result.fetchone()
        return row[0] if row else None

    async def read_reviewed_abstract(self, receipt: str, scope: str) -> dict | None:
        rows = await self._fetchall(
            "SELECT abstract_work->'work' FROM source_drift_acceptances "
            "WHERE acceptance_token = %s AND abstract_work->>'scope' = %s",
            (receipt, scope),
        )
        return rows[0][0] if rows else None

    async def save_reviewed_abstract(
        self, document_id: str, attempt: int, scope: str, work: dict
    ) -> bool:
        async with self._pool.connection() as conn, conn.transaction():
            receipt = await self._active_reviewed_receipt(conn, document_id, attempt)
            if receipt is None:
                return False
            await conn.execute(
                "UPDATE source_drift_acceptances SET abstract_work = %s "
                "WHERE acceptance_token = %s",
                (Jsonb({"scope": scope, "work": work}), receipt),
            )
            return True

    async def read_reviewed_vectors(
        self, receipt: str, scope: str, inputs: list[str]
    ) -> dict[str, list[float]]:
        if len(inputs) > 4096:
            raise ValueError("too many selected reviewed embedding inputs")
        rows = await self._fetchall(
            "SELECT input_hash, embedding FROM source_drift_vectors "
            "WHERE acceptance_token = %s AND scope = %s AND input_hash = ANY(%s)",
            (receipt, scope, inputs),
        )
        return {
            key: vector.tolist() if hasattr(vector, "tolist") else list(vector)
            for key, vector in rows
        }

    async def save_reviewed_vectors(
        self, document_id: str, attempt: int, scope: str, vectors: dict[str, list[float]]
    ) -> bool:
        if len(vectors) > 32:
            raise ValueError("reviewed embedding increment exceeds provider window")
        async with self._pool.connection() as conn, conn.transaction():
            receipt = await self._active_reviewed_receipt(conn, document_id, attempt)
            if receipt is None:
                return False
            async with conn.cursor() as cursor:
                await cursor.executemany(
                    "INSERT INTO source_drift_vectors "
                    "(acceptance_token, scope, input_hash, embedding) VALUES (%s,%s,%s,%s) "
                    "ON CONFLICT (acceptance_token, scope, input_hash) DO NOTHING",
                    [(receipt, scope, key, vector) for key, vector in vectors.items()],
                )
            return True

    async def read_embedding_vectors(
        self, document_id: str, indices: list[int]
    ) -> dict[int, list[float]]:
        if len(indices) > 4096:
            raise ValueError("embedding recovery read exceeds selected passage bound")
        rows = await self._fetchall(
            "SELECT chunk_index, embedding FROM chunks WHERE document_id = %s "
            "AND chunk_index = ANY(%s) AND embedding IS NOT NULL",
            (document_id, indices),
        )
        return {
            index: vector.tolist() if hasattr(vector, "tolist") else list(vector)
            for index, vector in rows
        }

    async def embedding_scope_is_compatible(
        self, document_id: str, identity: ProcessingIdentity
    ) -> bool:
        rows = await self._fetchall(
            "SELECT embedding_accounting FROM documents WHERE id = %s", (document_id,)
        )
        if not rows:
            return False
        ledger = rows[0][0] or {}
        return (
            not ledger.get("identity")
            or ledger.get("source") != identity.source_hash
            or ledger["identity"] == canonical_configuration_hash(identity.model_dump(mode="json"))
        )

    async def authorize_embedding_scope(
        self,
        document_id: str,
        attempt: int,
        decision: str,
    ) -> bool:
        if not decision.strip() or len(decision) > 512:
            raise ValueError("reprocessing requires a nonempty bounded operator decision")
        async with self._pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                "SELECT embedding_accounting FROM documents WHERE id = %s "
                "AND (processing_coverage->>'attempt')::bigint = %s FOR UPDATE",
                (document_id, attempt),
            )
            row = await cur.fetchone()
            if row is None:
                return False
            previous = row[0] or {}
            if (previous.get("authorization") or {}).get("decision") == decision:
                return True
            authorization = {
                "decision": decision,
                "attempt": attempt,
                "at": datetime.now(timezone.utc).isoformat(),
                "previous_identity": previous.get("identity"),
                "previous_tokens": previous.get("tokens", 0),
            }
            await conn.execute(
                "UPDATE documents SET embedding_accounting = %s WHERE id = %s",
                (Jsonb({"authorization": authorization}), document_id),
            )
            return True

    async def publish_embedding_increment(
        self,
        document_id: str,
        attempt: int,
        vectors: dict[int, list[float]],
        evidence: CoverageDimension,
        *,
        indexing_complete: bool = False,
    ) -> bool:
        """A vector increment cannot replace content, addresses or keyword scope."""
        if len(vectors) > 128:
            raise ValueError("embedding increment exceeds 128 established references")
        async with self._pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                "SELECT processing_coverage, source_content_hash FROM documents WHERE id = %s "
                "AND (processing_coverage->>'attempt')::bigint = %s FOR UPDATE",
                (document_id, attempt),
            )
            row = await cur.fetchone()
            if row is None:
                return False
            if evidence.identity is not None and evidence.identity.source_hash != row[1]:
                raise ValueError("embedding source identity mismatch")
            for index, vector in vectors.items():
                cur = await conn.execute(
                    "UPDATE chunks SET embedding = %s WHERE document_id = %s AND chunk_index = %s",
                    (vector, document_id, index),
                )
                if cur.rowcount != 1:
                    raise ValueError("embedding increment must address an existing passage")
            cur = await conn.execute(
                "SELECT count(*) FROM chunks WHERE document_id = %s AND embedding IS NOT NULL",
                (document_id,),
            )
            represented = (await cur.fetchone())[0]
            if any(c.unit == "passages" and c.represented > represented for c in evidence.counts):
                raise ValueError("coverage exceeds published embeddings")
            coverage = ProcessingCoverage.model_validate(row[0] or {})
            value = CoverageDimension.model_validate(
                {**evidence.model_dump(), "generation": attempt}
            )
            coverage.passage_embeddings = value
            await conn.execute(
                "UPDATE documents SET processing_coverage = %s, "
                "processing_resume_stage = CASE WHEN %s THEN 'abstraction' "
                "ELSE processing_resume_stage END, "
                "indexed_at = CASE WHEN %s THEN %s ELSE indexed_at END WHERE id = %s",
                (
                    Jsonb(coverage.storage_dump()),
                    indexing_complete,
                    indexing_complete,
                    datetime.now(timezone.utc).isoformat(),
                    document_id,
                ),
            )
            return True

    async def publish_processing(
        self,
        document_id: str,
        attempt: int,
        dimensions: dict[str, CoverageDimension],
        *,
        chunks: list[Chunk] | None = None,
        surface: DocumentSurface | None = None,
        semantic_abstract: str | None = None,
        abstraction_quality: AbstractionQuality | None = None,
        abstraction_candidate: dict | None = None,
        indexing_complete: bool = True,
        text_repair: bool = False,
        expected_abstract: str | None = None,
        accepted_source: ReviewedSourcePublication | None = None,
    ) -> bool:
        """Commit artifact replacements and their evidence together under a database fence.

        None leaves an artifact unchanged unless explicit quality publication marks
        the abstract unavailable; an empty passage list publishes an empty projection.
        Stale producers cannot change either artifacts or the summary.
        Pipeline scheduling and outcome remain owned by pipeline_status.
        """
        if text_repair and (
            dimensions
            or chunks is not None
            or semantic_abstract is None
            or abstraction_quality is not None
            or abstraction_candidate is not None
        ):
            raise ValueError("text repair cannot publish processing evidence or passages")
        if (
            attempt < (0 if text_repair else 1)
            or (not dimensions and surface is None)
            or set(dimensions) - set(DIMENSIONS)
        ):
            raise ValueError("invalid processing publication")
        if (
            chunks is None
            and {"projection", "keyword_indexing", "passage_embeddings"} & dimensions.keys()
        ):
            raise ValueError("artifact coverage must be published with its passages")
        if (
            chunks is not None
            and not {"projection", "keyword_indexing", "passage_embeddings"} <= dimensions.keys()
        ):
            raise ValueError("passage replacement requires evidence for every affected dimension")
        if any(c.document_id != document_id for c in chunks or []) or (
            surface is not None and surface.document_id != document_id
        ):
            raise ValueError("artifact document identity mismatch")
        if chunks is not None:
            for name in ("projection", "keyword_indexing", "passage_embeddings"):
                evidence = dimensions[name]
                bounds = {
                    "characters": sum(len(c.content) for c in chunks),
                    "passages": sum(c.embedding is not None for c in chunks)
                    if name == "passage_embeddings"
                    else sum(c.keyword_indexed for c in chunks)
                    if name == "keyword_indexing"
                    else len(chunks),
                }
                if any(
                    c.unit in bounds and c.represented > bounds[c.unit] for c in evidence.counts
                ):
                    raise ValueError("coverage exceeds published artifacts")
        async with (
            observed_context(
                self._pool.connection(),
                "database.pool",
                "database.return",
                "database.return_failed",
            ) as conn,
            observed_context(
                conn.transaction(), "database.begin", "database.commit", "database.rollback"
            ),
        ):
            cur = await conn.execute(
                "SELECT processing_coverage, source_content_hash, embedding_accounting, "
                "semantic_abstract "
                "FROM documents "
                "WHERE id = %s AND "
                "COALESCE((processing_coverage->>'attempt')::bigint, 0) = %s FOR UPDATE",
                (document_id, attempt),
            )
            row = await cur.fetchone()
            if row is None or (text_repair and row[3] != expected_abstract):
                return False
            embedding_ledger = row[2]
            if accepted_source is not None:
                acceptance_token = accepted_source.acceptance_token
                observed_hash = accepted_source.observed_hash
                accepted = await conn.execute(
                    "UPDATE source_drift_acceptances AS a SET status = 'complete', error = NULL, "
                    "lease_owner = NULL, lease_until = NULL, abstract_work = NULL "
                    "FROM documents AS d WHERE a.acceptance_token = %s AND a.document_id = %s "
                    "AND d.id = a.document_id AND a.attempt = %s AND a.status = 'pending' "
                    "AND a.lease_owner = %s AND a.lease_until > clock_timestamp() "
                    "AND d.version_token = a.reviewed_version + 1 "
                    "AND d.stored_content_hash = %s "
                    "AND a.review->>'observed_content_hash' = %s "
                    "RETURNING a.abstraction_accounting, a.embedding_accounting",
                    (
                        acceptance_token,
                        document_id,
                        attempt,
                        accepted_source.lease_owner,
                        observed_hash,
                        observed_hash,
                    ),
                )
                accounting = await accepted.fetchone()
                if accounting is None:
                    return False
                abstraction_ledger, embedding_ledger = accounting
                await conn.execute(
                    "DELETE FROM source_drift_vectors WHERE acceptance_token = %s",
                    (acceptance_token,),
                )
                media = accepted_source.media_properties
                terminal = (
                    "abstraction_complete"
                    if semantic_abstract is not None or abstraction_quality is not None
                    else "abstraction_skipped"
                )
                await conn.execute(
                    "UPDATE documents SET pipeline_status = %s, pipeline_error = NULL, "
                    "adapter_version = %s, media_properties = %s, projected_at = %s, "
                    "updated_at = %s, embedding_accounting = %s, "
                    "abstraction_state = (COALESCE(abstraction_state, '{}'::jsonb) "
                    "- 'accounting') || %s WHERE id = %s",
                    (
                        terminal,
                        accepted_source.adapter_version,
                        Jsonb(media.model_dump(mode="json", exclude_none=True)) if media else None,
                        datetime.now(timezone.utc).isoformat(),
                        datetime.now(timezone.utc).isoformat(),
                        Jsonb(embedding_ledger) if embedding_ledger is not None else None,
                        Jsonb({"accounting": abstraction_ledger} if abstraction_ledger else {}),
                        document_id,
                    ),
                )
            if abstraction_quality is not None:
                from sage.models.abstraction_evidence import validate_quality_publication

                if surface is None:
                    raise ValueError("abstract quality requires coherent document surface")
                validate_quality_publication(
                    abstraction_quality, row[1], attempt, semantic_abstract, abstraction_candidate
                )
            elif abstraction_candidate is not None:
                raise ValueError("private candidate requires quality publication")
            current = ProcessingCoverage.model_validate(row[0] or {})
            # Check the durable allowance in the same transaction as replacement.
            # A policy change must not erase established vectors before admission
            # discovers that an attributable expansion decision is required.
            identity = dimensions["passage_embeddings"].identity if chunks is not None else None
            if identity is not None and accepted_source is None:
                receipt = await self._unfinished_reviewed_receipt(conn, document_id, identity)
                if receipt is not None:
                    accounting = await conn.execute(
                        "SELECT embedding_accounting FROM source_drift_acceptances "
                        "WHERE acceptance_token = %s",
                        (receipt,),
                    )
                    (embedding_ledger,) = await accounting.fetchone()
            if identity is not None and (ledger := embedding_ledger or {}).get("identity"):
                if ledger.get("source") == row[1] and ledger[
                    "identity"
                ] != canonical_configuration_hash(identity.model_dump(mode="json")):
                    if accepted_source is not None:
                        raise ReviewedSourceScopeChanged
                    raise ValueError(
                        "embedding scope changed; explicit reprocessing decision required"
                    )
            changes = {}
            for name, evidence in dimensions.items():
                payload = evidence.model_dump()
                payload["generation"] = attempt
                value = CoverageDimension.model_validate(payload)
                if value.identity is not None and value.identity.source_hash != row[1]:
                    raise ValueError("coverage source identity mismatch")
                changes[name] = value.model_dump(mode="json")
            if semantic_abstract is not None and not text_repair:
                changes["served_abstraction_generation"] = attempt
            if abstraction_quality is not None or semantic_abstract is not None:
                changes["abstraction_quality"] = (
                    abstraction_quality or AbstractionQuality()
                ).model_dump(mode="json")
            if accepted_source is not None and semantic_abstract is None:
                if abstraction_quality is None:
                    changes["abstraction_quality"] = AbstractionQuality().model_dump(mode="json")
                changes["served_abstraction_generation"] = None
            if abstraction_quality is not None and semantic_abstract is None:
                changes["served_abstraction_generation"] = None
            merged = ProcessingCoverage.model_validate({**current.model_dump(), **changes})
            if chunks is not None:
                with span("database.write_chunks"):
                    await conn.execute("DELETE FROM chunks WHERE document_id = %s", (document_id,))
                    if chunks:
                        try:
                            async with conn.transaction(), conn.cursor() as cur:
                                await cur.executemany(
                                    _INSERT_SQL, [self._chunk_row(c) for c in chunks]
                                )
                        except ProgramLimitExceeded:
                            # A backend keyword ceiling must not destroy the readable
                            # projection. Identify only the rows the backend refuses,
                            # preserving exact authored bytes and vector eligibility.
                            for chunk in chunks:
                                try:
                                    async with conn.transaction():
                                        await conn.execute(_INSERT_SQL, self._chunk_row(chunk))
                                except ProgramLimitExceeded:
                                    chunk.keyword_indexed = False
                                    await conn.execute(_INSERT_SQL, self._chunk_row(chunk))
                            keyword = merged.keyword_indexing.model_dump()
                            keyword["limitations"] = list(
                                dict.fromkeys(
                                    [
                                        *keyword.get("limitations", []),
                                        "backend_keyword_limit",
                                    ]
                                )
                            )[:16]
                            if keyword.get("identity") is not None:
                                keyword["scope"] = "limited"
                                for count in keyword.get("counts", []):
                                    if count["unit"] == "passages":
                                        count["represented"] = sum(
                                            c.keyword_indexed for c in chunks
                                        )
                            merged.keyword_indexing = CoverageDimension.model_validate(keyword)
            if surface is not None:
                if surface.embedding is None:
                    previous = await conn.execute(
                        "SELECT embedding, authored_embedding, matchable FROM document_surface "
                        "WHERE document_id = %s",
                        (document_id,),
                    )
                    prior = await previous.fetchone()
                    if prior and prior[0] is not None:
                        surface.embedding = prior[0]
                        surface.authored_embedding = bool(
                            prior[1]
                            and prior[2] == surface.matchable
                            and current.passage_embeddings.identity is not None
                            and current.passage_embeddings.identity.source_hash == row[1]
                        )
                await conn.execute(
                    "DELETE FROM document_surface WHERE document_id = %s", (document_id,)
                )
                await conn.execute(
                    "INSERT INTO document_surface (document_id, matchable, orienting, embedding, "
                    "doc_type, lifecycle_status, project, authored_embedding) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        document_id,
                        surface.matchable,
                        surface.orienting,
                        surface.embedding,
                        surface.doc_type,
                        surface.lifecycle_status,
                        surface.project,
                        surface.authored_embedding,
                    ),
                )
            await conn.execute(
                "UPDATE documents SET processing_coverage = %s, "
                "indexed_at = CASE WHEN %s THEN %s ELSE indexed_at END, "
                "processing_resume_stage = CASE WHEN %s THEN 'abstraction' "
                "ELSE processing_resume_stage END WHERE id = %s",
                (
                    Jsonb(merged.storage_dump()),
                    chunks is not None and indexing_complete,
                    datetime.now(timezone.utc).isoformat(),
                    chunks is not None and indexing_complete,
                    document_id,
                ),
            )
            if abstraction_candidate is not None:
                await conn.execute(
                    "UPDATE documents SET abstraction_state = "
                    "COALESCE(abstraction_state, '{}'::jsonb) || %s WHERE id = %s",
                    (Jsonb({"candidate": abstraction_candidate}), document_id),
                )
            if accepted_source is not None and accepted_source.package is not None:
                from sage.models.abstraction_evidence import encode_package

                await conn.execute(
                    "UPDATE documents SET abstraction_state = "
                    "COALESCE(abstraction_state, '{}'::jsonb) || %s WHERE id = %s",
                    (Jsonb({"package": encode_package(accepted_source.package)}), document_id),
                )
            if accepted_source is not None and abstraction_candidate is None:
                await conn.execute(
                    "UPDATE documents SET abstraction_state = abstraction_state - 'candidate' "
                    "WHERE id = %s",
                    (document_id,),
                )
            if (
                accepted_source is not None
                or semantic_abstract is not None
                or abstraction_quality is not None
            ):
                await conn.execute(
                    "UPDATE documents SET semantic_abstract = %s, updated_at = %s WHERE id = %s",
                    (semantic_abstract, datetime.now(timezone.utc).isoformat(), document_id),
                )
            return True

    async def index_chunks(self, document_id: str, chunks: list[Chunk]) -> None:
        """Replace all chunks for a document (delete-then-insert, atomic)."""
        with self._query_timer.measure("index_chunks", params={"chunks": len(chunks)}):
            async with (
                observed_context(
                    self._pool.connection(),
                    "database.pool",
                    "database.return",
                    "database.return_failed",
                ) as conn,
                observed_context(
                    conn.transaction(), "database.begin", "database.commit", "database.rollback"
                ),
            ):
                await self._invalidate_processing(
                    conn, document_id, ("projection", "keyword_indexing", "passage_embeddings")
                )
                with span("database.write_chunks"):
                    await conn.execute("DELETE FROM chunks WHERE document_id = %s", (document_id,))
                    if chunks:
                        async with conn.cursor() as cur:
                            await cur.executemany(_INSERT_SQL, [self._chunk_row(c) for c in chunks])

    async def upsert_document_surface(self, surface: DocumentSurface) -> None:
        """Write a document's document-level row; its passages are untouched."""
        with self._query_timer.measure("upsert_document_surface"):
            async with (
                observed_context(
                    self._pool.connection(),
                    "database.pool",
                    "database.return",
                    "database.return_failed",
                ) as conn,
                observed_context(
                    conn.transaction(), "database.begin", "database.commit", "database.rollback"
                ),
            ):
                await self._invalidate_processing(
                    conn, surface.document_id, ("keyword_indexing", "abstraction_evidence")
                )
                await conn.execute(
                    "DELETE FROM document_surface WHERE document_id = %s",
                    (surface.document_id,),
                )
                await conn.execute(
                    "INSERT INTO document_surface"
                    " (document_id, matchable, orienting, embedding,"
                    "  doc_type, lifecycle_status, project, authored_embedding)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        surface.document_id,
                        surface.matchable,
                        surface.orienting,
                        surface.embedding,
                        surface.doc_type,
                        surface.lifecycle_status,
                        surface.project,
                        surface.authored_embedding,
                    ),
                )

    async def remove_document_surface(self, document_id: str) -> None:
        """Remove a document's document-level row (idempotent)."""
        with self._query_timer.measure("remove_document_surface"):
            async with self._pool.connection() as conn, conn.transaction():
                await self._invalidate_processing(
                    conn, document_id, ("keyword_indexing", "abstraction_evidence")
                )
                await conn.execute(
                    "DELETE FROM document_surface WHERE document_id = %s", (document_id,)
                )

    async def update_document_surface_text(
        self, document_id: str, matchable: str, orienting: str
    ) -> bool:
        """Retain vectors, quarantining admission when their authored input changes."""
        with self._query_timer.measure("update_document_surface_text"):
            async with self._pool.connection() as conn, conn.transaction():
                await self._invalidate_processing(
                    conn, document_id, ("keyword_indexing", "abstraction_evidence")
                )
                cur = await conn.execute(
                    "UPDATE document_surface SET authored_embedding = "
                    "authored_embedding AND matchable = %s, matchable = %s, orienting = %s"
                    " WHERE document_id = %s",
                    (matchable, matchable, orienting, document_id),
                )
                return bool(cur.rowcount)

    async def update_indexed_structure(
        self, document_id: str, derived: Sequence[tuple[str, str]]
    ) -> int:
        """Rewrite one document's derived structure, by ``(heading_path, structure)``."""
        if not derived:
            return 0
        with self._query_timer.measure("update_indexed_structure", params={"paths": len(derived)}):
            async with (
                observed_context(
                    self._pool.connection(),
                    "database.pool",
                    "database.return",
                    "database.return_failed",
                ) as conn,
                observed_context(
                    conn.transaction(), "database.begin", "database.commit", "database.rollback"
                ),
            ):
                await self._invalidate_processing(conn, document_id, ("keyword_indexing",))
                async with conn.cursor() as cur:
                    await cur.executemany(
                        "UPDATE chunks SET indexed_structure = %s"
                        " WHERE document_id = %s AND heading_path = %s",
                        [(structure, document_id, path) for path, structure in derived],
                    )
                    return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

    async def remove_document(self, document_id: str) -> None:
        """Remove a document's passages and document surface (idempotent)."""
        with self._query_timer.measure("remove_document"):
            async with (
                observed_context(
                    self._pool.connection(),
                    "database.pool",
                    "database.return",
                    "database.return_failed",
                ) as conn,
                observed_context(
                    conn.transaction(), "database.begin", "database.commit", "database.rollback"
                ),
            ):
                await self._invalidate_processing(
                    conn,
                    document_id,
                    (
                        "projection",
                        "keyword_indexing",
                        "passage_embeddings",
                        "abstraction_evidence",
                    ),
                )
                await conn.execute("DELETE FROM chunks WHERE document_id = %s", (document_id,))
                await conn.execute(
                    "DELETE FROM document_surface WHERE document_id = %s", (document_id,)
                )

    # -- migration off the single-surface layout (CAS-ADR-049) ---------------

    async def legacy_document_header_rows(self) -> list[tuple[str, list[float] | None]]:
        """Return ``(document_id, embedding)`` for each legacy header row."""
        with self._query_timer.measure("legacy_document_header_rows"):
            rows = await self._fetchall(
                "SELECT document_id, embedding FROM chunks WHERE heading_path = %s",
                (LEGACY_DOCUMENT_HEADER_HEADING_PATH,),
            )
            return [(r[0], list(r[1]) if r[1] is not None else None) for r in rows]

    async def delete_legacy_document_header_rows(self) -> int:
        """Delete every legacy header row; returns the number removed."""
        with self._query_timer.measure("delete_legacy_document_header_rows"):
            async with self._pool.connection() as conn:
                cur = await conn.execute(
                    "DELETE FROM chunks WHERE heading_path = %s",
                    (LEGACY_DOCUMENT_HEADER_HEADING_PATH,),
                )
                return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

    # -- migration to the relative indexed structure (CAS-ADR-049 Decision 3) --

    async def documents_with_passages_longer_than(self, byte_bound: int) -> list[str]:
        """Return the ids of documents holding a passage over ``byte_bound`` bytes."""
        with self._query_timer.measure("documents_with_passages_longer_than"):
            rows = await self._fetchall(
                "SELECT DISTINCT document_id FROM chunks "  # noqa: S608 -- fixed predicate constant
                f"WHERE {_passage_rows_only()} "
                "AND octet_length(heading_path) + octet_length(content) > %s "
                "ORDER BY document_id",
                (byte_bound,),
            )
            return [r[0] for r in rows]

    async def passages_awaiting_indexed_structure(self) -> list[tuple[str, str]]:
        """Return the distinct ``(document_id, heading_path)`` still underived."""
        with self._query_timer.measure("passages_awaiting_indexed_structure"):
            rows = await self._fetchall(
                "SELECT DISTINCT document_id, heading_path FROM chunks "
                "WHERE indexed_structure IS NULL"
            )
            return [(r[0], r[1]) for r in rows]

    async def passage_vector_is_current(self) -> bool:
        """Whether the keyword vector is built from the current expression."""
        with self._query_timer.measure("passage_vector_is_current"):
            async with self._pool.connection() as conn:
                return await self._vector_is_current(conn)

    @staticmethod
    async def _vector_is_current(conn: AsyncConnection) -> bool:
        """Read the stored generation expression on an open connection."""
        cur = await conn.execute(CHUNKS_TSV_GENERATION_EXPRESSION_PROBE)
        row = await cur.fetchone()
        if row is None:
            raise RuntimeError(
                "the passage table carries no generated keyword vector; a rebuild "
                "was interrupted outside a transaction and the table needs repair "
                "before a migration can proceed"
            )
        expression = row[0] or ""
        return all(marker in expression for marker in CHUNKS_TSV_CURRENT_MARKERS)

    async def document_surface_vector_is_current(self) -> bool:
        """Whether both surface vectors are built from the current expressions."""
        with self._query_timer.measure("document_surface_vector_is_current"):
            async with self._pool.connection() as conn:
                return await self._surface_vector_is_current(conn)

    @staticmethod
    async def _surface_vector_is_current(conn: AsyncConnection) -> bool:
        """Read both stored surface expressions on an open connection."""
        cur = await conn.execute(DOCUMENT_SURFACE_TSV_GENERATION_EXPRESSION_PROBE)
        expressions = {row[0]: row[1] or "" for row in await cur.fetchall()}
        missing = set(DOCUMENT_SURFACE_TSV_CURRENT_MARKERS) - set(expressions)
        if missing:
            raise RuntimeError(
                "the document surface carries no generated keyword vector "
                f"{sorted(missing)}; a rebuild was interrupted outside a transaction "
                "and the table needs repair before a migration can proceed"
            )
        return all(
            marker in expressions[column]
            for column, markers in DOCUMENT_SURFACE_TSV_CURRENT_MARKERS.items()
            for marker in markers
        )

    async def rebuild_document_surface_vector(self) -> bool:
        """Rebuild both surface vectors in one transaction, when either is stale.

        Locked and re-checked as ``migrate_indexed_structure`` locks and
        re-checks the passage table, and for the same reasons: the mode stops a
        second migrator deciding to rebuild without holding up searches or
        ingest, and the drop escalates on its own where the rewrite needs it.
        The table holds one row per document, so the rewrite is far cheaper than
        the passage table's.
        """
        with self._query_timer.measure("rebuild_document_surface_vector"):
            async with (
                observed_context(
                    self._pool.connection(),
                    "database.pool",
                    "database.return",
                    "database.return_failed",
                ) as conn,
                observed_context(
                    conn.transaction(), "database.begin", "database.commit", "database.rollback"
                ),
            ):
                # A full-table rewrite can outlast the pool's statement timeout;
                # lift it for this transaction only, the lock wait included.
                await conn.execute("SET LOCAL statement_timeout = 0")
                await conn.execute("LOCK TABLE document_surface IN SHARE UPDATE EXCLUSIVE MODE")
                if await self._surface_vector_is_current(conn):
                    return False
                for statement in DOCUMENT_SURFACE_TSV_REBUILD:
                    await conn.execute(statement)
                return True

    async def drop_unread_vector_indexes(self) -> bool:
        """Drop each unread vector index the vault's own schema still holds.

        One transaction per index, so the exclusive lock on one table is released
        before the other is asked for. The timeout covers the wait for that lock
        and is reported as any other statement timeout is; an index dropped
        before a later one timed out stays dropped.
        """
        with self._query_timer.measure("drop_unread_vector_indexes"):
            dropped = False
            for index in UNREAD_VECTOR_INDEXES:
                try:
                    async with (
                        observed_context(
                            self._pool.connection(),
                            "database.pool",
                            "database.return",
                            "database.return_failed",
                        ) as conn,
                        observed_context(
                            conn.transaction(),
                            "database.begin",
                            "database.commit",
                            "database.rollback",
                        ),
                    ):
                        # Qualified to the vault's own schema: the search path falls
                        # through to ``public``, and a bare name would resolve an
                        # index this vault never owned. With the vault's schema
                        # gone, ``public`` is itself the current schema, and no
                        # vault is ever named that.
                        cur = await conn.execute(
                            "SELECT current_schema(), current_schema() <> 'public' AND to_regclass("
                            "format('%%I.%%I', current_schema(), %s::text)) IS NOT NULL",
                            (index,),
                        )
                        schema, present = await cur.fetchone()
                        if not present:
                            continue
                        await conn.execute(
                            f"SET LOCAL statement_timeout = '{_VECTOR_INDEX_DROP_TIMEOUT}'"
                        )
                        await conn.execute(
                            pg_sql.SQL("DROP INDEX {}").format(pg_sql.Identifier(schema, index))
                        )
                        dropped = True
                except UndefinedObject:
                    # Another process migrating this vault dropped it while this
                    # one waited for the table. That is the state asked for.
                    continue
            return dropped

    async def migrate_indexed_structure(self, derived: Sequence[tuple[str, str, str]]) -> int:
        """Apply derived structure and, if needed, rebuild the keyword vector.

        One transaction, because the statement order is what makes this
        affordable and a half-applied order is worse than either end of it. The
        vector column is dropped *before* the backfill and re-added after, so
        the backfill maintains one fewer index -- dropping the column takes the
        GIN over it along -- and does not recompute a vector it is about to
        invalidate. The re-add then rewrites the table over final values,
        compacting the dead tuples the backfill created instead of leaving them
        for a later optimize.

        The rebuild is skipped when the stored expression is already current,
        so an ordinary re-run costs a catalog read. A vector built from an older
        expression is rebuilt whether or not any structure was outstanding. The table is locked
        explicitly before that check, which is belt-and-braces rather than a
        repair. Reading a generated column's expression out of the catalog
        renders it through ``pg_get_expr``, which opens the relation and takes a
        share lock of its own -- measured, on a server where the probe blocks
        under a concurrent exclusive lock and so reads a settled answer. But
        that serialization is an artifact of how a catalog view happens to be
        evaluated rather than a documented guarantee, and this table is rebuilt
        on a different major version from the one the tests run against. The
        contention it covers is not two operators but one, re-invoking after a
        client timed out on a call still running.

        ``SHARE UPDATE EXCLUSIVE``, and the mode is load-bearing rather than
        incidental -- do not "strengthen" it. What this lock has to do is stop
        two migrators from both deciding to rebuild, and that mode conflicts
        with itself, so it does exactly that. What it must *not* do is stop
        anyone else: the decision is followed by a plain ``UPDATE`` whenever the
        vector is already current and only rows are outstanding, and taking an
        exclusive lock there would hold every search and ingest on the vault
        behind a backfill that does not need it. On the rebuild path the
        ``DROP`` escalates to ``ACCESS EXCLUSIVE`` on its own, so the stronger
        lock is still taken exactly where it is needed and no earlier.

        Expensive and exclusive when the rebuild does run: the re-add rewrites
        the passage table and every index over it.

        Returns the number of rows the backfill wrote.
        """
        with self._query_timer.measure("migrate_indexed_structure", params={"pairs": len(derived)}):
            written = 0
            async with (
                observed_context(
                    self._pool.connection(),
                    "database.pool",
                    "database.return",
                    "database.return_failed",
                ) as conn,
                observed_context(
                    conn.transaction(), "database.begin", "database.commit", "database.rollback"
                ),
            ):
                # A full-table rewrite can outlast the pool's statement timeout;
                # lift it for this transaction only, the lock wait included.
                await conn.execute("SET LOCAL statement_timeout = 0")
                await conn.execute("LOCK TABLE chunks IN SHARE UPDATE EXCLUSIVE MODE")
                rebuilding = not await self._vector_is_current(conn)
                drop, add, index = CHUNKS_TSV_REBUILD

                if rebuilding:
                    affected = await conn.execute("SELECT DISTINCT document_id FROM chunks")
                    for (document_id,) in await affected.fetchall():
                        await self._invalidate_processing(conn, document_id, ("keyword_indexing",))
                    await conn.execute(drop)

                if derived:
                    pending = await conn.execute(
                        "SELECT DISTINCT document_id FROM chunks WHERE indexed_structure IS NULL "
                        "AND document_id = ANY(%s)",
                        (list({doc for doc, _, _ in derived}),),
                    )
                    for (document_id,) in await pending.fetchall():
                        if not rebuilding:
                            await self._invalidate_processing(
                                conn, document_id, ("keyword_indexing",)
                            )
                    async with conn.cursor() as cur:
                        for start in range(0, len(derived), _BACKFILL_BATCH_SIZE):
                            batch = derived[start : start + _BACKFILL_BATCH_SIZE]
                            # Restricted to rows still awaiting derivation, so a
                            # re-run cannot overwrite a value a later ingest
                            # already wrote from a newer title.
                            await cur.executemany(
                                "UPDATE chunks SET indexed_structure = %s "
                                "WHERE document_id = %s AND heading_path = %s "
                                "AND indexed_structure IS NULL",
                                [(structure, doc, path) for doc, path, structure in batch],
                            )
                            written += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

                if rebuilding:
                    await conn.execute(add)
                    await conn.execute(index)
            return written

    async def update_chunk_metadata(
        self,
        document_id: str,
        metadata: dict[str, str | None],
    ) -> None:
        """Update metadata columns on both of a document's retrieval surfaces.

        Both surfaces carry the same filter columns so a caller's predicates
        apply identically to each (CAS-ADR-049), which holds only while both
        are kept current. Updating passages alone would leave a document
        matchable by its title under the lifecycle, doc_type or project it had
        before the change -- archiving a document would not stop it answering
        an ``active``-filtered query. Both writes share one transaction, so the
        two surfaces cannot disagree even if the second fails.

        Content, and hence every generated vector, is never rewritten here.
        """
        with self._query_timer.measure("update_chunk_metadata"):
            cols = [c for c in _METADATA_COLUMNS if c in metadata]
            if not cols:
                return
            set_clause = ", ".join(f"{c} = %s" for c in cols)
            params: list[object] = [metadata[c] for c in cols]
            params.append(document_id)
            async with (
                observed_context(
                    self._pool.connection(),
                    "database.pool",
                    "database.return",
                    "database.return_failed",
                ) as conn,
                observed_context(
                    conn.transaction(), "database.begin", "database.commit", "database.rollback"
                ),
            ):
                await conn.execute(
                    f"UPDATE chunks SET {set_clause} WHERE document_id = %s",  # noqa: S608
                    params,
                )
                await conn.execute(
                    f"UPDATE document_surface SET {set_clause} WHERE document_id = %s",  # noqa: S608
                    params,
                )

    # -- read paths ---------------------------------------------------------

    @_processing_read
    async def search_semantic(
        self,
        query_embedding: list[float],
        limit: int = 10,
        filters: dict[str, str | list[str]] | None = None,
    ) -> list[SearchResult]:
        """Vector similarity search; score is ``1 - cosine_distance``.

        Covers both retrieval surfaces (CAS-ADR-049): a document's passages and
        its document-level row compete in one ranking. Similarity is not
        matching, so derived text is in scope here -- it exists to make a
        document findable and triageable, which is a ranking and orientation
        value this preserves.

        The ranking is exact: every embedded row the filters admit is measured
        against the query, and no approximate index takes part. A graph index
        answers from the neighbourhood its walk reaches, and on a corpus with
        many near-identical passages that walk can miss the nearest row
        altogether, whatever candidate list it is given. The cost is one pass
        over the admitted embeddings, so it grows with the vault and not with
        ``limit``.

        ``limit`` counts documents, and documents are what is ranked: each takes
        its best score across both surfaces, so one document's many near
        passages cannot displace another document.

        The section and passage counts cover the nearest ``limit`` passages.
        Every passage has some similarity to every query, so counting without a
        bound would report each document's size. A document is represented by
        its nearest passage when one of its passages is within that bound, or
        when that passage is what scored it, in which case it counts at least
        that one. Otherwise only its document-level row matched: the hit counts
        no passage and carries an empty heading path and excerpt, because a
        document-level row is not a passage (CAS-ADR-049).

        The order is total: documents sharing a score are separated by id, and
        passages by their index. A row with a zero vector has a NaN distance
        and takes no part.
        """
        with self._query_timer.measure(
            "search_semantic", params={"limit": limit, "filtered": bool(filters)}
        ):
            sql, params = self._semantic_statement(query_embedding, limit, filters)
            async with observed_context(
                self._read_connection(),
                "database.pool",
                "database.return",
                "database.return_failed",
            ) as conn:
                cur = await conn.execute(sql, params)
                rows = await cur.fetchall()
            return [self._row_to_semantic_result(r) for r in rows]

    def _semantic_statement(
        self,
        query_embedding: list[float],
        limit: int,
        filters: dict[str, str | list[str]] | None,
    ) -> tuple[str, list[object]]:
        """The exact document ranking behind ``search_semantic``, with its parameters.

        The distances are materialized before anything orders them. That is what
        keeps the vector index out: an ordering on a stored distance is one it
        cannot serve, so exactness follows from the statement rather than from a
        planner setting. Passage text is read only for the rows returned.
        """
        where, where_params = self._build_where(filters)
        admitted = f" AND {where}" if where else ""
        sql = (
            "WITH measured_passages AS MATERIALIZED ("  # noqa: S608
            "SELECT ctid AS row_ref, document_id, chunk_index,"
            f" {_SECTION_KEY} AS section_key, embedding <=> %s::vector AS distance"
            f" FROM chunks WHERE {_passage_rows_only()} AND embedding IS NOT NULL{admitted}),"
            " measured_surfaces AS MATERIALIZED ("
            "SELECT document_id, embedding <=> %s::vector AS distance FROM document_surface"
            f" WHERE authored_embedding AND embedding IS NOT NULL{admitted}),"
            # NaN is what a zero vector measures, and it is no similarity at all.
            " passages AS NOT MATERIALIZED ("
            "SELECT * FROM measured_passages WHERE distance <> 'NaN'::float8),"
            " surfaces AS NOT MATERIALIZED ("
            "SELECT * FROM measured_surfaces WHERE distance <> 'NaN'::float8),"
            " docs AS (SELECT document_id, min(distance) AS distance FROM"
            " (SELECT document_id, distance FROM passages"
            " UNION ALL SELECT document_id, distance FROM surfaces) both_surfaces"
            " GROUP BY document_id ORDER BY distance, document_id LIMIT %s),"
            " nearest AS (SELECT document_id, section_key FROM passages"
            " ORDER BY distance, document_id, chunk_index LIMIT %s),"
            # A section divided into several passages counts once.
            " counts AS (SELECT document_id, count(DISTINCT section_key) AS matched_sections,"
            " count(*) AS matched_passages FROM nearest GROUP BY document_id),"
            # Two passages can share a distance and a heading, so the passage
            # index settles which one represents the document.
            " best AS (SELECT DISTINCT ON (document_id) document_id, row_ref, section_key,"
            " passages.distance"
            " FROM passages JOIN docs USING (document_id)"
            " ORDER BY document_id, passages.distance, chunk_index)"
            " SELECT d.document_id, COALESCE(c.heading_path, ''), COALESCE(c.content, ''),"
            " 1 - d.distance,"
            " (b.document_id IS NULL) AS is_document_surface, b.section_key,"
            " CASE WHEN b.document_id IS NULL THEN 0 ELSE COALESCE(n.matched_sections, 1) END,"
            " CASE WHEN b.document_id IS NULL THEN 0 ELSE COALESCE(n.matched_passages, 1) END"
            " FROM docs d LEFT JOIN counts n USING (document_id)"
            # A passage neither near the query nor the source of the score is
            # no evidence of a match, so it does not stand for the document.
            " LEFT JOIN best b ON b.document_id = d.document_id"
            " AND (n.document_id IS NOT NULL OR b.distance = d.distance)"
            " LEFT JOIN LATERAL (SELECT heading_path, content FROM chunks"
            " WHERE ctid = b.row_ref) c ON true"
            " ORDER BY d.distance, d.document_id"
        )
        params: list[object] = [
            query_embedding,
            *where_params,
            query_embedding,
            *where_params,
            limit,
            limit,
        ]
        return sql, params

    @_processing_read
    async def search_bm25(
        self,
        query: str,
        limit: int = 10,
        filters: dict[str, str | list[str]] | None = None,
    ) -> list[SearchResult]:
        """Keyword search scoped to the document (CAS-ADR-048).

        The match unit is the document: one intersected arm per operand of the
        parsed query, each asking whether *some* chunk of the document
        satisfies that operand. Intersecting on document id makes the
        conjunction hold across the document's chunks rather than within any
        one of them, which is what the document-shaped result already claims.
        The shape also carries the phrase exception without a special case: an
        operand that is a phrase is satisfied only by a chunk holding its terms
        adjacently, so adjacency stays chunk-scoped while bare terms do not.

        A top-level alternation is distributed rather than refused, so the
        scope reaches it too: ``a | (b & c)`` is an arm for ``a`` unioned with
        the intersection of arms for ``b`` and ``c``. The rendering is already
        in disjunctive normal form -- the text-search configuration has no
        grouping operator to produce anything else -- so this is a split of the
        query rather than an expansion of it, and the arm count stays linear in
        the query's length. A conjunction is the single-branch case of the same
        shape.

        Each arm is an indexed predicate over the generated tsvector, which
        covers heading_path (weight A) and content (weight D), so a term
        present only in a heading is findable.

        Each operand is satisfied by the document's *authored* text wherever it
        lives: a passage, or the document surface carrying its title and tags
        (CAS-ADR-049). The arm is therefore a union of the two surfaces, and
        the intersection across operands runs over that union -- so a query
        whose terms are split between a title and a body still matches, which a
        pair of independently-ranked surfaces could not express. Derived text
        reaches only the document surface's ranking vector and so can never
        satisfy an operand.

        Two matching paths answer a query, and one arm grafts onto the first.
        The whole set is stated here and only here: each path's own docstring
        carries its internals, none of them carries its placement relative to
        the others, and a reader who needs the shape should not have to
        assemble it from three of them.

        ``_search_bm25_across_document``. Scope: the document. Tokenization:
        the query as the text-search configuration renders it, split into
        branches of operands and cast back verbatim, since re-parsing a
        rendered lexeme would stem it a second time. Admitted when the query
        requires at least one lexeme and ``_split_branches`` accepts its shape.

        The folded arm. Not a third scope: the same document scope reached by a
        different tokenization, spliced into the path above as an extra
        ``UNION`` over the document surface alone. Admitted when folding
        changes the query and the folded text still renders. Confining it to
        the document surface is what keeps passage matching on literal
        tokenization.

        Two directions need it, for two different reasons. A caller typing
        ``documentLevelTextHandling`` reaches a title written ``Document Level
        Text Handling`` only through this arm, because no index-side widening
        can: the expansion adds a compound's folded and split forms and never
        synthesizes a joining of words the author wrote apart. A caller typing
        ``epsilon-level`` reaches ``Epsilon Level`` only through this arm too,
        because the configuration reads a hyphenated pair as the hyphenated
        whole *followed by* its parts -- so the query demands a lexeme the
        expansion never produced.

        The underscore is the separator that needs no arm: it renders as the
        parts alone, which the expansion already writes into adjacent
        positions. Hyphen and underscore are one character class to the folding
        transform and two different things to the tokenizer, and the hyphenated
        form is the one nearly every identifier-shaped title carries.

        ``_search_bm25_within_chunk``. Scope: one unit of text -- a passage, or
        the document surface as a second such unit. Tokenization: the whole
        query, rendered in SQL and never decomposed. Admitted when the query
        requires no lexeme at all, or when ``_split_branches`` refuses its
        shape, which now means a negation and nothing else.

        The set is exhaustive because the dispatch is two decisions over the
        parse, taken in order and jointly total -- whether the query requires a
        lexeme, and whether its rendered shape decomposes. Nothing else is
        consulted, and the folded arm answers nothing on its own: it widens
        what the first path matches and is unreachable without it.

        The two are ordered, not independent. Every query requiring no lexeme
        also fails the decomposition -- an empty rendering yields no operand,
        and a rendering of only negations carries the character that refuses
        one -- so the first decision routes nothing the second would not.
        It stays because it names a different thing: nothing to intersect on
        rather than a shape that will not split, and it says so before a
        rendering is scanned for a shape it does not have.

        The two paths stay two because merging them changes what a caller sees,
        not merely how the answer is computed. The document-scoped path ranks
        on the query's required lexemes joined by ``|`` rather than on the
        query itself, which is empty for a query asking only for absences and
        would collapse every row to a document-level one; its excerpt is the
        best-ranking chunk under that alternation, which for a negated query
        can be a chunk holding the very term the caller excluded; and its
        ``matched_chunk_count`` counts chunks carrying a required lexeme, which
        a negation-only query has none of.

        What they no longer differ in is the budget. Both answer with one row
        per matching document and spend ``limit`` on documents, because a row
        budget over per-passage rows let one document's passages fill it and
        left every other document -- including the active head of that
        document's own supersedes chain -- unfetched, which no downstream
        re-rank can undo. The scope stayed where it was; only the budget moved.

        The fallback covers the negation and nothing else, because the
        negation's scope is the only one genuinely undecided. An alternation's
        was not: refusing to *split* a top-level ``|`` is forced by precedence,
        but refusing to *distribute* it was where the splitting stopped rather
        than a position anyone held, and it left a discontinuity a caller could
        reach -- ``b c`` matched a document carrying the terms in separate
        passages while the weaker ``a or (b c)`` did not. CAS-ADR-048 now
        states the scope for both shapes; the recall it adds is a document
        satisfying a branch across its passages, and, because the folded arm
        rides on this path, a title an alternation could not previously fold
        its way to.
        """
        with self._query_timer.measure(
            "search_bm25", params={"limit": limit, "filtered": bool(filters)}
        ):
            if not query or not query.strip():
                return []
            # Both renderings the dispatch can need, asked for once. Reading
            # the parse from the rendering rather than through
            # ``parse_keyword_query`` is what keeps it to one: that method
            # renders the query itself, and rendering is the only thing either
            # decision below needs the backend for.
            rendered, folded = await self._render_query_forms(query)
            branches = _split_branches(rendered)
            # No span renderings: the dispatch routes on terms and scope and
            # never reads adjacency, so rendering the spans would add columns
            # for a field this path discards.
            parse = _parse_rendered(rendered, branches, ())
            if not parse.terms:
                # Nothing to rank against, and nothing to intersect on: either
                # every word was discarded, or the query asked only for
                # absences, which the decomposition refuses.
                return await self._search_bm25_within_chunk(query, limit, filters)
            if branches is None:
                return await self._search_bm25_within_chunk(query, limit, filters)
            return await self._search_bm25_across_document(
                branches,
                _or_form(parse.terms),
                limit,
                filters,
                folded,
            )

    async def _render_query_forms(self, query: str) -> tuple[str, str | None]:
        """Both renderings a keyword search needs, in one round-trip.

        Returns the query as the text-search configuration reads it, and its
        separator-folded rendering -- the latter ``None`` when folding changes
        nothing or leaves no lexemes, so the caller drops the extra union arm
        rather than repeating one it already has.

        Folding is a pure text transform, so whether a second rendering is
        wanted is known before the statement is built. A query with nothing to
        fold therefore asks for one column rather than two and costs what it
        did when the renderings were separate calls; one with something to fold
        pays a column instead of a round-trip.
        """
        folded = fold_for_query(query)
        wants_folded = bool(folded.strip()) and folded != query
        renderings = await self._render_many([query, folded] if wants_folded else [query])
        return renderings[0], (renderings[1] or None) if wants_folded else None

    async def _render_many(self, texts: Sequence[str]) -> list[str]:
        """Each text as the text-search configuration parses it, in one round-trip.

        One column per text, in order; a text that renders nothing, or a
        backend that returns no row, yields the empty string in its place.
        """
        column = f"websearch_to_tsquery('{TEXT_SEARCH_CONFIG}', %s)::text"
        rows = await self._fetchall(
            f"SELECT {', '.join([column] * len(texts))}",  # noqa: S608
            list(texts),
        )
        if not rows:
            return [""] * len(texts)
        return [value or "" for value in rows[0]]

    async def _search_bm25_across_document(
        self,
        branches: list[list[str]],
        or_form: str,
        limit: int,
        filters: dict[str, str | list[str]] | None,
        folded: str | None = None,
    ) -> list[SearchResult]:
        """Resolve each operand across both surfaces, intersect, union, then rank.

        What this path matches, in what tokenization, when it is admitted, and
        how it sits relative to the other one are stated at ``search_bm25`` and
        are not restated here. What follows is this path's own shape.

        A branch's operands intersect and the branches union, which is the
        query's own structure read straight off: the rendering arrives in
        disjunctive normal form, so nothing is expanded to reach this shape and
        the arm count stays linear in the query's length. A query with no
        alternation is the single-branch case and emits exactly what it did
        before the union existed.

        ``limit`` bounds documents rather than rows: a matching document is
        returned once, carrying its best-ranking passage as the excerpt and a
        count of how many of its passages carry a query term. A document
        matched only through its document surface is returned with no excerpt
        and a passage count of zero -- the count names passages, so a
        document-level hit must not inflate it.

        Passage ranking and counting run over ``or_form``, the whole query's lexemes
        alternated, and so do not distinguish the branch a document matched on:
        a document is excerpted by its best chunk under any of the query's
        terms, and counted by the chunks carrying one. That is the same
        treatment a conjunction already gets -- its arms intersect, while its
        ranking asks only that a chunk carry *some* term -- rather than a
        looseness the alternation introduces.

        The document surface takes the greater score under the original and
        folded required lexemes. Keeping two scores preserves the original
        signal without diluting it with extra terms, while a folded-only hit
        ranks on the words that admitted it. Folded terms never reach passage
        scoring, excerpt ordering or counts: passage tokenization stays literal.
        """
        where, where_params = self._build_where(filters)
        # Interpolated into the fragments below. Column names come from a fixed
        # allowlist and every value stays bound, so the S608 suppressions below
        # cover a clause with nothing caller-supplied in its text.
        predicate = f" AND {where}" if where else ""

        # One arm per operand, each spanning both authored surfaces. DISTINCT
        # rather than relying on the set operators to deduplicate: a
        # single-operand query has no INTERSECT, and duplicate document ids
        # would multiply every row the ranking join produces.
        arm = (
            "(SELECT DISTINCT document_id FROM chunks"  # noqa: S608
            f" WHERE {_passage_rows_only()} AND keyword_indexed AND tsv @@ %s::tsquery{predicate}"
            " UNION"
            " SELECT DISTINCT document_id FROM document_surface"
            f" WHERE tsv_match @@ %s::tsquery{predicate})"
        )
        # Each branch's arms intersect; the branches union. Parenthesized for
        # the reader rather than for the parser -- INTERSECT already binds
        # tighter than UNION -- and in the same shape the folded arm below
        # splices onto.
        params: list[object] = []
        groups: list[str] = []
        for branch in branches:
            for operand in branch:
                params += [operand, *where_params, operand, *where_params]
            groups.append("(" + "\nINTERSECT\n".join([arm] * len(branch)) + ")")
        matched = "\nUNION\n".join(groups)

        # The normalized whole-query arm, document surface only.
        if folded:
            # ``predicate`` is built from a fixed column allowlist and every
            # value stays bound, so nothing caller-supplied reaches the text.
            matched = (
                f"({matched})\nUNION\n"  # noqa: S608
                "(SELECT DISTINCT document_id FROM document_surface"
                f" WHERE tsv_match @@ %s::tsquery{predicate})"
            )
            params += [folded, *where_params]

        surface_rank = "ts_rank(tsv_rank, %s::tsquery)"
        surface_params: list[object] = [or_form]
        if folded:
            folded_parse = _parse_rendered(folded, _split_branches(folded), ())
            if folded_parse.terms:
                surface_rank = f"GREATEST({surface_rank}, ts_rank(tsv_rank, %s::tsquery))"
                surface_params.append(_or_form(folded_parse.terms))

        sql = (
            f"WITH matched AS (\n{matched}\n),"  # noqa: S608
            " surf AS ("
            f" SELECT document_id, {surface_rank} AS surf_score"
            " FROM document_surface WHERE document_id IN (SELECT document_id FROM matched)"
            " ), ranked AS ("
            " SELECT c.document_id, c.heading_path, c.content,"
            " max(ts_rank(c.tsv, %s::tsquery)) OVER (PARTITION BY c.document_id) AS chunk_score,"
            # A section divided to fit the embedder is several passages of one
            # section, and the count is of sections: the densest rank over the
            # section key is how many distinct sections carry a match.
            " dense_rank() OVER (PARTITION BY c.document_id"
            " ORDER BY coalesce(c.section_index, c.chunk_index)) AS section_rank,"
            " coalesce(c.section_index, c.chunk_index) AS section_key,"
            " row_number() OVER (PARTITION BY c.document_id ORDER BY"
            " ts_rank(c.tsv, %s::tsquery) DESC, c.chunk_index) AS rn"
            " FROM chunks c JOIN matched USING (document_id)"
            f" WHERE {_passage_rows_only('c')} AND c.keyword_indexed "
            f"AND c.tsv @@ %s::tsquery{predicate}"
            " ) SELECT m.document_id,"
            " COALESCE(r.heading_path, ''), COALESCE(r.content, ''),"
            " GREATEST(COALESCE(r.chunk_score, 0), COALESCE(s.surf_score, 0)) AS doc_score,"
            " COALESCE(n.matched_chunks, 0) AS matched_chunks,"
            # No surviving passage row means nothing but the document surface
            # answered, which is what makes the row a document-level one.
            " (r.document_id IS NULL) AS is_document_surface, r.section_key,"
            " COALESCE(n.matched_passages, 0) AS matched_passages"
            " FROM matched m"
            " LEFT JOIN (SELECT * FROM ranked WHERE rn = 1) r USING (document_id)"
            " LEFT JOIN (SELECT document_id, max(section_rank) AS matched_chunks,"
            " count(*) AS matched_passages"
            " FROM ranked GROUP BY document_id) n USING (document_id)"
            " LEFT JOIN surf s USING (document_id)"
            " ORDER BY doc_score DESC, m.document_id LIMIT %s"
        )
        params += [*surface_params, or_form, or_form, or_form, *where_params, limit]
        rows = await self._fetchall(sql, params)
        return [self._row_to_document_result(r) for r in rows]

    async def _search_bm25_within_chunk(
        self,
        query: str,
        limit: int,
        filters: dict[str, str | list[str]] | None,
    ) -> list[SearchResult]:
        """Evaluate the whole query against a single text unit.

        Which queries reach this path, and why it and the document-scoped one
        are the whole set, are stated at ``search_bm25`` and are not restated
        here. What follows is why the scope is the one it is.

        What is unsettled for the shapes that arrive here is the *scope* of the
        match, so this keeps the scope they already had rather than inventing
        one: the query is satisfied within one unit of text, not assembled
        across a document.

        The scope is not the budget, and only the scope was ever unsettled.
        Answering per unit once meant reporting per unit too -- one row for
        each matching passage under a single outer limit -- so ``limit``
        counted rows here and documents everywhere else, and a document with
        more matching passages than the budget was the whole answer. The rows
        are therefore collapsed to one per document before the limit applies,
        exactly as the document-scoped path does: the match still has to be
        satisfied inside one unit, and the caller is still handed documents.

        The document surface is a second such unit, not a second scope. A
        document's authored text spans both surfaces (CAS-ADR-049 Decision 7),
        so reading passages alone left a title unreachable by any query of
        these shapes -- a hole in the guarantee that a document is findable by
        its own name, and one no ordinary conjunction would reveal. Adding the
        surface as another unit closes it while leaving the open question --
        whether a negation should be document-scoped -- exactly as open.

        Provenance does not lapse here either. The surface arm matches on
        ``tsv_match``, which covers the authored half alone, and ranks on
        ``tsv_rank``, which also covers the derived half: derived text ranks
        and orients, and never satisfies a match (Decision 4).
        """
        where, where_params = self._build_where(filters)
        predicate = f" AND {where}" if where else ""
        # The interpolations are a module constant and a predicate built from a
        # fixed column allowlist; every value stays bound.
        ranked = (
            "SELECT c.document_id, c.heading_path, c.content,"  # noqa: S608
            " max(ts_rank(c.tsv, q)) OVER (PARTITION BY c.document_id) AS chunk_score,"
            # A section divided to fit the embedder is several passages of one
            # section, and the count is of sections: the densest rank over the
            # section key is how many distinct sections carry a match.
            " dense_rank() OVER (PARTITION BY c.document_id"
            " ORDER BY coalesce(c.section_index, c.chunk_index)) AS section_rank,"
            " coalesce(c.section_index, c.chunk_index) AS section_key,"
            " row_number() OVER (PARTITION BY c.document_id ORDER BY"
            " ts_rank(c.tsv, q) DESC, c.chunk_index) AS rn"
            f" FROM chunks c, websearch_to_tsquery('{TEXT_SEARCH_CONFIG}', %s) AS q"
            f" WHERE c.keyword_indexed AND c.tsv @@ q AND {_passage_rows_only('c')}{predicate}"
        )
        surf = (
            "SELECT s.document_id, ts_rank(s.tsv_rank, q) AS surf_score"  # noqa: S608
            f" FROM document_surface s, websearch_to_tsquery('{TEXT_SEARCH_CONFIG}', %s) AS q"
            f" WHERE s.tsv_match @@ q{predicate}"
        )
        sql = (
            f"WITH ranked AS ({ranked}), surf AS ({surf}),"  # noqa: S608
            " matched AS ("
            " SELECT document_id FROM ranked UNION SELECT document_id FROM surf"
            " ) SELECT m.document_id,"
            " COALESCE(r.heading_path, ''), COALESCE(r.content, ''),"
            " GREATEST(COALESCE(r.chunk_score, 0), COALESCE(s.surf_score, 0)) AS doc_score,"
            " COALESCE(n.matched_chunks, 0) AS matched_chunks,"
            # No surviving passage row means nothing but the document surface
            # answered, which is what makes the row a document-level one. The
            # surface is a second unit of text rather than a second scope, so
            # it can win the document and cannot win the excerpt: a document
            # whose passages matched is represented by its best one.
            " (r.document_id IS NULL) AS is_document_surface, r.section_key,"
            " COALESCE(n.matched_passages, 0) AS matched_passages"
            " FROM matched m"
            " LEFT JOIN (SELECT * FROM ranked WHERE rn = 1) r USING (document_id)"
            " LEFT JOIN (SELECT document_id, max(section_rank) AS matched_chunks,"
            " count(*) AS matched_passages"
            " FROM ranked GROUP BY document_id) n USING (document_id)"
            " LEFT JOIN surf s USING (document_id)"
            # Total, for the reason the semantic verb's own sort gives. For
            # much of what reaches this path the id is not breaking a tie
            # between scores but supplying the order outright: ``ts_rank``
            # returns its floor wherever the negation is what the match turns
            # on, identically for every row. It is not the whole path, though
            # -- an alternation one of whose branches carries no exclusion
            # ranks above the floor -- so the score clause leads rather than
            # decorates.
            " ORDER BY doc_score DESC, m.document_id LIMIT %s"
        )
        params: list[object] = [query, *where_params, query, *where_params, limit]
        rows = await self._fetchall(sql, params)
        return [self._row_to_document_result(r) for r in rows]

    async def parse_keyword_query(self, query: str) -> KeywordQueryParse:
        """How the text-search configuration read this query.

        ``search_bm25`` builds its query with ``websearch_to_tsquery``, which
        joins bare terms with AND -- so a document matches only if its chunks
        between them carry every lexeme. Reporting those lexemes lets a caller
        see why a query matched nothing, which the raw query text cannot tell
        them: stopwords are dropped and the rest are stemmed, so the terms
        actually required are neither the words typed nor a whitespace split
        of them.

        The forms the query language admits beyond bare terms are reported
        rather than assumed away, because each makes a different sentence true
        of an empty result. Terms the query excludes (``-word``, ``-"a
        phrase"``) are not something the caller must supply, so they leave
        ``terms`` and are reported in ``excluded``. A query using ``or``
        renders an alternation, which makes it non-conjunctive. A quoted
        phrase renders adjacency, which is stronger than carrying every term
        and is the one predicate still scoped to a single chunk: a document
        can hold them all, apart, and still not match.

        The scope is reported from the same decomposition ``search_bm25``
        routes on, so a query this binding answers within one passage says so
        rather than being described at the scope the usual query gets.
        """
        with self._query_timer.measure("parse_keyword_query"):
            if not query or not query.strip():
                # Nothing was rendered, so nothing was refused a scope. The
                # blank query is reported at the ordinary one rather than at a
                # narrowing no shape asked for.
                return KeywordQueryParse(
                    terms=(), excluded=(), all_required=True, adjacent=False, document_scoped=True
                )
            # Each required span is rendered twice, quoted and bare, in the same
            # statement as the query: adjacency is whether the quotes changed
            # the rendering, which only the backend's own parse can say.
            spans = _required_phrase_spans(query)
            texts = [query]
            for span in spans:
                texts += [f'"{span}"', span]
            rendered, *span_forms = await self._render_many(texts)
            span_renderings = list(zip(span_forms[::2], span_forms[1::2], strict=True))
            return _parse_rendered(rendered, _split_branches(rendered), span_renderings)

    async def get_chunks_by_heading_prefix(
        self, document_id: str, heading_prefix: str
    ) -> list[Chunk]:
        """Return chunks at the heading or any child heading, document order.

        Scoped to the passage surface by ``_passage_rows_only``, which is where
        that scoping is explained.
        """
        with self._query_timer.measure("get_chunks_by_heading_prefix"):
            child_pattern = self._escape_like(heading_prefix) + HEADING_PATH_SEPARATOR + "%"
            rows = await self._fetchall(
                f"SELECT {_SELECT_CHUNK_COLUMNS} FROM chunks "  # noqa: S608 -- fixed column and predicate constants
                f"WHERE document_id = %s AND {_passage_rows_only()} "
                "AND (heading_path = %s OR heading_path LIKE %s) "
                "ORDER BY chunk_index",
                (document_id, heading_prefix, child_pattern),
            )
            return [self._row_to_chunk(r) for r in rows]

    async def get_heading_paths(self, document_id: str) -> list[str]:
        """Return distinct heading paths in document order.

        Scoped to the passage surface by ``_passage_rows_only``, which is where
        that scoping is explained.
        """
        with self._query_timer.measure("get_heading_paths"):
            rows = await self._fetchall(
                "SELECT heading_path FROM chunks "  # noqa: S608 -- fixed predicate constant
                f"WHERE document_id = %s AND {_passage_rows_only()} "
                "GROUP BY heading_path ORDER BY MIN(chunk_index)",
                (document_id,),
            )
            return [r[0] for r in rows]

    async def has_chunks(self, document_id: str) -> bool:
        """Return True if at least one chunk exists for the document."""
        with self._query_timer.measure("has_chunks"):
            rows = await self._fetchall(
                "SELECT 1 FROM chunks WHERE document_id = %s LIMIT 1", (document_id,)
            )
            return bool(rows)

    async def get_all_chunks(self, document_id: str) -> list[Chunk]:
        """Return a document's passages in document order.

        Scoped to the passage surface by ``_passage_rows_only``, which is what
        keeps a legacy document-level row out of reconstructed projection text
        and out of the abstraction stage's input.
        """
        with self._query_timer.measure("get_all_chunks"):
            rows = await self._fetchall(
                f"SELECT {_SELECT_CHUNK_COLUMNS} FROM chunks "  # noqa: S608 -- fixed constants
                f"WHERE document_id = %s AND {_passage_rows_only()} ORDER BY chunk_index",
                (document_id,),
            )
            return [self._row_to_chunk(r) for r in rows]

    # -- stats / bloat ------------------------------------------------------

    async def count_rows(self) -> int:
        """Total content-store rows across every surface; 0 for an absent surface.

        Counts the store rather than one of its tables, because this is the
        live-row figure the dead-tuple count below is read against: a fraction
        whose numerator spans both surfaces and whose denominator spans one
        describes neither.
        """
        with self._query_timer.measure("count_rows"):
            counts = [
                await self._scalar_or_zero(f"SELECT count(*) FROM {surface}")  # noqa: S608
                for surface in _CONTENT_STORE_SURFACES
            ]
            return sum(counts)

    async def count_retained_versions(self) -> int:
        """Dead MVCC tuples awaiting VACUUM -- retained old row versions.

        Rises with un-optimized write churn, independent of corpus size, and is
        reset by ``optimize``. Both surfaces accumulate them by construction
        rather than by accident: a passage re-index and a document-level write
        are each a delete-then-insert, and the document-level one runs on every
        metadata change and every abstract refresh. Read via ``pgstattuple``;
        an absent surface contributes 0.
        """
        with self._query_timer.measure("count_retained_versions"):
            return await self._scalar_or_zero(
                _surface_bloat_sql(_DEAD_TUPLES), _CONTENT_STORE_SURFACES
            )

    async def count_small_fragments(self) -> int:
        """Reclaimable free-space pages -- the un-compacted-fragment analog.

        After churn is vacuumed, dead tuples become in-page free space;
        ``optimize`` (VACUUM FULL) returns it to the OS. Reported as whole
        pages so a tightly packed store reads near zero. An absent surface
        contributes 0.
        """
        with self._query_timer.measure("count_small_fragments"):
            return await self._scalar_or_zero(
                _surface_bloat_sql(_FREE_PAGES), _CONTENT_STORE_SURFACES
            )

    async def measured_byte_size(self) -> int:
        """On-disk footprint of the content store (heap + indexes + toast).

        Summed across the surfaces. Neither store reported the document-level
        surface's footprint before it was summed here: the graph store's own
        size names its five tables explicitly and this one named the passages.
        """
        with self._query_timer.measure("measured_byte_size"):
            return await self._scalar_or_zero(_SURFACE_SIZE_SQL, _CONTENT_STORE_SURFACES)

    async def optimize(self, cleanup_older_than: timedelta) -> ContentStoreOptimizeSnapshot:
        """Reclaim bloat with ``VACUUM (FULL, ANALYZE)``; snapshot pre/post.

        Removes dead tuples, returns free space to the OS, and shrinks the
        relations, so the retained-version, fragment, and byte signals all drop.
        Reclaims the surfaces the schema actually holds, so the scope matches
        the readings the snapshot is taken with rather than merely naming the
        same set. ``cleanup_older_than`` is accepted for the port contract but
        has no Postgres analog: VACUUM has no age threshold and reclaims every
        eligible dead tuple, a superset of the LanceDB age-based pruning.
        Runs on an autocommit connection (VACUUM cannot run inside a
        transaction block). A full rewrite can outlast the pool's statement
        timeout, so the timeout is lifted for this connection's work and
        restored before the connection returns to the pool.
        """
        del cleanup_older_than  # no Postgres age-threshold analog; see docstring
        with self._query_timer.measure("optimize"):
            async with self._pool.connection() as conn:
                await conn.set_autocommit(True)
                await conn.execute("SET statement_timeout = 0")
                try:
                    pre = await self._bloat_snapshot(conn)
                    present = await self._present_surfaces(conn, _CONTENT_STORE_SURFACES)
                    if present:
                        await conn.execute(f"VACUUM (FULL, ANALYZE) {', '.join(present)}")
                    post = await self._bloat_snapshot(conn)
                finally:
                    await conn.execute("RESET statement_timeout")
            return ContentStoreOptimizeSnapshot(
                pre_bytes=pre["bytes"],
                post_bytes=post["bytes"],
                pre_versions=pre["versions"],
                post_versions=post["versions"],
                pre_fragments=pre["fragments"],
                post_fragments=post["fragments"],
                pre_small_fragments=pre["small_fragments"],
                post_small_fragments=post["small_fragments"],
            )

    # -- internals ----------------------------------------------------------

    @staticmethod
    async def _present_surfaces(conn: AsyncConnection, surfaces: Sequence[str]) -> tuple[str, ...]:
        """Those of ``surfaces`` the connection's schema actually holds.

        VACUUM resolves its whole relation list before it processes any of it,
        so naming one absent surface reclaims nothing at all -- not the absent
        one and not the present ones either. Every reading above tolerates an
        absent surface individually; filtering here is what gives the
        reclamation the same scope, rather than one that merely names the same
        set. A partly provisioned schema is where the two come apart, and it is
        the shape a single-surface reclamation could afford to ignore.
        """
        values = ", ".join(["(%s)"] * len(surfaces))
        # noqa below: the only interpolation is a placeholder list sized from the
        # surface set; every surface name travels as a bound parameter.
        sql = (
            f"SELECT n.name FROM (VALUES {values}) AS n(name) WHERE to_regclass(n.name) IS NOT NULL"  # noqa: S608, E501
        )
        async with conn.cursor() as cur:
            await cur.execute(sql, tuple(surfaces))
            return tuple(row[0] for row in await cur.fetchall())

    @staticmethod
    async def _bloat_snapshot(conn: AsyncConnection) -> dict[str, int]:
        """Capture (bytes, versions, fragments, small_fragments) for the store.

        Summed over the same surfaces the reclamation runs against, so the
        pre/post pair a caller compares is denominated in the scope that was
        actually reclaimed.
        """
        async with conn.cursor() as cur:
            await cur.execute(
                _surface_bloat_sql(
                    "pg_total_relation_size(r.rel)", _DEAD_TUPLES, _TABLE_PAGES, _FREE_PAGES
                ),
                _CONTENT_STORE_SURFACES,
            )
            row = await cur.fetchone()
        if row is None:  # pragma: no cover -- an aggregate always returns one row
            return {"bytes": 0, "versions": 0, "fragments": 0, "small_fragments": 0}
        return {
            "bytes": int(row[0]),
            "versions": int(row[1]),
            "fragments": int(row[2]),
            "small_fragments": int(row[3]),
        }

    async def _fetchall(self, sql: str, params: object = ()) -> list[tuple]:
        active = _PROCESSING_READ.get()
        if active is not None and active[0] is self:
            cur = await active[1].execute(sql, params)
            return await cur.fetchall()
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, params)
            return await cur.fetchall()

    async def _scalar_or_zero(self, sql: str, params: object = ()) -> int:
        import psycopg

        try:
            rows = await self._fetchall(sql, params)
        except psycopg.errors.UndefinedTable:
            return 0
        return int(rows[0][0]) if rows and rows[0][0] is not None else 0

    @staticmethod
    def _row_to_document_result(row: tuple) -> SearchResult:
        """A row from either keyword path, which both answer per document.

        The passage count is selected alongside the discriminant rather than
        following from it: the row stands for a whole document, so how many of
        its sections matched is not recoverable from the row itself.
        """
        return SearchResult(
            document_id=row[0],
            heading_path=row[1],
            content=row[2],
            score=float(row[3]),
            matched_chunk_count=int(row[4]),
            is_document_surface=bool(row[5]),
            section_index=row[6],
            matched_passage_count=int(row[7]),
        )

    @staticmethod
    def _row_to_semantic_result(row: tuple) -> SearchResult:
        """A row from the semantic search, which answers per document.

        The section count is selected alongside the discriminant rather than
        following from it: the row stands for a whole document, so how many of
        its sections are near the query is not recoverable from the row itself. A
        document only its surface answered counts none, since a document-level
        row is not a passage (CAS-ADR-049 Decision 5).
        """
        return SearchResult(
            document_id=row[0],
            heading_path=row[1],
            content=row[2],
            score=float(row[3]),
            matched_chunk_count=int(row[6]),
            is_document_surface=bool(row[4]),
            section_index=row[5],
            matched_passage_count=int(row[7]),
        )

    @staticmethod
    def _row_to_chunk(row: tuple) -> Chunk:
        return Chunk(
            document_id=row[0],
            heading_path=row[1],
            indexed_structure=row[2],
            content=row[3],
            chunk_index=row[4],
            doc_type=row[5],
            lifecycle_status=row[6],
            project=row[7],
            section_index=row[8],
            keyword_indexed=row[9],
            keyword_content=row[10],
        )

    _escape_like = staticmethod(escape_like)

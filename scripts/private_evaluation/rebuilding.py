"""Reconstruct only a second disposable copy and account for search differences."""

import json
import math
from collections import defaultdict, deque

from psycopg.rows import dict_row

from sage.adapters.content_store_postgres import PostgresContentStore
from sage.adapters.interfaces import LEGACY_DOCUMENT_HEADER_CHUNK_INDEX
from sage.services.document_surface import compose_document_surface, embedding_text
from sage.services.passage_division import redivide_stored
from sage.services.passage_split import SECTION_SEPARATOR
from sage.services.selective_embedding import (
    paragraphs_were_split,
    reindex_passages,
    title_tokens,
)
from sage.storage.postgres.graph_store import PostgresGraphStore


async def rebuild(pool, provider, document_ids):
    """Discard all reusable vectors before the first production selection."""
    graph = PostgresGraphStore(pool)
    store = PostgresContentStore(pool)
    store.bind_processing_store(graph)
    async with pool.connection() as conn:
        await conn.execute("UPDATE chunks SET embedding=NULL")
        await conn.execute("UPDATE document_surface SET embedding=NULL")
        await conn.execute("UPDATE documents SET embedding_accounting=NULL")
        await conn.execute(
            "DELETE FROM chunks WHERE chunk_index<=%s", (LEGACY_DOCUMENT_HEADER_CHUNK_INDEX,)
        )
    marks = {}
    for key in document_ids:
        marks[key] = []
        async with pool.connection() as conn:
            status, coverage = await (
                await conn.execute(
                    "SELECT pipeline_status,processing_coverage::text FROM documents WHERE id=%s",
                    (key,),
                )
            ).fetchone()
        doc = await graph.get_document(key)
        stored = await store.get_all_chunks(key)
        split = paragraphs_were_split(doc.processing_coverage)
        passages = redivide_stored(provider, key, stored, split_paragraphs=split)
        if passages is None:
            passages = stored
            marks[key].append("not_redivided")
        evidence = await store.read_abstraction_evidence(key)
        if evidence is None:
            configuration = {}
            marks[key].append("no_stored_configuration")
        else:
            configuration = json.loads(evidence.identity.configuration_json)
        if split:
            configuration["split_paragraphs"] = True
        await reindex_passages(store, provider, doc, passages, configuration=configuration)
        surface = compose_document_surface(key, doc)
        text = embedding_text(surface)
        if title_tokens(provider, text) is not None:
            [surface.embedding] = await provider.embed([text])
        await store.upsert_document_surface(surface)
        async with pool.connection() as conn:
            await conn.execute(
                "UPDATE documents SET pipeline_status=%s,processing_coverage=%s::jsonb WHERE id=%s",
                (status, coverage, key),
            )
    return marks


# Non-generated columns of the two search surfaces, grouped by observation.
_FILTERS = ("doc_type", "lifecycle_status", "project")
COMPARED = {
    "chunks": {
        "division": ("chunk_index", "section_index", "heading_path", "content"),
        "passage_filters": _FILTERS,
        "keyword_indexing": ("keyword_indexed", "keyword_content"),
        "indexed_structure": ("indexed_structure",),
        "vector_missing": ("embedding",),
        "vector_differs": ("embedding",),
    },
    "document_surface": {
        "title_text": ("matchable", "orienting"),
        "title_vector": ("embedding", "authored_embedding"),
        "title_filters": _FILTERS,
    },
}
EXCLUDED = {
    table: {"document_id": "The query pairs rows within one document id."} for table in COMPARED
}


async def _read(conn, key):
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            """SELECT chunk_index, section_index, heading_path, content, keyword_content,
            keyword_indexed, indexed_structure, doc_type, lifecycle_status, project,
            embedding::text AS embedding FROM chunks WHERE document_id=%s ORDER BY chunk_index""",
            (key,),
        )
        chunks = await cursor.fetchall()
        await cursor.execute(
            """SELECT matchable, orienting, authored_embedding, embedding::text AS embedding,
            doc_type,lifecycle_status,project FROM document_surface WHERE document_id=%s""",
            (key,),
        )
        title = await cursor.fetchone() or {}
    passages = [r for r in chunks if r["chunk_index"] > LEGACY_DOCUMENT_HEADER_CHUNK_INDEX]
    return passages, title, len(chunks) - len(passages)


def _summary(passages, title, legacy, *, matched):
    return {
        "count": len(passages),
        "unmatched": len(passages) - matched,
        "boundaries": [[r["chunk_index"], r["section_index"], len(r["content"])] for r in passages],
        "missing": [r["chunk_index"] for r in passages if r["embedding"] is None],
        "legacy": legacy,
        "title_vector": title.get("embedding") is not None,
    }


def _input(row):
    text = row["keyword_content"]
    # Historical inputs may exceed today's tokenizer bound. Compare the
    # complete text without submitting it to the bounded inference path.
    heading = row["heading_path"]
    body = row["content"] if text is None else text
    return heading + SECTION_SEPARATOR + body if heading else body


def _offsets(passages, columns):
    """Record the text offset of each change, ignoring splits inside a run."""
    transitions = []
    offset = 0
    for row in passages:
        values = tuple(row[k] if k != "embedding" else row[k] is not None for k in columns)
        if not transitions or transitions[-1][1] != values:
            transitions.append((offset, values))
        offset += len(row["content"])
    return transitions


async def _compare(conn, left, right):
    before, old, legacy = left
    after, new, remaining = right
    differences = set()
    if legacy != remaining:
        differences.add("legacy_row")
    chunks = COMPARED["chunks"]
    division = chunks["division"]
    if len(before) != len(after) or any(
        a[k] != b[k] for a, b in zip(before, after, strict=True) for k in division
    ):
        differences.add("division")
    for field in ("passage_filters", "keyword_indexing", "indexed_structure", "vector_missing"):
        columns = chunks[field]
        if _offsets(before, columns) != _offsets(after, columns):
            differences.add(field)

    titles = COMPARED["document_surface"]
    for field in ("title_text", "title_filters"):
        if any(old.get(k) != new.get(k) for k in titles[field]):
            differences.add(field)
    (changed,) = await (
        await conn.execute(
            "SELECT %s::vector IS DISTINCT FROM %s::vector",
            (old.get("embedding"), new.get("embedding")),
        )
    ).fetchone()
    if changed or old.get("authored_embedding") != new.get("authored_embedding"):
        differences.add("title_vector")

    matched = 0
    # Equal inputs can occur repeatedly. Pair occurrences in reading order.
    by_input = defaultdict(deque)
    for row in before:
        by_input[_input(row)].append(row)
    distances = []
    for row in after:
        matches = by_input[_input(row)]
        if not matches:
            continue
        prior = matches.popleft()
        matched += 1
        a, b = prior["embedding"], row["embedding"]
        if a is None or b is None:
            continue
        equal, distance = await (
            await conn.execute(
                "SELECT a=b, a <=> b FROM (VALUES (%s::vector,%s::vector)) v(a,b)", (a, b)
            )
        ).fetchone()
        if not equal:
            differences.add("vector_differs")
        distances.append(
            {
                "stored": prior["chunk_index"],
                "rebuilt": row["chunk_index"],
                "distance": distance if math.isfinite(distance) else None,
            }
        )
    return {
        "stored": _summary(*left, matched=matched),
        "rebuilt": _summary(*right, matched=matched),
        "differences": sorted(differences),
        "distances": distances,
    }


async def compare_copies(stored, rebuilt, document_ids):
    """Use exact vector values for equality and PostgreSQL cosine for distance."""
    result = {}
    async with stored.connection() as first, rebuilt.connection() as second:
        for key in document_ids:
            result[key] = await _compare(second, await _read(first, key), await _read(second, key))
    return result

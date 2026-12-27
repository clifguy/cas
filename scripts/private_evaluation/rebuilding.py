"""Reconstruct only a second disposable copy and account for search differences."""

import json
import math
from collections import defaultdict, deque

from psycopg.rows import dict_row

from sage.adapters.content_store_postgres import PostgresContentStore
from sage.adapters.interfaces import LEGACY_DOCUMENT_HEADER_CHUNK_INDEX
from sage.services.document_surface import compose_document_surface, embedding_text
from sage.services.passage_division import redivide_stored
from sage.services.passage_split import embedding_input
from sage.services.selective_embedding import reindex_passages, title_tokens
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
        passages = redivide_stored(provider, key, stored)
        if passages is None:
            passages = stored
            marks[key].append("not_redivided")
        evidence = await store.read_abstraction_evidence(key)
        if evidence is None:
            configuration = {}
            marks[key].append("no_stored_configuration")
        else:
            configuration = json.loads(evidence.identity.configuration_json)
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


async def _read(conn, key):
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            """SELECT chunk_index, section_index, heading_path, content, keyword_content,
            keyword_indexed, indexed_structure, doc_type, lifecycle_status, project,
            embedding::text AS vector FROM chunks WHERE document_id=%s ORDER BY chunk_index""",
            (key,),
        )
        chunks = await cursor.fetchall()
        await cursor.execute(
            """SELECT matchable, orienting, authored_embedding, embedding::text AS vector,
            doc_type,lifecycle_status,project FROM document_surface WHERE document_id=%s""",
            (key,),
        )
        title = await cursor.fetchone() or {}
    passages = [r for r in chunks if r["chunk_index"] > LEGACY_DOCUMENT_HEADER_CHUNK_INDEX]
    return passages, title, len(chunks) - len(passages)


def _boundaries(passages):
    return [
        [r["chunk_index"], r["section_index"], r["heading_path"], r["content"]] for r in passages
    ]


def _summary(passages, title, legacy):
    return {
        "count": len(passages),
        "boundaries": [[r["chunk_index"], r["section_index"], len(r["content"])] for r in passages],
        "missing": [r["chunk_index"] for r in passages if r["vector"] is None],
        "legacy": legacy,
        "title_vector": title.get("vector") is not None,
    }


def _input(row):
    text = row["keyword_content"]
    return embedding_input(row["heading_path"], row["content"] if text is None else text)


async def _compare(conn, left, right):
    before, old, legacy = left
    after, new, remaining = right
    causes = set()
    if legacy != remaining:
        causes.add("legacy_row")
    if _boundaries(before) != _boundaries(after):
        causes.add("division")
    if any(old.get(k) != new.get(k) for k in ("matchable", "orienting")):
        causes.add("surface_text")
    if any(old.get(k) != new.get(k) for k in ("vector", "authored_embedding")):
        causes.add("surface_vector")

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
        a, b = prior["vector"], row["vector"]
        if a is None or b is None:
            if a != b:
                causes.update(("vector_missing", "selection"))
            continue
        if a != b:
            causes.add("vector_differs")
        (distance,) = await (
            await conn.execute("SELECT %s::vector <=> %s::vector", (a, b))
        ).fetchone()
        distances.append(
            {
                "stored": prior["chunk_index"],
                "rebuilt": row["chunk_index"],
                "distance": distance if math.isfinite(distance) else None,
            }
        )
    if left != right and not causes:
        causes.add("unexplained")
    return {
        "stored": _summary(*left),
        "rebuilt": _summary(*right),
        "causes": sorted(causes),
        "distances": distances,
    }


async def compare_copies(stored, rebuilt, document_ids):
    """Use exact vector values for equality and PostgreSQL cosine for distance."""
    result = {}
    async with stored.connection() as first, rebuilt.connection() as second:
        for key in document_ids:
            result[key] = await _compare(second, await _read(first, key), await _read(second, key))
    return result

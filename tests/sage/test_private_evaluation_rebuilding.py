"""Rebuild only the second of two verified, invented copies."""

import os

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

from sage.adapters.content_store_postgres import PostgresContentStore
from sage.adapters.stubs import SeededEmbeddingProvider
from sage.models.abstraction_evidence import encode_package
from sage.models.schemas import DiscoverRequest
from sage.services.ingestion import IngestionService
from sage.services.retrieval import RetrievalService
from sage.services.selective_embedding import select_passages
from sage.source_adapters.base import ProjectionResult
from sage.storage.postgres.graph_store import PostgresGraphStore
from sage.storage.postgres.schema import assert_disposable_target
from scripts.private_evaluation.storage import DisposableServer
from tests.helpers.private_evaluation import invented_source
from tests.sage.test_private_evaluation_copying import ALPHA, BETA, copy, rows, vector

IDS = [ALPHA, BETA]
PROVIDER = SeededEmbeddingProvider(max_input_tokens=128)
HASH = "sha256:" + "a" * 64


@pytest.fixture
def source(pg_dsn):
    with invented_source(pg_dsn) as made:
        with psycopg.connect(pg_dsn) as conn:
            conn.execute(
                sql.SQL("SET search_path TO {}, public").format(sql.Identifier(made.vault))
            )
            conn.execute(
                """UPDATE documents SET title='Oriole', created_at='2026-01-01T00:00:00Z',
            updated_at='2026-01-01T00:00:00Z', source_content_hash=%s""",
                (HASH,),
            )
            conn.execute(
                """INSERT INTO chunks
            (document_id,heading_path,content,chunk_index,section_index,embedding)
            VALUES (%s,'Reeds','marsh',0,0,%s)""",
                (ALPHA, vector(1)),
            )
            conn.execute(
                """INSERT INTO document_surface
            (document_id,matchable,orienting,embedding,authored_embedding)
            SELECT id,title,'',%s,true FROM documents""",
                (vector(1),),
            )
        yield made


@pytest.fixture
async def copies(source):
    names = [assert_disposable_target("sage_test_" + os.urandom(5).hex()) for _ in IDS]
    with psycopg.connect(source.dsn) as conn:
        server = DisposableServer(
            "localhost", source.dsn, conn.execute("SHOW server_version").fetchone()[0]
        )
    try:
        for name in names:
            await copy(source, (server, name))
        async with server.pool(names[0]) as stored, server.pool(names[1]) as rebuilt:
            yield stored, rebuilt
    finally:
        for name in names:
            source.admin("DROP SCHEMA IF EXISTS {} CASCADE", name)


async def execute(pool, statement, *params):
    async with pool.connection() as conn:
        result = await conn.execute(statement, params)
        if result.description:
            return await result.fetchall()


async def run(pool):
    from scripts.private_evaluation.rebuilding import rebuild

    return await rebuild(pool, PROVIDER, IDS)


async def test_rebuild_equals_what_ingestion_would_store(
    copies, minimal_config, lock_manager, stub_abstraction_provider
):
    stored, rebuilt = copies
    for pool in copies:
        await execute(
            pool, "UPDATE chunks SET heading_path=%s,content=%s", "rush " * 15, "wetland\r\n" * 90
        )
    ingestion = IngestionService(
        PostgresGraphStore(stored),
        lock_manager,
        PostgresContentStore(stored),
        PROVIDER,
        stub_abstraction_provider,
        minimal_config,
    )
    assert await ingestion._divide_stored_passages(ALPHA)
    await run(rebuilt)
    query = (
        "SELECT heading_path,content,section_index,embedding::text FROM chunks ORDER BY chunk_index"
    )
    expected = await execute(stored, query)
    assert len(expected) > 1 and any(row[-1] for row in expected)
    assert await execute(rebuilt, query) == expected


async def test_no_source_vector_survives(copies, monkeypatch):
    from scripts.private_evaluation import rebuilding

    _, rebuilt = copies
    original = rebuilding.reindex_passages

    async def inspect(*args, **kwargs):
        if args[2].id == ALPHA:
            assert await execute(rebuilt, "SELECT count(embedding) FROM chunks") == [(0,)]
            assert await execute(rebuilt, "SELECT count(embedding) FROM document_surface") == [(0,)]
            assert await execute(rebuilt, "SELECT count(embedding_accounting) FROM documents") == [
                (0,)
            ]
        return await original(*args, **kwargs)

    await execute(rebuilt, "UPDATE documents SET embedding_accounting='{}'")
    monkeypatch.setattr(rebuilding, "reindex_passages", inspect)
    await run(rebuilt)
    assert await execute(rebuilt, "SELECT embedding <> %s::vector FROM chunks", (vector(1))) == [
        (True,)
    ]
    assert (
        await execute(rebuilt, "SELECT embedding <> %s::vector FROM document_surface", vector(1))
        == [(True,)] * 2
    )


async def test_the_stored_copy_is_untouched(copies, source):
    stored, rebuilt = copies
    [(name,)] = await execute(stored, "SELECT current_schema()")
    before = rows(source, name)
    await run(rebuilt)
    assert rows(source, name) == before


async def test_titles_are_embedded(copies):
    _, rebuilt = copies
    await execute(rebuilt, "UPDATE documents SET title='' WHERE id=%s", ALPHA)
    await run(rebuilt)
    [query] = await PROVIDER.embed(["Oriole"])
    hits = await PostgresContentStore(rebuilt).search_semantic(query, 10)
    assert hits[0].document_id == BETA and hits[0].is_document_surface
    assert await execute(
        rebuilt,
        "SELECT embedding IS NULL,authored_embedding FROM document_surface ORDER BY document_id",
    ) == [(True, True), (False, True)]


async def test_a_hidden_document_stays_hidden(copies, minimal_config):
    for pool in copies:
        await execute(
            pool,
            "UPDATE documents SET pipeline_status='failed',processing_coverage=NULL WHERE id=%s",
            ALPHA,
        )
    await run(copies[1])
    for pool in copies:
        store = PostgresContentStore(pool)
        service = RetrievalService(PostgresGraphStore(pool), store, PROVIDER, minimal_config)
        assert [r.document_id for r in await store.search_bm25("marsh")] == [ALPHA]
        result = await service.discover(DiscoverRequest(mode="keyword", query="marsh"))
        assert not result.results
        assert await execute(
            pool, "SELECT pipeline_status, processing_coverage FROM documents WHERE id=%s", ALPHA
        ) == [("failed", None)]


async def test_a_title_too_long_to_embed_has_no_vector(copies):
    _, rebuilt = copies
    await execute(rebuilt, "UPDATE documents SET title=%s", "r" * 150)
    await run(rebuilt)
    assert await execute(rebuilt, "SELECT embedding IS NULL FROM document_surface") == [(True,)] * 2


async def test_cell_evidence_keeps_its_passages(copies):
    _, rebuilt = copies
    await execute(rebuilt, "UPDATE chunks SET keyword_content='stem'")
    await run(rebuilt)
    assert await execute(
        rebuilt, "SELECT content,keyword_content,embedding IS NOT NULL FROM chunks"
    ) == [("marsh", "stem", True)]


async def test_marks_are_recorded(copies, monkeypatch):
    from scripts.private_evaluation import rebuilding

    seen = []
    reindex = rebuilding.reindex_passages

    async def observe(*args, configuration):
        seen.append(configuration)
        return await reindex(*args, configuration=configuration)

    monkeypatch.setattr(rebuilding, "reindex_passages", observe)
    _, rebuilt = copies
    await execute(rebuilt, "UPDATE chunks SET keyword_content='stem'")
    assert await run(rebuilt) == {
        ALPHA: ["not_redivided", "no_stored_configuration"],
        BETA: ["no_stored_configuration"],
    }
    projection = ProjectionResult("", [], HASH, "1", "Oriole")
    package = select_passages(
        [], projection, PROVIDER, HASH, configuration={"selection": {"max_excerpts": 12}}
    ).package
    await execute(
        rebuilt,
        "UPDATE documents SET abstraction_state=%s",
        Jsonb({"package": encode_package(package)}),
    )
    assert await run(rebuilt) == {ALPHA: ["not_redivided"], BETA: []}
    assert seen[:2] == [{}, {}]
    assert [c["selection"]["max_excerpts"] for c in seen[2:]] == [12, 12]


@pytest.mark.parametrize(
    ("change", "causes"),
    [
        ("SELECT 1", []),
        ("UPDATE chunks SET content='fern'", ["division"]),
        ("UPDATE chunks SET embedding=NULL", ["vector_missing", "selection"]),
        ("UPDATE chunks SET embedding=embedding+embedding", ["vector_differs"]),
        ("UPDATE document_surface SET matchable='Iris'", ["surface_text"]),
        ("UPDATE document_surface SET embedding=NULL", ["surface_vector"]),
        ("UPDATE chunks SET project='other'", ["unexplained"]),
        (
            "INSERT INTO chunks(document_id,heading_path,content,chunk_index) "
            "SELECT document_id,'','old',-1 FROM chunks",
            ["legacy_row"],
        ),
    ],
)
async def test_each_difference_has_its_cause(copies, change, causes):
    from scripts.private_evaluation.rebuilding import compare_copies

    stored, rebuilt = copies
    await execute(rebuilt if causes != ["legacy_row"] else stored, change)
    result = (await compare_copies(stored, rebuilt, IDS))[ALPHA]
    assert set(result["causes"]) == set(causes)
    if "vector_differs" in causes:
        assert result["distances"] == [{"stored": 0, "rebuilt": 0, "distance": 0.0}]
    if "selection" in causes:
        assert result["rebuilt"]["missing"] == [0] and result["stored"]["missing"] == []

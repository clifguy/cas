"""Rebuild only the second of two verified, invented copies."""

import os

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

from sage.adapters.content_store_postgres import PostgresContentStore
from sage.adapters.stubs import SeededEmbeddingProvider
from sage.models.abstraction_evidence import encode_package
from sage.models.coverage import CoverageDimension, ProcessingCoverage
from sage.models.schemas import DiscoverRequest
from sage.services.document_surface import compose_document_surface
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


@pytest.mark.parametrize("split", [True, False])
async def test_a_document_keeps_the_split_it_was_stored_with(copies, monkeypatch, split):
    from scripts.private_evaluation import rebuilding

    seen = []
    reindex = rebuilding.reindex_passages

    async def observe(*args, configuration):
        seen.append(configuration)
        return await reindex(*args, configuration=configuration)

    monkeypatch.setattr(rebuilding, "reindex_passages", observe)
    _, rebuilt = copies
    projection = ProjectionResult("", [], HASH, "1", "Oriole", split_paragraphs=split)
    identity = select_passages([], projection, PROVIDER, HASH).identity
    coverage = ProcessingCoverage(projection=CoverageDimension(identity=identity))
    await execute(
        rebuilt,
        "UPDATE documents SET processing_coverage=%s WHERE id=%s",
        Jsonb(coverage.model_dump(mode="json")),
        ALPHA,
    )
    await execute(rebuilt, "UPDATE chunks SET content=%s", "marsh\n\nwren")
    await run(rebuilt)
    assert await execute(rebuilt, "SELECT content FROM chunks ORDER BY chunk_index") == (
        [("marsh\n\n",), ("wren",)] if split else [("marsh\n\nwren",)]
    )
    assert seen[0].get("split_paragraphs", False) is split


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
    await execute(
        rebuilt,
        "UPDATE documents SET title='RiverDelta',tags=%s WHERE id=%s",
        Jsonb(["shorebird"]),
        BETA,
    )
    await run(rebuilt)
    doc = await PostgresGraphStore(rebuilt).get_document(BETA)
    text = compose_document_surface(BETA, doc).matchable
    assert "shorebird" in text and text != doc.title
    [expected] = await PROVIDER.embed([text])
    assert await execute(
        rebuilt,
        "SELECT matchable,embedding=%s::vector FROM document_surface WHERE document_id=%s",
        str(expected),
        BETA,
    ) == [(text, True)]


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


@pytest.mark.parametrize("heading", ["Marsh", "reed " * 7000])
async def test_compare_includes_oversize_stored_inputs(copies, heading):
    from scripts.private_evaluation.rebuilding import compare_copies

    stored, rebuilt = copies
    for pool in copies:
        await execute(
            pool, "UPDATE chunks SET heading_path=%s,content=%s", heading, "river " * 5500
        )
    await run(rebuilt)
    evidence = (await compare_copies(stored, rebuilt, IDS))[ALPHA]
    assert evidence["stored"]["count"] == 1
    if heading == "Marsh":
        assert evidence["rebuilt"]["count"] > 1
        assert "division" in evidence["differences"]
    else:
        assert evidence["rebuilt"]["missing"] == [0]
        assert "vector_missing" in evidence["differences"]


async def test_numeric_equality_and_occurrence_distances(copies):
    from scripts.private_evaluation.rebuilding import compare_copies

    stored, rebuilt = copies
    for pool in copies:
        await execute(
            pool,
            """INSERT INTO chunks
            (document_id,heading_path,content,chunk_index,section_index,embedding)
            SELECT document_id,heading_path,content,1,0,embedding FROM chunks""",
        )
    await execute(rebuilt, "UPDATE chunks SET embedding=%s", vector(1, -0.0))
    await execute(rebuilt, "UPDATE document_surface SET embedding=%s", vector(1, -0.0))
    assert (await compare_copies(stored, rebuilt, IDS))[ALPHA]["differences"] == []
    await execute(rebuilt, "UPDATE chunks SET embedding=%s WHERE chunk_index=1", vector(0, 1))
    await execute(rebuilt, "UPDATE chunks SET chunk_index=2 WHERE chunk_index=1")
    await execute(
        rebuilt,
        """INSERT INTO chunks
        (document_id,heading_path,content,chunk_index,section_index,embedding)
        VALUES (%s,'Reeds','pond',1,0,%s)""",
        ALPHA,
        vector(1),
    )
    result = (await compare_copies(stored, rebuilt, IDS))[ALPHA]
    assert result["stored"]["unmatched"] == 0
    assert result["rebuilt"]["unmatched"] == 1
    assert result["stored"]["count"] == 2 and result["rebuilt"]["count"] == 3
    assert result["stored"]["boundaries"] == [[0, 0, 5], [1, 0, 5]]
    assert result["rebuilt"]["boundaries"] == [[0, 0, 5], [1, 0, 4], [2, 0, 5]]
    assert result["distances"] == [
        {"stored": 0, "rebuilt": 0, "distance": 0.0},
        {"stored": 1, "rebuilt": 2, "distance": 1.0},
    ]
    assert set(result["differences"]) == {"division", "vector_differs"}


async def test_an_undefined_distance_is_null(copies):
    from scripts.private_evaluation.rebuilding import compare_copies

    stored, rebuilt = copies
    await execute(rebuilt, "UPDATE chunks SET embedding=%s", vector(0))
    result = (await compare_copies(stored, rebuilt, IDS))[ALPHA]
    assert result["distances"] == [{"stored": 0, "rebuilt": 0, "distance": None}]
    assert result["differences"] == ["vector_differs"]


async def test_failed_inference_reports_missing_vector(copies):
    from scripts.private_evaluation.rebuilding import compare_copies, rebuild

    class Failing(SeededEmbeddingProvider):
        async def embed(self, texts):
            raise RuntimeError("inference failed")

    stored, rebuilt = copies
    with pytest.raises(RuntimeError, match="inference failed"):
        await rebuild(stored, Failing(128), IDS)
    await run(rebuilt)
    result = (await compare_copies(stored, rebuilt, IDS))[ALPHA]
    assert "vector_missing" in result["differences"]
    assert set(result) == {"stored", "rebuilt", "differences", "distances"}


async def test_missing_vector_with_other_inputs(copies):
    from scripts.private_evaluation.rebuilding import compare_copies, rebuild

    stored, rebuilt = copies
    for pool in copies:
        await execute(
            pool,
            """INSERT INTO chunks
            (document_id,heading_path,content,chunk_index,section_index)
            VALUES (%s,'Pond','fern',1,1)""",
            ALPHA,
        )
        await execute(pool, "UPDATE chunks SET keyword_content=content")
        await execute(
            pool, "UPDATE chunks SET keyword_content=repeat('grass ',50) WHERE chunk_index=0"
        )
    await rebuild(stored, SeededEmbeddingProvider(512), IDS)
    await run(rebuilt)
    result = (await compare_copies(stored, rebuilt, IDS))[ALPHA]
    assert result["stored"]["missing"] == []
    assert result["rebuilt"]["missing"] == [0]
    assert set(result["differences"]) == {"vector_missing"}


@pytest.mark.parametrize("change", ["project", "keyword_indexed", "none"])
async def test_split_keeps_independent_search_differences(copies, change):
    from scripts.private_evaluation.rebuilding import compare_copies

    stored, rebuilt = copies
    for pool in copies:
        await execute(pool, "UPDATE document_surface SET lifecycle_status='current'")
        await execute(
            pool, "UPDATE chunks SET lifecycle_status='current',content=repeat('river ',50)"
        )
    await run(rebuilt)
    if change == "project":
        await execute(stored, "UPDATE chunks SET project='delta'")
        filters = {"project": "delta"}
    elif change == "keyword_indexed":
        await execute(stored, "UPDATE chunks SET keyword_indexed=false")
        filters = None
    else:
        filters = None
    hits = [
        await PostgresContentStore(pool).search_bm25("river", filters=filters) for pool in copies
    ]
    assert [bool(h) for h in hits] == [change != "keyword_indexed", change != "project"]
    result = (await compare_copies(stored, rebuilt, IDS))[ALPHA]
    assert result["stored"]["count"] == 1 and result["rebuilt"]["count"] > 1
    assert "division" in result["differences"]
    assert ("passage_filters" in result["differences"]) == (change == "project")
    assert ("keyword_indexing" in result["differences"]) == (change == "keyword_indexed")


async def test_missing_vector_without_other_inputs(copies):
    from scripts.private_evaluation.rebuilding import compare_copies, rebuild

    stored, rebuilt = copies
    for pool in copies:
        await execute(pool, "UPDATE chunks SET keyword_content=repeat('grass ',50)")
    await rebuild(stored, SeededEmbeddingProvider(512), IDS)
    await run(rebuilt)
    assert await execute(
        rebuilt, "SELECT embedding_accounting FROM documents WHERE id=%s", ALPHA
    ) == [(None,)]
    result = (await compare_copies(stored, rebuilt, IDS))[ALPHA]
    assert result["stored"]["missing"] == []
    assert result["rebuilt"]["missing"] == [0]
    assert set(result["differences"]) == {"vector_missing"}


async def test_split_without_vectors_reports_both_differences(copies):
    from scripts.private_evaluation.rebuilding import compare_copies

    stored, rebuilt = copies
    await execute(stored, "UPDATE chunks SET content='marshtide'")
    await execute(rebuilt, "UPDATE chunks SET embedding=NULL")
    await execute(
        rebuilt,
        """INSERT INTO chunks
        (document_id,heading_path,content,chunk_index,section_index)
        VALUES (%s,'Reeds','tide',1,0)""",
        ALPHA,
    )
    result = (await compare_copies(stored, rebuilt, IDS))[ALPHA]
    assert set(result["differences"]) == {"division", "vector_missing"}
    assert result["stored"]["unmatched"] == 1
    assert result["rebuilt"]["unmatched"] == 2
    assert result["distances"] == []


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize(
    ("statement", "field"),
    [
        ("SELECT 1", None),
        ("UPDATE chunks SET chunk_index=2 WHERE chunk_index=0", "division"),
        ("UPDATE chunks SET section_index=4 WHERE chunk_index=0", "division"),
        ("UPDATE chunks SET heading_path='Moss' WHERE chunk_index=0", "division"),
        ("UPDATE chunks SET content='dunes' WHERE chunk_index=0", "division"),
        ("UPDATE chunks SET doc_type='map' WHERE chunk_index=0", "passage_filters"),
        ("UPDATE chunks SET lifecycle_status='active' WHERE chunk_index=0", "passage_filters"),
        ("UPDATE chunks SET project='delta' WHERE chunk_index=0", "passage_filters"),
        ("UPDATE chunks SET keyword_indexed=false WHERE chunk_index=0", "keyword_indexing"),
        ("UPDATE chunks SET keyword_content='cell' WHERE chunk_index=0", "keyword_indexing"),
        ("UPDATE chunks SET indexed_structure='bank' WHERE chunk_index=0", "indexed_structure"),
        ("UPDATE chunks SET embedding=NULL WHERE chunk_index=0", "vector_missing"),
        ("UPDATE chunks SET embedding=embedding+embedding WHERE chunk_index=3", "vector_differs"),
        ("UPDATE document_surface SET matchable='Heron'", "title_text"),
        ("UPDATE document_surface SET orienting='north'", "title_text"),
        ("UPDATE document_surface SET authored_embedding=false", "title_vector"),
        ("UPDATE document_surface SET embedding=NULL", "title_vector"),
        ("UPDATE document_surface SET embedding=embedding+embedding", "title_vector"),
        ("UPDATE document_surface SET doc_type='map'", "title_filters"),
        ("UPDATE document_surface SET lifecycle_status='active'", "title_filters"),
        ("UPDATE document_surface SET project='shore'", "title_filters"),
        (
            "INSERT INTO chunks(document_id,heading_path,content,chunk_index) "
            "SELECT document_id,'','old',-1 FROM chunks WHERE chunk_index=0",
            "legacy_row",
        ),
    ],
)
async def test_independent_differences(copies, statement, field, split):
    from scripts.private_evaluation.rebuilding import compare_copies

    stored, rebuilt = copies
    for pool in copies:
        await execute(
            pool,
            """INSERT INTO chunks
            (document_id,heading_path,content,chunk_index,section_index,embedding)
            SELECT document_id,heading_path,'pond',3,1,embedding FROM chunks""",
        )
    if split:
        await execute(rebuilt, "UPDATE chunks SET content='ma' WHERE chunk_index=0")
        await execute(
            rebuilt,
            """INSERT INTO chunks
            (document_id,heading_path,content,chunk_index,section_index,embedding)
            SELECT document_id,heading_path,'rsh',1,0,embedding+embedding
            FROM chunks WHERE chunk_index=0""",
        )
    await execute(stored if field == "legacy_row" else rebuilt, statement)
    result = (await compare_copies(stored, rebuilt, IDS))[ALPHA]
    expected = {"division"} if split else set()
    if field:
        expected.add(field)
    assert set(result["differences"]) == expected
    if not split and ("SET heading_path=" in statement or "SET keyword_content=" in statement):
        assert result["stored"]["unmatched"] == result["rebuilt"]["unmatched"] == 1
        assert result["distances"] == [{"stored": 3, "rebuilt": 3, "distance": 0.0}]
    if field == "vector_differs":
        assert result["distances"][-1] == {"stored": 3, "rebuilt": 3, "distance": 0.0}


async def test_each_search_column_is_accounted_for(copies):
    from scripts.private_evaluation.rebuilding import COMPARED, EXCLUDED

    for table in ("chunks", "document_surface"):
        columns = await execute(
            copies[0],
            """SELECT attname FROM pg_attribute
            WHERE attrelid=%s::regclass AND attnum>0 AND NOT attisdropped AND attgenerated=''""",
            table,
        )
        compared = {column for group in COMPARED[table].values() for column in group}
        assert not compared.intersection(EXCLUDED[table])
        assert {name for (name,) in columns} == compared | set(EXCLUDED[table])
        assert all(EXCLUDED[table].values())


async def test_offsets_distinguish_moved_gaps(copies):
    from scripts.private_evaluation.rebuilding import compare_copies

    for pool, first, last in zip(copies, ["mar", "mars"], ["sh", "h"], strict=True):
        await execute(pool, "UPDATE chunks SET content=%s", first)
        await execute(
            pool,
            """INSERT INTO chunks
            (document_id,heading_path,content,chunk_index,section_index,project,keyword_indexed)
            VALUES (%s,'Reeds',%s,1,0,'shore',false)""",
            ALPHA,
            last,
        )
    result = (await compare_copies(*copies, IDS))[ALPHA]
    assert set(result["differences"]) == {
        "division",
        "passage_filters",
        "keyword_indexing",
        "vector_missing",
    }
    assert result["stored"]["unmatched"] == result["rebuilt"]["unmatched"] == 2

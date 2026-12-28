"""Compare invented indexes against independent row and vector expectations."""

from contextlib import asynccontextmanager

import pytest
from psycopg.types.json import Jsonb

from sage.adapters.content_store_postgres import PostgresContentStore
from sage.adapters.interfaces import Chunk
from sage.adapters.stubs import SeededEmbeddingProvider
from sage.models.abstraction_evidence import encode_package
from sage.services.selective_embedding import reindex_passages, select_passages
from sage.source_adapters.base import ProjectionResult
from sage.storage.postgres.graph_store import PostgresGraphStore
from scripts.private_evaluation.indexing import account, build, check
from scripts.private_evaluation.refusals import Reason, Refused
from scripts.private_evaluation.storage import Locale, disposable_server
from scripts.private_evaluation.treatments import Treatment
from tests.helpers.private_evaluation import short_directory, vector_postgres_bin
from tests.sage.test_postgres_graph_store import _doc
from tests.sage.test_private_evaluation_copying import vector
from tests.sage.test_private_evaluation_rebuilding import execute

A, B, C = [_doc(i).id for i in (1, 2, 3)]
RED = "red oak\n\n"
BLUE = "blue fir\n\n"
TEXT = RED + BLUE + RED
SMALL = Treatment("small", "smaller", "none", paragraph_minimum=0)
BOTH = Treatment("both", "combined", "none", tokens=2)
MORE = Treatment("more", "production", "none")


class Provider(SeededEmbeddingProvider):
    def __init__(self):
        super().__init__()
        self.calls = []

    def count_tokens(self, text):
        return len(text.split())

    async def embed(self, texts):
        self.calls.extend(texts)
        return [
            [1.0, {"Tree\n\n" + RED: 0.001, "Tree\n\n" + BLUE: 0.002}.get(t, 0.5)] + [0.0] * 766
            for t in texts
        ]


@pytest.fixture
async def template():
    with short_directory() as root:
        async with disposable_server(vector_postgres_bin(), root / "db") as server:
            base = await server.create_database("original", Locale("c", "C", "C", None, None))
            await base.create_vault("sample_vault")
            async with base.pool("sample_vault") as pool:
                graph = PostgresGraphStore(pool)
                store = PostgresContentStore(pool)
                store.bind_processing_store(graph)
                config = {"selection": {"max_excerpts": 2}}
                for i, text in enumerate([TEXT, RED, RED], 1):
                    doc = _doc(i, title="Garden")
                    await graph.insert_document(doc)
                    passages = [
                        Chunk(
                            document_id=doc.id,
                            heading_path="Tree",
                            content=text,
                            chunk_index=0,
                            section_index=7,
                        )
                    ]
                    await reindex_passages(store, Provider(), doc, passages, configuration=config)
                    package = select_passages(
                        [],
                        ProjectionResult("", [], doc.source_content_hash, "1", "Garden"),
                        Provider(),
                        doc.source_content_hash,
                        configuration=config,
                    ).package
                    await execute(
                        pool,
                        "UPDATE documents SET abstraction_state=%s WHERE id=%s",
                        Jsonb({"package": encode_package(package)}),
                        doc.id,
                    )
                    await execute(
                        pool,
                        (
                            "INSERT INTO document_surface(document_id,matchable,orienting,"
                            "embedding,authored_embedding) VALUES (%s,'Garden','',%s,true)"
                        ),
                        doc.id,
                        vector(0, 1),
                    )
                await execute(
                    pool,
                    "UPDATE chunks SET embedding=%s WHERE document_id=%s",
                    vector(1, 0.0011),
                    C,
                )
            yield base


@asynccontextmanager
async def arm(template, treatment=SMALL, ids=(A,), shared=None):
    clone = await template.clone(treatment.name)
    async with template.pool("sample_vault") as control, clone.pool("sample_vault") as pool:
        provider = Provider()
        before, vectors = await account(control, provider, ids)
        built = await build(pool, provider, treatment, ids, vectors if shared is None else shared)
        yield pool, control, before, built.account, provider, vectors, built


async def test_a_clone_is_separate(template):
    other = await template.clone('sample-"copy')
    async with other.pool("sample_vault") as pool:
        assert await execute(pool, "SELECT document_id FROM chunks ORDER BY document_id") == [
            (A,),
            (B,),
            (C,),
        ]
        await execute(pool, "DELETE FROM chunks")
        assert await execute(pool, "SELECT count(*) FROM chunks") == [(0,)]
    async with template.pool("sample_vault") as pool:
        assert await execute(pool, "SELECT count(*) FROM chunks") == [(3,)]


@pytest.mark.parametrize(
    "t",
    [
        SMALL,
        BOTH,
        MORE,
        Treatment("tiny", "smaller", "none", tokens=2),
        Treatment("mixed", "combined", "none", paragraph_minimum=0),
    ],
)
async def test_rows_of_each_treatment(template, t):
    if t == MORE:
        async with template.pool("sample_vault") as pool:
            await execute(pool, "UPDATE chunks SET embedding=NULL WHERE document_id=%s", A)
    async with arm(template, t) as (pool, control, *rest):
        expected = [(0, 7, TEXT, True, t.kind != "smaller")]
        if t.kind != "production":
            expected.extend(
                [(1, 7, RED, False, True), (2, 7, BLUE, False, True), (3, 7, RED, False, True)]
            )
        assert (
            await execute(
                pool,
                (
                    "SELECT chunk_index,section_index,content,keyword_indexed,embedding "
                    "IS NOT NULL FROM chunks WHERE document_id=%s ORDER BY chunk_index"
                ),
                A,
            )
            == expected
        )
        await check(control, pool, rest[-1])


@pytest.mark.parametrize("t", [SMALL, BOTH, MORE])
async def test_keyword_search_is_the_same_in_every_arm(template, t):
    async def hits(pool):
        return [
            (x.document_id, x.score, x.matched_chunk_count, x.matched_passage_count)
            for x in await PostgresContentStore(pool).search_bm25("oak")
        ]

    async with arm(template, t) as (pool, control, *_):
        expected = await hits(control)
        assert len(expected) == 3 and await hits(pool) == expected


async def test_equal_text_keeps_its_own_place_and_row(template):
    async with arm(template) as (pool, _, _, summary, *_):
        assert summary["documents"][A]["units"] == [
            [1, 7, 0, 9, True],
            [2, 7, 9, 19, True],
            [3, 7, 19, 28, True],
        ]
        assert await execute(
            pool,
            (
                "SELECT chunk_index FROM chunks WHERE content=%s "
                "AND document_id=%s ORDER BY chunk_index"
            ),
            RED,
            A,
        ) == [(1,), (3,)]


async def test_vectors_belong_to_their_rows(template):
    async with arm(template) as (pool, *_):
        assert await execute(
            pool,
            (
                "SELECT chunk_index,embedding=%s::vector,embedding=%s::vector FROM "
                "chunks WHERE document_id=%s AND chunk_index>0 ORDER BY chunk_index"
            ),
            vector(1, 0.001),
            vector(1, 0.002),
            A,
        ) == [(1, True, False), (2, False, True), (3, True, False)]


async def test_equal_inputs_are_embedded_once_across_arms(template):
    async with arm(template, SMALL, (A, B)) as (_, _, _, summary, p, vectors, _):
        assert p.calls == ["Tree\n\n" + BLUE]
        assert (summary["inputs"], summary["tokens"]) == (3, 7)
    async with arm(template, BOTH, (A, B), vectors) as (_, _, _, summary, p, *_):
        assert not p.calls
        assert (summary["inputs"], summary["tokens"]) == (4, 14)


async def test_the_account_matches_the_rows(template):
    rows = (
        "SELECT chunk_index,content,embedding IS NOT NULL FROM chunks "
        "WHERE document_id=%s ORDER BY chunk_index"
    )
    async with arm(template, BOTH) as (_, _, before, summary, *_):
        assert before["documents"][A] == dict(
            units=[[0, 7, 0, 28, True]], omitted=0, not_embedded=0, marks=[], embedded=28, total=28
        )
        assert summary["documents"][A]["embedded"] == 28
    capped = Treatment("capped", "smaller", "production", paragraph_minimum=0, cap=1)
    async with arm(template, capped) as (pool, control, _, summary, *rest):
        assert await execute(pool, rows, A) == [(0, TEXT, False), (1, BLUE, True)]
        await check(control, pool, rest[-1])
        assert summary["documents"][A] == dict(
            units=[[1, 7, 9, 19, True]], omitted=2, not_embedded=0, marks=[], embedded=10, total=28
        )
    limited = Treatment("limited", "smaller", "production", paragraph_minimum=0)
    async with arm(template, limited) as (pool, control, _, summary, *rest):
        assert await execute(pool, rows, A) == [
            (0, TEXT, False),
            (1, RED, False),
            (2, BLUE, True),
            (3, RED, False),
        ]
        await check(control, pool, rest[-1])
        assert summary["documents"][A] == dict(
            units=[[1, 7, 0, 9, False], [2, 7, 9, 19, True], [3, 7, 19, 28, False]],
            omitted=0,
            not_embedded=2,
            marks=[],
            embedded=10,
            total=28,
        )


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE chunks SET content='other' WHERE chunk_index=0",
        "UPDATE chunks SET keyword_indexed=false WHERE chunk_index=0",
        "UPDATE chunks SET content='other' WHERE chunk_index=1",
        "UPDATE chunks SET section_index=8 WHERE chunk_index=1",
        "DELETE FROM chunks WHERE chunk_index=1",
        "UPDATE chunks SET embedding=NULL WHERE chunk_index=2",
        (
            "UPDATE chunks SET embedding=(SELECT embedding FROM "
            "chunks WHERE chunk_index=1) WHERE chunk_index=2"
        ),
    ]
    + ["extra"],
)
async def test_check_refuses(template, change):
    async with arm(template, SMALL if change == "extra" else BOTH, (A, B, C)) as (
        pool,
        control,
        *rest,
    ):
        await check(control, pool, rest[-1])
        if change == "extra":
            await execute(pool, "UPDATE chunks SET embedding=%s WHERE chunk_index=0", vector(1))
        else:
            await execute(pool, change)
        with pytest.raises(Refused) as caught:
            await check(control, pool, rest[-1])
        assert caught.value.reason == Reason.INDEX_DIFFERS


async def test_document_state_is_untouched(template):
    async with arm(template) as (pool, control, *_):
        sql = (
            "SELECT pipeline_status,processing_coverage,"
            "embedding_accounting FROM documents WHERE id=%s"
        )
        expected = await execute(control, sql, A)
        assert expected[0][1] and await execute(pool, sql, A) == expected


@pytest.mark.parametrize(
    "change",
    [
        lambda units: units.append(list(units[-1])),
        lambda units: units[-1].__setitem__(3, 99),
        lambda units: units[-1].__setitem__(2, -1),
        lambda units: units[-1].__setitem__(1, 8),
        lambda units: units[0].__setitem__(3, 19),
    ],
    ids=["twice", "past_the_end", "before_the_start", "no_such_section", "production_moved"],
)
async def test_check_refuses_a_wrong_account(template, change):
    async with arm(template, BOTH) as (pool, control, *rest):
        built = rest[-1]
        await check(control, pool, built)
        units = built.account["documents"][A]["units"]
        assert units[0][:4] == [0, 7, 0, 28] and units[-1][0] > 0
        change(units)
        with pytest.raises(Refused) as caught:
            await check(control, pool, built)
        assert caught.value.reason == Reason.INDEX_DIFFERS

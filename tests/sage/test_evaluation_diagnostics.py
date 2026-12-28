"""Independent checks on a tiny pair of disposable search indexes."""

from unittest.mock import patch

import pytest

from sage.adapters.content_store_postgres import PostgresContentStore
from scripts.private_evaluation import diagnostics as d
from scripts.private_evaluation.comparing import Arm
from scripts.private_evaluation.indexing import account
from scripts.retrieval_evaluation.experiment import Query
from tests.sage.test_passage_indexing import A, B, C, Provider, arm, execute, template, vector  # noqa: F401

Q = Query("one", "needle", "tree", [A])
ANSWER = dict(document_id=A, text="blue fir")
EAST = [1.0] + [0.0] * 767


class Direction(Provider):
    async def embed(self, texts):
        return [
            EAST
            if t in {"needle", "Tree\n\nblue fir", "Tree\n\nred oak"}
            else [0.0, 1.0] + [0.0] * 766
            for t in texts
        ]


@pytest.fixture
async def pair(template):  # noqa: F811
    async with arm(template, ids=(A, B, C)) as (fine, base, before, after, *_):
        for pool in [base, fine]:
            for key, v in [(A, vector(0, 1)), (B, vector(3, 4)), (C, vector(4, 3))]:
                await execute(pool, "UPDATE chunks SET embedding=%s WHERE document_id=%s", v, key)
        await execute(fine, "UPDATE chunks SET embedding=%s WHERE content LIKE 'blue%%'", vector(1))
        yield {"production": Arm(base, None, before), "fine": Arm(fine, None, after)}


async def test_dilution_by_arm(pair):
    rows = await d.dilution(pair, Direction(), Q, ANSWER, {})
    assert rows["production"] == dict(quote=1, passage=0, rival=pytest.approx(0.8), diluted=True)
    assert rows["fine"] == dict(quote=1, passage=1, rival=pytest.approx(0.8), diluted=False)


async def test_a_tie_with_the_rival_goes_to_the_lower_id(pair):
    assert A < B < C
    for other, expected in [(B, True), (A, False)]:
        pool = pair["production"].pool
        await execute(
            pool, "UPDATE document_surface SET embedding=%s WHERE document_id=%s", vector(1), other
        )
        target = A if other == B else B
        query = Query("q", "needle", "tree", [target])
        quote = ANSWER if target == A else dict(document_id=B, text="red oak")
        filters = {"document_ids": [target, other]}
        rows = await d.dilution(pair, Direction(), query, quote, filters)
        assert rows["production"]["rival"] == 1
        assert rows["production"]["diluted"] is expected


async def test_dilution_unavailable(pair):
    async def missing(text, reason, provider=None):
        rows = await d.dilution(pair, provider or Direction(), Q, dict(ANSWER, text=text), {})
        assert rows["production"] == dict(diluted=None, reason=reason)

    await missing("maple", "answer_not_found")
    await missing("red oak", "answer_repeated")
    tiny = Direction()
    tiny._max_input_tokens = 2
    await missing("blue fir", "answer_too_long", tiny)
    base = pair["production"].pool
    await execute(base, "UPDATE chunks SET embedding=NULL WHERE document_id=%s", A)
    await missing("blue fir", "answer_not_embedded")
    await execute(
        base, "UPDATE chunks SET content='blue', keyword_content='blue' WHERE document_id=%s", A
    )
    await execute(
        base,
        """INSERT INTO chunks(document_id,heading_path,content,keyword_content,
        chunk_index,section_index)
        VALUES (%s,'Tree',' fir',' fir',1,7)""",
        A,
    )
    await missing("blue fir", "answer_not_found")


async def test_filters_that_cannot_apply_are_reported(pair):
    allowed = {"document_ids": [A, B]}
    blocked = {"tags": ["garden"]}
    rows = await d.dilution(pair, Direction(), Q, ANSWER, blocked)
    assert rows["fine"] == dict(diluted=None, reason="filters_not_applicable")
    rows = await d.dilution(pair, Direction(), Q, ANSWER, allowed)
    assert rows["production"]["rival"] == pytest.approx(0.6)
    with patch.object(PostgresContentStore, "search_semantic", autospec=True) as search:
        result = await d.latency(pair, [(EAST, blocked), (EAST, allowed)], 2)
        assert result["unavailable"] == [
            dict(index=0, seconds=None, reason="filters_not_applicable")
        ]
        assert search.call_count == 12
        for call in search.call_args_list:
            assert call.args[1:] == (EAST, 2, {"document_id": [A, B]})


async def trimmed(pair):
    pool = pair["production"].pool
    await execute(pool, "DELETE FROM chunks WHERE document_id=%s", C)
    data, _ = await account(pool, Direction(), [A, B, C])
    return Arm(pool, None, data)


async def test_lengths_count_title_only_documents_as_zero(pair):
    values = await d.lengths(await trimmed(pair), Direction())
    assert values["characters"] == dict(count=3, minimum=0, q1=4.5, median=9, q3=18.5, maximum=28)
    assert values["tokens"] == dict(count=3, minimum=1, q1=2, median=3, q3=5, maximum=7)


async def test_coverage_and_cost(pair):
    index = await trimmed(pair)
    assert d.cost(index) == dict(inputs=3, tokens=11)
    assert d.coverage(index) == dict(share=1, none=1)
    await execute(index.pool, "UPDATE chunks SET embedding=NULL WHERE document_id=%s", A)
    assert d.coverage(await trimmed(pair)) == dict(share=9 / 37, none=2)


async def test_space_counts_rows_and_indexes(pair):
    index = pair["production"]
    pool = index.pool
    await execute(
        pool,
        """INSERT INTO chunks(document_id,heading_path,content,chunk_index,section_index)
        SELECT %s,'Tree',repeat('oak',200),i,7 FROM generate_series(100,599) i""",
        A,
    )
    large = await d.space(index)
    await execute(pool, "DELETE FROM chunks WHERE chunk_index>=100")
    small = await d.space(index)
    assert large["chunks"]["rows"] > small["chunks"]["rows"] > 0
    for name in ["chunks", "document_surface"]:
        [(rows, toast, indexes)] = await execute(
            pool,
            """SELECT pg_relation_size(oid),
            pg_total_relation_size(reltoastrelid),pg_indexes_size(oid)
            FROM pg_class WHERE oid=%s::regclass""",
            name,
        )
        assert small[name] == dict(rows=rows, toast=toast, indexes=indexes)
        assert indexes > 0


async def test_latency_is_interleaved(pair):
    order = []

    async def record(store, vec, limit, filters):
        order.append((store._pool, vec[0]))

    a, b = (item.pool for item in pair.values())
    with (
        patch.object(PostgresContentStore, "search_semantic", record),
        patch.object(
            d, "perf_counter", side_effect=[v for i in range(1, 11) for v in (0, i, 0, i)]
        ) as clock,
    ):
        result = await d.latency(pair, [([1], {}), ([2], {})], 1)
    assert order == [(p, i) for i in (1, 2) for p in [a, b, b, a] * 3]
    assert clock.call_count == 40
    assert result["seconds"] == {
        name: dict(count=10, median=5.5, p95=pytest.approx(9.55)) for name in pair
    }

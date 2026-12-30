"""Independent checks on a tiny pair of disposable search indexes."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from sage.adapters.content_store_postgres import PostgresContentStore
from sage.models.displacement import Displacement
from scripts.private_evaluation import diagnostics as d
from scripts.private_evaluation.comparing import Arm
from scripts.private_evaluation.indexing import account
from scripts.retrieval_evaluation.experiment import Query
from tests.sage.test_passage_indexing import A, B, C, Provider, arm, execute, template, vector  # noqa: F401

Q = Query("one", "needle", "tree", [A])
ANSWER = dict(document_id=A, text="blue fir")
NONE = Displacement()
OLD = Displacement(states=frozenset({"old"}))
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
    rows = await d.dilution(pair, Direction(), Q, ANSWER, {}, NONE)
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
        rows = await d.dilution(pair, Direction(), query, quote, filters, NONE)
        assert rows["production"]["rival"] == 1
        assert rows["production"]["diluted"] is expected
        await execute(pool, "UPDATE chunks SET embedding=NULL WHERE document_id=%s", other)
        rows = await d.dilution(pair, Direction(), query, quote, filters, NONE)
        assert rows["production"]["rival"] == 1
        assert rows["production"]["diluted"] is expected
        await execute(
            pool, "UPDATE chunks SET embedding=%s WHERE document_id=%s", vector(3, 4), other
        )


async def test_dilution_unavailable(pair):
    async def missing(text, reason, provider=None):
        rows = await d.dilution(pair, provider or Direction(), Q, dict(ANSWER, text=text), {}, NONE)
        expected = dict(diluted=None, reason=reason)
        if reason == "answer_not_embedded":
            expected.update(quote=1, passage=None, rival=pytest.approx(0.8))
        assert rows["production"] == expected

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
    rows = await d.dilution(pair, Direction(), Q, ANSWER, blocked, NONE)
    assert rows["fine"] == dict(diluted=None, reason="filters_not_applicable")
    rows = await d.dilution(pair, Direction(), Q, ANSWER, allowed, NONE)
    assert rows["production"]["rival"] == pytest.approx(0.6)
    with patch.object(PostgresContentStore, "search_semantic", autospec=True) as search:
        result = await d.latency(pair, [(EAST, blocked), (EAST, allowed)], 2, NONE)
        assert result["unavailable"] == [
            dict(index=0, seconds=None, reason="filters_not_applicable")
        ]
        assert search.call_count == 12
        for call in search.call_args_list:
            assert call.args[1:] == (EAST, 2, {"document_id": [A, B]}, NONE)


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
    assert (await d.latency(pair, [], 1, NONE))["seconds"]["fine"] == dict(
        count=0, median=None, p95=None, reason="empty"
    )
    order = []

    async def record(store, vec, limit, filters, displacement):
        order.append((store._pool, vec[0], clock.call_count))

    a, b = (item.pool for item in pair.values())
    with (
        patch.object(PostgresContentStore, "search_semantic", record),
        patch.object(
            d,
            "perf_counter",
            side_effect=[
                v
                for i in range(1, 11)
                for v in ((0, 10 * i, 0, i) if i % 5 in (1, 3, 0) else (0, i, 0, 10 * i))
            ],
        ) as clock,
    ):
        result = await d.latency(pair, [([1], {}), ([2], {})], 1, NONE)
    assert [(pool, vec) for pool, vec, _ in order] == [
        (p, i) for i in (1, 2) for p in [a, b, b, a] * 3
    ]
    assert [calls for _, _, calls in order] == [0, 0, *range(1, 21, 2), 20, 20, *range(21, 41, 2)]
    assert clock.call_count == 40
    assert result["seconds"] == {
        "production": dict(count=10, median=5.5, p95=pytest.approx(9.55)),
        "fine": dict(count=10, median=55, p95=pytest.approx(95.5)),
    }


async def test_only_eligible_rows_can_compete(pair):
    for filters in [{"document_ids": [B]}, {"project": "elsewhere"}]:
        row = (await d.dilution(pair, Direction(), Q, ANSWER, filters, NONE))["production"]
        assert row["diluted"] is None and row["reason"] == "filters_not_applicable"
        assert row["quote"] == 1 and row["passage"] is None
    row = (await d.dilution(pair, Direction(), Q, ANSWER, {"document_ids": [A]}, NONE))[
        "production"
    ]
    assert row == dict(quote=1, passage=0, rival=None, diluted=None, reason="no_rival")


async def test_undefined_distances_are_savable(pair):
    from scripts.private_evaluation.custody import encode

    class Zero(Direction):
        async def embed(self, texts):
            result = await super().embed(texts)
            result[self.index] = [0.0] * 768
            return result

    for index in (0, 1, 2):
        provider = Zero()
        provider.index = index
        if index == 2:
            await execute(
                pair["production"].pool,
                "UPDATE chunks SET embedding=%s WHERE document_id=%s",
                vector(0),
                A,
            )
            provider = Direction()
        rows = await d.dilution(pair, provider, Q, ANSWER, {}, NONE)
        encode(rows)
        assert rows["production"]["diluted"] is None
        assert rows["production"]["reason"] == "undefined_similarity"


async def test_a_better_passage_outside_the_answer_does_not_count(pair):
    pool = pair["fine"].pool
    await execute(
        pool,
        """UPDATE chunks SET embedding=CASE WHEN content LIKE 'blue%%'
        THEN %s::vector ELSE %s::vector END WHERE document_id=%s""",
        vector(0, 1),
        vector(1),
        A,
    )
    row = (await d.dilution(pair, Direction(), Q, ANSWER, {}, NONE))["fine"]
    assert row["passage"] == 0 and row["diluted"] is True


async def test_a_displaced_document_ranks_last(pair):
    async def retire(*keys):
        for item in pair.values():
            for table in ("chunks", "document_surface"):
                await execute(
                    item.pool,
                    f"UPDATE {table} SET lifecycle_status="  # noqa: S608
                    "CASE WHEN document_id=ANY(%s) THEN 'old' ELSE 'current' END",
                    list(keys),
                )

    async def measure(displacement):
        rows = await d.dilution(pair, Direction(), Q, ANSWER, {}, displacement)
        return rows["production"]

    await retire(C)
    near = await measure(NONE)
    assert (near["rival"], near["diluted"]) == (pytest.approx(0.8), True)
    current = await measure(OLD)
    assert (current["rival"], current["diluted"]) == (pytest.approx(0.6), True)
    await retire(B, C)
    assert (await measure(OLD))["diluted"] is False
    await retire(A)
    assert (await measure(OLD))["diluted"] is False
    await retire(A, B, C)
    alike = await measure(OLD)
    assert (alike["rival"], alike["diluted"]) == (pytest.approx(0.8), True)


async def test_latency_times_the_search_production_runs(pair):
    with patch.object(PostgresContentStore, "search_semantic", autospec=True) as search:
        await d.latency(pair, [(EAST, {})], 2, OLD)
    assert {call.args[4] for call in search.call_args_list} == {OLD}


async def test_each_arm_has_its_own_rival(pair):
    await execute(
        pair["fine"].pool,
        "UPDATE chunks SET embedding=%s WHERE document_id=%s",
        vector(0, 1),
        C,
    )
    rows = await d.dilution(pair, Direction(), Q, ANSWER, {}, NONE)
    assert rows["production"]["rival"] == pytest.approx(0.8)
    assert rows["fine"]["rival"] == pytest.approx(0.6)


async def test_the_best_unit_holding_part_of_the_answer_counts(pair):
    fine = pair["fine"]
    # The answer ends one unit and begins the next. Only the second is near.
    across = dict(ANSWER, text="oak\n\nblue")
    row = (await d.dilution(pair, Direction(), Q, across, {}, NONE))["fine"]
    assert row["passage"] == 1
    # The same offsets in another section hold none of the answer.
    await execute(fine.pool, "UPDATE chunks SET embedding=%s WHERE document_id=%s", vector(0, 1), A)
    await execute(
        fine.pool,
        """INSERT INTO chunks(document_id,heading_path,content,chunk_index,section_index,embedding)
        VALUES (%s,'Tree','elm',20,8,%s)""",
        A,
        vector(1),
    )
    units = fine.account["documents"][A]["units"]
    units.append([20, 8, 9, 19, True])
    row = (await d.dilution(pair, Direction(), Q, ANSWER, {}, NONE))["fine"]
    assert row["passage"] == 0
    # A unit without a vector is missing, whatever the filters admit.
    for unit in units:
        unit[4] = False
    await execute(fine.pool, "UPDATE chunks SET embedding=NULL WHERE document_id=%s", A)
    row = (await d.dilution(pair, Direction(), Q, ANSWER, {"document_ids": [B]}, NONE))["fine"]
    assert row["reason"] == "answer_not_embedded"


async def test_indexes_with_little_or_nothing_in_them(pair):
    pool = pair["production"].pool
    empty = Arm(pool, None, dict(documents={}))
    nothing = dict(count=0, minimum=None, q1=None, median=None, q3=None, maximum=None)
    assert await d.lengths(empty, Direction()) == dict.fromkeys(
        ("characters", "tokens"), dict(nothing, reason="empty")
    )
    await execute(pool, "DELETE FROM chunks WHERE document_id=%s", C)
    data, _ = await account(pool, Direction(), [C])
    title = Arm(pool, None, data)
    values = await d.lengths(title, Direction())
    for unit, n in [("characters", 0), ("tokens", 1)]:
        assert values[unit] == dict(count=1, minimum=n, q1=n, median=n, q3=n, maximum=n)
    assert d.coverage(title) == dict(share=None, none=1, reason="no_characters")


async def test_measuring_space_leaves_the_connection_as_it_was(pair):
    async with pair["production"].pool.connection() as conn:
        assert not conn.autocommit
        fixed = SimpleNamespace(connection=lambda: nullcontext(conn))
        assert await d.space(Arm(fixed, None, {}))
        assert not conn.autocommit


async def test_skipped_requests_are_named_by_their_place(pair):
    blocked = {"tags": ["garden"]}
    skipped = dict(seconds=None, reason="filters_not_applicable")
    result = await d.latency(pair, [(EAST, {}), (EAST, blocked)], 1, NONE)
    assert result["unavailable"] == [dict(skipped, index=1)]
    assert result["seconds"]["fine"]["count"] == 5
    result = await d.latency(pair, [(EAST, blocked)], 1, NONE)
    assert result["seconds"]["fine"] == dict(
        count=0, median=None, p95=None, reason="filters_not_applicable"
    )

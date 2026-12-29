"""Ranking variants over invented PostgreSQL rows, with independently worked orders."""

import json
import math
import re
import subprocess
import sys
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from statistics import mean
from unittest.mock import patch

import pytest
from psycopg.types.json import Jsonb

from sage.adapters.content_store_postgres import PostgresContentStore
from sage.models.schemas import DiscoverRequest
from sage.services import retrieval
from sage.services.retrieval import RankingSettings, RetrievalService
from sage.storage.postgres.graph_store import PostgresGraphStore
from scripts.private_evaluation import baseline, storage
from scripts.private_evaluation.__main__ import _evaluate
from scripts.private_evaluation.refusals import Reason, Refused
from tests.helpers.private_evaluation import (
    ROOT,
    SENTINELS,
    environment,
    private_directory,
    put,
    queries,
    settings,
    short_directory,
    vector_postgres_bin,
)
from tests.sage.test_retrieval_baseline import (  # noqa: F401
    MODEL,
    East,
    configured,
    execute,
    pool,
    source,
)

NOW = datetime(2026, 1, 2, tzinfo=UTC)
OLD = "2010-01-01"


def key(n):
    return f"{n:08x}_leaf"


def toward(similarity, axis=1):
    """A unit vector with this cosine to the query, leaning along one other axis."""
    values = [0.0] * 768
    values[0] = similarity
    values[axis] = math.sqrt(1 - similarity**2)
    return str(values)


def leaf(n, similarity, body="reed", **changes):
    row = dict(
        n=n,
        vectors=[toward(similarity)],
        body=body,
        title="Marsh",
        date=OLD,
        state="active",
        tags=[],
        abstract=None,
        modified=None,
    )
    return row | changes


async def plant(database, *rows):
    """Replace every document with these."""
    async with database.connection() as conn, conn.cursor() as cur:
        for table in ("chunks", "document_surface", "document_tags", "documents"):
            await cur.execute(f"DELETE FROM {table}")  # noqa: S608
        await cur.executemany(
            """INSERT INTO documents (id,title,doc_type,source_type,source_path,lifecycle_status,
            source_content_hash,adapter_version,created_by,created_at,last_modified_by,updated_at,
            document_date,source_modified_at,semantic_abstract,tags)
            VALUES (%s,%s,'document','markdown','x',%s,%s,'1','x','2025-01-01T00:00:00Z','x',
            '2025-01-01T00:00:00Z',%s,%s,%s,%s)""",
            [
                (
                    key(r["n"]),
                    r["title"],
                    r["state"],
                    "sha256:" + f"{r['n']:064x}",
                    r["date"],
                    r["modified"],
                    r["abstract"],
                    Jsonb(r["tags"]),
                )
                for r in rows
            ],
        )
        await cur.executemany(
            """INSERT INTO chunks (document_id,content,heading_path,chunk_index,section_index,
            embedding,doc_type,lifecycle_status) VALUES (%s,%s,'',%s,%s,%s,'document',%s)""",
            [
                (key(r["n"]), r["body"], i, i, v, r["state"])
                for r in rows
                for i, v in enumerate(r["vectors"])
            ],
        )


async def served(database, config, text="delta", limit=10, **ranking):
    """A direct production request, with its clock held still."""
    options = {"ranking": RankingSettings(**ranking)} if ranking else {}
    stores = PostgresGraphStore(database), PostgresContentStore(database)
    service = RetrievalService(*stores, East(), config, **options)
    with patch.object(retrieval, "datetime") as clock:
        clock.now.return_value = NOW
        response = await service.discover(DiscoverRequest(mode="semantic", query=text, limit=limit))
    return [(int(h.document.id[:8], 16), h.relevance_score) for h in response.results]


def order(rows):
    return [n for n, _ in rows]


RECENT = "2026-01-02"
# Each setting's value, the documents, and the pair it puts the other way round.
SETTINGS = {
    # Both lists reach document 2 unless each contributes only its first.
    "arm_depth": (1, [leaf(1, 0.9), leaf(2, 0.8, "delta")], 2, 1),
    # The recency boost cannot lift a document it is never shown.
    "pool": (1, [leaf(1, 0.9), leaf(2, 0.8, date=RECENT)], 2, 1),
    # Fourth in both lists beats first in one, until the first places count for more.
    "fusion_constant": (
        1,
        [leaf(1, 0.95), leaf(2, 0.9), leaf(3, 0.85), leaf(4, 0.8, "delta")]
        + [leaf(n, 0.1, "delta " * 9) for n in (5, 6, 7)],
        4,
        1,
    ),
    "keyword_weight": (2.0, [leaf(1, 0.9), leaf(2, 0, "delta", vectors=[None])], 1, 2),
    "recency_boost": (0.0, [leaf(1, 0.9), leaf(2, 0.8, date=RECENT)], 2, 1),
    "title_boost": (False, [leaf(1, 0.9), leaf(2, 0.8, title="Delta")], 2, 1),
    "abstract_boost": (False, [leaf(1, 0.9), leaf(2, 0.8, abstract="delta")], 2, 1),
}


@pytest.mark.parametrize("name", SETTINGS)
async def test_each_setting_changes_the_order(source, pool, name):  # noqa: F811
    value, rows, above, below = SETTINGS[name]
    await plant(pool, *rows)
    usual = order(await served(pool, source[1]))
    assert usual.index(above) < usual.index(below)
    changed = order(await served(pool, source[1], **{name: value}))
    assert below in changed
    assert above not in changed or changed.index(below) < changed.index(above)


RULE = {"similarity": 0.9, "match_gap": 0.1}
NEWEST = {"name": "newest", "recency_boost": 0, "newest_first": RULE}
PLAIN = {"name": "plain", "recency_boost": 0}
PARAMS = {"limit": 10, "cutoffs": [1, 10], "variants": [PLAIN, NEWEST]}
ASK = {"id": "one", "type": "topic", "text": "delta", "targets": [key(1)]}


def options(pair, params=PARAMS, **changes):
    return configured(
        pair[0],
        experiment="ranking-variants",
        model=MODEL,
        parameters=params,
        lifecycle_states=["active", "archived"],
        postgres_bin=str(vector_postgres_bin()),
        **changes,
    )


async def experiment(pair, *asked, params=PARAMS):
    """Run it as a command would, and return what it saved."""
    with (
        short_directory() as root,
        patch.object(baseline, "make_provider", return_value=East()),
    ):
        (root / "tmp").mkdir()
        await _evaluate(root, options(pair, params), list(asked or [ASK]), SENTINELS["password"])
        lines = (root / "queries.jsonl").read_text().splitlines()
        return (
            {row["id"]: row for row in map(json.loads, lines)},
            json.loads((root / "rankings.json").read_text()),
            json.loads((root / "comparisons.json").read_text()),
        )


async def orders(pair, database, *rows, rule=RULE, text="delta"):
    """The orders without a recency boost, and with the newest-first rule in its place."""
    await plant(database, *rows)
    params = PARAMS | {"variants": [PLAIN, NEWEST | {"newest_first": rule}]}
    saved, _, _ = await experiment(pair, dict(ASK, text=text, targets=[key(1)]), params=params)
    results = saved["one"]["evidence"]["results"]
    return [[int(r["id"][:8], 16) for r in results[name]] for name in ("plain", "newest")]


async def test_the_control_is_the_default_request_however_many_are_recorded(
    source,  # noqa: F811
    pool,  # noqa: F811
):
    rows = [
        leaf(
            n,
            1 - n / 250,
            # The best keyword matches are past the 150th nearest vector, so depth decides them.
            "delta " * (n % 7 + (8 if n > 150 else 0) if n > 20 else 0) + "reed",
            date=f"{2015 + n % 11}-03-04",
            abstract="delta" if n % 5 == 0 else None,
            title="Delta" if n == 199 else "Marsh",
            state="archived" if n % 17 == 0 else "active",
        )
        for n in range(1, 201)
    ]
    await plant(pool, *rows)
    saved, rankings, _ = await experiment(
        source, params={"limit": 50, "cutoffs": [10], "variants": [PLAIN]}
    )
    data = saved["one"]["evidence"]
    assert rankings["variants"]["control"] == {
        "ranking": asdict(RankingSettings(arm_depth=150, pool=50)),
        "newest_first": None,
    }
    instant = datetime.fromisoformat(data["now"])

    async def direct(limit):
        with patch(f"{__name__}.NOW", instant):
            return await served(pool, source[1], limit=limit)

    recorded = [(int(r["id"][:8], 16), r["score"]) for r in data["results"]["control"]]
    assert len(recorded) == 50
    assert recorded[:10] == await direct(10)
    assert recorded[:10] != (await direct(50))[:10]


async def test_similar_documents_come_newest_first_from_below_the_results(
    source,  # noqa: F811
    pool,  # noqa: F811
):
    rows = [leaf(n, 0.8 - n / 1000, date=f"20{n:02}-01-01") for n in range(1, 15)]
    plain, newest = await orders(source, pool, *rows)
    assert plain == list(range(1, 11))
    assert newest == list(range(14, 4, -1))


async def test_a_group_keeps_to_the_positions_it_holds(source, pool):  # noqa: F811
    rows = [
        leaf(1, 0.80, date="2020-01-01"),
        leaf(2, 0.79, vectors=[toward(0.79, axis=2)], date="2025-01-01"),
        leaf(3, 0.78, date=None),
        leaf(4, 0.77, date="2024-01-01"),
        leaf(5, 0.76, date="2020-01-01"),
        leaf(6, 0.75, date=None, modified="2025-06-01T00:00:00Z"),
    ]
    plain, newest = await orders(source, pool, *rows)
    assert plain == [1, 2, 3, 4, 5, 6]
    # 2 is unlike the rest and 3 has no date; 1 and 5 share one, so keep their order.
    assert newest == [6, 2, 3, 4, 1, 5]


GUARDS = {
    # A closer match by meaning, by keyword, and by title. Each pair differs in nothing else.
    "meaning": (
        [leaf(1, 0.95), leaf(2, 0.80, date=RECENT)],
        RULE | {"similarity": 0.5},
    ),
    "keyword": ([leaf(1, 0.8, "delta"), leaf(2, 0.8, date=RECENT)], RULE),
    "title": ([leaf(1, 0.8, title="Delta"), leaf(2, 0.8, date=RECENT)], RULE),
}


@pytest.mark.parametrize("guard", GUARDS)
async def test_a_clearly_better_older_match_stays_first(source, pool, guard):  # noqa: F811
    rows, rule = GUARDS[guard]
    assert await orders(source, pool, *rows, rule=rule) == [[1, 2], [1, 2]]
    level = [leaf(r["n"], 0.8, date=r["date"]) for r in rows]
    assert await orders(source, pool, *level, rule=rule) == [[1, 2], [2, 1]]


async def test_an_abstract_match_does_not_hold_a_place(source, pool):  # noqa: F811
    rows = [leaf(1, 0.79, abstract="delta"), leaf(2, 0.8, date=RECENT)]
    assert await orders(source, pool, *rows) == [[1, 2], [2, 1]]


async def test_a_keyword_match_counts_however_many_are_stronger(source, pool):  # noqa: F811
    """Stronger matches that were not ranked must not use up the lookup's places."""
    rows = [leaf(1, 0.80, "delta" + " reed" * 9), leaf(2, 0.79, date=RECENT)]
    rows += [leaf(n, 0.1, "delta " * 9) for n in range(10, 40)]
    await plant(pool, *rows)
    variants = [v | {"arm_depth": 2} for v in (PLAIN, NEWEST)]
    saved, _, _ = await experiment(source, params=PARAMS | {"variants": variants})
    results = saved["one"]["evidence"]["results"]
    for name in ("plain", "newest"):
        assert [int(r["id"][:8], 16) for r in results[name]] == [1, 10, 2, 11]


async def test_a_replaced_document_stays_below_every_current_one(source, pool):  # noqa: F811
    rows = [
        leaf(1, 0.80, date="2020-01-01"),
        leaf(2, 0.79, date="2021-01-01"),
        leaf(3, 0.81, date="2022-01-01", state="archived"),
        leaf(4, 0.78, date="2023-01-01", state="archived"),
    ]
    assert await orders(source, pool, *rows) == [[1, 2, 3, 4], [2, 1, 4, 3]]


async def test_a_group_is_not_a_chain(source, pool):  # noqa: F811
    def lean(degrees):
        values = [0.8, 0.6 * math.cos(math.radians(degrees)), 0.6 * math.sin(math.radians(degrees))]
        return [str(values + [0.0] * 765)]

    rows = [
        leaf(1, 0, vectors=lean(0), date="2020-01-01"),
        leaf(2, 0, vectors=lean(40), date="2021-01-01"),
        leaf(3, 0, vectors=lean(80), date="2022-01-01"),
    ]
    # Neighbours are 0.92 alike and the ends 0.70, so 3 may not join 1 and 2.
    assert await orders(source, pool, *rows) == [[1, 2, 3], [2, 1, 3]]


async def test_closeness_to_the_query_is_not_a_chain_either(source, pool):  # noqa: F811
    rows = [leaf(n, s, date=f"202{n}-01-01") for n, s in [(1, 0.90), (2, 0.82), (3, 0.74)]]
    assert await orders(source, pool, *rows, rule=RULE | {"similarity": 0.5}) == [
        [1, 2, 3],
        [2, 1, 3],
    ]


async def test_likeness_is_between_whole_documents(source, pool):  # noqa: F811
    """One shared passage does not make two documents alike, nor does an empty vector."""
    shared, other = toward(0.8), str([0.0, 0.0, 1.0] + [0.0] * 765)
    rows = [
        leaf(1, 0, vectors=[shared], date="2020-01-01"),
        leaf(2, 0, vectors=[shared, other, other], date="2021-01-01"),
    ]
    assert await orders(source, pool, *rows) == [[1, 2], [1, 2]]
    nothing = str([0.0] * 768)
    rows = [
        leaf(1, 0, "delta", vectors=[nothing], date="2020-01-01"),
        leaf(2, 0, "delta", vectors=[nothing], date="2021-01-01"),
    ]
    assert await orders(source, pool, *rows) == [[1, 2], [1, 2]]


async def test_an_old_header_row_does_not_count_towards_likeness(source, pool):  # noqa: F811
    from scripts.private_evaluation.ranking import alike

    await plant(pool, leaf(1, 0.8), leaf(2, 0.8))
    pair = {frozenset([key(1), key(2)])}
    assert await alike(pool, [key(1), key(2)], 0.99) == pair
    await execute(
        pool,
        """INSERT INTO chunks(document_id,heading_path,content,chunk_index,embedding)
        VALUES (%s,'','x',-1,%s)""",
        key(2),
        toward(0),
    )
    assert await alike(pool, [key(1), key(2)], 0.99) == pair


@pytest.mark.parametrize(
    "ranked,expected",
    [
        # a is newest, b and c share a date, d is older, and u has none.
        ("abcd", (5, 5, 1, 1)),
        ("dcba", (0, 5, 4, 1 / 4)),
        ("xa", (3, 3, 2, 1 / 2)),
        ("d", (0, 3, None, 0)),
        ("b", (1, 2, None, 0)),
        ("u", (0, 0, None, 0)),
        ("", (0, 0, None, 0)),
    ],
)
def test_pairs_are_judged(ranked, expected):
    from scripts.private_evaluation.ranking import judge

    days = {"a": 4, "b": 3, "c": 3, "d": 2}
    dates = {k: datetime(2026, 1, v, tzinfo=UTC) for k, v in days.items()} | {"u": None}
    correct, counted, rank, rr = expected
    assert judge(list(ranked), dates) == {
        "correct": correct,
        "counted": counted,
        "share": correct / counted if counted else None,
        "newest_rank": rank,
        "newest_rr": rr,
    }


def test_the_best_placed_of_equally_new_documents_counts():
    from scripts.private_evaluation.ranking import judge

    dates = dict.fromkeys("ab", NOW)
    found = judge(["b", "a"], dates)
    assert (found["counted"], found["newest_rank"]) == (0, 1)
    assert judge(["a"], {"a": None, "b": None})["newest_rr"] is None


async def test_variants_are_compared_with_the_control_by_query_type(source, pool):  # noqa: F811
    await plant(
        pool,
        leaf(1, 0.80, date="2020-01-01"),
        leaf(2, 0.79, date="2021-01-01"),
        leaf(3, 0.78, date="2022-01-01"),
        leaf(4, 0.30, "birch", date=OLD),
        leaf(5, 0.29, "birch", date=OLD),
    )
    group = [key(1), key(2), key(3)]
    saved, _, comparisons = await experiment(
        source,
        dict(ASK, id="group", type="recent", targets=group, newest_first=group),
        dict(ASK, id="level", type="recent", targets=group[:2] + [key(4), key(5)])
        | {"newest_first": [key(4), key(5)]},
        dict(ASK, id="old", type="exact", targets=[key(1)]),
        params=PARAMS | {"variants": [NEWEST]},
    )
    first = saved["group"]["evidence"]
    assert first["recency"]["control"] == {
        "correct": 0,
        "counted": 3,
        "share": 0,
        "newest_rank": 3,
        "newest_rr": 1 / 3,
    }
    assert first["recency"]["newest"]["share"] == 1
    assert first["scores"]["newest"] == {"rank": 1, "rr": 1, "success": {"1": 1, "10": 1}}
    assert "recency" not in saved["old"]["evidence"]

    recent, exact = comparisons["recent"]["newest"], comparisons["exact"]["newest"]
    pairs = recent["newer_first_share"]
    assert (pairs["count"], pairs["control"], pairs["treated"]) == (1, 0, 1)
    assert pairs["left_out"] == ["level"] and pairs["gains"] == ["group"]
    newest = recent["newest_rr"]
    assert newest["count"] == 2
    assert newest["difference"] == pytest.approx(mean([1 - 1 / 3, 0]))
    assert set(exact) == {"rr", "success@1", "success@10"}
    assert exact["rr"]["difference"] == pytest.approx(1 / 3 - 1)
    assert exact["success@1"]["losses"] == ["old"]
    assert exact["success@10"]["ties"] == ["old"]
    assert not re.search("winner|choice|adopt|decision|retain", json.dumps(comparisons))


async def test_filters_apply_and_an_unanswerable_query_is_left_out(source, pool):  # noqa: F811
    await plant(pool, *[leaf(n, 1 - n / 20, date=f"202{n}-01-01") for n in (1, 2, 3)])
    some = [key(2), key(3)]
    saved, _, comparisons = await experiment(
        source,
        dict(ASK, id="some", targets=[key(3)], filters={"document_ids": some}),
        dict(ASK, id="gone", targets=[key(9)]),
        params=PARAMS | {"variants": [NEWEST | {"newest_first": RULE | {"similarity": 0.5}}]},
    )
    results = saved["some"]["evidence"]["results"]
    assert [r["id"] for r in results["control"]] == some
    assert [r["id"] for r in results["newest"]] == some[::-1]
    assert saved["gone"]["outcome"] == "excluded"
    assert comparisons["topic"]["newest"]["success@1"]["gains"] == ["some"]
    assert comparisons["topic"]["newest"]["success@1"]["count"] == 1


VALID = {"name": "one", "pool": 60}
BAD_SETTINGS = [
    {"variants": []},
    {"variants": {}},
    {"variants": ["one"]},
    {"variants": [{"name": "one"}]},
    {"variants": [{"name": "one", "pool": 50, "keyword_weight": 1}]},
    {"variants": [VALID, VALID]},
    {"variants": [VALID | {"name": "control"}]},
    {"variants": [VALID | {"name": "One"}]},
    {"variants": [VALID | {"name": 1}]},
    {"variants": [{"pool": 60}]},
    {"variants": [VALID | {"other": 1}]},
    {"variants": [VALID | {"pool": 9}]},
    {"cutoffs": [1]},
    {"limit": 51, "cutoffs": [10]},
    {"limit": 9, "cutoffs": [9]},
    {"rebuild": False},
] + [
    {"variants": [{"name": "one", name: value}]}
    for name, values in {
        "arm_depth": [0, 1001, 2.0, True, None],
        "pool": [1001, 60.0, True],
        "fusion_constant": [0, 1001, 1.5],
        "keyword_weight": [0, 0.09, 10.1, True, "1"],
        "recency_boost": [-0.1, 1.1, False],
        "title_boost": [0, None],
        "abstract_boost": [0, "no"],
        "newest_first": [
            None,
            {},
            {"similarity": 0.9},
            RULE | {"other": 1},
            RULE | {"similarity": 0},
            RULE | {"similarity": 1.1},
            RULE | {"similarity": True},
            RULE | {"match_gap": -0.1},
            RULE | {"match_gap": 1.1},
        ],
    }.items()
    for value in values
]
BAD_QUERIES = [
    {"newest_first": value}
    for value in [None, [], [key(1)], [key(1), key(1)], [key(1), key(3)], [key(1), 2], key(1)]
] + [{"split": "tuning"}, {"targets": []}, {"filters": []}]


async def test_bad_input_is_refused_before_anything_opens(source):  # noqa: F811
    from scripts.private_evaluation.ranking import validate

    base = PARAMS | {"variants": [VALID]}
    row = dict(ASK, targets=[key(1), key(2)], newest_first=[key(1), key(2)])
    validate(options(source, base), [row])
    cases = [(base | change, row) for change in BAD_SETTINGS]
    cases += [(base, row | change) for change in BAD_QUERIES]
    with (
        patch.object(storage, "open_source") as opening,
        patch.object(storage, "disposable_server") as starting,
    ):
        for params, asked in cases:
            with pytest.raises(Refused) as exc:
                await _evaluate(Path("/x"), options(source, params), [asked], None)
            assert exc.value.reason is Reason.EXPERIMENT_INPUT, (params, asked)
        opening.assert_not_called()
        starting.assert_not_called()


def test_the_ends_of_each_range_are_accepted(source):  # noqa: F811
    from scripts.private_evaluation.ranking import validate

    ends = {
        "arm_depth": (1, 1000),
        "pool": (10, 1000),
        "fusion_constant": (1, 1000),
        "keyword_weight": (0.1, 10),
        "recency_boost": (0, 1),
    }
    variants = [
        {"name": f"{name.replace('_', '-')}-{i}", name: value}
        for name, values in ends.items()
        for i, value in enumerate(values)
    ]
    variants += [
        NEWEST | {"name": "loose", "newest_first": {"similarity": 0.01, "match_gap": 1}},
        NEWEST | {"name": "strict", "newest_first": {"similarity": 1, "match_gap": 0}},
    ]
    validate(options(source, PARAMS | {"variants": variants}), [ASK])


def test_the_guides_example_is_accepted(source):  # noqa: F811
    from scripts.private_evaluation.ranking import validate

    guide = (ROOT / "docs/process/private-evaluation.md").read_text()
    section = guide[guide.index("## 12.") :]
    params, asked = [
        json.loads(block) for block in re.findall(r"```json\n(.*?)```", section, re.DOTALL)
    ]
    validate(options(source, params), [asked])


async def test_a_run_is_complete_and_quotes_nothing_from_the_vault(source, pool):  # noqa: F811
    made, _ = source
    await plant(
        pool, leaf(1, 0.8, "zz-body-fern", title="zz-title-moss", abstract="zz-abstract-peat")
    )
    await execute(pool, "UPDATE chunks SET heading_path='zz-heading-sedge'")
    with short_directory() as root:
        inputs = private_directory(root / "input")
        output = private_directory(root / "out")
        put(
            inputs / "settings.json",
            settings(
                vault=made.vault,
                source=made.source,
                lifecycle_states=["active"],
                model=MODEL,
                parameters=PARAMS,
                experiment="ranking-variants",
                postgres_bin=str(vector_postgres_bin()),
            ),
        )
        put(inputs / "queries.json", queries(ASK))
        put(inputs / "password", SENTINELS["password"].encode())

        def command(*args):
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "from scripts.private_evaluation import baseline; "
                    "from tests.sage.test_retrieval_baseline import East; "
                    "baseline.make_provider=lambda model: East(); "
                    "from scripts.private_evaluation.__main__ import main;exit(main())",
                    *args,
                ],
                env=environment(),
                capture_output=True,
                text=True,
                timeout=120,
                cwd=root,
            )
            assert result.returncode == 0, result.stderr

        command("approve", inputs, "Reader")
        command("run", inputs, output)
        [folder] = (output / "runs").iterdir()
        command("verify", output, folder.name)
        saved = {
            name: (folder / name).read_text()
            for name in ("queries.jsonl", "rankings.json", "comparisons.json", "manifest.json")
        }
        assert key(1) in saved["queries.jsonl"]
        for name, text in saved.items():
            assert "zz-" not in text, name

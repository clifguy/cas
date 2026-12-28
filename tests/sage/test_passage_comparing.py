"""Independent expected orders and evidence for disposable indexes."""

import json
import subprocess
import sys
from datetime import datetime
from unittest.mock import patch

import pytest
from psycopg.types.json import Jsonb

from sage.models.abstraction_evidence import encode_package
from sage.services.selective_embedding import select_passages
from sage.source_adapters.base import ProjectionResult
from scripts.private_evaluation import baseline, comparing, indexing, storage
from scripts.private_evaluation.__main__ import _evaluate
from scripts.private_evaluation.refusals import Reason, Refused
from tests.helpers.private_evaluation import (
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
    BOTH,
    HYBRID,
    MODEL,
    QUERY,
    RAW,
    SERVICE,
    A,
    B,
    C,
    East,
    configured,
    digest,
    execute,
    pool,
    production,
    source,
)

SMALL = dict(name="small", kind="smaller", paragraph_minimum=0, allowance="none")
COMBINED = dict(name="both", kind="combined", tokens=1, allowance="none")
MORE = dict(name="more", kind="production", allowance="none")
PARAMS = dict(limit=3, cutoffs=[1, 3], treatments=[SMALL, COMBINED])
ASK = dict(QUERY, text="compass")
MODES = [RAW, HYBRID, SERVICE, BOTH]
BODIES = ["alder\n\nwind", "birch\n\nwater", "cedar\nleaf\n\nsun"]


class Compass(East):
    def __init__(self, **changes):
        super().__init__()
        self.distances = {
            BODIES[0]: 0.25,
            BODIES[1]: 0.7,
            BODIES[2]: 0.8,
            "alder": 0.4,
            "birch": 0.1,
            "cedar": 0.0,
            "cedar\nleaf": 0.6,
            "water": 0.9,
            **changes,
        }

    def count_tokens(self, text):
        return len(text.split())

    async def embed(self, texts):
        return [
            [
                1.0,
                0.0
                if t == "compass"
                else self.distances.get(t.removeprefix("Waters\n\n").strip(), 1.0),
            ]
            + [0.0] * 766
            for t in texts
        ]


@pytest.fixture
async def garden(pool):  # noqa: F811
    for key, text in zip([A, B, C], BODIES, strict=True):
        await execute(pool, "UPDATE chunks SET content=%s WHERE document_id=%s", text, key)
    return pool


async def run_example(pair, provider, rows=None, params=PARAMS, population="all"):
    options = configured(
        pair[0],
        experiment="passage-treatments",
        model=MODEL,
        parameters=params,
        population=population,
        lifecycle_states=["active"],
        postgres_bin=str(vector_postgres_bin()),
    )
    with short_directory() as root, patch.object(baseline, "make_provider", return_value=provider):
        (root / "tmp").mkdir()
        await _evaluate(root, options, rows or [ASK], SENTINELS["password"])
        return [
            json.loads(line)["evidence"]
            for line in (root / "queries.jsonl").read_text().splitlines()
        ], json.loads((root / "treatments.json").read_text())


async def test_each_treatment_can_win_in_each_mode(source, garden):  # noqa: F811
    [data], details = await run_example(source, Compass())
    for name, order in [("production", [A, B, C]), ("small", [B, A, C]), ("both", [C, B, A])]:
        rank = order.index(B) + 1
        for m in MODES:
            assert [hit["id"] for hit in data["results"][name][m]] == order
            assert data["scores"][name][m] == {
                "rank": rank,
                "rr": 1 / rank,
                "success": {"1": int(rank == 1), "3": 1},
            }
        assert data["results"][name][RAW][0]["score"] > 0.9
        assert data["results"][name][HYBRID][0]["score"] < 0.1
    assert details["copy"]["documents"] == details["copy"]["passages"] == 3
    assert details["marks"] == {k: ["no_stored_configuration"] for k in (A, B, C)}
    assert details["arms"]["production"]["settings"] is None
    whole = [0, 0, 0, 11, True]
    pieces = [[1, 0, 0, 7, True], [2, 0, 7, 11, True]]
    for name, spans in [("production", [whole]), ("small", pieces), ("both", [whole, *pieces])]:
        saved = details["arms"][name]["account"]["documents"][A]
        assert saved["units"] == spans and saved["embedded"] == saved["total"] == 11
    assert details["arms"]["small"]["settings"] == SMALL
    assert details["arms"]["both"]["settings"] == COMBINED


async def restrict(database):
    digest_value = "sha256:" + "b" * 64
    package = select_passages(
        [],
        ProjectionResult("", [], digest_value, "1", "Marsh"),
        Compass(),
        digest_value,
        configuration={"selection": {"max_excerpts": 2}},
    ).package
    await execute(
        database,
        "UPDATE documents SET abstraction_state=%s WHERE id=%s",
        Jsonb({"package": encode_package(package)}),
        B,
    )


async def test_an_allowance_changes_the_winner(source, garden):  # noqa: F811
    await restrict(garden)
    [data], _ = await run_example(
        source,
        Compass(),
        params=dict(
            PARAMS, treatments=[SMALL, dict(SMALL, name="limited", allowance="production")]
        ),
    )
    assert [data["results"][k][RAW][0]["id"] for k in ("small", "limited")] == [B, A]


async def test_a_cap_changes_the_winner(source, garden):  # noqa: F811
    [data], _ = await run_example(
        source,
        Compass(wind=0.35),
        params=dict(PARAMS, treatments=[SMALL, dict(SMALL, name="cap", cap=1)]),
    )
    assert [data["results"][k][RAW][0]["id"] for k in ("small", "cap")] == [B, A]


async def test_more_allowance_without_finer_units_is_its_own_arm(source, garden):  # noqa: F811
    await restrict(garden)
    await execute(
        garden,
        """INSERT INTO chunks(document_id,heading_path,content,chunk_index,
    section_index,doc_type,lifecycle_status)
    SELECT document_id,heading_path,'pond',1,1,doc_type,lifecycle_status
    FROM chunks WHERE document_id=%s""",
        B,
    )
    [data], _ = await run_example(
        source, Compass(**{BODIES[1]: 0.01}), params=dict(PARAMS, treatments=[MORE])
    )
    assert [data["results"][k][RAW][0]["id"] for k in ("production", "more")] == [A, B]


async def test_equal_scores(source, garden):  # noqa: F811
    [data], _ = await run_example(source, Compass(**{BODIES[0]: 0.0, "alder": 0.0}))
    hits = data["results"]["both"][RAW]
    assert [r["id"] for r in hits] == [A, C, B]
    assert hits[0]["excerpt"] == digest(BODIES[0])


async def test_results_equal_a_direct_production_request(source, garden):  # noqa: F811
    original = baseline.run_modes
    requests = []

    async def observe(service, text, limit, filters, now):
        requests.append(
            (filters, now, await production(service._content._pool, source[1], text, filters, now))
        )
        return await original(service, text, limit, filters, now)

    with patch.object(baseline, "run_modes", observe):
        records, _ = await run_example(
            source,
            East(),
            [QUERY, dict(QUERY, id="tags", filters={"tags": ["École"]})],
            population=[A, B],
        )
    assert len(requests) == 6
    for i, record in enumerate(records):
        for j, k in enumerate(["production", "small", "both"]):
            filters, instant, result = requests[i * 3 + j]
            assert filters.get("document_ids") == [A, B]
            assert instant == datetime.fromisoformat(records[0]["now"])
            assert record["results"][k] == result
            if i:
                assert result[RAW] is result[HYBRID] is None
                assert result[SERVICE][0]["id"] == B


async def test_a_title_can_beat_every_unit(source, garden):  # noqa: F811
    [data], _ = await run_example(
        source, Compass(Delta=0.0, cedar=0.6), params=dict(PARAMS, limit=1, cutoffs=[1])
    )
    for name in ["production", "small", "both"]:
        assert data["results"][name][RAW][0]["id"] == C
        assert data["results"][name][RAW][0]["title_only"]


async def test_a_bad_filter_value_is_refused(source):  # noqa: F811
    bad = dict(QUERY, filters={"tier3_metadata": {"zone": {"any": ["water"]}}})
    with pytest.raises(Refused) as exc:
        await run_example(source, East(), [bad])
    assert exc.value.reason is Reason.EXPERIMENT_INPUT


async def test_settings_are_refused_before_the_source_is_opened(source):  # noqa: F811
    with patch.object(storage, "open_source", side_effect=AssertionError) as opening:
        for changes in [
            dict(treatments=[]),
            dict(treatments=[dict(SMALL, cap=True)]),
            dict(limit=True),
            dict(cutoffs=[4]),
            dict(rebuild=True),
        ]:
            with pytest.raises(Refused) as exc:
                await run_example(source, East(), params={**PARAMS, **changes})
            assert exc.value.reason is Reason.EXPERIMENT_INPUT
        opening.assert_not_called()


def test_the_run_is_complete_and_private(source):  # noqa: F811
    made, _ = source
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
                experiment="passage-treatments",
                postgres_bin=str(vector_postgres_bin()),
            ),
        )
        put(inputs / "queries.json", queries(dict(QUERY, text=SENTINELS["query"])))
        put(inputs / "password", SENTINELS["password"].encode())

        def command(*args):
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "from scripts.private_evaluation import baseline; "
                    "from sage.adapters.stubs import SeededEmbeddingProvider; "
                    "baseline.make_provider=lambda model: SeededEmbeddingProvider(); "
                    "from scripts.private_evaluation.__main__ import main;exit(main())",
                    *args,
                ],
                env=environment(),
                capture_output=True,
                text=True,
                timeout=120,
                cwd=root,
            )
            for private in (
                SENTINELS["query"],
                SENTINELS["password"],
                made.vault,
                A,
                B,
                C,
                str(root),
            ):
                assert private not in result.stdout + result.stderr
            assert result.returncode == 0, result.stderr

        command("approve", inputs, "Reader")
        command("run", inputs, output)
        [folder] = (output / "runs").iterdir()
        command("verify", output, folder.name)
        assert (folder / "treatments.json").stat().st_mode & 0o777 == 0o600
        assert json.loads((folder / "queries.jsonl").read_text())["outcome"] == "scored"
        for f in output.rglob("*"):
            if f.is_file() and folder not in f.parents:
                assert SENTINELS["query"].encode() not in f.read_bytes()


async def test_a_run_checks_the_indexes_it_builds(source, garden):  # noqa: F811
    real = indexing.build

    async def lossy(pool, *args):  # noqa: F811
        built = await real(pool, *args)
        await execute(pool, "DELETE FROM chunks WHERE chunk_index=1 AND document_id=%s", A)
        return built

    with (
        patch.object(indexing, "build", lossy),
        patch.object(comparing, "ask", side_effect=AssertionError),
        pytest.raises(Refused) as exc,
    ):
        await run_example(source, Compass())
    assert exc.value.reason is Reason.INDEX_DIFFERS

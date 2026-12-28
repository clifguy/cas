"""Private comparison, from approved inputs through the sealed report."""

import json
import subprocess
import sys
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import DEFAULT, AsyncMock, patch

import pytest

from sage.models.displacement import Displacement
from scripts.private_evaluation import baseline, comparing, reporting, storage
from scripts.private_evaluation import methodology as m
from scripts.private_evaluation.__main__ import _evaluate
from scripts.private_evaluation.custody import digest
from scripts.private_evaluation.evidence import QueryLog
from scripts.private_evaluation.refusals import Reason, Refused
from scripts.private_evaluation.settings import new_approval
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
from tests.sage.test_passage_comparing import (
    COMBINED,
    MODEL,
    QUERY,
    RAW,
    SERVICE,
    SMALL,
    A,
    B,
    Compass,
    configured,
)  # noqa: F401
from tests.sage.test_retrieval_baseline import source  # noqa: F401

NAME = "passage-comparison"
PRIMARY = dict(mode=RAW, metric="success@1", type="topic")
PARAMS = dict(
    limit=3,
    cutoffs=[1, 3],
    treatments=[SMALL, dict(SMALL, name="alternate", cap=1), COMBINED],
    primary=PRIMARY,
    margin=0.1,
    minimum_queries=2,
)
TUNE = dict(QUERY, id="t", split="tuning", text="practice")
ONE = dict(
    QUERY,
    id="h1",
    split="held_out",
    answer=dict(document_id=B, text="delta"),
    text=SENTINELS["query"],
)
TWO = dict(QUERY, id="h2", split="held_out", text="fresh")
ROWS = [ONE, TUNE, TWO]


def inputs(made, params):
    return dict(
        vault=made.vault,
        source=made.source,
        lifecycle_states=["active"],
        experiment=NAME,
        model=MODEL,
        parameters=params,
        postgres_bin=str(vector_postgres_bin()),
    )


async def test_inputs_are_checked_before_the_source_is_opened(source, tmp_path):  # noqa: F811
    async def invalid(params=PARAMS, rows=ROWS):
        options = replace(configured(source[0], experiment=NAME, model=MODEL), parameters=params)
        with (
            patch.object(storage, "open_source", side_effect=AssertionError),
            pytest.raises(Refused) as error,
        ):
            await _evaluate(tmp_path, options, rows, None)
        assert error.value.reason is Reason.EXPERIMENT_INPUT

    for key in PARAMS:
        await invalid({k: v for k, v in PARAMS.items() if k != key})
    for change in [
        dict(extra=1),
        dict(margin=True),
        dict(margin=0),
        dict(margin=1.1),
        dict(margin=float("inf")),
        dict(margin="1"),
        dict(minimum_queries=1),
        dict(minimum_queries=2.0),
        dict(treatments=[]),
        dict(treatments=[{}]),
        dict(cutoffs=[4]),
        dict(limit=0),
    ]:
        await invalid(dict(PARAMS, **change))
    for primary in [
        None,
        {},
        dict(PRIMARY, mode="other"),
        dict(PRIMARY, metric="success@2"),
        dict(PRIMARY, type=""),
        dict(PRIMARY, other=True),
    ]:
        await invalid(dict(PARAMS, primary=primary))
    for row in [
        QUERY,
        dict(ONE, split="other"),
        dict(ONE, split="other", type="rare"),
        dict(ONE, text=TUNE["text"]),
        dict(ONE, extra=True),
        dict(ONE, answer=None),
        dict(ONE, answer={}),
        dict(ONE, answer=dict(document_id=A, text="oak")),
        dict(ONE, answer=dict(document_id=B, text=" ")),
        dict(ONE, answer=dict(ONE["answer"], extra=True)),
    ]:
        await invalid(rows=[row, TUNE, TWO])
    for rows in [[TUNE], [ONE], [dict(ONE, type="other"), TUNE], [ONE, dict(TUNE, type="other")]]:
        await invalid(rows=rows)


def read(path):
    return json.loads(path.read_bytes())


async def example(pair, rows=ROWS, alter=None, params=PARAMS):
    made = pair[0]
    options = configured(
        made,
        lifecycle_states=["active"],
        experiment=NAME,
        model=MODEL,
        parameters=deepcopy(params),
        postgres_bin=str(vector_postgres_bin()),
    )
    real = comparing.ask
    save = m._save
    write = m.write_new
    log = QueryLog.scored
    events = []
    with short_directory() as root:
        (root / "tmp").mkdir()
        put(root / "settings.json", settings(**inputs(made, params)))
        put(root / "queries.json", queries(*rows))

        put(
            root / "approval.json",
            new_approval(
                "Reader",
                (root / "settings.json").read_bytes(),
                (root / "queries.json").read_bytes(),
                datetime.now(UTC),
            ),
        )

        def tamper(moment):
            """Replace a file of the run at a named moment, given as (moment, file)."""
            if not isinstance(alter, tuple) or alter[0] != moment:
                return
            name = alter[1]
            if name == "treatments.json":
                data = read(root / name)
                data["arms"]["small"]["settings"]["cap"] = 77
                put(root / name, data)
            elif name == "approval.json":
                # The new record matches the new settings, so only its bytes give it away.
                put(root / "settings.json", settings(**inputs(made, dict(params, margin=0.9))))
                put(
                    root / name,
                    new_approval(
                        "Reader",
                        (root / "settings.json").read_bytes(),
                        (root / "queries.json").read_bytes(),
                        datetime.now(UTC),
                    ),
                )
            else:
                put(root / name, {})

        def published(path, data):
            write(path, data)
            if path.name == "report.md":
                tamper("report")

        instants = set()

        async def ranked(arms, query, row, *args):
            instants.add(args[1])
            if alter in ("queries.json", "settings.json"):
                assert row["split"] == "tuning"
                put(root / alter, {})
            if alter == "late" and query.id == "h1":
                put(root / "frozen.json", {})
            if alter == "titles":
                for arm in arms.values():
                    for doc in arm.account["documents"].values():
                        doc.update(total=0, embedded=0)
            if alter == "variation":
                arms["alternate"].account["documents"][A]["embedded"] = 0
            events.append((query.id, list(arms), (root / "frozen.json").exists()))
            result = await real(arms, query, row, *args)
            if result:
                for name, modes in result["scores"].items():
                    for mode, item in modes.items():
                        if item is None:
                            continue
                        if alter == "variation":
                            rank = 1 if name == "small" else 3
                            if mode == SERVICE:
                                rank = 2 if name == "alternate" else 3
                            elif mode == "raw-hybrid":
                                rank = 1 if name == "alternate" else 2
                            elif mode == "service-hybrid":
                                rank = None if name == "alternate" else 1
                            item.update(
                                rank=rank,
                                rr=1 / rank if rank else 0,
                                success={"1": int(rank == 1), "3": int(rank is not None)},
                            )
                            continue
                        # The alternate wins both held-out queries if allowed to compete.
                        win = (
                            name == "small"
                            if query.id == "t"
                            else name in ("alternate", "small" if mode == RAW else "both")
                        )
                        if query.type == "secondary":
                            win = name in ("production", "alternate")
                        if alter == "reverse" and row["split"] == "held_out":
                            win = name in ("alternate", "production")
                        item.update(
                            rank=1 if win else None,
                            rr=int(win),
                            success={"1": int(win), "3": int(win)},
                        )
            return result

        def recorded(self, key, value):
            log(self, key, value)
            if alter == "memory":
                value["scores"]["small"][RAW]["success"]["1"] = 0

        def written(path, value):
            save(path, value)
            tamper(path.stem)
            if path.name == "frozen.json":
                if alter in ("digests", "choice"):
                    data = read(path)
                    data[alter] = {}
                    put(path, data)
                if alter == "memory":
                    options.parameters["treatments"][0]["cap"] = 77
                    value["candidates"]["small"]["mean"] = 77
            if path.name == "results.json" and alter == "result":
                data = read(path)
                data["arms"]["small"][RAW]["decision"]["decision"] = "retain"
                put(path, data)
            if path.name == "results.json" and alter == "memory":
                value["arms"]["small"][RAW]["decision"]["decision"] = "altered"
                value["arms"]["wrong"] = value["arms"].pop("small")

        with (
            patch.object(baseline, "make_provider", return_value=Compass()),
            patch.object(comparing, "ask", ranked),
            patch.object(m, "_save", written),
            patch.object(m, "write_new", published),
            patch.object(QueryLog, "scored", recorded),
        ):
            await _evaluate(root, options, rows, SENTINELS["password"])
        assert len(instants) == 1
        labels = {row["id"]: (row["split"], row["type"]) for row in rows}
        for line in (root / "queries.jsonl").read_text().splitlines():
            logged = json.loads(line)
            evidence = logged["evidence"]
            assert (evidence["split"], evidence["type"]) == labels[logged["id"]]
        frozen = read(root / "frozen.json")
        assert frozen["digests"] == {
            name: digest((root / name).read_bytes()) for name in ["settings.json", "queries.json"]
        }
        assert frozen["interval"] == dict(samples=10000, seed=0, percentiles=[2.5, 97.5])
        return events, read(root / "results.json"), (root / "report.md").read_text()


async def test_the_choice_is_on_disk_before_held_out_queries_run(source):  # noqa: F811
    events, results, _ = await example(source)
    assert events == [
        ("t", ["production", "small", "alternate", "both"], False),
        ("h1", ["production", "small", "both"], True),
        ("h2", ["production", "small", "both"], True),
    ]
    assert results["frozen"]["choice"] == {"smaller": "small", "combined": "both"}


async def test_tuning_decides_and_held_out_judges(source):  # noqa: F811
    _, results, report = await example(source)
    assert results["frozen"]["candidates"] == {
        "small": dict(count=1, mean=1),
        "alternate": dict(count=1, mean=0),
        "both": dict(count=1, mean=0),
    }
    assert report.index("| small |") < report.index("| alternate |")
    assert "Difference 1.0, 95% interval 1.0 to 1.0" in report
    assert set(results["arms"]) == {"small", "both"}
    main = results["arms"]["small"][RAW]["types"]["topic"]["success@1"]
    assert main["count"] == 2 and main["gains"] == ["h1", "h2"]
    assert main["low"] == main["high"] == main["difference"] == 1
    assert "small" in report and "h1" in report and "h2" in report
    assert "| Type | Measure | Pairs | Control | Treatment | Difference | 95% interval |" in report
    assert "| topic | rr | 2 | 0.0 | 1.0 | 1.0 | 1.0 to 1.0 |" in report
    main["gains"] = ["none"]
    main["losses"] = []
    assert 'Gains `"none"`. Losses none.' in reporting.render(results)
    main["gains"] = ["a, b", "foo*bar*"]
    assert 'Gains `"a, b"`, `"foo*bar*"`.' in reporting.render(results)
    main["gains"] = ["a", "b"]
    assert 'Gains `"a"`, `"b"`.' in reporting.render(results)
    _, reversed_result, second = await example(source, alter="reverse")
    assert reversed_result["frozen"]["choice"]["smaller"] == "small"
    row = reversed_result["arms"]["small"][RAW]
    assert row["types"]["topic"]["rr"]["losses"] == ["h1", "h2"]
    # The main type is not also counted among the other types.
    assert row["decision"] == dict(decision="retain", conditions=["below_margin"])
    assert 'Losses `"h1"`, `"h2"`' in second
    assert "| topic | rr | 2 | 1.0 | 0.0 | -1.0 | -1.0 to -1.0 |" in second


async def test_opposite_outcomes_across_arms_and_modes(source):  # noqa: F811
    _, results, _ = await example(source)
    for name, winner in [("small", RAW), ("both", SERVICE)]:
        for mode in [RAW, SERVICE]:
            row = results["arms"][name][mode]
            assert row["decision"]["decision"] == ("adopt" if winner == mode else "retain")
            assert row["types"]["topic"]["rr"]["difference"] == int(winner == mode)


async def test_every_decision_reaches_the_report(source):  # noqa: F811
    more = [
        dict(TUNE, id="extra", type="rare"),
        dict(
            ONE,
            id="outside",
            targets=["00000009_missing"],
            answer=dict(document_id="00000009_missing", text="leaf"),
        ),
        dict(TWO, id="filtered", filters={"tags": ["garden"]}),
    ]
    _, results, report = await example(source, ROWS + more)
    row = results["arms"]["small"][RAW]
    assert row["decision"] == dict(decision="further_study", conditions=["other_type_too_small"])
    assert row["types"]["rare"]["rr"]["unavailable"] == "no_queries"
    assert "| rare | rr | 0 | — | — | — | unavailable (no_queries) |" in report
    assert (row["excluded"], row["inapplicable"]) == (1, 1)
    for token in [
        "further_study",
        "retain",
        "unavailable",
        "no_queries",
        "other_type_too_small",
        "filters_not_applicable",
    ]:
        assert token in report
    assert "adopt" in (await example(source))[2]


async def test_a_group_without_a_usable_query_is_refused(source):  # noqa: F811
    for i in (0, 1):
        rows = [TUNE, ONE]
        rows[i] = dict(rows[i], filters={"document_ids": ["00000009_missing"]})
        with pytest.raises(Refused) as error:
            await example(source, rows)
        assert error.value.reason is Reason.NOTHING_TO_SCORE
        with pytest.raises(Refused) as error:
            await example(source, [*rows, dict([TUNE, ONE][i], id="spare", type="rare")])
        assert error.value.reason is Reason.NOTHING_TO_SCORE


def test_a_query_is_usable_only_where_every_arm_was_searched():
    def row(outcome, *arms):
        return dict(
            outcome=outcome, evidence=dict(scores={i: {RAW: a} for i, a in enumerate(arms)})
        )

    assert m._usable(row("scored", {}, {}), RAW)
    assert not m._usable(row("scored", {}, None), RAW)
    assert not m._usable(row("excluded", {}, {}), RAW)


async def test_substitution_is_noticed(source):  # noqa: F811
    for key in ["digests", "choice"]:
        with pytest.raises(Refused) as error:
            await example(source, alter=key)
        assert error.value.reason is Reason.FROZEN_DIFFERS
    _, data, report = await example(source, alter="memory")
    assert data["arms"]["small"][RAW]["decision"]["decision"] == "adopt"
    assert data["frozen"]["candidates"]["small"]["mean"] == 1
    assert data["settings"]["small"] == SMALL
    assert report == reporting.render(data) and "wrong" not in report and "altered" not in report


def test_the_report_repeats_results_and_no_private_text(source):  # noqa: F811
    made = source[0]
    for status in ["completed", "refused", "failed"]:
        with short_directory() as root:
            inputs_dir = private_directory(root / "input")
            out = private_directory(root / "out")
            put(inputs_dir / "settings.json", settings(**inputs(made, PARAMS)))
            put(inputs_dir / "queries.json", queries(*(ROWS if status != "refused" else [ONE])))
            put(inputs_dir / "password", SENTINELS["password"].encode())

            def command(*args):
                code = (
                    "from scripts.private_evaluation import baseline; "
                    "from sage.adapters.stubs import SeededEmbeddingProvider; "
                    "baseline.make_provider=lambda model: SeededEmbeddingProvider(); "
                )
                if status == "failed":
                    code += "baseline.make_provider=lambda model: 1/0; "
                result = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        code + "from scripts.private_evaluation.__main__ import main;exit(main())",
                        *args,
                    ],
                    env=environment(),
                    capture_output=True,
                    text=True,
                    timeout=120,
                    cwd=root,
                )
                for secret in [SENTINELS["query"], SENTINELS["password"], made.vault, str(root)]:
                    assert secret not in result.stdout + result.stderr
                return result.returncode

            assert command("approve", inputs_dir, "Reader") == 0
            assert command("run", inputs_dir, out) == int(status != "completed")
            [folder] = (out / "runs").iterdir()
            for f in out.rglob("*"):
                if f.is_file() and folder not in f.parents:
                    assert SENTINELS["query"].encode() not in f.read_bytes()
            if status != "completed":
                assert read(folder / "failed.json")["outcome"] == status
                continue
            assert command("verify", out, folder.name) == 0
            data = read(folder / "results.json")
            report = (folder / "report.md").read_text()
            assert report == reporting.render(data)
            assert set(data["diagnostics"]["indexes"]) == {"production", "small", "both"}
            assert set(data["diagnostics"]["dilution"]) == {"h1"}
            assert data["diagnostics"]["latency"]["seconds"]["production"]["count"] == 10
            for token in [
                "raw-semantic",
                "service-hybrid",
                "success@3",
                "median",
                "tokens",
                "coverage",
                "small",
                "both",
                "margin",
                "local",
            ]:
                assert token in report
            for secret in [SENTINELS["query"], "Marsh", "Delta", "delta", made.vault]:
                assert secret not in report
            log = [json.loads(line) for line in (folder / "queries.jsonl").read_text().splitlines()]
            assert [(r["id"], r["evidence"]["split"]) for r in log] == [
                ("t", "tuning"),
                ("h1", "held_out"),
                ("h2", "held_out"),
            ]
            (folder / "report.md").write_text("altered")
            assert command("verify", out, folder.name) == 1


async def test_changes_during_the_run_are_refused(source):  # noqa: F811
    for change, reason in [
        ("queries.json", Reason.FROZEN_DIFFERS),
        ("settings.json", Reason.FROZEN_DIFFERS),
        ("late", Reason.FROZEN_DIFFERS),
        ("result", Reason.EVIDENCE_CHANGED),
        (("frozen", "treatments.json"), Reason.EVIDENCE_CHANGED),
        (("results", "treatments.json"), Reason.EVIDENCE_CHANGED),
        (("frozen", "approval.json"), Reason.FROZEN_DIFFERS),
        (("report", "approval.json"), Reason.FROZEN_DIFFERS),
        (("report", "settings.json"), Reason.FROZEN_DIFFERS),
        (("report", "frozen.json"), Reason.FROZEN_DIFFERS),
        (("report", "results.json"), Reason.EVIDENCE_CHANGED),
        (("report", "report.md"), Reason.EVIDENCE_CHANGED),
    ]:
        with pytest.raises(Refused) as error:
            await example(source, alter=change)
        assert error.value.reason is reason


async def test_primary_settings_reach_each_mode_and_decision(source):  # noqa: F811
    params = dict(
        PARAMS, primary=dict(PRIMARY, mode=SERVICE, metric="rr"), minimum_queries=3, margin=0.15
    )
    _, short, _ = await example(source, alter="variation", params=params)
    assert short["frozen"]["choice"]["smaller"] == "alternate"
    assert short["frozen"]["candidates"]["alternate"] == dict(count=1, mean=0.5)
    assert short["arms"]["alternate"][SERVICE]["decision"]["conditions"] == ["too_few_queries"]
    rows = [*ROWS, dict(TWO, id="h3")]
    _, data, report = await example(source, rows, "variation", params)
    row = data["arms"]["alternate"][SERVICE]
    assert row["decision"] == dict(decision="further_study", conditions=["coverage_loss"])
    # Treatment mean and paired difference, in rr, success@1, success@3 order.
    expected = {
        RAW: [(1 / 3, 0), (0, 0), (1, 0)],
        SERVICE: [(0.5, 1 / 6), (0, 0), (1, 0)],
        "raw-hybrid": [(1, 0.5), (1, 1), (1, 0)],
        "service-hybrid": [(0, -1), (0, -1), (0, -1)],
    }
    for mode, pairs in expected.items():
        measures = data["arms"]["alternate"][mode]["types"]["topic"]
        assert [
            (measures[k]["treated"], measures[k]["difference"])
            for k in ("rr", "success@1", "success@3")
        ] == pairs
    assert "service-semantic, topic, rr" in report
    assert "coverage_loss" in report
    _, wide, _ = await example(source, rows, "variation", dict(params, margin=0.2))
    assert wide["arms"]["alternate"][SERVICE]["decision"] == dict(
        decision="retain", conditions=["below_margin"]
    )

    restricted = [dict(r, filters={"tags": ["garden"]}) for r in rows]
    _, limited, report = await example(source, restricted, "variation", params)
    for mode in (RAW, "raw-hybrid"):
        raw = limited["arms"]["alternate"][mode]
        assert raw["inapplicable"] == 3
        assert raw["decision"] == dict(decision="unavailable", conditions=["no_queries"])
    assert "**unavailable** (no_queries)" in report


async def test_secondary_losses_can_rule_out_the_primary_winner(source):  # noqa: F811
    rows = [
        *ROWS,
        dict(TUNE, id="practice2", type="secondary"),
        dict(TUNE, id="practice3", type="secondary"),
        dict(TWO, id="s1", type="secondary"),
        dict(TWO, id="s2", type="secondary"),
    ]
    _, results, report = await example(source, rows)
    assert results["frozen"]["choice"]["smaller"] == "small"
    assert results["frozen"]["candidates"]["small"] == dict(count=1, mean=1)
    row = results["arms"]["small"][RAW]
    assert row["types"]["topic"]["success@1"]["difference"] == 1
    losses = row["types"]["secondary"]["success@1"]
    assert losses["losses"] == ["s1", "s2"] and losses["high"] == -1
    assert row["decision"] == dict(decision="retain", conditions=["other_type_lost"])
    assert "other_type_lost" in report
    _, few, _ = await example(source, rows[:-1])
    assert few["arms"]["small"][RAW]["decision"] == dict(
        decision="further_study", conditions=["other_type_too_small"]
    )


async def test_missing_coverage_cannot_override_earlier_rules(source):  # noqa: F811
    _, data, _ = await example(source, alter="titles")
    assert data["arms"]["both"][RAW]["decision"] == dict(
        decision="retain", conditions=["below_margin"]
    )
    assert data["arms"]["small"][RAW]["decision"] == dict(
        decision="unavailable", conditions=["no_characters"]
    )
    _, few, _ = await example(source, [TUNE, ONE], alter="titles")
    assert few["arms"]["small"][RAW]["decision"] == dict(
        decision="further_study", conditions=["too_few_queries"]
    )


async def test_the_diagnostics_get_each_request_and_the_vaults_rule():
    rule = Displacement(states=frozenset({"old"}))
    lifecycle = SimpleNamespace(displacement=lambda: rule)
    config = SimpleNamespace(lifecycle=lifecycle)
    arms = {"production": SimpleNamespace(service=SimpleNamespace(_config=config))}
    names = ["lengths", "coverage", "cost", "space", "dilution", "latency"]
    with patch.multiple(m.diagnostics, **{name: DEFAULT for name in names}) as fake:
        fake["latency"].return_value = {}
        first, second = (SimpleNamespace(id=i, text=i) for i in ("h1", "h2"))
        provider = AsyncMock(**{"embed.side_effect": lambda texts: [[t] for t in texts]})
        allowed = {"project": "garden"}
        data = await m._describe(
            arms, provider, [(first, {"text": "oak"}, {}), (second, None, allowed)], 3
        )
    assert data["latency"]["queries"] == ["h1", "h2"]
    assert fake["latency"].call_args.args[1:3] == ([(["h1"], {}), (["h2"], allowed)], 3)
    assert list(data["dilution"]) == ["h1"]
    assert fake["dilution"].call_args.args[-1] is rule
    assert fake["latency"].call_args.args[-1] is rule

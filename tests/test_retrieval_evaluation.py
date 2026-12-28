"""Worked scores for the public, in-memory retrieval experiment."""

import json
import re
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "scripts/retrieval_evaluation"

# Observe the whole subprocess, including imports. A socket pair used by the
# event loop is local and does not connect to another process.
OFFLINE = """
import os, runpy, sys

def guard(event,args):
    if event == "socket.connect":
        raise AssertionError("outbound connection")
    if event == "open" and args[2] & (os.O_CREAT | os.O_WRONLY | os.O_RDWR):
        raise AssertionError("file write")
    if event in {"os.mkdir", "os.rename", "os.link", "os.symlink"}:
        raise AssertionError("filesystem change")

sys.addaudithook(guard)
runpy.run_module("scripts.retrieval_evaluation",run_name="__main__")
"""


def run(home, *args):
    return subprocess.run(
        [sys.executable, "-c", OFFLINE, *args],
        cwd=ROOT,
        env={"HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        check=True,
        timeout=60,
    ).stdout


def test_command_needs_nothing_outside_the_checkout(tmp_path):
    first = run(tmp_path)
    assert json.loads(first)["settings"]["cutoffs"] == [1, 2]
    assert first == run(tmp_path)
    with pytest.raises(subprocess.CalledProcessError) as refused:
        run(tmp_path, "--vault", "invented")
    assert refused.value.returncode == 2
    assert b"unrecognized arguments: --vault invented" in refused.value.stderr
    assert list(tmp_path.iterdir()) == []


async def test_concept_vectors_have_unit_or_zero_length():
    from scripts.retrieval_evaluation.__main__ import ConceptEmbeddingProvider

    provider = ConceptEmbeddingProvider([["wave", "surf"], ["bell"]], 48)
    mixed, zero = await provider.embed(["Wave surf wave bell bell bell bell", "stone"])
    assert mixed == pytest.approx([0.6, 0.8])
    assert zero == [0, 0]


@pytest.fixture(scope="module")
def report(tmp_path_factory):
    return json.loads(run(tmp_path_factory.mktemp("empty")))


def test_scores_match_the_worked_figures(report):
    # Each group has four queries. Entries are ranks in fixture order,
    # then sums of reciprocal ranks, hits at one and hits at two.
    worked = {
        ("production", "raw-semantic"): ([1, 1, 2, None], 2.5, 2, 3),
        ("production", "raw-hybrid"): ([1, 1, 1, None], 3, 3, 3),
        ("whole-section", "raw-semantic"): ([2, 2, 2, None], 1.5, 0, 3),
        ("whole-section", "raw-hybrid"): ([2, 1, 1, None], 2.5, 2, 3),
    }
    fixture = yaml.safe_load((PACKAGE / "fixture.yaml").read_text())
    judgments = {q["id"]: q["targets"] for q in fixture["queries"]}
    assert report["settings"] == {"bound": 48, "cutoffs": [1, 2], "concepts": fixture["concepts"]}
    assert report["not_established"] == [
        "PostgreSQL text search, stemming and heading weight",
        "title, tag and abstract boosts",
        "recency and lifecycle order",
        "real embedding quality",
        "speed",
    ]
    assert set(report["runs"]) == {"production", "whole-section"}
    for (treatment, mode), (detail, rr, one, two) in worked.items():
        assert set(report["runs"][treatment]) == {"raw-semantic", "raw-hybrid"}
        result = report["runs"][treatment][mode]
        hybrid = mode == "raw-hybrid"
        expected = dict(zip(["surf", "tide", "ember", "saplings"], detail, strict=True))
        expected.update(dict.fromkeys(["water", "sound", "light", "fruit"], 1))
        expected.update(dict.fromkeys(["A17", "B28", "C39", "D40"], 1 if hybrid else None))
        assert {k: v["rank"] for k, v in result["queries"].items()} == expected
        assert set(result) == {"queries", "summary"}
        for key, row in result["queries"].items():
            ids = row["ranked_ids"]
            assert len(ids) == len(set(ids)) and set(ids) <= fixture["documents"].keys()
            rank = next((i for i, doc in enumerate(ids, 1) if doc in judgments[key]), None)
            assert rank == expected[key]
            assert row == {
                "ranked_ids": ids,
                "rank": rank,
                "title_only": key == "fruit",
                "rr": 1 / rank if rank else 0,
                "success": {str(k): int(rank is not None and rank <= k) for k in (1, 2)},
            }
        assert result["summary"] == {
            "detail": {"count": 4, "mrr": rr / 4, "success": {"1": one / 4, "2": two / 4}},
            "theme": {"count": 4, "mrr": 1, "success": {"1": 1, "2": 1}},
            "identifier": {
                "count": 4,
                "mrr": int(hybrid),
                "success": {"1": int(hybrid), "2": int(hybrid)},
            },
        }
        assert result["queries"]["fruit"]["title_only"] is True
        assert result["queries"]["saplings"]["ranked_ids"] == []
        assert result["queries"]["light"]["ranked_ids"][:2] == ["00000003_lamp", "00000004_fire"]


def test_metrics_at_the_cutoff():
    from scripts.retrieval_evaluation.experiment import Query, score

    q = Query("q", "text", "theme", ["t", "u"])
    for pos in (50, 51):
        result = score(["x"] * (pos - 1) + ["t", "u"], q, [50])
        assert result == {"rank": pos, "rr": 1 / pos, "success": {"50": float(pos == 50)}}
    assert score([], q, [50]) == {"rank": None, "rr": 0, "success": {"50": 0}}


def test_metrics_agree_with_the_existing_synthetic_controls():
    from sage.utils.keyword_fidelity_eval import reciprocal_rank, success_at_k
    from scripts.retrieval_evaluation.experiment import Query, score

    for ids in (
        ["t", "x", "y"],
        ["x", "t", "y"],
        ["x", "y", "z"],
        ["a", "b", "c", "t"],
        ["t", "x", "u"],
    ):
        q = Query("q", "text", "theme", ["t", "u"])
        got = score(ids, q, [3, 4])
        assert got["rr"] == reciprocal_rank(ids, set(q.targets))
        assert got["success"] == {str(k): success_at_k(ids, set(q.targets), k) for k in [3, 4]}


def test_wrong_treatment_or_mode_changes_a_score(report):
    runs = report["runs"]
    semantic = runs["production"]["raw-semantic"]["queries"]
    assert semantic["surf"]["rr"] == 1
    assert runs["whole-section"]["raw-semantic"]["queries"]["surf"]["rr"] == 0.5
    assert semantic["A17"]["rr"] == 0
    assert runs["production"]["raw-hybrid"]["queries"]["A17"]["rr"] == 1


async def test_raw_semantic_mode_demotes_what_the_service_demotes():
    """The raw vector mode cuts its ranking the way production's search does."""
    from types import SimpleNamespace

    from sage.adapters.interfaces import Chunk
    from sage.adapters.stubs import SeededEmbeddingProvider, StubContentStore
    from sage.models.displacement import Displacement
    from scripts.retrieval_evaluation.experiment import Mode

    provider, store = SeededEmbeddingProvider(), StubContentStore()
    [exact, other] = await provider.embed(["query", "something else"])
    for doc_id, state, vector in (("old", "replaced", exact), ("new", "current", other)):
        chunk = Chunk(doc_id, "Section", doc_id, vector, 0, lifecycle_status=state)
        await store.index_chunks(doc_id, [chunk])
    lifecycle = SimpleNamespace(displacement=lambda: Displacement(frozenset({"replaced"})))
    service = SimpleNamespace(
        _embedding=provider, _content=store, _config=SimpleNamespace(lifecycle=lifecycle)
    )

    assert [r.document_id for r in await store.search_semantic(exact, 1)] == ["old"], (
        "precondition: similarity alone must prefer the displaced document"
    )
    [row] = await Mode.RAW_SEMANTIC.raw(service, "query", 1)
    assert row.document_id == "new"


def test_judgments_survive_serialization():
    from scripts.retrieval_evaluation.experiment import parse_queries

    row = dict(id="1", text="light", type="detail", targets=["lamp"], sections=[0])
    other = dict(row, id="01", targets=["fire"], sections=[1])
    assert json.loads(json.dumps([asdict(q) for q in parse_queries([row, other])])) == [row, other]
    for bad in (1, True, "", " ", None):
        with pytest.raises(ValueError):
            parse_queries([dict(row, id=bad)])
    with pytest.raises(ValueError):
        parse_queries([row, row])
    for bad in (-1, 1.0, True):
        with pytest.raises(ValueError):
            parse_queries([dict(row, sections=[bad])])


def test_output_and_fixture_hold_nothing_private(report):
    sources = [
        PACKAGE / "fixture.yaml",
        ROOT / "docs/process/retrieval-evaluation.md",
        *(PACKAGE / "documents").glob("*.md"),
    ]
    for body in [json.dumps(report), *(p.read_text() for p in sources)]:
        assert not re.search(
            r"(?:^|[\s\"'=])(?:/[\w.-]+/|[a-z]:\\|~/)|://|localhost|127\.0\.0\.1|[\w.-]+@[\w.-]+|run_id|created_at|hostname|username|\b(?:host|user)\b|queries\.jsonl",
            body,
            re.I,
        )
    assert set(report) == {"settings", "runs", "not_established"}

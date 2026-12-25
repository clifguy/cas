"""The passage-resolution experiment's own arithmetic, guards and framing.

The experiment ends in a recommendation about how sections are embedded, so an
instrument that lost text, counted a document twice or scored an unreviewed
query set would mislead whoever acts on it. These cover the arithmetic, the
report and its verdicts, the entry-point refusals, and the guards that keep a
run away from live data. The embedding model is a stand-in throughout.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import psycopg
import pytest
import yaml

from sage.adapters.tokenization import (
    MAX_TOKENIZATION_CHARACTERS,
    require_bounded_tokenizer_length,
)
from scripts.evaluate_passage_resolution import (
    ARMS,
    ApprovalError,
    ArmContentStore,
    Corpus,
    HashProvider,
    Index,
    Query,
    Section,
    SmallSpec,
    Unit,
    VectorCache,
    VocabularyProvider,
    _length_bias,
    approve_queries,
    budgeted,
    build_arm,
    cap_small_units,
    coverage,
    disposable_schema,
    divide_small,
    embedding_time,
    integrity,
    live_connection,
    load_held_out,
    load_queries,
    paired_bootstrap,
    prevalence,
    quality,
    rank_documents,
    read_vault,
    recommend,
    render_report,
    run_evaluate,
    run_tune,
    scoreable,
    seed_synthetic,
    stored_run,
    summarize,
)

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "passage_resolution.yaml"


def words(text: str) -> int:
    """A deterministic tokenizer stand-in: whitespace words, or long-run quarters."""
    return max(len(text.split()), len(text) // 40)


PARAGRAPHS = "\n\n".join(
    " ".join(f"w{p}x{i}" for i in range(size)) for p, size in enumerate((12, 3, 9, 14, 2, 11))
)


@pytest.mark.parametrize(
    "text",
    [
        PARAGRAPHS,
        PARAGRAPHS.replace("\n", "\r\n"),
        "one line with no break at all " * 40,
        "x" * 3000,
        "\n\nleading and trailing blank lines\n\n\n\nsecond\n\n",
        "short",
    ],
    ids=["lf", "crlf", "long-line", "unbroken", "blank-edges", "short"],
)
@pytest.mark.parametrize("spec", [SmallSpec("tokens", 16), SmallSpec("paragraph", 4)])
def test_small_passages_rejoin_to_the_exact_section(text: str, spec: SmallSpec) -> None:
    pieces = divide_small(text, "Heading", spec, words, bound=64)

    assert "".join(pieces) == text
    assert all(pieces)
    if len(text) > 200:
        assert len(pieces) > 1, "nothing was divided, so the round trip proves nothing"


def test_paragraph_spec_keeps_subjects_apart_and_merges_tiny_ones() -> None:
    pieces = divide_small(PARAGRAPHS, "", SmallSpec("paragraph", 4), words, bound=64)

    # Paragraph sizes are 12, 3, 9, 14, 2, 11: the two under the floor join a neighbour.
    assert [len(p.split()) for p in pieces] == [12, 12, 14, 13]


def test_a_paragraph_past_the_tokenizer_limit_is_divided_without_being_counted_whole() -> None:
    def refuses_past_the_limit(text: str) -> int:
        require_bounded_tokenizer_length(len(text))
        return words(text)

    text = "opening words of the section\n\n" + "x" * (MAX_TOKENIZATION_CHARACTERS + 5)
    pieces = divide_small(text, "", SmallSpec("paragraph", 4), refuses_past_the_limit, bound=64)

    assert "".join(pieces) == text
    assert len(pieces) > 2


def sections() -> list[Section]:
    long = Section("a", 0, "A > One", (PARAGRAPHS,))
    short = Section("a", 1, "A > Two", ("only a few words",))
    divided = Section("b", 0, "B", ("first half of it. ", "second half of it."))
    return [long, short, divided]


def test_two_level_keeps_every_baseline_vector_and_never_embeds_a_section_twice() -> None:
    spec = SmallSpec("tokens", 16)
    baseline = build_arm("baseline", sections(), spec, words, bound=64)
    two_level = build_arm("two_level", sections(), spec, words, bound=64)
    small = build_arm("small", sections(), spec, words, bound=64)

    assert [u.text for u in baseline] == [p for s in sections() for p in s.pieces]
    assert [u for u in two_level if u.level == "section"] == baseline
    extra = [u for u in two_level if u.level == "small"]
    assert extra and {(u.document_id, u.section_index) for u in extra} == {("a", 0)}
    inputs = [(u.document_id, u.section_index, u.text) for u in two_level]
    assert len(inputs) == len(set(inputs))
    for section in sections():
        mine = [u.text for u in small if u.section_key == section.key]
        assert "".join(mine) == section.text


def test_a_small_passage_already_stored_is_not_embedded_again() -> None:
    section = Section("a", 0, "a/0", ("one two three four\n\n", "five six seven eight"))
    units = build_arm("two_level", [section], SmallSpec("paragraph", 4), words, bound=64)

    assert [(u.level, u.text) for u in units] == [("section", p) for p in section.pieces]


def test_a_heading_that_leaves_no_room_keeps_the_stored_division() -> None:
    heading = " ".join(["heading"] * 50)

    assert divide_small(PARAGRAPHS, heading, SmallSpec("paragraph", 4), words, 60) == [PARAGRAPHS]
    assert len(divide_small(PARAGRAPHS, "h", SmallSpec("paragraph", 4), words, 60)) > 1


def unit(doc: str, section: int, text: str, level: str = "section", start: int = 0) -> Unit:
    return Unit(doc, section, f"{doc}/{section}", text, level, start)


def test_a_document_with_many_hits_appears_once_with_its_parent_section() -> None:
    parents = {
        ("long", 0): Section("long", 0, "long/0", ("alpha beta gamma",)),
        ("other", 0): Section("other", 0, "other/0", ("delta",)),
    }
    units = [
        unit("long", 0, "alpha beta gamma"),
        unit("long", 0, "alpha ", "small"),
        unit("long", 0, "beta gamma", "small"),
        unit("other", 0, "delta"),
    ]
    vectors = np.array([[0.6, 0.8], [0.8, 0.6], [1.0, 0.0], [0.9, np.sqrt(0.19)]])
    ranked = rank_documents(np.array([1.0, 0.0]), units, vectors, parents, limit=10)

    assert [r.document_id for r in ranked] == ["long", "other"]
    assert ranked[0].content == "alpha beta gamma"
    assert ranked[0].matched_text == "beta gamma"
    assert ranked[0].score == pytest.approx(1.0)


def test_the_blend_scores_a_small_passage_with_its_parent() -> None:
    parents = {("a", 0): Section("a", 0, "a/0", ("p q",)), ("b", 0): Section("b", 0, "b/0", ("r",))}
    units = [unit("a", 0, "p q"), unit("a", 0, "p ", "small"), unit("b", 0, "r")]
    vectors = np.array([[0.0, 1.0], [1.0, 0.0], [0.6, 0.8]])
    query = np.array([1.0, 0.0])

    assert rank_documents(query, units, vectors, parents, 5)[0].document_id == "a"
    blended = rank_documents(query, units, vectors, parents, 5, section_weight=0.5)
    assert [(r.document_id, round(r.score, 3)) for r in blended] == [("b", 0.6), ("a", 0.5)]
    # A quarter on the section leaves three quarters on the passage.
    lighter = rank_documents(query, units, vectors, parents, 5, section_weight=0.25)
    assert [(r.document_id, round(r.score, 3)) for r in lighter] == [("a", 0.75), ("b", 0.6)]
    # A divided section never competes on its whole vector alone.
    strong_whole = rank_documents(query, units, vectors[[1, 0, 2]], parents, 5, section_weight=0.25)
    assert [(r.document_id, round(r.score, 3)) for r in strong_whole] == [("b", 0.6), ("a", 0.25)]


def test_tied_documents_rank_by_id_as_the_store_ranks_them() -> None:
    parents = {(d, 0): Section(d, 0, f"{d}/0", (d,)) for d in "cab"}
    units = [unit(d, 0, d) for d in "cab"]
    ranked = rank_documents(np.array([1.0]), units, np.ones((3, 1)), parents, limit=3)

    assert [r.document_id for r in ranked] == ["a", "b", "c"]


def test_the_cap_limits_small_passages_per_document_only() -> None:
    units = [unit("a", 0, "whole")] + [unit("a", 0, f"s{i}", "small") for i in range(10)]
    units += [unit("b", 0, "whole"), unit("b", 0, "s", "small")]
    kept = [units[i] for i in cap_small_units(units, 4)]

    assert [u.level for u in kept if u.document_id == "a"].count("small") == 4
    assert [u.level for u in kept if u.document_id == "b"].count("small") == 1
    assert sum(u.level == "section" for u in kept) == 2


def test_coverage_counts_text_reached_at_either_level_once() -> None:
    sections = [Section("a", 0, "h", ("abcd", "efgh")), Section("a", 1, "h", ("zz",))]
    units = [
        unit("a", 0, "abcd"),
        unit("a", 0, "efgh", start=4),
        unit("a", 0, "ab", "small"),
        unit("a", 0, "cdef", "small", 2),
        unit("a", 0, "gh", "small", 6),
        unit("a", 1, "z", "small"),
        unit("a", 1, "z", "small", 1),
    ]

    assert coverage(units, range(7), sections) == 1
    assert coverage(units, [0, 2], sections) == pytest.approx(4 / 10)
    assert coverage(units, [0, 3], sections) == pytest.approx(6 / 10)
    assert coverage(units, [0, 4, 6], sections) == pytest.approx(7 / 10)
    assert coverage(units, [], sections) == 0


def test_a_query_counts_as_diluted_only_if_its_answer_alone_would_have_won() -> None:
    held = {
        "whole": [0.6, 0.8],
        "good\n\n": [1.0, 0.0],
        "poor": [0.5, 0.75**0.5],
        "rival": [0.8, 0.6],
    }
    sections = [Section("t", 0, "", ("good\n\npoor",)), Section("r", 0, "", ("rival",))]
    index = Index(
        [unit("t", 0, "good\n\npoor"), unit("r", 0, "rival")],
        np.array([held["whole"], held["rival"]]),
        {s.key: s for s in sections},
    )
    cache = SimpleNamespace(
        fits=lambda t: True, embed=lambda texts: np.array([held[t.lstrip("\n")] for t in texts])
    )
    queries = [
        Query("won", "detail", "held_out", "c", "?", "t", 0, (0,)),
        Query("lost", "detail", "held_out", "c", "?", "t", 0, (1,)),
        Query("first", "detail", "held_out", "c", "?", "r", 0),
    ]
    vectors = {q.id: np.array([1.0, 0.0]) for q in queries}

    rows = prevalence(Corpus("c", sections), queries, vectors, index, cache)

    assert {k: (v["target_first"], v["diluted"]) for k, v in rows.items()} == {
        "won": (False, True),
        "lost": (False, False),
        "first": (True, False),
    }


def test_metrics_match_hand_worked_rankings_including_a_missing_target() -> None:
    q = [Query(f"q{i}", "detail", "held_out", "c", "?", "t", 0) for i in range(4)]
    rankings = {
        "q0": ["t", "x"],
        "q1": ["x", "t"],
        "q2": [f"x{i}" for i in range(10)] + ["t"],
        "q3": ["x", "y"],
    }
    for position, expected in [(50, 0.02), (51, 0.0)]:
        order = [f"x{i}" for i in range(position - 1)] + ["t"]
        assert quality(q[:1], {"q0": order})["q0"]["rr"] == expected
    scores = quality(q, rankings)

    assert [scores[f"q{i}"]["rr"] for i in range(4)] == pytest.approx([1, 0.5, 1 / 11, 0])
    theme = Query("other", "theme", "held_out", "c", "?", "t", 0)
    scores |= quality([theme], {"other": ["t"]})
    assert summarize([*q, theme], scores)["all"]["n"] == 5
    summary = summarize([*q, theme], scores)["detail"]
    assert summary["n"] == 4
    assert summary["top1"] == pytest.approx(0.25)
    assert summary["recall10"] == pytest.approx(0.5)
    assert summary["mrr"] == pytest.approx((1 + 0.5 + 1 / 11) / 4)


def test_the_interval_is_paired_and_repeatable() -> None:
    before = [0.2, 0.9, 0.4, 0.7] * 10
    after = [x + 0.1 for x in before]

    # The spread between queries is large and the paired difference is constant,
    # so an unpaired interval would be wide and this one has no width.
    assert paired_bootstrap(before, after) == pytest.approx((0.1, 0.1, 0.1))
    drawn = np.random.default_rng(1).normal(0.1, 0.3, 400)
    mean, low, high = paired_bootstrap(np.zeros(400), drawn)
    assert paired_bootstrap(np.zeros(400), drawn) == (mean, low, high)
    # A 95% interval reaches 1.96 standard errors each way; 80% would reach 1.28.
    assert (high - low) / (2 * drawn.std() / 20) == pytest.approx(1.96, rel=0.05)


@pytest.mark.parametrize(
    ("detail", "others", "coverage", "expected"),
    [
        ((0.1, 0.02, 0.2), [(0.0, -0.04, 0.1)], 0.0, "adopt"),
        ((0.1, 0.02, 0.2), [(0.0, -0.09, 0.1)], 0.0, "further_study"),
        ((0.1, 0.02, 0.2), [(0.0, -0.04, 0.1)], -0.2, "further_study"),
        ((0.1, 0.02, 0.2), [(-0.2, -0.3, -0.06)], 0.0, "retain"),
        ((0.0, -0.02, 0.02), [(0.0, -0.04, 0.1)], 0.0, "retain"),
        ((0.1, -0.02, 0.2), [(0.0, -0.04, 0.1)], 0.0, "further_study"),
    ],
)
def test_the_recommendation_follows_the_rule_fixed_in_advance(
    detail: tuple, others: list, coverage: float, expected: str
) -> None:
    assert recommend(detail, others, coverage) == expected


def write_queries(path: Path) -> None:
    rows = [
        {"id": "a", "type": "detail", "split": "tuning", "query": "?", "target": "d"},
        {"id": "b", "type": "theme", "split": "held_out", "query": "??", "target": "d"},
    ]
    path.write_text(yaml.safe_dump({"corpus": "c", "queries": rows}))


def test_unmarked_rows_split_three_to_one_and_struck_rows_are_dropped(tmp_path: Path) -> None:
    rows = [{"id": f"q{i}", "type": "detail", "query": "?", "target": "t"} for i in range(8)]
    rows[5]["struck"] = True
    path = tmp_path / "queries"
    path.write_text(yaml.safe_dump({"queries": rows}))

    assert [q.id for q in load_queries(path, "tuning")] == ["q0", "q4"]
    assert [q.id for q in load_queries(path, "held_out")] == ["q1", "q2", "q3", "q6", "q7"]


def test_held_out_scoring_refuses_an_unapproved_or_changed_query_file(tmp_path: Path) -> None:
    queries, approval = tmp_path / "q.yaml", tmp_path / "approval.json"
    write_queries(queries)

    with pytest.raises(ApprovalError, match="not approved"):
        load_held_out(queries, approval)
    approve_queries(queries, approval, approved_by="owner")
    assert [q.id for q in load_held_out(queries, approval)] == ["b"]
    assert [q.id for q in load_queries(queries, "tuning")] == ["a"]

    queries.write_text(queries.read_text().replace("??", "a different question"))
    with pytest.raises(ApprovalError, match="changed"):
        load_held_out(queries, approval)


async def test_a_live_connection_rejects_writes(pg_dsn: str) -> None:
    async with await live_connection(pg_dsn) as conn:
        assert (await (await conn.execute("SELECT 1")).fetchone())[0] == 1
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            await conn.execute("CREATE TABLE should_not_exist (x int)")


async def test_only_a_disposable_schema_is_provisioned_and_it_is_dropped(pg_dsn: str) -> None:
    for refused in ("sample_source", "public"):
        with pytest.raises(ValueError, match="disposable"):
            async with disposable_schema(pg_dsn, refused):
                pass
    async with disposable_schema(pg_dsn, "sage_test_passres_unit") as pool:
        async with pool.connection() as conn:
            found = await (await conn.execute("SELECT to_regclass('chunks')")).fetchone()
            assert found[0] is not None
    async with await live_connection(pg_dsn) as conn:
        gone = await conn.execute(
            "SELECT count(*) FROM information_schema.schemata WHERE schema_name = %s",
            ("sage_test_passres_unit",),
        )
        assert (await gone.fetchone())[0] == 0


@pytest.mark.parametrize("failing", [False, True], ids=["completes", "fails-midway"])
async def test_a_stored_run_ranks_as_the_index_does_and_leaves_nothing_behind(
    pg_dsn: str, monkeypatch: pytest.MonkeyPatch, failing: bool
) -> None:
    provider = HashProvider()
    cache = SimpleNamespace(
        provider=provider, embed=lambda texts: np.array([provider.vector(t) for t in texts])
    )
    sections = [
        Section(name, 0, "Entry", (f"{name} harbour walk\n\n{name} kitchen repair",))
        for name in ("one", "two", "three")
    ]
    corpus = Corpus("synthetic", sections, titles={s.document_id: s.document_id for s in sections})
    indexes = {}
    for arm in ARMS:
        units = build_arm(arm, sections, SmallSpec("paragraph", 2), words, 2048)
        indexes[arm] = Index(units, cache.embed([u.input for u in units]), corpus.parents)
    query = Query("q", "detail", "held_out", "synthetic", "harbour walk", "two", 0)
    args = argparse.Namespace(scratch_dsn=pg_dsn, repeats=1)

    async def leftovers() -> list:
        async with await psycopg.AsyncConnection.connect(pg_dsn) as conn:
            found = await conn.execute(
                "SELECT nspname FROM pg_namespace WHERE nspname LIKE 'sage_test_passres_unit%'"
            )
            return await found.fetchall()

    if failing:
        seen = []

        async def refuse(*_: object, **__: object) -> None:
            seen.append(await leftovers())
            raise RuntimeError("stopped midway")

        monkeypatch.setattr(
            "scripts.evaluate_passage_resolution.ArmContentStore.search_semantic", refuse
        )
        with pytest.raises(RuntimeError, match="stopped midway"):
            await stored_run(args, corpus, indexes, [query], cache, "unit")
        assert len(seen[0]) == 2
    else:
        outcome = await stored_run(args, corpus, indexes, [query], cache, "unit")
        assert outcome["parity"] == dict.fromkeys(ARMS, 1.0)
        assert outcome["keyword_unchanged"]
    assert await leftovers() == []


async def test_what_a_killed_run_left_is_dropped_first(pg_dsn: str) -> None:
    schema = "sage_test_passres_left"
    async with await psycopg.AsyncConnection.connect(pg_dsn, autocommit=True) as conn:
        await conn.execute(f'CREATE SCHEMA "{schema}"')
        await conn.execute(f'CREATE TABLE "{schema}".stale (x int)')
    async with disposable_schema(pg_dsn, schema) as pool, pool.connection() as conn:
        found = await (await conn.execute("SELECT to_regclass('stale')")).fetchone()
    assert found == (None,)


def test_a_query_whose_answer_is_not_in_the_corpus_is_excluded_and_named() -> None:
    corpus = Corpus("x", [Section("a", 0, "A", ("one\n\ntwo",))], titles={"a": "A"})

    def query(name: str, target: str, section: int, *paragraphs: int) -> Query:
        return Query(name, "detail", "held_out", "x", "?", target, section, paragraphs)

    kept, excluded = scoreable(
        [
            query("last-paragraph", "a", 0, 1),
            query("whole-section", "a", 0),
            query("no-document", "gone", 0, 0),
            query("no-section", "a", 7, 0),
            query("no-paragraph", "a", 0, 0, 2),
        ],
        corpus,
    )

    assert [q.id for q in kept] == ["last-paragraph", "whole-section"]
    assert excluded == ["no-document", "no-section", "no-paragraph"]


def test_the_committed_queries_point_at_real_paragraphs() -> None:
    # The last two entries hold one subject each, unlike the others: they are the
    # single-topic controls.
    data = yaml.safe_load(FIXTURE.read_text())
    documents = {d["id"]: d["paragraphs"] for d in data["documents"]}

    assert len({q["id"] for q in data["queries"]}) == len(data["queries"])
    assert {q["type"] for q in data["queries"]} == {"detail", "theme", "neighbour", "control"}
    for query in data["queries"]:
        assert max(query["paragraphs"]) < len(documents[query["target"]]), query["id"]
    assert json.dumps(data), "the fixture stays plain data"


# ---------------------------------------------------------------------------
# Whole runs, over a stand-in model whose similarity is shared vocabulary
# ---------------------------------------------------------------------------


def vocabulary_cache(path: Path) -> VectorCache:
    return VectorCache(path, VocabularyProvider(), "stand-in")


# "Two" answers the query in one paragraph and is about something else in the
# next, so its whole section loses to "one" and its small passage wins.
ENTRIES = {
    "one": "harbour gulls today\n\nharbour boats again",
    "two": "harbour walk\n\n" + " ".join(f"kitchen{c} repair{c}" for c in "abcdefgh"),
    "three": "garden beans\n\nlibrary books",
}


def entries_corpus() -> Corpus:
    sections = [Section(name, 0, "", (text,)) for name, text in ENTRIES.items()]
    return Corpus("synthetic", sections, titles={name: f"Entry {name}" for name in ENTRIES})


def arm_indexes(corpus: Corpus, cache: VectorCache) -> dict[str, Index]:
    built = {}
    for arm in ARMS:
        units = build_arm(arm, corpus.sections, SmallSpec("paragraph", 2), cache.count, 2048)
        built[arm] = Index(units, cache.embed([u.input for u in units]), corpus.parents)
    return built


HARBOUR = Query("q", "detail", "held_out", "synthetic", "harbour walk", "two", 0, (0,))


async def test_the_service_searches_the_arm_it_is_given(pg_dsn: str, tmp_path: Path) -> None:
    corpus, cache = entries_corpus(), vocabulary_cache(tmp_path / "cache")
    args = argparse.Namespace(scratch_dsn=pg_dsn, repeats=1)
    outcome = await stored_run(args, corpus, arm_indexes(corpus, cache), [HARBOUR], cache, "arms")

    first = {arm: modes["service_semantic"]["q"][0] for arm, modes in outcome["rankings"].items()}
    assert first == {"baseline": "one", "small": "two", "two_level": "two"}
    assert outcome["rankings"]["baseline"]["service_hybrid"]["q"][0] == "two"


async def test_a_stored_run_reports_disagreement_and_changed_keywords(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sage.adapters.content_store_postgres import PostgresContentStore

    corpus, cache = entries_corpus(), vocabulary_cache(tmp_path / "cache")
    index = arm_indexes(corpus, cache)["baseline"]
    honest, search, calls = index.rank, PostgresContentStore.search_bm25, Counter()
    monkeypatch.setattr(index, "rank", lambda *a, **k: honest(*a, **k)[::-1])

    async def fading(self: object, *args: object, **kwargs: object) -> list:
        calls["bm25"] += 1
        rows = await search(self, *args, **kwargs)
        assert rows
        return rows if calls["bm25"] == 1 else []

    monkeypatch.setattr(PostgresContentStore, "search_bm25", fading)
    args = argparse.Namespace(scratch_dsn=pg_dsn, repeats=1)
    outcome = await stored_run(args, corpus, {"baseline": index}, [HARBOUR], cache, "differs")

    assert outcome["parity"] == {"baseline": 0.0}
    assert outcome["keyword_unchanged"] is False


async def test_a_stored_small_hit_is_returned_with_its_whole_section() -> None:
    whole = Section("a", 0, "h", ("first ", "second"))
    hits = [
        SimpleNamespace(
            document_id="a", section_index=0, is_document_surface=surface, content="second"
        )
        for surface in (False, True)
    ]

    async def found(*_: object, **__: object) -> list:
        return hits

    store = ArmContentStore(object(), SimpleNamespace(search_semantic=found), {whole.key: whole})

    assert [row.content for row in await store.search_semantic([])] == ["first second", "second"]


async def test_a_disposable_source_is_evaluated_and_reported(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read, copy, tune, approve, score and report, with a disposable schema as the vault."""
    from psycopg.types.json import Jsonb

    from sage.services.vault_registry import VaultRegistryService

    vault = "sage_test_passres_vault"
    corpus, cache = entries_corpus(), vocabulary_cache(tmp_path / "cache")
    # Only the last of 33 small passages answers the query. The cap omits it.
    paragraphs = ["kitchen repair"] * 32 + ["harbour walk"]
    corpus.sections[1] = Section("two", 0, "", ("\n\n".join(paragraphs),))
    whole = arm_indexes(corpus, cache)["baseline"]
    async with disposable_schema(pg_dsn, vault) as pool:
        await seed_synthetic(pool, corpus)
        config = VaultRegistryService.get_default_config(vault, "Vault", "evaluation")
        async with pool.connection() as conn:
            for section, vector in zip(corpus.sections, whole.vectors, strict=True):
                await conn.execute(
                    "UPDATE chunks SET embedding = %s::vector WHERE content = %s",
                    (str(vector.tolist()), section.text),
                )
            await conn.execute("INSERT INTO vault_config (config) VALUES (%s)", (Jsonb(config),))
            rows = await (await conn.execute("SELECT id, title FROM documents")).fetchall()
        ids = {title.removeprefix("Entry "): name for name, title in rows}

        def row(name: str, split: str, target: str, query: str) -> dict:
            common = {"id": name, "type": "detail", "split": split, "query": query}
            return common | {"target": target, "paragraphs": [32]}

        queries = tmp_path / "queries"
        rows = [
            row("t1", "tuning", ids["two"], "harbour walk"),
            row("h1", "held_out", ids["two"], "a harbour walk"),
            row("h2", "held_out", "00000000_gone", "a query with no document"),
        ]
        queries.write_text(yaml.safe_dump({"corpus": vault, "queries": rows}))
        from sage.adapters.interfaces import LEGACY_DOCUMENT_HEADER_CHUNK_INDEX

        async with pool.connection() as conn:
            await conn.execute(
                "INSERT INTO chunks(document_id,heading_path,content,chunk_index)"
                " VALUES (%s,'Legacy','marker',%s)",
                (ids["one"], LEGACY_DOCUMENT_HEADER_CHUNK_INDEX),
            )
        filtered = await read_vault(pg_dsn, vault, cache, ["active"])
        assert len(filtered.sections) == len(corpus.sections)
        assert not filtered.unembedded

        for authored in ("cell", ""):
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE chunks SET keyword_content=%s WHERE document_id=%s",
                    (authored, ids["one"]),
                )
            with pytest.raises(ValueError, match="projection"):
                await read_vault(pg_dsn, vault, cache, ["active"])
        async with pool.connection() as conn:
            await conn.execute("UPDATE chunks SET keyword_content=NULL")

        async def set_surface(text: str, scale: float = 1.0) -> None:
            vector = cache.provider.vector(text) * scale
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE document_surface SET matchable='garden', authored_embedding=true,"
                    " embedding=%s::vector"
                    " WHERE document_id=%s",
                    (str(vector.tolist()), ids["three"]),
                )

        await set_surface("garden")
        checked = await read_vault(pg_dsn, vault, cache, ["active"])
        assert checked.stored_checks["passages"]["checked"] == 3
        assert checked.stored_checks["surfaces"]["checked"] == 1
        assert checked.stored_checks["surfaces"]["minimum"] == pytest.approx(1)
        assert np.allclose(checked.surfaces[ids["three"]], cache.provider.vector("garden"))
        for text, scale in [("harbour walk", 1.0), ("garden", 2.0)]:
            await set_surface(text, scale)
            with pytest.raises(RuntimeError, match="stored vectors differ"):
                await read_vault(pg_dsn, vault, cache, ["active"])
        async with pool.connection() as conn:
            await conn.execute(
                "UPDATE document_surface SET authored_embedding=false, embedding=NULL"
            )

        shared = {"live_dsn": pg_dsn, "scratch_dsn": pg_dsn, "repeats": 1, "states": ["active"]}
        tuned = await run_tune(argparse.Namespace(queries=[queries], **shared), cache)
        frozen, approval = tmp_path / "frozen", tmp_path / "approval"
        frozen.write_text(json.dumps(tuned | {"spec": {"kind": "paragraph", "size": 2}}))
        approve_queries(queries, approval, "a reviewer")
        args = argparse.Namespace(
            queries=queries, approval=approval, frozen=frozen, split="held_out", **shared
        )
        result = await run_evaluate(args, cache)
        frozen.write_text(json.dumps(tuned | {"spec": {"kind": "paragraph", "size": 512}}))
        coarse = await run_evaluate(args, cache)
        assert coarse["spec"]["size"] == 512
        assert coarse["scores"]["small"]["semantic"]["h1"]["rr"] < 1
        assert coarse["units"]["small"]["vectors"] < result["units"]["small"]["vectors"]

        if os.environ.get("PASSAGE_TEST_LOCAL_CLUSTER") == "1":
            with tempfile.TemporaryDirectory(dir=Path(os.environ["PASSAGE_TEST_ROOT"])) as folder:
                source = Path(folder) / "input"
                output = Path(folder) / "out"
                source.mkdir(mode=0o700)
                output.mkdir(mode=0o700)
                marker = "invented-sensitive-token"
                (source / "queries.yaml").write_bytes(queries.read_bytes())
                (source / "approval.json").write_bytes(approval.read_bytes())
                (source / "settings.json").write_text(
                    json.dumps(
                        dict(
                            owner=marker,
                            deployment="fixture",
                            vault=vault,
                            source_dsn=psycopg.conninfo.make_conninfo(
                                pg_dsn,
                                user=psycopg.conninfo.conninfo_to_dict(pg_dsn).get(
                                    "user", getpass.getuser()
                                ),
                            ),
                            states=["active"],
                        )
                    )
                )
                script = """import sys
from scripts import evaluate_passage_resolution as ev
ev.open_cache=lambda path,threads: ev.VectorCache(path,ev.VocabularyProvider(),"stand-in")
sys.exit(ev.main())
"""
                proc = subprocess.run(
                    [sys.executable, "-c", script, "private", str(source), str(output)],
                    capture_output=True,
                    check=False,
                )
                assert proc.stdout == proc.stderr == b""
                run = output / "run"
                assert proc.returncode == 0
                assert (run / "complete").read_text() == hashlib.sha256(
                    (run / "results.json").read_bytes()
                ).hexdigest()
                recorded = json.loads((run / "results.json").read_text())
                assert recorded["provenance"]["owner"] == marker
                assert recorded["provenance"]["isolation"] == "repeatable read"
                assert recorded["provenance"]["read_only"] == "on"
                assert (
                    recorded["provenance"]["inputs"]["approval.json"]
                    == hashlib.sha256(approval.read_bytes()).hexdigest()
                )
                assert set(row[0] for row in recorded["source"]) == set(ids.values())
                assert (
                    set(recorded["queries"])
                    == set(recorded["scores"]["small"]["semantic"])
                    == {"h1"}
                )
                assert recorded["queries"]["h1"]["query"] == "a harbour walk"
                assert vault in (run / "report.md").read_text()
                assert not list(run.glob("tmp*"))

        async with pool.connection() as conn:
            analyzed = await conn.execute(
                "SELECT count(last_analyze) FROM pg_stat_user_tables WHERE schemaname = %s",
                (vault,),
            )
            # Statistics are gathered for the run's own schemas and no others.
            assert await analyzed.fetchone() == (0,)
            other = str((np.ones(768) / 768**0.5).tolist())
            await conn.execute("DELETE FROM chunks WHERE document_id=%s", (ids["three"],))
        await set_surface("garden")
        async with pool.connection() as conn:
            await conn.execute(
                "UPDATE document_surface SET matchable='a harbour walk', embedding=%s::vector"
                " WHERE document_id=%s",
                (str(cache.provider.vector("a harbour walk").tolist()), ids["three"]),
            )
        title_only = await run_evaluate(args, cache)
        assert title_only["rankings"]["baseline"]["semantic"]["h1"][0] == ids["three"]
        assert title_only["wrong_top_length_percentile"]["baseline"]["mean"] == pytest.approx(1 / 3)
        async with pool.connection() as conn:
            await conn.execute("UPDATE chunks SET embedding = %s::vector", (other,))
        with pytest.raises(RuntimeError, match="stored vectors differ"):
            await read_vault(pg_dsn, vault, cache, ["active"])

    assert result["excluded"] == ["h2"]
    assert result["documents"] == 3
    assert result["scores"]["baseline"]["semantic"]["h1"]["rr"] < 1
    assert result["scores"]["small"]["semantic"]["h1"]["rr"] == 1
    for arm in ARMS:
        modes = {"semantic", "hybrid", "service_hybrid", "service_semantic", "budgeted"}
        if arm != "baseline":
            modes.add("capped")
        if arm == "small":
            modes.add("hybrid_own_keywords")
        assert set(result["rankings"][arm]) == set(result["scores"][arm]) == modes
        for mode in modes:
            order = result["rankings"][arm][mode]["h1"]
            expected = 1 / (1 + order.index(ids["two"])) if ids["two"] in order else 0
            assert result["scores"][arm][mode]["h1"]["rr"] == expected
    for arm in ("two_level", "small"):
        assert result["rankings"][arm]["capped"]["h1"][0] == ids["one"]
        assert result["scores"][arm]["capped"]["h1"]["rr"] < 1
        assert result["rankings"][arm]["semantic"]["h1"][0] == ids["two"]
        assert result["scores"][arm]["semantic"]["h1"]["rr"] == 1
    assert "| total MB | index MB |" in render_report([result])
    assert result["prevalence"]["h1"]["diluted"]
    assert result["integrity"]["sections_rejoined"] == 3
    assert result["keyword_unchanged"] and set(result["parity"].values()) == {1.0}
    assert "queries scored 1; left out because the corpus lacks their answer 1" in render_report(
        [result]
    )
    assert "Not applied: no queries of type theme, neighbour, control." in render_report([result])


async def test_a_vault_name_that_leaves_its_quotes_is_refused_unread(tmp_path: Path) -> None:
    name = 'x"; SET TRANSACTION READ WRITE; CREATE SCHEMA "sage_test_escaped'

    with pytest.raises(ValueError, match="schema name"):
        await read_vault(
            "postgresql://unreachable.invalid/x", name, vocabulary_cache(tmp_path / "c"), ["active"]
        )


async def test_settings_frozen_on_another_file_are_refused(tmp_path: Path) -> None:
    frozen = tmp_path / "frozen"
    frozen.write_text(json.dumps({"query_files": ["another"], "spec": {}}))
    args = argparse.Namespace(queries=FIXTURE, split="tuning", frozen=frozen)

    with pytest.raises(ApprovalError, match="not frozen on this query file"):
        await run_evaluate(args, vocabulary_cache(tmp_path / "cache"))


async def test_tuning_freezes_the_best_two_level_size(tmp_path: Path) -> None:
    args = argparse.Namespace(queries=[FIXTURE])
    tuned = await run_tune(args, vocabulary_cache(tmp_path / "cache"))

    assert tuned["n"] == len(load_queries(FIXTURE, "tuning"))
    modified = yaml.safe_load(FIXTURE.read_text())
    for i, row in enumerate(modified["queries"]):
        if row.get("split", "held_out" if i % 4 else "tuning") == "held_out":
            row["query"] = "replacement"
            row["target"] = "absent"
    changed = tmp_path / "changed"
    changed.write_text(yaml.safe_dump(modified))
    again = await run_tune(
        argparse.Namespace(queries=[changed]), vocabulary_cache(tmp_path / "other")
    )
    assert {k: v for k, v in tuned.items() if k != "query_files"} == {
        k: v for k, v in again.items() if k != "query_files"
    }
    label = f"{tuned['spec']['kind']}{tuned['spec']['size']}"
    means = {k: v for k, v in tuned["mean_rr"].items() if k.startswith("two_level/")}
    assert len(set(means.values())) > 1
    assert means[f"two_level/{label}"] == max(means.values())


def test_a_cache_is_not_shared_between_models(tmp_path: Path) -> None:
    provider = VocabularyProvider()
    VectorCache(tmp_path / "cache", provider, "first").embed(["text"])
    VectorCache(tmp_path / "cache", provider, "first")
    with pytest.raises(ValueError, match="another model"):
        VectorCache(tmp_path / "cache", provider, "second")


def test_the_budget_applies_to_each_document_separately(tmp_path: Path) -> None:
    cache = vocabulary_cache(tmp_path / "cache")
    units = [unit("long", i, f"{i} " + "word " * 1500) for i in range(12)]
    units += [unit("short", 0, "a few words")]
    kept = budgeted(units, cache)

    long = [i for i in kept if units[i].document_id == "long"]
    assert 0 < sum(cache.count(units[i].input) for i in long) <= 8192
    assert 12 in kept


def test_integrity_reports_a_section_that_does_not_rejoin(tmp_path: Path) -> None:
    corpus, cache = entries_corpus(), vocabulary_cache(tmp_path / "cache")
    indexes = arm_indexes(corpus, cache)
    checked = integrity(corpus, indexes, cache)
    assert checked["sections_rejoined"] == 3
    assert checked["baseline_vectors_kept"]
    combined = indexes["two_level"]
    combined.vectors[-1] *= -1
    assert integrity(corpus, indexes, cache)["baseline_vectors_kept"]
    combined.vectors[0] *= -1
    assert not integrity(corpus, indexes, cache)["baseline_vectors_kept"]
    combined.vectors[0] *= -1

    indexes["small"].units = indexes["small"].units[1:]
    assert integrity(corpus, indexes, cache)["baseline_vectors_kept"]
    indexes["two_level"].units = indexes["two_level"].units[1:]
    broken = integrity(corpus, indexes, cache)
    assert (broken["sections_rejoined"], broken["baseline_vectors_kept"]) == (2, False)


def test_length_is_measured_over_wrong_first_results_only() -> None:
    lengths = Counter({"a": 10, "b": 20, "c": 30, "d": 40})
    queries = [Query(q, "detail", "held_out", "c", "?", "a", 0) for q in ("right", "wrong")]

    found = _length_bias(queries, {"right": ["a"], "wrong": ["d", "a"]}, lengths)
    assert found == {"n": 1, "mean": 1.0}
    assert _length_bias(queries[:1], {"right": ["a"]}, lengths) == {"n": 0, "mean": None}


def test_embedding_time_is_taken_for_every_arm_and_scaled_by_text(tmp_path: Path) -> None:
    corpus, cache = entries_corpus(), vocabulary_cache(tmp_path / "cache")
    taken = embedding_time(corpus, SmallSpec("paragraph", 2), cache, 99)

    assert {arm: row["inputs"] for arm, row in taken.items()} == {
        "baseline": 3,
        "small": 6,
        "two_level": 9,
    }
    for row in taken.values():
        assert row["corpus_minutes"] == pytest.approx(row["seconds"] / 60)


def saved_result(corpus: str, coverage_change: float, gains: dict[str, float]) -> dict:
    """A saved run whose reciprocal ranks move by ``gains`` in both compared arms."""
    queries = {f"{kind}{i}": {"type": kind} for kind in gains for i in range(4)}

    def rows(moved: bool) -> dict:
        return {
            q: {"rr": 0.4 + moved * gains[v["type"]], "top1": 0.0, "recall10": 1.0}
            for q, v in queries.items()
        }

    modes = ("semantic", "hybrid", "service_semantic", "service_hybrid", "budgeted")
    changes = {"baseline": 0.0, "small": coverage_change, "two_level": coverage_change}
    return {
        "corpus": corpus,
        "documents": 1,
        "spec": {},
        "excluded": [],
        "queries": queries,
        "scores": {arm: dict.fromkeys(modes, rows(arm != "baseline")) for arm in ARMS},
        "prevalence": {q: {"target_first": False, "diluted": True} for q in queries},
        "integrity": {},
        "keyword_unchanged": True,
        "stored_agreement": 1.0,
        "passages_without_stored_vector": 0,
        "units": {
            a: {"vectors": 1, "tokens": 1, "budget_coverage": 0.9 + c} for a, c in changes.items()
        },
        "cost": dict.fromkeys(ARMS, {"total_bytes": 1, "index_bytes": 1, "load_seconds": 7.5}),
        "latency_ms": dict.fromkeys(ARMS, {"p50": 1.0, "p95": 1.0}),
        "parity": dict.fromkeys(ARMS, 1.0),
        "sections": dict.fromkeys(ARMS, {"detail0": True}),
        "wrong_top_length_percentile": dict.fromkeys(ARMS, {"n": 0, "mean": None}),
    }


STEADY = {"detail": 0.2, "theme": 0.0, "neighbour": 0.0, "control": 0.0}


def test_the_report_gives_each_type_its_own_change() -> None:
    text = render_report([saved_result("c", 0.0, STEADY)])

    assert "| semantic | baseline | detail | 4 | 0.000 | 1.000 | 0.400 | – | – |" in text
    assert "| semantic | small | detail | 4 | 0.000 | 1.000 | 0.600 | +0.200 (+0.200 to" in text
    assert "| semantic | small | theme | 4 | 0.000 | 1.000 | 0.400 | +0.000 (+0.000 to" in text
    assert "| semantic | small | all | 16 | 0.000 | 1.000 | 0.450 | +0.050 (" in text
    assert "lost to a wrong document 4/4, of which the answer alone would have won 4" in text
    assert "| 7.5 |" in text
    saved = saved_result("c", 0.0, STEADY)
    saved["prevalence"]["detail0"]["diluted"] = None
    assert "won 3 (answer comparison unavailable for 1 detail queries)" in render_report([saved])


@pytest.mark.parametrize(
    ("coverage", "gains", "expected"),
    [
        ((0.0, 0.0), STEADY, "adopt"),
        # One corpus losing coverage is enough, whatever the other does.
        ((0.0, -0.2), STEADY, "further_study"),
        ((0.0, 0.0), STEADY | {"neighbour": -0.2}, "retain"),
        ((0.0, 0.0), STEADY | {"theme": -0.2}, "retain"),
        ((0.0, 0.0), STEADY | {"control": -0.2}, "retain"),
        ((0.0, 0.0), STEADY | {"detail": 0.0}, "retain"),
    ],
)
def test_the_reported_verdict_uses_every_type_and_the_worst_coverage(
    coverage: tuple, gains: dict, expected: str
) -> None:
    text = render_report([saved_result(f"c{i}", c, gains) for i, c in enumerate(coverage)])

    verdicts = re.findall(r"^- (?:small|two_level), \w+: \*\*(\w+)\*\*", text, re.MULTILINE)
    assert verdicts == [expected] * 4


async def test_tuning_requires_a_scoreable_target(tmp_path: Path) -> None:
    queries = tmp_path / "queries"
    queries.write_text(
        yaml.safe_dump(
            {"queries": [{"id": "t", "type": "detail", "query": "missing", "target": "absent"}]}
        )
    )
    with pytest.raises(ValueError, match="no scoreable tuning"):
        await run_tune(argparse.Namespace(queries=[queries]), vocabulary_cache(tmp_path / "cache"))


@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"])
def test_paragraph_positions_ignore_single_line_ends(ending: str) -> None:
    from scripts.evaluate_passage_resolution import paragraphs_of

    first = f"alpha{ending}beta{ending} {ending}"
    assert paragraphs_of(first + "gamma") == [first, "gamma"]


@pytest.mark.parametrize("spec", [SmallSpec("paragraph", 4), SmallSpec("tokens", 32)])
def test_heading_shares_character_budget(spec: SmallSpec) -> None:
    from sage.services.passage_split import embedding_input, split_passage

    heading = "Heading"
    text = "w" * (MAX_TOKENIZATION_CHARACTERS + 232)

    def count(value: str) -> int:
        require_bounded_tokenizer_length(len(value))
        return len(value.split()) + 2

    pieces = split_passage(
        text, lambda part: len(part) + len(heading) + 2 <= MAX_TOKENIZATION_CHARACTERS
    )
    section = Section("long", 0, heading, tuple(pieces))
    for arm in ("small", "two_level"):
        units = build_arm(arm, [section], spec, count, 2048)
        assert units and all(
            len(embedding_input(heading, u.text)) <= MAX_TOKENIZATION_CHARACTERS for u in units
        )
        assert (
            "".join(u.text for u in units if u.level == ("small" if arm == "small" else "section"))
            == text
        )


async def test_private_reads_hold_a_single_snapshot(pg_dsn: str) -> None:
    from scripts.passage_resolution_private import snapshot

    async with disposable_schema(pg_dsn, "sage_test_passres_snapshot") as pool:
        query = "SELECT n FROM sage_test_passres_snapshot.marker"
        async with pool.connection() as writer:
            await writer.execute("CREATE TABLE marker(n integer)")
            await writer.execute("INSERT INTO marker VALUES (1)")
            await writer.commit()
            async with snapshot(pg_dsn) as source:
                assert await (await source.execute(query)).fetchone() == (1,)
                await writer.execute("UPDATE marker SET n=2")
                await writer.commit()
                assert await (await writer.execute(query)).fetchone() == (2,)
                assert await (await source.execute(query)).fetchone() == (1,)


def test_coverage_preserves_offsets_after_omitting_a_duplicate_passage() -> None:
    sections = [Section("a", 0, "", ("alpha beta\n\n", "al", "pha"))]
    units = build_arm("two_level", sections, SmallSpec("paragraph", 1), words, 64)
    assert [u.text for u in units] == [*sections[0].pieces, "alpha"]
    assert coverage(units, [0, 3], sections) == 1
    assert coverage(units, [1, 2, 3], sections) == pytest.approx(5 / len(sections[0].text))


@pytest.mark.parametrize("parts", [(), (0, 1)])
@pytest.mark.parametrize("piece", ["one " * 1100, "a" * 17000], ids=["tokens", "characters"])
def test_answer_comparison_never_embeds_an_oversize_reconstruction(
    tmp_path: Path, parts: tuple, piece: str
) -> None:
    from scripts.evaluate_passage_resolution import paragraph_vectors

    cache = vocabulary_cache(tmp_path / "cache")
    corpus = Corpus("c", [Section("t", 0, "h", (piece + "\n\n", piece))])
    q = Query("q", "detail", "held_out", "c", "?", "t", 0, parts)
    assert paragraph_vectors(corpus, [q], cache) == {}
    assert cache.embedded == 0
    index = Index([unit("t", 0, "part")], np.array([[1.0, 0.0]]), corpus.parents)
    row = prevalence(corpus, [q], {"q": np.array([1.0, 0.0])}, index, cache)["q"]
    assert row["target_first"] and row["diluted"] is None and row["answer_alone"] is None


def test_reject_oversized_model_inputs_before_encoding(tmp_path: Path) -> None:
    cache = vocabulary_cache(tmp_path / "cache")
    for text in ("one " * 2050, "x" * (MAX_TOKENIZATION_CHARACTERS + 1)):
        with pytest.raises(ValueError, match="embedding input"):
            cache.embed([text])


async def test_cosine_near_unit_tie_matches_postgres(pg_dsn: str) -> None:
    from sage.adapters.content_store_postgres import PostgresContentStore
    from scripts.evaluate_passage_resolution import synthetic_id

    corpus = entries_corpus()
    names = sorted(synthetic_id(d) for d in corpus.titles)
    vectors = np.zeros((3, 768), np.float32)
    vectors[:, 0] = [1.0, 1.00005, 0.0]
    query = vectors[0].copy()
    async with disposable_schema(pg_dsn, "sage_test_passres_cosine") as pool:
        await seed_synthetic(pool, corpus)
        async with pool.connection() as conn:
            for name, vector in zip(names, vectors, strict=True):
                await conn.execute(
                    "UPDATE chunks SET embedding=%s::vector WHERE document_id=%s",
                    (str(vector.tolist()), name),
                )
        rows = await PostgresContentStore(pool).search_semantic(query.tolist(), 3)
    assert [r.document_id for r in rows] == names[:2]
    sections = [Section(d, 0, "", ("t",)) for d in names]
    original = vectors.copy()
    index = Index([unit(d, 0, "t") for d in names], vectors, {s.key: s for s in sections})
    assert [(r.document_id, r.score) for r in index.rank(query * 2, 3)] == [
        (d, 1.0) for d in names[:2]
    ]
    assert index.rank(np.zeros_like(query), 3) == []
    assert np.array_equal(index.vectors, original)


@pytest.mark.parametrize(("target", "rival", "won"), [("a", "z", True), ("z", "a", False)])
def test_answer_tie_uses_document_order(tmp_path: Path, target: str, rival: str, won: bool) -> None:
    cache = vocabulary_cache(tmp_path / "c")
    corpus = Corpus(
        "c",
        [Section(target, 0, "", ("walk\n\nkitchen repair",)), Section(rival, 0, "", ("walk\n\n",))],
    )
    q = Query("q", "detail", "held_out", "c", "walk", target, 0, (0,))
    row = prevalence(
        corpus,
        [q],
        {"q": cache.provider.vector("walk")},
        arm_indexes(corpus, cache)["baseline"],
        cache,
    )["q"]
    assert not row["target_first"]
    assert row["answer_alone"] == row["rival"]
    assert row["diluted"] is won


async def test_direct_fusion_distinguishes_both_keyword_sources(
    pg_dsn: str, tmp_path: Path
) -> None:
    corpus, cache = entries_corpus(), vocabulary_cache(tmp_path / "c")
    # Hold semantic rows constant while changing only the alternative lexical evidence.
    index = arm_indexes(corpus, cache)["baseline"]
    index.units = [
        replace(u, text="harbour walk" if u.document_id == "three" else "library")
        for u in index.units
    ]
    args = argparse.Namespace(scratch_dsn=pg_dsn, repeats=1)
    out = await stored_run(args, corpus, {"small": index}, [HARBOUR], cache, "own")
    ranks = out["rankings"]["small"]
    assert [ranks[m]["q"][0] for m in ("semantic", "hybrid", "hybrid_own_keywords")] == [
        "one",
        "two",
        "three",
    ]


def test_report_keeps_each_modes_scores_and_verdict_separate() -> None:
    saved = saved_result("c", 0.0, STEADY)
    for i, mode in enumerate(
        ("semantic", "hybrid", "service_semantic", "service_hybrid", "budgeted")
    ):
        for arm, base in (("baseline", 0.4), ("small", 0.6), ("two_level", 0.7)):
            scores = saved["scores"][arm]
            scores[mode] = {k: dict(v) for k, v in scores[mode].items()}
            for k, row in scores[mode].items():
                if k.startswith("detail"):
                    row["rr"] = base + (0.01 * i if arm == "baseline" else -0.1 * i)
    text = render_report([saved])
    assert "- small, semantic: **adopt**" in text
    assert "- small, hybrid: **adopt**" in text
    for i, mode in enumerate(
        ("semantic", "hybrid", "service_semantic", "service_hybrid", "budgeted")
    ):
        mean = 0.6 - 0.1 * i
        assert (
            f"| {mode} | small | detail | 4 | 0.000 | 1.000 | {mean:.3f} | "
            f"{mean - 0.4 - 0.01 * i:+.3f} (" in text
        )
    saved["scores"]["small"]["hybrid"] = saved["scores"]["small"]["budgeted"]
    text = render_report([saved])
    assert "- small, semantic: **adopt**" in text
    assert "- small, hybrid: **retain**" in text
    for arm in ("small", "two_level"):
        for mode in ("semantic", "hybrid"):
            verdict = "retain" if (arm, mode) == ("small", "hybrid") else "adopt"
            assert f"- {arm}, {mode}: **{verdict}**" in text
    for i, mode in enumerate(
        ("semantic", "hybrid", "service_semantic", "service_hybrid", "budgeted")
    ):
        mean = 0.7 - 0.1 * i
        assert (
            f"| {mode} | two_level | detail | 4 | 0.000 | 1.000 | {mean:.3f} | "
            f"{mean - 0.4 - 0.01 * i:+.3f} (" in text
        )


async def test_budget_drops_the_winning_passage_in_all_arms(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import evaluate_passage_resolution as ev

    cache = vocabulary_cache(tmp_path / "cache")
    # Each distinct section costs 1500 tokens. Five fit, the sixth answers.
    texts = [
        ("harbour walk" if i == 5 else "kitchen repair") + " " + (str(i) + " ") * 1498
        for i in range(12)
    ]
    rival = "harbour boats"
    sections = [Section("long", i, "", (text,)) for i, text in enumerate(texts)]
    sections.append(Section("short", 0, "", (rival,)))
    corpus = Corpus("synthetic", sections, titles={"long": "Long", "short": "Short"})
    monkeypatch.setattr(ev, "synthetic_corpus", lambda cache: corpus)
    q, approval, frozen = [tmp_path / n for n in ("queries", "approval", "frozen")]
    row = dict(
        id="q",
        type="detail",
        query="harbour walk",
        target="long",
        target_section=5,
        split="held_out",
    )
    q.write_text(json.dumps({"queries": [row]}))
    approve_queries(q, approval, "reviewer")
    frozen.write_text(
        json.dumps({"query_files": [ev._digest(q)], "spec": {"kind": "paragraph", "size": 2}})
    )
    args = argparse.Namespace(
        queries=q, approval=approval, frozen=frozen, split="held_out", scratch_dsn=pg_dsn, repeats=1
    )
    result = await run_evaluate(args, cache)
    fraction = (sum(map(len, texts[:5])) + len(rival)) / (sum(map(len, texts)) + len(rival))
    for arm in ARMS:
        assert result["units"][arm]["budgeted_vectors"] == 6
        assert result["units"][arm]["budget_coverage"] == pytest.approx(fraction)
        assert result["rankings"][arm]["semantic"]["q"] == ["long", "short"]
        assert result["rankings"][arm]["budgeted"]["q"] == ["short", "long"]
        assert result["scores"][arm]["budgeted"]["q"]["rr"] == 0.5


@pytest.mark.parametrize("near", [True, False], ids=["store-tie", "duplicate-vector"])
async def test_retained_vectors_and_order_match_source_rows(
    pg_dsn: str, tmp_path: Path, near: bool
) -> None:
    from sage.adapters.content_store_postgres import PostgresContentStore
    from scripts import evaluate_passage_resolution as ev

    cache = vocabulary_cache(tmp_path / "c")
    schema = "sage_test_passres_ordinal"
    corpus = Corpus(
        "synthetic", [Section(d, 0, "", ("walk",)) for d in "az"], titles={d: d for d in "az"}
    )
    names = sorted(ev.synthetic_id(d) for d in "az")
    if near:
        cache.provider.vector = lambda text: np.eye(1, 768, dtype=np.float32)[0]
    q = cache.provider.vector("walk")
    first = q.copy()
    if near:
        first[1] = 0.0001
    else:
        first += 0.01 * cache.provider.vector("other")
        first /= np.linalg.norm(first)
    async with disposable_schema(pg_dsn, schema) as pool:
        await seed_synthetic(pool, corpus)
        async with pool.connection() as conn:
            for name, vector in zip(names, [first, q], strict=True):
                await conn.execute(
                    "UPDATE chunks SET embedding=%s::vector WHERE document_id=%s",
                    (str(vector.tolist()), name),
                )
        rows = await PostgresContentStore(pool).search_semantic(q.tolist(), 2)
        assert [r.document_id for r in rows] == (names if near else names[::-1])
        args = argparse.Namespace(live_dsn=pg_dsn, scratch_dsn=pg_dsn, states=["active"])
        source = await ev.load_corpus(schema, args, cache)
        for arm in ARMS:
            index = ev.index_for(source, arm, SmallSpec("paragraph", 1), cache)
            assert np.array_equal(index.vectors, np.stack([first, q]))
            for candidate in (index, ev.subset(index, [0, 1], source)):
                ranked = candidate.rank(q, 2)
                assert [r.document_id for r in ranked] == [r.document_id for r in rows]
                assert [r.score for r in ranked] == pytest.approx(
                    [r.score for r in rows], abs=1e-12
                )
        assert cache.embedded == 0
        assert np.array_equal(cache.embed(["walk"])[0], q)
        assert cache.embedded == 1


def test_store_metric_keeps_position_over_batches(pg_dsn: str) -> None:
    from scripts.evaluate_passage_resolution import _store_cosines

    rows = np.zeros((259, 768), np.float32)
    rows[:, 0] = 1
    rows[255, 0] = -1
    rows[256, 0] = 0
    rows[257, 1] = 1
    scores = _store_cosines(pg_dsn, rows, rows[0])
    assert len(scores) == 259
    assert scores[254:].tolist() == pytest.approx([1.0, -1.0, -np.inf, 2**-0.5, 1.0])

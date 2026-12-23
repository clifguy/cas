"""The passage-resolution experiment's own arithmetic, guards and framing.

The experiment ends in a recommendation about how sections are embedded, so an
instrument that lost text, counted a document twice or scored an unreviewed
query set would mislead whoever acts on it. These cover the parts that decide
what the report claims, and the two guards that keep a run away from live data.
"""

from __future__ import annotations

import argparse
import hashlib
import json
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
    Corpus,
    Index,
    PrivateTextError,
    Query,
    Section,
    SmallSpec,
    Unit,
    approve_queries,
    assert_public,
    build_arm,
    cap_small_units,
    coverage,
    disposable_schema,
    divide_small,
    live_connection,
    load_held_out,
    load_queries,
    main,
    paired_bootstrap,
    prevalence,
    quality,
    rank_documents,
    recommend,
    scoreable,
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


def unit(doc: str, section: int, text: str, level: str = "section") -> Unit:
    return Unit(doc, section, f"{doc}/{section}", text, level)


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
        unit("a", 0, "efgh"),
        unit("a", 0, "ab", "small"),
        unit("a", 0, "cdef", "small"),
        unit("a", 0, "gh", "small"),
        unit("a", 1, "z", "small"),
        unit("a", 1, "z", "small"),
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
    cache = SimpleNamespace(embed=lambda texts: np.array([held[t.lstrip("\n")] for t in texts]))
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
    scores = quality(q, rankings)

    assert [scores[f"q{i}"]["rr"] for i in range(4)] == pytest.approx([1, 0.5, 1 / 11, 0])
    summary = summarize(q, scores)["detail"]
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
    noisy = [x + (0.3 if i % 2 else -0.1) for i, x in enumerate(before)]
    assert paired_bootstrap(before, noisy) == paired_bootstrap(before, noisy)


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


@pytest.mark.parametrize("leak", ["A Private Title", "where did it go", "0a1b2c3d_private_title"])
def test_a_public_report_refuses_private_corpus_text(leak: str) -> None:
    private = ["A Private Title", "Where did it go?", "0a1b2c3d_private_title"]

    assert_public("| detail | 20 | 0.61 |", private)
    with pytest.raises(PrivateTextError) as caught:
        assert_public(f"| detail | {leak} | 0.61 |", private)
    assert leak.lower() not in str(caught.value).lower(), "the error must not repeat the text"


async def test_a_live_connection_rejects_writes(pg_dsn: str) -> None:
    async with await live_connection(pg_dsn) as conn:
        assert (await (await conn.execute("SELECT 1")).fetchone())[0] == 1
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            await conn.execute("CREATE TABLE should_not_exist (x int)")


async def test_only_a_disposable_schema_is_provisioned_and_it_is_dropped(pg_dsn: str) -> None:
    for refused in ("cas", "public"):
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


class HashProvider:
    """A repeatable stand-in for the embedding model: equal text, equal vector."""

    dimensions = 768
    max_input_tokens = 2048
    model_id = "stand-in"

    def count_tokens(self, text: str) -> int:
        return words(text)

    def vector(self, text: str) -> np.ndarray:
        seed = int.from_bytes(hashlib.sha256(text.encode()).digest()[:8])
        drawn = np.random.default_rng(seed).normal(size=self.dimensions)
        return (drawn / np.linalg.norm(drawn)).astype(np.float32)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self.vector(t).tolist() for t in texts]

    async def embed_query(self, text: str) -> list[float]:
        return self.vector(text).tolist()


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


def test_an_existing_output_is_refused_before_any_scoring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "results"
    out.write_text("an earlier run")

    def loaded(*_: object) -> None:
        raise AssertionError("the model was loaded before the output was checked")

    monkeypatch.setattr("scripts.evaluate_passage_resolution.open_cache", loaded)
    arguments = ["tune", str(FIXTURE), "--cache", str(tmp_path / "cache"), "--out", str(out)]
    monkeypatch.setattr("sys.argv", ["evaluate_passage_resolution", *arguments])

    with pytest.raises(SystemExit):
        main()

    assert "never replaced" in capsys.readouterr().err
    assert out.read_text() == "an earlier run"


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
            query("no-paragraph", "a", 0, 2),
        ],
        corpus,
    )

    assert [q.id for q in kept] == ["last-paragraph", "whole-section"]
    assert excluded == ["no-document", "no-section", "no-paragraph"]


def test_the_committed_queries_point_at_real_paragraphs() -> None:
    data = yaml.safe_load(FIXTURE.read_text())
    documents = {d["id"]: d["paragraphs"] for d in data["documents"]}

    assert len({q["id"] for q in data["queries"]}) == len(data["queries"])
    assert {q["type"] for q in data["queries"]} == {"detail", "theme", "neighbour", "control"}
    for query in data["queries"]:
        assert max(query["paragraphs"]) < len(documents[query["target"]]), query["id"]
    assert json.dumps(data), "the fixture stays plain data"

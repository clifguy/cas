"""Reordering a ranking variant's results with a local model, over invented rows."""

import json
import math
import re
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from scripts.private_evaluation import storage
from scripts.private_evaluation.__main__ import _evaluate
from scripts.private_evaluation.refusals import Reason, Refused
from scripts.private_evaluation.settings import Model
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
from tests.helpers.real_models import real_model_lock, requires_real_models
from tests.sage.test_ranking_variants import (
    ASK,
    PLAIN,
    experiment,
    key,
    leaf,
    options,
    plant,
)
from tests.sage.test_retrieval_baseline import (  # noqa: F401
    MODEL,
    East,
    execute,
    pool,
    source,
)

NAME = "cross-encoder/ettin-reranker-150m-v1"
REVISION = "025501c4e0f9bbeb4c5b198318e0089ff061cc14"
PINNED = {"name": NAME, "revision": REVISION}
# These runs read a whole invented vault, which needs an earlier run's figure.
MEASURED = {"measured_peak_mib": 900}
RERANK = {"start": "control", "model": PINNED, "depth": 10, "text": "passage"}


class Judge:
    """Scores a text by the grade written in it, and remembers what it was given."""

    token_limit = 5

    def __init__(self):
        self.asked = []

    def score(self, query, texts):
        self.asked.append((query, list(texts)))
        return [
            (float(found[1]) if (found := re.search(r"grade(\d+)", text)) else 0.0, len(text))
            for text in texts
        ]


def params(rerank=RERANK, *, variants=(), limit=10, cutoffs=(1, 10)):
    return {
        "limit": limit,
        "cutoffs": list(cutoffs),
        "variants": list(variants),
        "rerank": rerank,
    }


@contextmanager
def judged():
    from scripts.private_evaluation import reranking

    judge = Judge()
    with patch.object(reranking, "load", return_value=judge) as loading:
        judge.loading = loading
        yield judge


async def reranked(pair, *asked, settings=None):
    """Run it, and return the queries, both comparisons and the model's inputs."""
    captured = {}
    chosen = settings or params()
    chosen = chosen | {"rerank": chosen["rerank"] | MEASURED}
    from scripts.private_evaluation import ranking

    original = ranking.write_new

    def keep(path, data):
        captured[path.name] = json.loads(data)
        original(path, data)

    with judged() as judge, patch.object(ranking, "write_new", keep):
        saved, _, comparisons = await experiment(pair, *asked, params=chosen)
    return saved, comparisons, captured["reranking.json"], judge


def numbers(rows):
    return [int(row["id"][:8], 16) for row in rows]


def graded(n, similarity, grade, **changes):
    return leaf(n, similarity, f"reed grade{grade}", **changes)


async def test_the_model_decides_the_order(source, pool):  # noqa: F811
    await plant(pool, graded(1, 0.9, 1), graded(2, 0.8, 2), graded(3, 0.7, 3))
    saved, _, _, judge = await reranked(source, dict(ASK, targets=[key(3)]))
    data = saved["one"]["evidence"]
    assert numbers(data["results"]["control"]) == [1, 2, 3]
    assert numbers(data["results"]["reranked"]) == [3, 2, 1]
    assert [r["score"] for r in data["results"]["reranked"]] == [3, 2, 1]
    assert data["scores"]["control"]["rank"] == 3
    assert data["scores"]["reranked"]["rank"] == 1
    assert judge.asked == [("delta", ["reed grade1", "reed grade2", "reed grade3"])]
    assert numbers(data["reranking"]["read"]) == [1, 2, 3]


async def test_equal_scores_keep_the_starting_order(source, pool):  # noqa: F811
    rows = [(3, 0.9, 5), (1, 0.8, 5), (2, 0.7, 5), (4, 0.6, 6)]
    await plant(pool, *[graded(*row) for row in rows])
    saved, _, _, _ = await reranked(source)
    assert numbers(saved["one"]["evidence"]["results"]["reranked"]) == [4, 3, 1, 2]


async def test_results_below_the_depth_keep_their_places(source, pool):  # noqa: F811
    await plant(pool, *[graded(n, 1 - n / 20, n) for n in range(1, 6)])
    saved, _, _, judge = await reranked(source, settings=params(RERANK | {"depth": 3}))
    data = saved["one"]["evidence"]
    assert numbers(data["results"]["reranked"]) == [3, 2, 1, 4, 5]
    assert [r["score"] for r in data["results"]["reranked"]] == [3, 2, 1, None, None]
    assert len(judge.asked[0][1]) == 3
    assert len(data["reranking"]["read"]) == 3


async def test_it_starts_from_the_named_variant(source, pool):  # noqa: F811
    """The variant alone leaves out the document that only a deeper search finds."""
    await plant(
        pool, graded(1, 0.9, 1), graded(2, 0.8, 2), leaf(3, 0.1, "delta grade9"), graded(4, 0.7, 4)
    )
    narrow = {"name": "narrow", "keyword_weight": 0.1, "arm_depth": 2}
    saved, _, record, _ = await reranked(
        source, settings=params(RERANK | {"start": "narrow", "depth": 2}, variants=[narrow])
    )
    results = saved["one"]["evidence"]["results"]
    assert set(results) == {"control", "narrow", "reranked"}
    assert numbers(results["control"])[:2] != numbers(results["narrow"])[:2]
    first = numbers(results["narrow"])
    grades = {1: 1, 2: 2, 3: 9, 4: 4}
    assert numbers(results["reranked"]) == sorted(first[:2], key=lambda n: -grades[n]) + first[2:]
    assert numbers(results["reranked"]) != first
    assert record["settings"]["start"] == "narrow"


async def test_a_replaced_document_stays_below_every_current_one(source, pool):  # noqa: F811
    await plant(
        pool,
        graded(1, 0.9, 1),
        graded(2, 0.8, 2),
        graded(3, 0.7, 8, state="archived"),
        graded(4, 0.6, 9, state="archived"),
    )
    saved, _, _, _ = await reranked(source)
    assert numbers(saved["one"]["evidence"]["results"]["reranked"]) == [2, 1, 4, 3]


@pytest.mark.parametrize("choice", ["passage", "title-and-passage"])
async def test_what_the_model_reads(source, pool, choice):  # noqa: F811
    await plant(
        pool,
        graded(1, 0.9, 1, title="Fen", tags=["wet"]),
        # Neither has a passage the search could match, so only the title and tags are left.
        graded(2, 0, 5, title="Delta", vectors=[None]),
        graded(3, 0, 6, title="Moss", tags=["delta", "peat"], vectors=[None]),
    )
    saved, _, _, judge = await reranked(source, settings=params(RERANK | {"text": choice}))
    data = saved["one"]["evidence"]
    order = numbers(data["results"]["control"])
    assert sorted(order) == [1, 2, 3]
    texts = dict(zip(order, judge.asked[0][1], strict=True))
    passage = "reed grade1"
    assert texts == {
        1: passage if choice == "passage" else f"Fen\n{passage}",
        2: "Delta",
        3: "Moss\ndelta, peat",
    }
    read = {int(r["id"][:8], 16): r for r in data["reranking"]["read"]}
    assert {n: r["from"] for n, r in read.items()} == {1: "passage", 2: "title", 3: "title"}
    assert {n: r["tokens"] for n, r in read.items()} == {n: len(t) for n, t in texts.items()}
    # The stand-in accepts five tokens and counts one for each character.
    assert {n: r["trimmed"] for n, r in read.items()} == {1: True, 2: False, 3: True}


async def test_a_match_on_a_stored_title_vector_is_read_as_a_title(source, pool):  # noqa: F811
    await plant(pool, graded(1, 0, 5, title="Bog", vectors=[None]))
    await execute(
        pool,
        """INSERT INTO document_surface(document_id,matchable,orienting,embedding,
        authored_embedding,doc_type,lifecycle_status)
        VALUES (%s,'Bog','',%s,true,'document','active')""",
        key(1),
        str([1.0] + [0.0] * 767),
    )
    saved, _, _, judge = await reranked(source)
    assert judge.asked == [("delta", ["Bog"])]
    assert saved["one"]["evidence"]["reranking"]["read"][0]["from"] == "title"


async def test_a_search_with_no_results_asks_the_model_nothing(source, pool):  # noqa: F811
    await plant(pool, graded(1, 0.9, 1, vectors=[None]))
    saved, _, _, judge = await reranked(source)
    data = saved["one"]["evidence"]
    assert data["results"] == {"control": [], "reranked": []}
    assert judge.asked == [("delta", [])]


async def test_both_starting_orders_are_compared_by_query_type(source, pool):  # noqa: F811
    await plant(
        pool,
        graded(1, 0.9, 1),
        graded(2, 0.8, 2),
        graded(3, 0.7, 3, abstract="delta"),
    )
    plain = {"name": "plain", "abstract_boost": False}
    saved, against_control, record, _ = await reranked(
        source,
        dict(ASK, id="last", type="exact", targets=[key(3)]),
        dict(ASK, id="first", type="topic", targets=[key(1)]),
        settings=params(RERANK | {"start": "plain"}, variants=[plain]),
    )
    results = saved["last"]["evidence"]["results"]
    assert numbers(results["control"]) == [3, 1, 2]
    assert numbers(results["plain"]) == [1, 2, 3]
    assert numbers(results["reranked"]) == [3, 2, 1]
    against_start = record["comparisons"]

    def change(table, kind, metric="rr"):
        return table[kind]["reranked"][metric]["difference"]

    assert set(against_control["exact"]) == {"plain", "reranked"}
    assert set(against_start["exact"]) == {"reranked"}
    assert change(against_control, "exact") == 0
    assert change(against_start, "exact") == pytest.approx(1 - 1 / 3)
    assert change(against_control, "topic") == pytest.approx(1 / 3 - 1 / 2)
    assert change(against_start, "topic") == pytest.approx(1 / 3 - 1)
    assert against_start["exact"]["reranked"]["success@1"]["gains"] == ["last"]


async def test_recency_is_judged_after_reordering(source, pool):  # noqa: F811
    await plant(
        pool,
        graded(1, 0.9, 1, date="2020-01-01"),
        graded(2, 0.8, 2, date="2021-01-01"),
    )
    group = [key(1), key(2)]
    saved, _, record, _ = await reranked(source, dict(ASK, targets=group, newest_first=group))
    recency = saved["one"]["evidence"]["recency"]
    assert (recency["control"]["newest_rank"], recency["reranked"]["newest_rank"]) == (2, 1)
    assert record["comparisons"]["topic"]["reranked"]["newest_rr"]["difference"] == 0.5


async def test_time_and_memory_are_recorded(source, pool):  # noqa: F811
    from scripts.private_evaluation import ranking, reranking

    await plant(pool, graded(1, 0.9, 1))
    # A clock that moves one more second at each reading, and memory that only grows.
    readings = iter([0, 1, 3, 6])
    with (
        patch.object(ranking, "perf_counter", lambda: next(readings)),
        patch.object(reranking, "peak_mib", side_effect=[100, 900]),
    ):
        saved, _, record, judge = await reranked(source)
    timed = saved["one"]["evidence"]["reranking"]
    assert (timed["search_seconds"], timed["seconds"]) == (1, 3)
    assert record["peak_memory_mib"] == {"before_loading": 100, "whole_run": 900}
    assert record["token_limit"] == Judge.token_limit
    assert record["settings"] == RERANK | MEASURED
    judge.loading.assert_called_once_with(Model(**PINNED))


def test_peak_memory_is_in_mebibytes():
    from scripts.private_evaluation import reranking

    assert reranking.peak_mib() > 10
    with patch.object(reranking, "_self_rss_bytes", return_value=3 * 2**20):
        assert reranking.peak_mib() == 3


async def test_the_model_loads_before_the_vault_is_copied(source, pool):  # noqa: F811
    from scripts.private_evaluation import ranking, reranking

    with (
        patch.object(reranking, "load", side_effect=OSError("no such model")),
        patch.object(ranking, "copy_population") as copying,
        pytest.raises(OSError, match="no such model"),
    ):
        await experiment(source, params=params(RERANK | MEASURED))
    copying.assert_not_called()


async def test_without_reranking_nothing_is_added(source, pool):  # noqa: F811
    from scripts.private_evaluation import ranking, reranking

    await plant(pool, graded(1, 0.9, 1), graded(2, 0.8, 2))
    names = []
    original = ranking.write_new

    def keep(path, data):
        names.append(path.name)
        original(path, data)

    plain = {"limit": 10, "cutoffs": [1, 10], "variants": [PLAIN]}
    with patch.object(reranking, "load") as loading, patch.object(ranking, "write_new", keep):
        saved, rankings, comparisons = await experiment(source, params=plain)
    loading.assert_not_called()
    assert names == ["rankings.json", "comparisons.json"]
    assert set(rankings) == {"copy", "variants"}
    assert set(saved["one"]["evidence"]) == {"results", "scores"}
    assert set(saved["one"]["evidence"]["results"]) == {"control", "plain"}
    assert set(comparisons["topic"]) == {"plain"}


WIDE = {"name": "wide", "pool": 60}
BAD = [
    None,
    [],
    {},
    {k: v for k, v in RERANK.items() if k != "depth"},
    RERANK | {"other": 1},
    RERANK | {"start": "absent"},
    RERANK | {"start": "reranked"},
    RERANK | {"start": ["control"]},
    RERANK | {"model": None},
    RERANK | {"model": {"name": NAME}},
    RERANK | {"model": PINNED | {"revision": "main"}},
    RERANK | {"model": PINNED | {"name": "cross-encoder/other"}},
    RERANK | {"model": PINNED | {"name": [NAME]}},
    RERANK | {"model": PINNED | {"extra": 1}},
    RERANK | {"depth": 1},
    RERANK | {"depth": 11},
    RERANK | {"depth": 5.0},
    RERANK | {"depth": True},
    RERANK | {"text": "abstract"},
    RERANK | {"text": ["passage"]},
    RERANK | {"measured_peak_mib": 0},
    RERANK | {"measured_peak_mib": 1.5},
    RERANK | {"measured_peak_mib": True},
    RERANK | {"measured_peak_mib": None},
]


async def test_bad_settings_are_refused_before_anything_opens(source):  # noqa: F811
    from scripts.private_evaluation.ranking import validate

    good = params(variants=[WIDE])
    some = {"population": [key(1)]}
    validate(options(source, good, **some), [ASK])
    cases = [(good | {"rerank": value}, some) for value in BAD]
    # A whole vault needs a memory figure from an earlier run.
    cases.append((good, {"population": "all"}))
    # The arm's own name is taken, and only reranking makes an empty list useful.
    cases.append((good | {"variants": [WIDE | {"name": "reranked"}]}, some))
    cases.append(({k: v for k, v in params().items() if k != "rerank"}, some))
    with (
        patch.object(storage, "open_source") as opening,
        patch.object(storage, "disposable_server") as starting,
    ):
        for bad, chosen in cases:
            with pytest.raises(Refused) as exc:
                await _evaluate(Path("/x"), options(source, bad, **chosen), [ASK], None)
            assert exc.value.reason is Reason.EXPERIMENT_INPUT, bad
        opening.assert_not_called()
        starting.assert_not_called()


def test_the_ends_of_each_range_are_accepted(source):  # noqa: F811
    from scripts.private_evaluation.ranking import validate

    some = {"population": [key(1)]}
    for depth in (2, 10):
        validate(options(source, params(RERANK | {"depth": depth}), **some), [ASK])
    measured = params(RERANK | {"measured_peak_mib": 1})
    validate(options(source, measured, population="all"), [ASK])


def test_the_model_loads_pinned_and_only_from_the_cache():
    from scripts.private_evaluation import reranking

    assert reranking.MODELS == {NAME: REVISION}
    scored, counted = [], []
    with patch("sentence_transformers.CrossEncoder") as made:
        made.return_value = SimpleNamespace(
            max_seq_length=9,
            predict=lambda pairs, **k: scored.extend(pairs) or [0.0],
            tokenizer=lambda *pair, **k: counted.append(pair) or {"input_ids": [0]},
        )
        model = reranking.load(Model(**PINNED))
        assert model.token_limit == 9
        # Loading runs the model once, so the first query is not the slow one.
        assert len(scored) == 1
        model.score("asked", ["read"])
    # The model was trained on the query first.
    assert scored[1:] == counted[1:] == [("asked", "read")]
    [call] = made.call_args_list
    assert call.args == (NAME,)
    assert call.kwargs == {
        "revision": REVISION,
        "device": "cpu",
        "local_files_only": True,
        "trust_remote_code": False,
        "model_kwargs": {"use_kernels": False},
    }


@pytest.fixture(scope="module")
def tiny(tmp_path_factory):
    """An untrained model of the pinned kind that accepts sixteen tokens."""
    import torch
    from tokenizers import Tokenizer, models, pre_tokenizers, processors
    from transformers import (
        ModernBertConfig,
        ModernBertForSequenceClassification,
        PreTrainedTokenizerFast,
    )

    words = ["[PAD]", "[UNK]", "[CLS]", "[SEP]", *(f"w{i}" for i in range(60))]
    tokenizer = Tokenizer(
        models.WordLevel({word: i for i, word in enumerate(words)}, unk_token="[UNK]")  # noqa: S106
    )
    tokenizer.pre_tokenizer = pre_tokenizers.Whitespace()
    tokenizer.post_processor = processors.TemplateProcessing(
        single="[CLS] $A [SEP]",
        pair="[CLS] $A [SEP] $B [SEP]",
        special_tokens=[("[CLS]", 2), ("[SEP]", 3)],
    )
    folder = tmp_path_factory.mktemp("tiny")
    PreTrainedTokenizerFast(
        tokenizer_object=tokenizer,
        model_max_length=16,
        pad_token="[PAD]",  # noqa: S106
        unk_token="[UNK]",  # noqa: S106
        cls_token="[CLS]",  # noqa: S106
        sep_token="[SEP]",  # noqa: S106
        model_input_names=["input_ids", "attention_mask"],
    ).save_pretrained(folder)
    torch.manual_seed(1)
    ModernBertForSequenceClassification(
        ModernBertConfig(
            vocab_size=len(words),
            hidden_size=16,
            intermediate_size=32,
            num_hidden_layers=2,
            num_attention_heads=2,
            max_position_embeddings=64,
            num_labels=1,
            pad_token_id=0,
            cls_token_id=2,
            sep_token_id=3,
            bos_token_id=2,
            eos_token_id=3,
        )
    ).save_pretrained(folder)
    from scripts.private_evaluation import reranking

    return reranking.load(Model(str(folder), "none"))


def test_overlong_text_is_cut_at_its_end_and_still_scored(tiny):
    assert tiny.token_limit == 16
    long = [f"w{i}" for i in range(40)]
    # Three special tokens and one for the query leave twelve for the text.
    late, early = [*long], [*long]
    late[12], early[11] = "w50", "w50"
    texts = [" ".join(t) for t in (long, long[:12], late, early, long[:3])]
    scored = tiny.score("w59", texts)
    values = [value for value, _ in scored]
    assert [tokens for _, tokens in scored] == [44, 16, 44, 44, 7]
    assert all(math.isfinite(v) for v in values)
    assert values[0] == values[1] == values[2]
    assert values[3] != values[0]


def test_each_text_is_scored_as_if_alone(tiny):
    texts = ["w1 w2 w3", "w4", "w5 w6 w7 w8 w9 w10"]
    assert tiny.score("w0", texts) == [tiny.score("w0", [text])[0] for text in texts]
    assert tiny.score("w0", []) == []


@requires_real_models
def test_the_pinned_model_prefers_the_relevant_passage(monkeypatch):
    from scripts.private_evaluation import reranking

    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    query = "Which plants were counted in the autumn pond survey?"
    with real_model_lock():
        model = reranking.load(Model(**PINNED))
        (right, _), (wrong, _), (_, tokens) = model.score(
            query,
            [
                "The autumn pond survey counted reeds and marsh marigolds.",
                "The invoice was paid by bank transfer.",
                "reed " * 9000,
            ],
        )
    assert model.token_limit == 7999
    assert right > wrong
    assert tokens > model.token_limit


def test_the_guides_example_is_accepted(source):  # noqa: F811
    from scripts.private_evaluation.ranking import validate

    guide = (ROOT / "docs/process/private-evaluation.md").read_text()
    section = guide[guide.index("## 13.") :]
    [example] = [json.loads(b) for b in re.findall(r"```json\n(.*?)```", section, re.DOTALL)]
    validate(options(source, example, population=[key(1)]), [ASK])


@pytest.mark.parametrize("guide", ["private-evaluation.md", "hosted-evaluation.md"])
def test_the_guides_download_the_pinned_model(guide):
    text = (ROOT / "docs/process" / guide).read_text()
    fetched = re.findall(r"snapshot_download\('([^']+)', revision='([^']+)'", text)
    assert fetched == [(NAME, REVISION)]


async def test_a_run_quotes_nothing_from_the_vault(source, pool):  # noqa: F811
    made, _ = source
    await plant(
        pool,
        leaf(1, 0.8, "zz-body-fern", title="zz-title-moss", abstract="zz-abstract-peat"),
        # Reached by its tag alone.
        leaf(2, 0, "zz-body-sedge", title="zz-title-bog", tags=["delta", "zz-tag"], vectors=[None]),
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
                parameters=params(RERANK | MEASURED | {"text": "title-and-passage"}),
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
                    "from scripts.private_evaluation import baseline, reranking; "
                    "from tests.sage.test_reranking import East, Judge; "
                    "baseline.make_provider=lambda model: East(); "
                    "reranking.load=lambda model: Judge(); "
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
        saved = {path.name: path.read_text() for path in folder.glob("*.json*") if path.is_file()}
        assert {"queries.jsonl", "comparisons.json", "reranking.json"} <= set(saved)
        read = json.loads(saved["queries.jsonl"])["evidence"]["reranking"]["read"]
        assert {r["from"] for r in read} == {"passage", "title"}
        for name, text in saved.items():
            assert "zz-" not in text, name

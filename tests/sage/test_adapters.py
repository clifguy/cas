"""SAGE adapter tests (TEST-SAGE-AD-001 through AD-207).

Production adapter tests for nomic-embed-text EmbeddingProvider, Qwen3
AbstractionProvider (with lazy loading), and Markdown source adapter
provenance. Embedding tests require nomic-embed-text (~270MB download on
first run). Abstraction tests require mlx-lm and the weights of the model
``sage/config.yaml`` ships (several GB on first run); they form the opt-in
real-model tier, skipped unless ``SAGE_TEST_REAL_MODELS=1`` (see
``tests/helpers/real_models.py``), which keeps the default run fast and
light. Markdown adapter tests have no external dependencies. Content-store
adapter tests live in tests/sage/test_content_store_postgres.py for the
Postgres binding and tests/sage/test_stub_content_store.py for the in-memory
double.

Tests are organized in implementation dependency order: embedding provider
first, then abstraction provider, then markdown adapter.
"""

import math
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path

import pytest

from sage.adapters.abstraction_qwen3 import Qwen3AbstractionProvider
from sage.config import load_sage_core_config
from tests.helpers.adapter_scratch_fixtures import (
    decoy_potx_package,
    fail_zip_writes,
    retype_docx_main_part,
)
from tests.helpers.real_models import (
    REAL_MODELS_SKIP_REASON,
    loaded_provider,
    real_model_lock,
    real_models_enabled,
    release_provider,
)

# ── Skip if dependencies unavailable ────────────────────────────────

try:
    from sage.adapters.embedding_nomic import NomicEmbeddingProvider

    _HAS_EMBEDDING = True
except ImportError, RuntimeError:
    _HAS_EMBEDDING = False


def _mlx_lm_loads() -> bool:
    """Whether mlx-lm imports -- a missing runtime dependency, not just a
    missing module, has to read as unavailable."""
    try:
        import mlx_lm  # noqa: F401
    except ImportError, RuntimeError:
        return False
    return True


# Importing mlx-lm takes seconds, and only the opt-in real-model tier uses it, so
# the probe runs only when that tier is enabled.
_HAS_QWEN3 = real_models_enabled() and _mlx_lm_loads()


requires_embedding = pytest.mark.skipif(
    not _HAS_EMBEDDING, reason="sentence-transformers or nomic model not available"
)
# Skips on its own, naming whichever reason holds: the tier is not enabled, or it
# is and mlx-lm is unavailable.
requires_qwen3 = pytest.mark.skipif(
    not _HAS_QWEN3,
    reason=(
        (
            "Qwen3 abstraction tests require mlx-lm (Apple Silicon only); "
            "skipped on Linux CI runners by design"
        )
        if real_models_enabled()
        else REAL_MODELS_SKIP_REASON
    ),
)


# ── Fixtures ────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def embedding_provider():
    """Module-scoped embedding provider (model loads once for all tests)."""
    if not _HAS_EMBEDDING:
        pytest.skip("sentence-transformers or nomic model not available")
    return NomicEmbeddingProvider()


# ══════════════════════════════════════════════════════════════════════
# 1. nomic-embed-text EmbeddingProvider
# ══════════════════════════════════════════════════════════════════════


@requires_embedding
class TestNomicEmbeddingProvider:
    """Tests AD-001 through AD-008."""

    async def test_ad_001_embedding_dimension_is_768(self, embedding_provider):
        """AD-001: nomic-embed-text produces 768-dimensional vectors."""
        result = await embedding_provider.embed(
            ["The report claims a novel method for data synchronization."]
        )
        assert len(result) == 1
        assert len(result[0]) == 768
        assert all(isinstance(x, float) for x in result[0])

    async def test_ad_002_batch_preserves_order(self, embedding_provider):
        """AD-002: N input texts produce N output vectors in order."""
        texts = ["alpha", "beta", "gamma"]
        result = await embedding_provider.embed(texts)
        assert len(result) == 3
        for vec in result:
            assert len(vec) == 768

        # Verify order: re-embed individually and compare
        for i, text in enumerate(texts):
            single = await embedding_provider.embed([text])
            # Should match the corresponding batch vector
            diff = sum((a - b) ** 2 for a, b in zip(result[i], single[0]))
            assert diff < 1e-6, f"Batch vector {i} does not match single embed"

    async def test_ad_003_deterministic_embeddings(self, embedding_provider):
        """AD-003: Same text produces identical embeddings."""
        text = ["reproducibility test"]
        result1 = await embedding_provider.embed(text)
        result2 = await embedding_provider.embed(text)

        diff = sum((a - b) ** 2 for a, b in zip(result1[0], result2[0]))
        assert diff < 1e-6

    async def test_ad_004_l2_normalized(self, embedding_provider):
        """AD-004: Output vectors are L2-normalized (norm ~= 1.0)."""
        texts = [
            "Short text.",
            "A significantly longer passage with multiple sentences about "
            "various topics including report law, data management, and "
            "retrieval systems.",
        ]
        result = await embedding_provider.embed(texts)

        for vec in result:
            norm = math.sqrt(sum(x * x for x in vec))
            assert abs(norm - 1.0) < 1e-4, f"L2 norm = {norm}, expected ~1.0"

    async def test_ad_005_semantic_similarity(self, embedding_provider):
        """AD-005: Similar texts have higher cosine similarity than dissimilar texts."""
        texts = [
            "The document describes a method for synchronizing health records.",
            "A technique for keeping medical data in sync across systems.",
            "The basketball team scored 47 points in the first half.",
        ]
        vecs = await embedding_provider.embed(texts)

        sim_ab = _cosine_sim(vecs[0], vecs[1])
        sim_ac = _cosine_sim(vecs[0], vecs[2])
        sim_bc = _cosine_sim(vecs[1], vecs[2])

        assert sim_ab > sim_ac, f"sim(A,B)={sim_ab:.4f} should > sim(A,C)={sim_ac:.4f}"
        assert sim_ab > sim_bc, f"sim(A,B)={sim_ab:.4f} should > sim(B,C)={sim_bc:.4f}"

    async def test_ad_006_empty_input(self, embedding_provider):
        """AD-006: embed([]) returns [] immediately."""
        result = await embedding_provider.embed([])
        assert result == []

    async def test_ad_007_single_input(self, embedding_provider):
        """AD-007: A batch of one text works correctly."""
        result = await embedding_provider.embed(["single input"])
        assert len(result) == 1
        assert len(result[0]) == 768
        norm = math.sqrt(sum(x * x for x in result[0]))
        assert abs(norm - 1.0) < 1e-4

    def test_declared_input_bound_is_the_bound_the_model_applies(self, embedding_provider):
        """The bound chunking reads is the one inference truncates at.

        Two literals that happened to agree would pass a test comparing the
        declared bound with 2048; comparing it with the model's own setting is
        what makes a change to either one visible.
        """
        assert embedding_provider.max_input_tokens == embedding_provider._model.max_seq_length

    def test_token_count_is_the_tokenizer_count(self, embedding_provider):
        """Special tokens are counted, because they occupy the same window."""
        tokenizer = embedding_provider._model.tokenizer
        for text in ["", "alpha", "PostgreSQL 17 migration > Original: cutover.log", "漢字 🙂"]:
            expected = len(tokenizer(text)["input_ids"])
            assert embedding_provider.count_tokens(text) == expected
        assert embedding_provider.count_tokens("") > 0

    def test_token_count_never_exceeds_bytes_plus_special_tokens(self, embedding_provider):
        """The byte pre-check that skips counting rests on this bound."""
        samples = [
            "plain ascii prose with punctuation, numbers 12345 and symbols #!@",
            "漢字かなカナ混じり文と絵文字🙂🙃🚀",
            "def f(x):\n    return {k: v for k, v in x.items()}\n",
            "\n\n\n   \t  \n",
            "a" * 3000,
            "é" * 500 + "ß" * 500,
        ]
        for text in samples:
            assert embedding_provider.count_tokens(text) <= len(text.encode("utf-8")) + 2

    def test_ad_008_init_fails_on_bad_model(self, monkeypatch):
        """AD-008: Provider init fails fast if model unavailable.

        The unavailable model is given a pin, so the refusal comes from the
        model lookup itself rather than from the missing pin, which
        test_embedding_nomic_pins covers separately.
        """
        from sage.adapters.embedding_nomic import MODEL_REVISIONS, NOMIC_MODEL_NAME

        monkeypatch.setitem(
            MODEL_REVISIONS, "nonexistent-model-xyz", MODEL_REVISIONS[NOMIC_MODEL_NAME]
        )
        with pytest.raises(RuntimeError, match="nonexistent-model-xyz") as error:
            NomicEmbeddingProvider(model_name="nonexistent-model-xyz")
        assert isinstance(error.value.__cause__, OSError)


async def test_stub_content_store_reports_zero_retained_versions():
    """StubContentStore has no on-disk versioning, so count_retained_versions is 0.

    The substrate-agnostic contract: callers routing through the ContentStore
    interface receive a well-formed integer without special-casing the stub.
    """
    from sage.adapters.stubs import StubContentStore

    store = StubContentStore()
    assert await store.count_retained_versions() == 0


async def test_stub_content_store_counts_both_of_its_surfaces():
    """The stub honours the port's row count: passages plus document-level rows.

    The stub keeps its two surfaces in two dicts, and counting only the passages
    reports a store smaller than the one it serves -- which is what the port's
    live-row figure is divided into elsewhere. The second document carries a
    document-level row and no passages, so a count that walks the passage dict
    alone reads 2 against the 4 asserted here.
    """
    from sage.adapters.interfaces import Chunk, DocumentSurface
    from sage.adapters.stubs import StubContentStore

    store = StubContentStore()
    await store.index_chunks(
        "d1",
        [
            Chunk(document_id="d1", heading_path="H", content="a", embedding=[0.0], chunk_index=0),
            Chunk(document_id="d1", heading_path="H", content="b", embedding=[0.0], chunk_index=1),
        ],
    )
    for doc_id in ("d1", "d2"):
        await store.upsert_document_surface(
            DocumentSurface(document_id=doc_id, matchable="Title", orienting="abstract")
        )
    assert await store.count_rows() == 4


async def test_stub_content_store_reports_zero_small_fragments():
    """StubContentStore has no on-disk fragments, so count_small_fragments is 0.

    Same substrate-agnostic contract as the retained-version measure.
    """
    from sage.adapters.stubs import StubContentStore

    store = StubContentStore()
    assert await store.count_small_fragments() == 0


# ── Helpers ─────────────────────────────────────────────────────────


def _cosine_sim(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(x * x for x in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


# ══════════════════════════════════════════════════════════════════════
# 3. Qwen3 AbstractionProvider
# ══════════════════════════════════════════════════════════════════════

_PROJECT_ROOT = Path(__file__).resolve().parents[2]


def committed_qwen3_model_id() -> str:
    """The abstraction model the stack config ships, through the validated loader.

    Read lazily so a config problem surfaces in the real-model tier rather
    than failing this whole module at collection, and checked to be an MLX
    model so a committed switch to a hosted provider cannot hand its model id
    to MLX.
    """
    config = load_sage_core_config(_PROJECT_ROOT / "sage" / "config.yaml")
    if config.abstraction.provider != "local-mlx":
        raise RuntimeError(
            f"stack abstraction provider is {config.abstraction.provider!r}, not "
            "'local-mlx'; the committed model id is not an MLX model"
        )
    if not config.abstraction.model:
        raise RuntimeError("stack config declares no abstraction.model")
    return config.abstraction.model


def committed_qwen3_revision() -> str | None:
    """The repository commit the stack config pins its abstraction model to."""
    return load_sage_core_config(_PROJECT_ROOT / "sage" / "config.yaml").abstraction.revision


def _assert_released(provider: Qwen3AbstractionProvider) -> None:
    """Fail the class at teardown if its provider still holds model state."""
    assert provider._model is None, "provider still holds a model after release"
    assert provider._tokenizer is None, "provider still holds a tokenizer after release"
    assert provider._executor is None, "provider still holds its executor after release"


SAMPLE_TEXT = (
    "The document describes a method for synchronizing patient health records "
    "across distributed clinical systems using a conflict-free replicated data "
    "type (CRDT). The approach ensures eventual consistency while preserving "
    "the causal ordering of clinical events. The system handles concurrent "
    "updates from multiple hospital sites without requiring a central "
    "coordinator, reducing single points of failure in the health information "
    "exchange infrastructure."
)


@pytest.fixture(scope="class")
def qwen3_provider() -> Iterator[Qwen3AbstractionProvider]:
    """Class-scoped abstraction provider. With lazy loading, construction is
    cheap (no model allocated); the first generate_abstract() call loads the
    model. Held under the machine-wide real-model lock, and unloaded when the
    class finishes so the weights do not stay resident for the rest of the
    run; the teardown asserts the release actually happened."""
    if not _HAS_QWEN3:
        pytest.skip("mlx-lm or Qwen3 model not available")
    with loaded_provider(
        lambda: Qwen3AbstractionProvider(
            model_id=committed_qwen3_model_id(), revision=committed_qwen3_revision()
        )
    ) as provider:
        yield provider
    _assert_released(provider)


@pytest.fixture(scope="class")
def qwen3_provider_factory() -> Iterator[Callable[..., Awaitable[Qwen3AbstractionProvider]]]:
    """Builds providers on demand for the lazy-loading tests, under the same
    lock. Only one provider is ever loaded at a time: building a new one first
    unloads the earlier ones, and every provider built is unloaded again when
    the class finishes, which the teardown asserts."""
    if not _HAS_QWEN3:
        pytest.skip("mlx-lm or Qwen3 model not available")
    created: list[Qwen3AbstractionProvider] = []

    async def make(model_id: str | None = None) -> Qwen3AbstractionProvider:
        for earlier in created:
            await earlier.unload()
        provider = Qwen3AbstractionProvider(
            model_id=committed_qwen3_model_id() if model_id is None else model_id,
            revision=committed_qwen3_revision() if model_id is None else None,
        )
        created.append(provider)
        return provider

    with real_model_lock():
        try:
            yield make
        finally:
            for provider in created:
                release_provider(provider)
    for provider in created:
        _assert_released(provider)


@requires_qwen3
class TestQwen3AbstractionProvider:
    """Tests AD-026 through AD-033."""

    def test_ad_026_init_defers_loading(self):
        """AD-026: Provider constructor succeeds without loading model."""
        provider = Qwen3AbstractionProvider(model_id=committed_qwen3_model_id())
        assert provider._model is None
        assert provider._tokenizer is None

    def test_ad_026_bad_model_succeeds_at_init(self):
        """AD-026: Bad model ID succeeds at construction (lazy loading)."""
        provider = Qwen3AbstractionProvider(model_id="nonexistent-model-xyz")
        # Construction succeeds; failure deferred to first use
        assert provider._model is None

    async def test_ad_026_bad_model_fails_on_first_call(self):
        """AD-026: Bad model ID raises RuntimeError on first generate_abstract().

        A revision is supplied so the failure is the model lookup itself, not
        the missing-revision refusal that test_abstraction_qwen3_revision_pin
        covers.
        """
        provider = Qwen3AbstractionProvider(model_id="nonexistent-model-xyz", revision="0" * 40)
        with pytest.raises(RuntimeError, match="nonexistent-model-xyz"):
            await provider.generate_abstract("Test text.", 200, None)

    async def test_ad_027_non_empty_output(self, qwen3_provider):
        """AD-027: Generated abstract is a non-empty string."""
        result = await qwen3_provider.generate_abstract(SAMPLE_TEXT, 200, None)
        assert isinstance(result, str)
        assert len(result.strip()) > 0
        assert result == result.strip()  # No leading/trailing whitespace

    async def test_ad_028_max_tokens_bound(self, qwen3_provider):
        """AD-028: Output respects max_tokens upper bound."""
        # Use a longer input to encourage full-length generation
        long_text = SAMPLE_TEXT * 5
        result = await qwen3_provider.generate_abstract(long_text, 100, None)

        # Tokenize the result using the model's tokenizer
        tokens = qwen3_provider._tokenizer.encode(result)
        assert len(tokens) <= 100, f"Abstract has {len(tokens)} tokens, expected at most 100"

    async def test_ad_029_deterministic(self, qwen3_provider):
        """AD-029: Same input produces identical output."""
        r1 = await qwen3_provider.generate_abstract(SAMPLE_TEXT, 200, None)
        r2 = await qwen3_provider.generate_abstract(SAMPLE_TEXT, 200, None)
        assert r1 == r2

    async def test_ad_030_short_input(self, qwen3_provider):
        """AD-030: Short input produces a valid abstract."""
        result = await qwen3_provider.generate_abstract(
            "Brief note about record linkage.", 200, None
        )
        assert isinstance(result, str)
        assert len(result.strip()) > 0

    async def test_ad_031_long_input(self, qwen3_provider):
        """AD-031: Long input does not crash."""
        # 50,000+ characters of repeated technical prose
        very_long_text = SAMPLE_TEXT * 200
        assert len(very_long_text) > 50_000

        result = await qwen3_provider.generate_abstract(very_long_text, 200, None)
        assert isinstance(result, str)
        assert len(result.strip()) > 0

    async def test_ad_032_semantic_quality(self, qwen3_provider, embedding_provider):
        """AD-032: Abstract is semantically related to input."""
        abstract = await qwen3_provider.generate_abstract(SAMPLE_TEXT, 200, None)

        # Embed both input and abstract
        vecs = await embedding_provider.embed([SAMPLE_TEXT, abstract])
        similarity = _cosine_sim(vecs[0], vecs[1])

        assert similarity > 0.5, f"cosine_similarity={similarity:.4f}, expected > 0.5"

        # Keyword overlap: at least one key concept appears in the abstract
        key_terms = ["health", "record", "clinical", "CRDT", "synchron"]
        abstract_lower = abstract.lower()
        matches = [t for t in key_terms if t.lower() in abstract_lower]
        assert len(matches) >= 1, f"No key terms found in abstract. Terms checked: {key_terms}"

    async def test_ad_033_error_propagation(self, qwen3_provider, monkeypatch):
        """AD-033: LLM runtime error propagates as exception."""

        def failing_generate(*args, **kwargs):
            raise RuntimeError("Simulated MLX inference failure")

        monkeypatch.setattr(qwen3_provider, "_generate_fn", failing_generate)

        with pytest.raises(RuntimeError, match="Simulated MLX inference failure"):
            await qwen3_provider.generate_abstract(SAMPLE_TEXT, 200, None)


@requires_qwen3
class TestQwen3LazyLoading:
    """Tests AD-095 through AD-097: lazy model loading behavior."""

    async def test_ad_095_defers_load_to_first_call(self, qwen3_provider_factory):
        """AD-095: Constructor does not load model; first call triggers load."""
        provider = await qwen3_provider_factory()
        assert provider._model is None

        result = await provider.generate_abstract(SAMPLE_TEXT, 200, None)
        assert provider._model is not None
        assert isinstance(result, str)
        assert len(result.strip()) > 0

    async def test_ad_096_second_call_reuses_model(self, qwen3_provider_factory):
        """AD-096: Second generate_abstract() reuses the loaded model."""
        provider = await qwen3_provider_factory()

        await provider.generate_abstract(SAMPLE_TEXT, 200, None)
        model_after_first = provider._model
        assert model_after_first is not None

        await provider.generate_abstract("Different input text.", 200, None)
        assert provider._model is model_after_first  # Same object identity

    async def test_ad_097_load_failure_raises_and_stays_unloaded(self, qwen3_provider_factory):
        """AD-097: Model load failure raises RuntimeError; provider
        remains in unloaded state for potential retry."""
        provider = await qwen3_provider_factory("nonexistent-model-xyz")

        with pytest.raises(RuntimeError, match="nonexistent-model-xyz"):
            await provider.generate_abstract(SAMPLE_TEXT, 200, None)

        assert provider._model is None  # No partial state


# ── Markdown Adapter: Source Provenance ────────────────────────────

import os  # noqa: E402 -- grouped with the markdown-adapter test section below
from datetime import (  # noqa: E402 -- grouped with the markdown-adapter test section below
    datetime,
    timezone,
)
from pathlib import Path  # noqa: E402 -- grouped with the markdown-adapter test section below

from sage.source_adapters.markdown_adapter import (  # noqa: E402 -- grouped with the markdown-adapter test section below
    MarkdownAdapter,
)


class TestMarkdownAdapterProvenance:
    """AD-034: Markdown adapter extracts source_modified_at from file mtime."""

    async def test_ad_034_source_modified_at_in_metadata(self, tmp_path):
        """AD-034: Markdown adapter populates source_modified_at from st_mtime."""
        adapter = MarkdownAdapter()

        test_file = tmp_path / "test_provenance.md"
        test_file.write_text("# Test\n\nContent for provenance test.")

        # Set a known mtime
        known_mtime = datetime(2023, 4, 20, 10, 0, 0, tzinfo=timezone.utc)
        os.utime(test_file, (test_file.stat().st_atime, known_mtime.timestamp()))

        result = await adapter.project(test_file)

        assert "source_modified_at" in result.metadata
        parsed = datetime.fromisoformat(result.metadata["source_modified_at"])
        assert parsed.tzinfo is not None  # timezone-aware
        assert abs((parsed - known_mtime).total_seconds()) < 1.0


class TestMarkdownAdapterCodeBlockSuppression:
    """ATX heading-shaped lines inside code blocks must not extract.

    The regex parser at adapter_version 0.3.0 had no awareness of fenced or
    indented code-block context, so heading-format examples inside them were
    indexed as real headings and corrupted the heading hierarchy.
    """

    async def test_tc1_fenced_heading_not_extracted(self, tmp_path):
        adapter = MarkdownAdapter()
        test_file = tmp_path / "tc1.md"
        test_file.write_text("# Real\n\n```\n## Phantom\n```\n")

        result = await adapter.project(test_file)

        texts = [h.text for h in result.headings]
        assert "Phantom" not in texts
        assert texts == ["Real"]
        assert result.headings[0].level == 1

    async def test_tc2_indented_code_block_heading_not_extracted(self, tmp_path):
        adapter = MarkdownAdapter()
        test_file = tmp_path / "tc2.md"
        test_file.write_text("# Real\n\nbody\n\n    ## Phantom\n")

        result = await adapter.project(test_file)

        texts = [h.text for h in result.headings]
        assert "Phantom" not in texts
        assert texts == ["Real"]

    async def test_tc3_language_tagged_fence_heading_not_extracted(self, tmp_path):
        adapter = MarkdownAdapter()
        test_file = tmp_path / "tc3.md"
        test_file.write_text("# Real\n\n```python\n## Phantom\n```\n")

        result = await adapter.project(test_file)

        texts = [h.text for h in result.headings]
        assert "Phantom" not in texts
        assert texts == ["Real"]

    async def test_tc4_all_six_levels_in_fence_suppressed(self, tmp_path):
        adapter = MarkdownAdapter()
        test_file = tmp_path / "tc4.md"
        test_file.write_text(
            "# Real\n\n```\n# h1\n## h2\n### h3\n#### h4\n##### h5\n###### h6\n```\n"
        )

        result = await adapter.project(test_file)

        assert len(result.headings) == 1
        assert result.headings[0].text == "Real"
        assert result.headings[0].level == 1

    async def test_tc5_hierarchy_intact_across_phantom(self, tmp_path):
        adapter = MarkdownAdapter()
        test_file = tmp_path / "tc5.md"
        test_file.write_text("# A\n\n## B\n\n```\n## Phantom\n```\n\n## C\n")

        result = await adapter.project(test_file)

        by_text = {h.text: h for h in result.headings}
        assert "Phantom" not in by_text
        assert by_text["B"].level == 2
        assert by_text["C"].level == 2
        assert by_text["B"].path == "A > B"
        assert by_text["C"].path == "A > C"

    async def test_tc6_canonical_reproducer_open_questions_resolved(self, tmp_path):
        """Mirrors the example_vault design-note bug where `## Open Questions
        Resolved` inside a fenced block phantom-headed §3.2..§3.5."""
        adapter = MarkdownAdapter()
        test_file = tmp_path / "tc6.md"
        test_file.write_text(
            "# Doc\n\n## 3\n\n### 3.1\n\n```\n## Open Questions Resolved\n```\n\n### 3.2\n"
        )

        result = await adapter.project(test_file)

        by_text = {h.text: h for h in result.headings}
        assert "Open Questions Resolved" not in by_text
        assert by_text["3.2"].path == "Doc > 3 > 3.2"
        assert by_text["3.2"].level == 3


class TestMarkdownAdapterFrontmatterStripping:
    """YAML frontmatter must not extract as headings.

    Without the front_matter_plugin, the CommonMark parser binds the YAML
    body as a paragraph anchored to its closing ``---`` delimiter and
    interprets that delimiter as a setext H2 underline, admitting the raw
    YAML payload as the first H2 in the heading index.
    """

    async def test_tc1_multiline_description_no_yaml_in_headings(self, tmp_path):
        adapter = MarkdownAdapter()
        test_file = tmp_path / "tc1.md"
        test_file.write_text(
            "---\n"
            "name: skill-name\n"
            "description: A multi-line description that\n"
            "  wraps onto a second line via YAML block scalar.\n"
            "---\n"
            "\n"
            "# Real H1\n"
            "\n"
            "## Real H2\n"
        )

        result = await adapter.project(test_file)

        texts = [h.text for h in result.headings]
        assert texts == ["Real H1", "Real H2"]
        assert result.headings[0].level == 1
        assert result.headings[1].level == 2
        assert not any("name:" in t or "description:" in t for t in texts)

    async def test_tc2_single_line_description_no_yaml_in_headings(self, tmp_path):
        adapter = MarkdownAdapter()
        test_file = tmp_path / "tc2.md"
        test_file.write_text(
            "---\nname: skill\ndescription: One-line description.\n---\n\n# Real H1\n"
        )

        result = await adapter.project(test_file)

        texts = [h.text for h in result.headings]
        assert texts == ["Real H1"]
        assert not any("name:" in t or "description:" in t for t in texts)

    async def test_tc3_quoted_multiline_description_with_version(self, tmp_path):
        adapter = MarkdownAdapter()
        test_file = tmp_path / "tc3.md"
        test_file.write_text(
            "---\n"
            'description: "A quoted multi-line\n'
            '  description that wraps."\n'
            "version: 1.2.3\n"
            "---\n"
            "\n"
            "# Real H1\n"
            "\n"
            "## Real H2\n"
        )

        result = await adapter.project(test_file)

        texts = [h.text for h in result.headings]
        assert texts == ["Real H1", "Real H2"]
        assert not any("description:" in t or "version:" in t for t in texts)

    async def test_tc4_no_frontmatter_unchanged(self, tmp_path):
        """Regression guard: documents without frontmatter parse identically
        to adapter_version 0.4.0 behavior."""
        adapter = MarkdownAdapter()
        test_file = tmp_path / "tc4.md"
        test_file.write_text("# H1\n\n## H2\n\nbody\n\n### H3\n")

        result = await adapter.project(test_file)

        texts = [h.text for h in result.headings]
        assert texts == ["H1", "H2", "H3"]
        assert result.headings[0].level == 1
        assert result.headings[1].level == 2
        assert result.headings[2].level == 3

    async def test_tc5a_doc_start_dash_with_blank_is_thematic_break(self, tmp_path):
        """A document opening with ``---`` followed by a blank line and
        no later ``---``/``...`` closer is not a frontmatter opener.
        The plugin's end-marker search fails, the rule aborts, and the
        standard CommonMark thematic-break parser handles the opening
        ``---`` instead."""
        adapter = MarkdownAdapter()
        test_file = tmp_path / "tc5a.md"
        test_file.write_text("---\n\n# H1\n\nbody paragraph with no body-internal `---`.\n")

        result = await adapter.project(test_file)

        texts = [h.text for h in result.headings]
        assert texts == ["H1"]
        assert result.headings[0].level == 1

    async def test_tc5b_body_internal_thematic_break_unaffected(self, tmp_path):
        """A body-internal ``---`` thematic break in a document that does
        not start with ``---`` is never a frontmatter candidate (the
        plugin only fires at line 0). Both H1 and the H2 following the
        thematic break are extracted."""
        adapter = MarkdownAdapter()
        test_file = tmp_path / "tc5b.md"
        test_file.write_text("# H1\n\nbody paragraph.\n\n---\n\n## H2\n")

        result = await adapter.project(test_file)

        texts = [h.text for h in result.headings]
        assert texts == ["H1", "H2"]


class TestMarkdownAdapterADRTier3Extraction:
    """Markdown adapter extracts ``adr_id`` from ``cas-adr-NNN_*`` filenames.

    The cas vault names ADR sources with the lowercase ``cas-adr-NNN_<title>``
    convention. Per CAS-ADR-021, the adapter surfaces this filename-derived
    tier3 fact via ``ProjectionResult.metadata["adapter_tier3_metadata"]``.
    The ingestion service merges it below caller-supplied tier3 (caller wins).
    """

    async def test_adr_filename_emits_adr_id_in_adapter_tier3(self, tmp_path):
        adapter = MarkdownAdapter()
        test_file = tmp_path / "cas-adr-038_Some_Title.md"
        test_file.write_text("# ADR-038: Some Title\n\nBody.\n")

        result = await adapter.project(test_file)

        assert result.metadata.get("adapter_tier3_metadata") == {"adr_id": "038"}

    async def test_non_adr_markdown_emits_no_adapter_tier3(self, tmp_path):
        """Anti-coincidence: only ``cas-adr-NNN_*`` filenames emit tier3."""
        adapter = MarkdownAdapter()

        date_prefixed = tmp_path / "2026-05-27_CAS_Some_Note.md"
        date_prefixed.write_text("# Note\n\nBody.\n")
        result_a = await adapter.project(date_prefixed)
        assert "adapter_tier3_metadata" not in result_a.metadata

        bare_name = tmp_path / "not-an-adr_file.md"
        bare_name.write_text("# Title\n\nBody.\n")
        result_b = await adapter.project(bare_name)
        assert "adapter_tier3_metadata" not in result_b.metadata

    @pytest.mark.parametrize(
        "filename",
        [
            "cas-adr-9_Title.md",  # too few digits
            "cas-adr-9999_Title.md",  # too many digits
            "CAS-ADR-099_Title.md",  # uppercase
            "cas-adr-099.md",  # no trailing title segment
        ],
    )
    async def test_malformed_adr_filenames_emit_no_adapter_tier3(self, tmp_path, filename):
        """The extraction regex rejects shapes that violate the convention.

        The convention is strict: lowercase ``cas-adr-`` prefix, exactly
        three digits, an underscore separator, then a title segment.
        Anything else is not an ADR for extraction purposes — the adapter
        emits no tier3 hint and the ingestion path falls back to the
        caller (or to no tier3 at all).
        """
        adapter = MarkdownAdapter()
        test_file = tmp_path / filename
        test_file.write_text("# Title\n\nBody.\n")

        result = await adapter.project(test_file)

        assert "adapter_tier3_metadata" not in result.metadata


# ── Docx Adapter ────────────────────────────────────────────────────

import hashlib  # noqa: E402 -- grouped with the docx-adapter test section below

try:
    import docx
    from docx.oxml.ns import qn
    from lxml import etree

    _HAS_DOCX = True
except ImportError:
    _HAS_DOCX = False

requires_docx = pytest.mark.skipif(not _HAS_DOCX, reason="python-docx not available")


def _make_docx(tmp_path: Path, filename: str = "test.docx") -> Path:
    """Create a minimal empty .docx and return its path."""
    doc = docx.Document()
    path = tmp_path / filename
    doc.save(str(path))
    return path


def _add_heading_with_style(doc, text: str, style_name: str) -> None:
    """Add a paragraph with the given built-in heading style."""
    doc.add_paragraph(text, style=style_name)


def _add_table(doc, rows: list[list[str]]) -> None:
    """Add a table with the given cell data."""
    table = doc.add_table(rows=len(rows), cols=len(rows[0]))
    for i, row_data in enumerate(rows):
        for j, cell_text in enumerate(row_data):
            table.cell(i, j).text = cell_text


def _inject_numbering(doc, abstract_num_xml: str, num_xml: str) -> None:
    """Inject numbering definitions into the document's numbering part.

    Creates the numbering part if it doesn't exist, then appends the
    provided abstractNum and num elements.
    """
    # Ensure numbering part exists by adding and removing a dummy list
    doc.add_paragraph("dummy", style="List Bullet")
    # Remove the dummy paragraph
    body = doc.element.body
    body.remove(body[-1])

    numbering_part = doc.part.numbering_part
    numbering_elm = numbering_part.numbering_definitions._numbering

    # Parse and append abstractNum
    abstract_elem = etree.fromstring(abstract_num_xml)
    numbering_elm.append(abstract_elem)

    # Parse and append num
    num_elem = etree.fromstring(num_xml)
    numbering_elm.append(num_elem)


def _set_paragraph_numbering(paragraph, num_id: int, ilvl: int) -> None:
    """Set w:numPr on a paragraph to reference a numbering definition."""
    pPr = paragraph._element.get_or_add_pPr()
    numPr = etree.SubElement(pPr, qn("w:numPr"))
    ilvl_elem = etree.SubElement(numPr, qn("w:ilvl"))
    ilvl_elem.set(qn("w:val"), str(ilvl))
    numId_elem = etree.SubElement(numPr, qn("w:numId"))
    numId_elem.set(qn("w:val"), str(num_id))


def _inject_cross_ref_field(paragraph, instruction: str, display_text: str) -> None:
    """Inject a complex field (fldChar begin/separate/end) into a paragraph.

    Simulates a cross-reference field like REF _Ref12345 \\r \\h with a
    cached display value.
    """
    p_elem = paragraph._element

    # Begin
    r_begin = etree.SubElement(p_elem, qn("w:r"))
    fc_begin = etree.SubElement(r_begin, qn("w:fldChar"))
    fc_begin.set(qn("w:fldCharType"), "begin")

    # Instruction
    r_instr = etree.SubElement(p_elem, qn("w:r"))
    instr_text = etree.SubElement(r_instr, qn("w:instrText"))
    instr_text.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    instr_text.text = instruction

    # Separate
    r_sep = etree.SubElement(p_elem, qn("w:r"))
    fc_sep = etree.SubElement(r_sep, qn("w:fldChar"))
    fc_sep.set(qn("w:fldCharType"), "separate")

    # Display text (cached result)
    r_display = etree.SubElement(p_elem, qn("w:r"))
    t_display = etree.SubElement(r_display, qn("w:t"))
    t_display.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    t_display.text = display_text

    # End
    r_end = etree.SubElement(p_elem, qn("w:r"))
    fc_end = etree.SubElement(r_end, qn("w:fldChar"))
    fc_end.set(qn("w:fldCharType"), "end")


# Standard decimal numbering XML for heading levels 0-2
DECIMAL_ABSTRACT_NUM_XML = """
<w:abstractNum w:abstractNumId="100"
    xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:lvl w:ilvl="0">
    <w:start w:val="1"/>
    <w:numFmt w:val="decimal"/>
    <w:lvlText w:val="%1"/>
    <w:lvlJc w:val="left"/>
  </w:lvl>
  <w:lvl w:ilvl="1">
    <w:start w:val="1"/>
    <w:numFmt w:val="decimal"/>
    <w:lvlText w:val="%1.%2"/>
    <w:lvlJc w:val="left"/>
  </w:lvl>
  <w:lvl w:ilvl="2">
    <w:start w:val="1"/>
    <w:numFmt w:val="decimal"/>
    <w:lvlText w:val="%1.%2.%3"/>
    <w:lvlJc w:val="left"/>
  </w:lvl>
</w:abstractNum>
"""

DECIMAL_NUM_XML = """
<w:num w:numId="100"
    xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:abstractNumId w:val="100"/>
</w:num>
"""

# Mixed numbering: Roman, decimal, lowercase alpha
MIXED_ABSTRACT_NUM_XML = """
<w:abstractNum w:abstractNumId="200"
    xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:lvl w:ilvl="0">
    <w:start w:val="1"/>
    <w:numFmt w:val="upperRoman"/>
    <w:lvlText w:val="%1"/>
    <w:lvlJc w:val="left"/>
  </w:lvl>
  <w:lvl w:ilvl="1">
    <w:start w:val="1"/>
    <w:numFmt w:val="decimal"/>
    <w:lvlText w:val="%1.%2"/>
    <w:lvlJc w:val="left"/>
  </w:lvl>
  <w:lvl w:ilvl="2">
    <w:start w:val="1"/>
    <w:numFmt w:val="lowerLetter"/>
    <w:lvlText w:val="%1.%2.%3"/>
    <w:lvlJc w:val="left"/>
  </w:lvl>
</w:abstractNum>
"""

MIXED_NUM_XML = """
<w:num w:numId="200"
    xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:abstractNumId w:val="200"/>
</w:num>
"""


@requires_docx
class TestDocxAdapter:
    """AD-035 through AD-052: Docx source adapter tests."""

    async def test_ad_035_basic_projection(self, tmp_path):
        """AD-035: Basic projection returns valid ProjectionResult."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        doc = docx.Document()
        doc.add_paragraph("Introduction", style="Heading 1")
        doc.add_paragraph("This is the introduction text.")
        path = tmp_path / "basic.docx"
        doc.save(str(path))

        result = await adapter.project(path)

        assert isinstance(result.text, str)
        assert len(result.text) > 0
        assert len(result.headings) == 1
        assert result.headings[0].text == "Introduction"
        assert isinstance(result.content_hash, str)
        assert len(result.content_hash) == 64  # SHA-256 hex
        assert result.title == "basic"  # filename stem (no Title-styled paragraph)
        assert result.adapter_version == DocxAdapter.VERSION

    async def test_ad_036_heading_style_map_config(self, tmp_path):
        """AD-036: Heading extraction uses heading_style_map config."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        doc = docx.Document()
        doc.add_paragraph("My Title", style="Title")
        doc.add_paragraph("Body under title.")
        path = tmp_path / "custom_style.docx"
        doc.save(str(path))

        config = {"heading_style_map": {"Title": 1}}
        result = await adapter.project(path, config=config)

        assert len(result.headings) == 1
        assert result.headings[0].level == 1
        assert result.headings[0].text == "My Title"

    async def test_ad_037_default_heading_styles(self, tmp_path):
        """AD-037: Default heading styles work without explicit config."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        doc = docx.Document()
        doc.add_paragraph("Level One", style="Heading 1")
        doc.add_paragraph("Level Two", style="Heading 2")
        doc.add_paragraph("Level Three", style="Heading 3")
        path = tmp_path / "defaults.docx"
        doc.save(str(path))

        result = await adapter.project(path)

        assert len(result.headings) == 3
        assert result.headings[0].level == 1
        assert result.headings[1].level == 2
        assert result.headings[2].level == 3

    async def test_ad_038_heading_hierarchy_paths(self, tmp_path):
        """AD-038: Heading hierarchy paths use ' > ' separator."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        doc = docx.Document()
        doc.add_paragraph("Chapter", style="Heading 1")
        doc.add_paragraph("Section", style="Heading 2")
        doc.add_paragraph("Subsection", style="Heading 3")
        path = tmp_path / "hierarchy.docx"
        doc.save(str(path))

        result = await adapter.project(path)

        assert result.headings[0].path == "Chapter"
        assert result.headings[1].path == "Chapter > Section"
        assert result.headings[2].path == "Chapter > Section > Subsection"

    async def test_ad_039_title_extraction_priority_chain(self, tmp_path):
        """AD-039: Title priority: Title style > filename > key terms."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()

        # Priority 1: Title paragraph style takes precedence over H1
        doc1 = docx.Document()
        doc1.add_paragraph("Formal Document Title", style="Title")
        doc1.add_paragraph("System Architecture", style="Heading 1")
        path1 = tmp_path / "AuthoritativeAccumulator.docx"
        doc1.save(str(path1))
        result1 = await adapter.project(path1)
        assert result1.title == "Formal Document Title"

        # Priority 2: Filename stem when no Title style present
        doc2 = docx.Document()
        doc2.add_paragraph("Introduction", style="Heading 1")
        doc2.add_paragraph("Some body text about clinical normalization.")
        path2 = tmp_path / "AuthoritativeAccumulator.docx"
        doc2.save(str(path2))
        result2 = await adapter.project(path2)
        assert result2.title == "AuthoritativeAccumulator"

        # Priority 3: Key terms from first body paragraph when no Title
        # style and filename is degenerate
        doc3 = docx.Document()
        doc3.add_paragraph("Abstract", style="Heading 1")
        doc3.add_paragraph(
            "The authoritative accumulator validates clinical "
            "normalization through respiratory signal processing."
        )
        path3 = tmp_path / ".docx"
        doc3.save(str(path3))
        result3 = await adapter.project(path3)
        # Should contain content words, not stop words
        assert "authoritative" in result3.title.lower()
        assert "the" not in result3.title.lower().split()

    async def test_ad_040_content_hash_is_raw_bytes(self, tmp_path):
        """AD-040: content_hash is SHA-256 of raw .docx bytes."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        doc = docx.Document()
        doc.add_paragraph("Hash test content.")
        path = tmp_path / "hash_test.docx"
        doc.save(str(path))

        expected_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        result = await adapter.project(path)
        assert result.content_hash == expected_hash

    async def test_ad_041_source_modified_at(self, tmp_path):
        """AD-041: source_modified_at extracted from file mtime."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        doc = docx.Document()
        doc.add_paragraph("Provenance test.")
        path = tmp_path / "provenance.docx"
        doc.save(str(path))

        known_mtime = datetime(2023, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
        os.utime(path, (path.stat().st_atime, known_mtime.timestamp()))

        result = await adapter.project(path)

        assert "source_modified_at" in result.metadata
        parsed = datetime.fromisoformat(result.metadata["source_modified_at"])
        assert parsed.tzinfo is not None
        assert abs((parsed - known_mtime).total_seconds()) < 1.0

    async def test_ad_042_table_extraction(self, tmp_path):
        """AD-042: Table content extracted as pipe-delimited text rows."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        doc = docx.Document()
        doc.add_paragraph("Data Section", style="Heading 1")
        _add_table(doc, [["Name", "Value"], ["alpha", "1"], ["beta", "2"]])
        path = tmp_path / "table.docx"
        doc.save(str(path))

        result = await adapter.project(path)

        assert "| Name | Value |" in result.text
        assert "| alpha | 1 |" in result.text
        assert "| beta | 2 |" in result.text

    async def test_ad_043_mixed_content_ordering(self, tmp_path):
        """AD-043: Mixed headings, paragraphs, tables in correct order."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        doc = docx.Document()
        doc.add_paragraph("Overview", style="Heading 1")
        doc.add_paragraph("Intro paragraph.")
        _add_table(doc, [["A", "B"], ["1", "2"]])
        doc.add_paragraph("Details", style="Heading 2")
        doc.add_paragraph("Detail paragraph.")
        path = tmp_path / "mixed.docx"
        doc.save(str(path))

        result = await adapter.project(path)

        assert len(result.headings) == 2
        assert result.headings[0].text == "Overview"
        assert result.headings[1].text == "Details"
        # Table content should be under "Overview" heading
        assert "| A | B |" in result.headings[0].content
        assert "Intro paragraph." in result.headings[0].content

    async def test_ad_044_empty_document(self, tmp_path):
        """AD-044: Empty document produces valid result with filename title."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        doc = docx.Document()
        path = tmp_path / "empty_doc.docx"
        doc.save(str(path))

        result = await adapter.project(path)

        assert result.title == "empty_doc"
        assert result.headings == []
        assert isinstance(result.text, str)
        assert isinstance(result.content_hash, str)

    async def test_ad_045_custom_style_map_override(self, tmp_path):
        """AD-045: Custom heading_style_map overrides defaults."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        doc = docx.Document()
        doc.add_paragraph("Custom Top", style="Title")
        doc.add_paragraph("Standard H1", style="Heading 1")
        path = tmp_path / "override.docx"
        doc.save(str(path))

        # "Title" mapped to level 1; defaults still apply for "Heading 1"
        config = {"heading_style_map": {"Title": 1}}
        result = await adapter.project(path, config=config)

        titles = [h for h in result.headings if h.text == "Custom Top"]
        assert len(titles) == 1
        assert titles[0].level == 1

        h1s = [h for h in result.headings if h.text == "Standard H1"]
        assert len(h1s) == 1
        assert h1s[0].level == 1

    async def test_ad_046_body_under_heading(self, tmp_path):
        """AD-046: Non-heading paragraphs appear as content under nearest heading."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        doc = docx.Document()
        doc.add_paragraph("Section A", style="Heading 1")
        doc.add_paragraph("First body paragraph.")
        doc.add_paragraph("Second body paragraph.")
        doc.add_paragraph("Section B", style="Heading 1")
        doc.add_paragraph("Third body paragraph.")
        path = tmp_path / "body.docx"
        doc.save(str(path))

        result = await adapter.project(path)

        assert "First body paragraph." in result.headings[0].content
        assert "Second body paragraph." in result.headings[0].content
        assert "Third body paragraph." in result.headings[1].content
        assert "First body paragraph." not in result.headings[1].content

    async def test_ad_047_adapter_version(self, tmp_path):
        """AD-047: adapter_version matches DocxAdapter.VERSION."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        doc = docx.Document()
        doc.add_paragraph("Version check.")
        path = tmp_path / "version.docx"
        doc.save(str(path))

        result = await adapter.project(path)
        assert result.adapter_version == DocxAdapter.VERSION

    async def test_ad_048_decimal_heading_numbering(self, tmp_path):
        """AD-048: Decimal heading numbering prepended to heading text."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        doc = docx.Document()
        _inject_numbering(doc, DECIMAL_ABSTRACT_NUM_XML, DECIMAL_NUM_XML)

        # Two H1 headings, second with an H2 child
        p1 = doc.add_paragraph("Introduction", style="Heading 1")
        _set_paragraph_numbering(p1, num_id=100, ilvl=0)

        p2 = doc.add_paragraph("Background", style="Heading 1")
        _set_paragraph_numbering(p2, num_id=100, ilvl=0)

        p3 = doc.add_paragraph("Definitions", style="Heading 2")
        _set_paragraph_numbering(p3, num_id=100, ilvl=1)

        path = tmp_path / "numbered.docx"
        doc.save(str(path))

        result = await adapter.project(path)

        assert result.headings[0].text == "1 Introduction"
        assert result.headings[1].text == "2 Background"
        assert result.headings[2].text == "2.1 Definitions"

    async def test_ad_049_numbering_counter_reset(self, tmp_path):
        """AD-049: Child counters reset when parent level increments."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        doc = docx.Document()
        _inject_numbering(doc, DECIMAL_ABSTRACT_NUM_XML, DECIMAL_NUM_XML)

        # H1 -> H2, H2 -> H1 -> H2 (second H2 should restart at .1)
        p1 = doc.add_paragraph("Part A", style="Heading 1")
        _set_paragraph_numbering(p1, num_id=100, ilvl=0)
        p2 = doc.add_paragraph("Sub One", style="Heading 2")
        _set_paragraph_numbering(p2, num_id=100, ilvl=1)
        p3 = doc.add_paragraph("Sub Two", style="Heading 2")
        _set_paragraph_numbering(p3, num_id=100, ilvl=1)
        p4 = doc.add_paragraph("Part B", style="Heading 1")
        _set_paragraph_numbering(p4, num_id=100, ilvl=0)
        p5 = doc.add_paragraph("Sub One Again", style="Heading 2")
        _set_paragraph_numbering(p5, num_id=100, ilvl=1)

        path = tmp_path / "reset.docx"
        doc.save(str(path))

        result = await adapter.project(path)

        assert result.headings[0].text == "1 Part A"
        assert result.headings[1].text == "1.1 Sub One"
        assert result.headings[2].text == "1.2 Sub Two"
        assert result.headings[3].text == "2 Part B"
        assert result.headings[4].text == "2.1 Sub One Again"

    async def test_ad_050_custom_numbering_formats(self, tmp_path):
        """AD-050: upperRoman and lowerLetter numbering formats."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        doc = docx.Document()
        _inject_numbering(doc, MIXED_ABSTRACT_NUM_XML, MIXED_NUM_XML)

        p1 = doc.add_paragraph("First Chapter", style="Heading 1")
        _set_paragraph_numbering(p1, num_id=200, ilvl=0)
        p2 = doc.add_paragraph("First Section", style="Heading 2")
        _set_paragraph_numbering(p2, num_id=200, ilvl=1)
        p3 = doc.add_paragraph("First Item", style="Heading 3")
        _set_paragraph_numbering(p3, num_id=200, ilvl=2)

        path = tmp_path / "roman.docx"
        doc.save(str(path))

        result = await adapter.project(path)

        assert result.headings[0].text == "I First Chapter"
        assert result.headings[1].text == "I.1 First Section"
        assert result.headings[2].text == "I.1.a First Item"

    async def test_ad_051_cross_reference_field(self, tmp_path):
        """AD-051: Cross-ref field cached results in text, instructions excluded."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        doc = docx.Document()
        doc.add_paragraph("References", style="Heading 1")

        # Add paragraph with text + cross-reference field
        p = doc.add_paragraph()
        p.add_run("See Section ")
        _inject_cross_ref_field(p, " REF _Ref12345 \\r \\h ", "1.1")
        p.add_run(" for details.")

        path = tmp_path / "crossref.docx"
        doc.save(str(path))

        result = await adapter.project(path)

        # Cached display value should appear
        assert "See Section 1.1 for details." in result.text
        # Field instruction should NOT appear
        assert "REF _Ref12345" not in result.text
        assert "instrText" not in result.text

    async def test_ad_052_mixed_numbering_formats(self, tmp_path):
        """AD-052: Multi-level numbering with mixed formats (I.2.a)."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        doc = docx.Document()
        _inject_numbering(doc, MIXED_ABSTRACT_NUM_XML, MIXED_NUM_XML)

        # Two top-level chapters, each with subsections
        p1 = doc.add_paragraph("Alpha", style="Heading 1")
        _set_paragraph_numbering(p1, num_id=200, ilvl=0)
        p2 = doc.add_paragraph("Sub Alpha", style="Heading 2")
        _set_paragraph_numbering(p2, num_id=200, ilvl=1)
        p3 = doc.add_paragraph("Detail A", style="Heading 3")
        _set_paragraph_numbering(p3, num_id=200, ilvl=2)
        p4 = doc.add_paragraph("Detail B", style="Heading 3")
        _set_paragraph_numbering(p4, num_id=200, ilvl=2)
        p5 = doc.add_paragraph("Beta", style="Heading 1")
        _set_paragraph_numbering(p5, num_id=200, ilvl=0)
        p6 = doc.add_paragraph("Sub Beta", style="Heading 2")
        _set_paragraph_numbering(p6, num_id=200, ilvl=1)

        path = tmp_path / "mixed_fmt.docx"
        doc.save(str(path))

        result = await adapter.project(path)

        assert result.headings[0].text == "I Alpha"
        assert result.headings[1].text == "I.1 Sub Alpha"
        assert result.headings[2].text == "I.1.a Detail A"
        assert result.headings[3].text == "I.1.b Detail B"
        assert result.headings[4].text == "II Beta"
        assert result.headings[5].text == "II.1 Sub Beta"


_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _append_wrapped_xml(paragraph, xml: str) -> None:
    """Append a run-wrapping element, written with a bare ``w:`` prefix."""
    wrapped = f'<root xmlns:w="{_W_NS}" xmlns:r="{_R_NS}">{xml}</root>'
    for child in etree.fromstring(wrapped):
        paragraph._p.append(child)


_HYPERLINK_XML = '<w:hyperlink r:id="{rid}"><w:r><w:t>{text}</w:t></w:r></w:hyperlink>'
_INSERTION_XML = (
    '<w:ins w:id="1" w:author="Reviewer" w:date="2026-01-01T00:00:00Z">'
    '<w:r><w:t xml:space="preserve">{text}</w:t></w:r></w:ins>'
)
_DELETION_XML = (
    '<w:del w:id="2" w:author="Reviewer" w:date="2026-01-01T00:00:00Z">'
    '<w:r><w:delText xml:space="preserve">{text}</w:delText></w:r></w:del>'
)
_CONTENT_CONTROL_XML = (
    '<w:sdt><w:sdtPr><w:alias w:val="Client"/></w:sdtPr>'
    "<w:sdtContent><w:r><w:t>{text}</w:t></w:r></w:sdtContent></w:sdt>"
)


def _add_hyperlink(paragraph, text: str, url: str = "https://example.com/") -> None:
    rid = paragraph.part.relate_to(url, docx.opc.constants.RELATIONSHIP_TYPE.HYPERLINK, True)
    _append_wrapped_xml(paragraph, _HYPERLINK_XML.format(rid=rid, text=text))


@requires_docx
class TestDocxWrappedRunText:
    """AD-248 through AD-262: text in runs nested inside run-wrapping elements."""

    @staticmethod
    async def _project(doc, tmp_path: Path):
        from sage.source_adapters.docx_adapter import DocxAdapter

        path = tmp_path / "wrapped.docx"
        doc.save(str(path))
        return await DocxAdapter().project(path)

    async def test_ad_248_hyperlink_text_is_kept(self, tmp_path):
        """AD-248: A hyperlink's visible text is kept in reading order."""
        doc = docx.Document()
        p = doc.add_paragraph()
        p.add_run("Read the ")
        _add_hyperlink(p, "release notes")
        p.add_run(" first.")

        result = await self._project(doc, tmp_path)

        assert "Read the release notes first." in result.text
        # python-docx's own paragraph text keeps the same words.
        assert docx.Document(str(tmp_path / "wrapped.docx")).paragraphs[0].text == (
            "Read the release notes first."
        )

    async def test_ad_249_tracked_insertion_text_is_kept(self, tmp_path):
        """AD-249: Text in a tracked insertion is kept in reading order."""
        doc = docx.Document()
        p = doc.add_paragraph()
        p.add_run("Payment is due ")
        _append_wrapped_xml(p, _INSERTION_XML.format(text="within thirty days "))
        p.add_run("of invoice.")

        result = await self._project(doc, tmp_path)

        assert "Payment is due within thirty days of invoice." in result.text

    async def test_ad_250_tracked_deletion_text_is_excluded(self, tmp_path):
        """AD-250: Text in a tracked deletion is not part of the visible text."""
        doc = docx.Document()
        p = doc.add_paragraph()
        p.add_run("Payment is due ")
        _append_wrapped_xml(p, _DELETION_XML.format(text="immediately "))
        # A deleted run that carries w:t rather than w:delText: excluded because
        # the deletion is not entered, not because of the text element it uses.
        _append_wrapped_xml(
            p,
            '<w:del w:id="7" w:author="Reviewer" w:date="2026-01-01T00:00:00Z">'
            '<w:r><w:t xml:space="preserve">on demand </w:t></w:r></w:del>',
        )
        _append_wrapped_xml(p, _INSERTION_XML.format(text="within thirty days "))
        p.add_run("of invoice.")

        result = await self._project(doc, tmp_path)

        assert "Payment is due within thirty days of invoice." in result.text
        assert "immediately" not in result.text
        assert "on demand" not in result.text

    async def test_ad_251_content_control_text_is_kept(self, tmp_path):
        """AD-251: An inline content control's text is kept in reading order."""
        doc = docx.Document()
        p = doc.add_paragraph()
        p.add_run("Prepared for ")
        _append_wrapped_xml(p, _CONTENT_CONTROL_XML.format(text="Northwind Traders"))
        p.add_run(".")

        result = await self._project(doc, tmp_path)

        assert "Prepared for Northwind Traders." in result.text

    async def test_ad_252_nested_wrappers_in_headings_and_cells(self, tmp_path):
        """AD-252: Nested wrappers are kept in headings and table cells."""
        doc = docx.Document()
        h = doc.add_paragraph(style="Heading 1")
        h.add_run("Terms for ")
        _append_wrapped_xml(
            h,
            '<w:ins w:id="3" w:author="R" w:date="2026-01-01T00:00:00Z">'
            + _CONTENT_CONTROL_XML.format(text="Northwind")
            + "</w:ins>",
        )
        table = doc.add_table(rows=1, cols=1)
        cell_p = table.cell(0, 0).paragraphs[0]
        cell_p.add_run("See ")
        _add_hyperlink(cell_p, "schedule B")

        result = await self._project(doc, tmp_path)

        assert [hd.text for hd in result.headings] == ["Terms for Northwind"]
        assert "| See schedule B |" in result.text

    @pytest.mark.parametrize(
        ("open_tag", "close_tag"),
        [
            ('<w:moveTo w:id="4" w:author="R" w:date="2026-01-01T00:00:00Z">', "</w:moveTo>"),
            ('<w:smartTag w:uri="urn:example" w:element="place">', "</w:smartTag>"),
            ('<w:customXml w:element="party">', "</w:customXml>"),
            ('<w:fldSimple w:instr=" DOCPROPERTY Company ">', "</w:fldSimple>"),
            ('<w:dir w:val="ltr">', "</w:dir>"),
            ('<w:bdo w:val="ltr">', "</w:bdo>"),
        ],
        ids=["moveTo", "smartTag", "customXml", "fldSimple", "dir", "bdo"],
    )
    async def test_ad_253_other_run_wrappers_are_read(self, tmp_path, open_tag, close_tag):
        """AD-253: Runs in every other transparent wrapper are kept in reading order."""
        doc = docx.Document()
        p = doc.add_paragraph()
        p.add_run("Ship to ")
        _append_wrapped_xml(p, f"{open_tag}<w:r><w:t>Leeds</w:t></w:r>{close_tag}")
        p.add_run(" today.")

        result = await self._project(doc, tmp_path)

        assert "Ship to Leeds today." in result.text

    async def test_ad_254_move_origin_text_is_excluded(self, tmp_path):
        """AD-254: Text at a move's origin is excluded; at its destination it is kept."""
        doc = docx.Document()
        p = doc.add_paragraph()
        _append_wrapped_xml(
            p,
            '<w:moveFrom w:id="5" w:author="R" w:date="2026-01-01T00:00:00Z">'
            "<w:r><w:t>Urgent. </w:t></w:r></w:moveFrom>",
        )
        p.add_run("Review the draft. ")
        _append_wrapped_xml(
            p,
            '<w:moveTo w:id="6" w:author="R" w:date="2026-01-01T00:00:00Z">'
            "<w:r><w:t>Urgent.</w:t></w:r></w:moveTo>",
        )

        result = await self._project(doc, tmp_path)

        assert "Review the draft. Urgent." in result.text
        assert result.text.count("Urgent.") == 1

    async def test_ad_255_text_box_text_is_not_doubled(self, tmp_path):
        """AD-255: A text box stored with a fallback copy does not repeat its text."""
        box = "<w:txbxContent><w:p><w:r><w:t>Boxed note</w:t></w:r></w:p></w:txbxContent>"
        doc = docx.Document()
        p = doc.add_paragraph()
        p.add_run("Body text.")
        _append_wrapped_xml(
            p,
            '<w:r xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
            '<mc:AlternateContent><mc:Choice Requires="wps">'
            f"<w:drawing>{box}</w:drawing></mc:Choice>"
            f"<mc:Fallback><w:pict>{box}</w:pict></mc:Fallback>"
            "</mc:AlternateContent></w:r>",
        )

        result = await self._project(doc, tmp_path)

        assert "Body text." in result.text
        assert result.text.count("Boxed note") <= 1

    @pytest.mark.parametrize(
        ("showing", "kept"),
        [
            ("<w:showingPlcHdr/>", False),
            ('<w:showingPlcHdr w:val="1"/>', False),
            ('<w:showingPlcHdr w:val="true"/>', False),
            ('<w:showingPlcHdr w:val="On"/>', False),
            ('<w:showingPlcHdr w:val="0"/>', True),
            ('<w:showingPlcHdr w:val="false"/>', True),
            ('<w:showingPlcHdr w:val="OFF"/>', True),
            ("", True),
        ],
        ids=[
            "placeholder",
            "placeholder-1",
            "placeholder-true",
            "placeholder-on",
            "placeholder-0",
            "placeholder-false",
            "placeholder-off",
            "filled",
        ],
    )
    async def test_ad_256_content_control_placeholder_is_excluded(self, tmp_path, showing, kept):
        """AD-256: A content control showing its placeholder prompt contributes no text."""
        doc = docx.Document()
        p = doc.add_paragraph()
        p.add_run("Name: ")
        _append_wrapped_xml(
            p,
            f"<w:sdt><w:sdtPr>{showing}</w:sdtPr><w:sdtContent>"
            "<w:r><w:t>Click or tap here to enter text.</w:t></w:r>"
            "</w:sdtContent></w:sdt>",
        )

        result = await self._project(doc, tmp_path)

        assert "Name:" in result.text
        assert ("Click or tap here to enter text." in result.text) is kept

    async def test_ad_257_table_of_contents_paragraphs_are_excluded(self, tmp_path):
        """AD-257: Paragraphs in a contents or figures-list style contribute no text."""
        from docx.enum.style import WD_STYLE_TYPE

        doc = docx.Document()
        for level in (1, 2):
            # Word's own spelling: style id TOC<n>, style name "toc <n>".
            # The second level's name is upper case: the match ignores case.
            name = f"toc {level}" if level == 1 else f"TOC {level}"
            style = doc.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
            style.element.styleId = f"TOC{level}"
        for title, page, level in (("Introduction", "3", 1), ("Scope of work", "4", 2)):
            entry = doc.add_paragraph(style=f"toc {level}" if level == 1 else f"TOC {level}")
            _add_hyperlink(entry, title)
            entry.add_run(page)
        # Word's list of captions: style id TableofFigures, name "table of figures".
        figures = doc.styles.add_style("table of figures", WD_STYLE_TYPE.PARAGRAPH)
        figures.element.styleId = "TableofFigures"
        figure_entry = doc.add_paragraph(style="table of figures")
        _add_hyperlink(figure_entry, "Figure 1 Site layout")
        figure_entry.add_run("7")
        # Only the named styles are left out: a table of authorities is kept.
        authorities = doc.styles.add_style("table of authorities", WD_STYLE_TYPE.PARAGRAPH)
        authorities.element.styleId = "TableofAuthorities"
        doc.add_paragraph("Smith v. Jones, 4", style="table of authorities")
        doc.add_paragraph("Introduction", style="Heading 1")
        doc.add_paragraph("Body of the introduction.")

        result = await self._project(doc, tmp_path)

        assert [hd.text for hd in result.headings] == ["Introduction"]
        assert "Site layout" not in result.text
        assert "Smith v. Jones" in result.text
        assert "Scope of work" not in result.text
        assert "Introduction3" not in result.text
        assert result.text.count("Introduction") == 1
        assert "Body of the introduction." in result.text

    async def test_ad_258_tabs_and_breaks_inside_runs(self, tmp_path):
        """AD-258: Tabs and line breaks inside runs separate the words they divide."""
        doc = docx.Document()
        t = doc.add_paragraph(style="Title")
        _append_wrapped_xml(t, "<w:r><w:t>Plan</w:t><w:br/><w:t>2027</w:t></w:r>")
        h = doc.add_paragraph(style="Heading 1")
        _append_wrapped_xml(h, "<w:r><w:t>Annual</w:t><w:br/><w:t>Report</w:t></w:r>")
        p = doc.add_paragraph()
        _append_wrapped_xml(
            p,
            "<w:r><w:t>Name:</w:t><w:tab/><w:t>Value</w:t><w:br/><w:t>next</w:t>"
            '<w:cr/><w:t>line</w:t><w:ptab w:relativeTo="margin" w:alignment="right"'
            ' w:leader="none"/><w:t>end</w:t></w:r>',
        )
        q = doc.add_paragraph()
        _append_wrapped_xml(
            q,
            '<w:r><w:t>co</w:t><w:noBreakHyphen/><w:t>op</w:t><w:br w:type="page"/>'
            "<w:t>after</w:t></w:r>",
        )
        cell_p = doc.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0]
        _append_wrapped_xml(cell_p, "<w:r><w:t>first</w:t><w:br/><w:t>second</w:t></w:r>")

        result = await self._project(doc, tmp_path)

        # The title and a heading are one line: a line break reads as a space.
        assert result.title == "Plan 2027"
        assert [hd.text for hd in result.headings] == ["Annual Report"]
        assert "Name:\tValue\nnext\nline\tend" in result.text
        # Matches python-docx: a page break has no text equivalent.
        assert "co-opafter" in result.text
        assert docx.Document(str(tmp_path / "wrapped.docx")).paragraphs[2].text == (
            "Name:\tValue\nnext\nline\tend"
        )
        # A table row stays on one line.
        assert "| first second |" in result.text

    async def test_ad_259_nested_placeholder_is_excluded(self, tmp_path):
        """AD-259: A placeholder content control inside another wrapper contributes no text."""
        doc = docx.Document()
        p = doc.add_paragraph()
        p.add_run("Owner: ")
        _append_wrapped_xml(
            p,
            '<w:ins w:id="7" w:author="A" w:date="2026-01-01T00:00:00Z">'
            "<w:sdt><w:sdtPr><w:showingPlcHdr/></w:sdtPr><w:sdtContent>"
            "<w:r><w:t>Choose an item.</w:t></w:r></w:sdtContent></w:sdt>"
            "<w:sdt><w:sdtPr/><w:sdtContent>"
            "<w:r><w:t>Finance</w:t></w:r></w:sdtContent></w:sdt></w:ins>",
        )
        # A filled control holding a placeholder control: the outer control's
        # own properties carry no flag, so its text is kept.
        q = doc.add_paragraph()
        _append_wrapped_xml(
            q,
            "<w:sdt><w:sdtPr/><w:sdtContent>"
            '<w:r><w:t xml:space="preserve">Dept </w:t></w:r>'
            "<w:sdt><w:sdtPr><w:showingPlcHdr/></w:sdtPr><w:sdtContent>"
            "<w:r><w:t>Enter a code.</w:t></w:r></w:sdtContent></w:sdt>"
            "</w:sdtContent></w:sdt>",
        )

        result = await self._project(doc, tmp_path)

        assert "Owner: Finance" in result.text
        assert "Choose an item." not in result.text
        assert "Dept" in result.text
        assert "Enter a code." not in result.text

    async def test_ad_260_contents_entries_in_a_table_cell_are_excluded(self, tmp_path):
        """AD-260: A table-of-contents paragraph inside a table cell contributes no text."""
        from docx.enum.style import WD_STYLE_TYPE

        doc = docx.Document()
        for name, style_id in (("toc 9", "TOC9"), ("table of figures", "TableofFigures")):
            style = doc.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
            style.element.styleId = style_id
        cell = doc.add_table(rows=1, cols=1).cell(0, 0)
        cell.paragraphs[0].add_run("Before")
        for name, text in (("toc 9", "Introduction"), ("table of figures", "Figure 1 Plan")):
            entry = cell.add_paragraph(style=name)
            _add_hyperlink(entry, text)
            entry.add_run("3")
        cell.add_paragraph("After")

        result = await self._project(doc, tmp_path)

        # A skipped entry leaves no gap between the cell's other paragraphs.
        assert "| Before After |" in result.text
        assert "Introduction" not in result.text
        assert "Figure 1" not in result.text

    async def test_ad_261_one_line_text_reads_tabs_and_breaks_as_one_space(self, tmp_path):
        """AD-261: In one-line text, tabs and breaks read as one space, none at the edges."""
        doc = docx.Document()
        # The table comes first: injecting numbering drops the body's last
        # element, the section properties a table needs for its width.
        cell_p = doc.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0]
        _append_wrapped_xml(
            cell_p,
            '<w:r><w:t xml:space="preserve">  first </w:t><w:tab/>'
            '<w:t xml:space="preserve">second  third </w:t></w:r>',
        )
        _inject_numbering(doc, DECIMAL_ABSTRACT_NUM_XML, DECIMAL_NUM_XML)
        t = doc.add_paragraph(style="Title")
        _append_wrapped_xml(
            t,
            '<w:r><w:t xml:space="preserve"> Plan</w:t><w:tab/>'
            '<w:t xml:space="preserve">2027 </w:t></w:r>',
        )
        h1 = doc.add_paragraph(style="Heading 1")
        _append_wrapped_xml(
            h1,
            '<w:r><w:br/><w:t xml:space="preserve">Annual </w:t><w:tab/>'
            '<w:t xml:space="preserve"> Report</w:t><w:tab/></w:r>',
        )
        h2 = doc.add_paragraph(style="Heading 1")
        _set_paragraph_numbering(h2, num_id=100, ilvl=0)
        _append_wrapped_xml(h2, "<w:r><w:t>Scope</w:t><w:br/><w:br/><w:t>of work</w:t></w:r>")
        p = doc.add_paragraph()
        _append_wrapped_xml(p, '<w:r><w:t>left</w:t><w:br w:type="column"/><w:t>right</w:t></w:r>')

        result = await self._project(doc, tmp_path)

        assert result.title == "Plan 2027"
        assert [hd.text for hd in result.headings] == ["Annual Report", "1 Scope of work"]
        assert [hd.path for hd in result.headings] == ["Annual Report", "1 Scope of work"]
        # Matches python-docx: a column break has no text equivalent.
        assert "leftright" in result.text
        # Spacing other than tabs and breaks is kept, except at the edges.
        assert "| first second  third |" in result.text

    def test_ad_262_one_line_rewrite_is_linear(self):
        """AD-262: Rewriting a long run of spaces as one line finishes quickly."""
        import time

        from sage.source_adapters.docx_adapter import _single_line

        text = "a" + " " * 40000 + "b"
        started = time.perf_counter()
        assert _single_line(text) == text
        # The same run behind a tab, so the rewrite itself runs at length.
        assert _single_line("a\t" + text) == "a " + text
        assert time.perf_counter() - started < 0.5


@requires_docx
class TestDocxAdapterADRTier3Extraction:
    """Docx adapter extracts ``adr_id`` from ``cas-adr-NNN_*`` filenames.

    Mirrors the markdown adapter behaviour. The cas vault's ADR doc_type
    declares ``source_types: [docx, markdown]``; both adapters share the
    helper at ``sage.source_adapters.base.extract_adr_id_from_filename``.
    """

    async def test_adr_docx_filename_emits_adr_id_in_adapter_tier3(self, tmp_path):
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        doc = docx.Document()
        doc.add_paragraph("ADR-038: Some Title", style="Heading 1")
        doc.add_paragraph("Body.")
        path = tmp_path / "cas-adr-038_Some_Title.docx"
        doc.save(str(path))

        result = await adapter.project(path)

        assert result.metadata.get("adapter_tier3_metadata") == {"adr_id": "038"}

    async def test_non_adr_docx_emits_no_adapter_tier3(self, tmp_path):
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        doc = docx.Document()
        doc.add_paragraph("Some Note", style="Heading 1")
        path = tmp_path / "2026-05-27_CAS_Some_Note.docx"
        doc.save(str(path))

        result = await adapter.project(path)

        assert "adapter_tier3_metadata" not in result.metadata

    @pytest.mark.parametrize(
        "filename",
        [
            "cas-adr-9_Title.docx",  # too few digits
            "cas-adr-9999_Title.docx",  # too many digits
            "CAS-ADR-099_Title.docx",  # uppercase
            "cas-adr-099.docx",  # no trailing title segment
        ],
    )
    async def test_malformed_adr_docx_filenames_emit_no_adapter_tier3(self, tmp_path, filename):
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        doc = docx.Document()
        doc.add_paragraph("Title", style="Heading 1")
        path = tmp_path / filename
        doc.save(str(path))

        result = await adapter.project(path)

        assert "adapter_tier3_metadata" not in result.metadata


# ── Docx Adapter: .dotx template support ──────────────────────────


def _add_custom_style(
    doc,
    style_id: str,
    style_name: str,
    style_type: str = "paragraph",
    based_on: str | None = None,
    num_id: int | None = None,
) -> None:
    """Inject a <w:style> element into styles.xml with customStyle="1".

    python-docx does not expose `customStyle` when adding styles via its
    API, so we go directly to XML. `num_id` links a paragraph style to a
    numbering definition created via _inject_numbering().
    """
    style_type_attr = {
        "paragraph": "paragraph",
        "character": "character",
        "table": "table",
        "numbering": "numbering",
    }[style_type]
    style_elem = etree.SubElement(doc.styles.element, qn("w:style"))
    style_elem.set(qn("w:type"), style_type_attr)
    style_elem.set(qn("w:styleId"), style_id)
    style_elem.set(qn("w:customStyle"), "1")
    name_elem = etree.SubElement(style_elem, qn("w:name"))
    name_elem.set(qn("w:val"), style_name)
    if based_on is not None:
        based_on_elem = etree.SubElement(style_elem, qn("w:basedOn"))
        based_on_elem.set(qn("w:val"), based_on)
    if num_id is not None and style_type == "paragraph":
        pPr = etree.SubElement(style_elem, qn("w:pPr"))
        numPr = etree.SubElement(pPr, qn("w:numPr"))
        ilvl = etree.SubElement(numPr, qn("w:ilvl"))
        ilvl.set(qn("w:val"), "0")
        numId = etree.SubElement(numPr, qn("w:numId"))
        numId.set(qn("w:val"), str(num_id))


def _attach_numbering_to_builtin_style(doc, style_id: str, num_id: int) -> None:
    """Wire an existing style (custom or built-in) to a numbering definition.

    Ensures the style's w:pPr contains a numPr referencing num_id. Used to
    simulate a template that has customized the built-in Heading 1 style
    with auto-numbering.
    """
    style = doc.styles[style_id]
    pPr = style.element.find(qn("w:pPr"))
    if pPr is None:
        pPr = etree.SubElement(style.element, qn("w:pPr"))
    # Remove any existing numPr
    existing = pPr.find(qn("w:numPr"))
    if existing is not None:
        pPr.remove(existing)
    numPr = etree.SubElement(pPr, qn("w:numPr"))
    ilvl = etree.SubElement(numPr, qn("w:ilvl"))
    ilvl.set(qn("w:val"), "0")
    numId = etree.SubElement(numPr, qn("w:numId"))
    numId.set(qn("w:val"), str(num_id))


def _convert_docx_to_dotx(docx_path: Path, dotx_path: Path) -> None:
    """Rewrite a .docx's content-type entry to template flavor and save as .dotx.

    Creates a structurally valid .dotx (OPC content type set to template)
    that python-docx will reject at load unless the adapter's workaround
    applies, so this fixture exercises the real format path.
    """
    import zipfile as _zipfile

    with _zipfile.ZipFile(docx_path, "r") as z_in:
        with _zipfile.ZipFile(dotx_path, "w", _zipfile.ZIP_DEFLATED) as z_out:
            for item in z_in.namelist():
                data = z_in.read(item)
                if item == "[Content_Types].xml":
                    data = data.replace(
                        b"application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
                        b"application/vnd.openxmlformats-officedocument.wordprocessingml.template.main+xml",
                    )
                z_out.writestr(item, data)


def _build_template_fixture(tmp_path: Path, filename: str) -> Path:
    """Build a .dotx fixture with the style surface required by AD-071/073.

    The fixture contains:
    - AppendixHeading (custom, paragraph, no numbering)
    - DefinitionsHeader (custom, paragraph, active numbering)
    - AnnotationChar (custom, character, based_on Normal)
    - Built-in Heading 1 with active numbering (template-local wiring)
    - Built-in Normal unmodified
    """
    doc = docx.Document()
    doc.add_paragraph("Intro", style="Heading 1")
    doc.add_paragraph("Body paragraph.")

    # Numbering definitions for the two styles that need active numbering
    _inject_numbering(doc, DECIMAL_ABSTRACT_NUM_XML, DECIMAL_NUM_XML)
    second_num_xml = """
    <w:num w:numId="101"
        xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
      <w:abstractNumId w:val="100"/>
    </w:num>
    """
    numbering_part = doc.part.numbering_part
    numbering_elm = numbering_part.numbering_definitions._numbering
    numbering_elm.append(etree.fromstring(second_num_xml))

    _add_custom_style(doc, "AppendixHeading", "Appendix Heading", "paragraph")
    _add_custom_style(
        doc,
        "DefinitionsHeader",
        "Definitions Header",
        "paragraph",
        num_id=100,
    )
    _add_custom_style(
        doc,
        "AnnotationChar",
        "Annotation Char",
        "character",
        based_on="Normal",
    )
    _attach_numbering_to_builtin_style(doc, "Heading 1", num_id=101)

    docx_path = tmp_path / (filename.removesuffix(".dotx") + ".docx")
    dotx_path = tmp_path / filename
    doc.save(str(docx_path))
    _convert_docx_to_dotx(docx_path, dotx_path)
    docx_path.unlink()
    return dotx_path


@requires_docx
class TestDocxAdapterDotxSupport:
    """AD-068 through AD-073: .dotx template support in DocxAdapter."""

    async def test_ad_068_extensions_includes_dotx(self):
        """AD-068: DocxAdapter.EXTENSIONS contains both .docx and .dotx."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        assert ".docx" in DocxAdapter.EXTENSIONS
        assert ".dotx" in DocxAdapter.EXTENSIONS

    async def test_ad_069_dotx_loads_without_error(self, tmp_path):
        """AD-069: A .dotx file is parsed successfully despite template content type."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        dotx_path = _build_template_fixture(tmp_path, "fixture.dotx")

        result = await adapter.project(dotx_path)

        assert len(result.text) > 0
        assert isinstance(result.content_hash, str)
        assert len(result.content_hash) == 64
        assert len(result.headings) >= 1
        # content_hash is over raw .dotx bytes, not the shadow copy
        assert result.content_hash == hashlib.sha256(dotx_path.read_bytes()).hexdigest()

    async def test_ad_074_unreadable_docx_and_dotx_name_the_source_not_the_shadow(self, tmp_path):
        """A .docx or .dotx the library cannot open fails as a ValueError naming
        the file the caller supplied -- in the library's own text as well as in
        the prefix.

        Two properties. The library's exception (`PackageNotFoundError`, which
        is not a `ValueError`) is wrapped, so a corrupt document fails in the
        same shape the pdf and pptx adapters produce. And the .dotx branch
        opens a *shadow* copy this method writes under a temp directory, so the
        library names the shadow rather than the caller's file -- a scratch
        location that describes nothing the caller could act on.

        Anti-coincidental-pass: the second fixture is the load-bearing one, and
        it is built to reach the single python-docx failure that names the file
        it was handed on the shadow branch -- the content-type check, which
        fires only after the package opens cleanly. A malformed package cannot
        reach it: python-docx dies earlier with an error naming nothing, so a
        `sage_dotx_` assertion over that input is satisfied by any
        implementation, including one that interpolates the shadow verbatim.
        Hence a real package with its main-part content type rewritten to the
        macro-enabled-template type and a .dotx suffix, which takes the shadow
        branch (keyed on suffix) and then fails the content-type check against
        the shadow's path. Dropping the substitution turns this red; dropping
        the prefix turns the source assertion red.
        """
        from sage.source_adapters.docx_adapter import _DOCX_CONTENT_TYPE, DocxAdapter

        adapter = DocxAdapter()

        not_a_zip = tmp_path / "corrupt.docx"
        not_a_zip.write_bytes(b"not a zip at all")
        with pytest.raises(ValueError) as excinfo:
            await adapter.project(not_a_zip)
        assert str(not_a_zip) in str(excinfo.value), excinfo.value

        # A well-formed package whose main part is typed as a macro-enabled
        # template: the shadow rewrite only swaps the plain dotx type, so this
        # reaches python-docx's content-type check with the shadow's path.
        built = tmp_path / "built.docx"
        docx.Document().save(str(built))
        bad_template = retype_docx_main_part(
            built, tmp_path / "macro_template.dotx", _DOCX_CONTENT_TYPE
        )

        with pytest.raises(ValueError) as excinfo:
            await adapter.project(bad_template)
        message = str(excinfo.value)
        # The precondition the whole test rests on: this input really did reach
        # the content-type failure, the only one that names a path here.
        assert "is not a Word file" in message, message
        assert str(bad_template) in message, message
        assert "sage_dotx_" not in message, message
        assert "shadow.docx" not in message, message

    async def test_ad_133_dotx_shadow_write_failure_names_the_source(self, tmp_path, monkeypatch):
        """A failure writing the .dotx shadow copy names the caller's file.

        AD-074 pins the spelling when the *library* rejects the shadow. The
        write that produces the shadow can fail too, and its OSError names the
        file being written -- a scratch path the caller never sent.

        Anti-coincidental-pass: the stub fails write-mode opens only, so the
        caller's package still opens and the adapter genuinely reaches the
        shadow write; failing every open would raise against the caller's own
        path and pin nothing. The surviving-diagnosis assertion fails an
        implementation that discards the reason instead of substituting the
        path.
        """
        from sage.source_adapters import docx_adapter as docx_adapter_mod
        from sage.source_adapters.docx_adapter import DocxAdapter

        path = _build_template_fixture(tmp_path, "fixture.dotx")

        fail_zip_writes(monkeypatch, docx_adapter_mod)

        with pytest.raises(ValueError) as excinfo:
            await DocxAdapter().project(path)
        message = str(excinfo.value)

        assert "No space left on device" in message, message
        assert str(path) in message, message
        assert "sage_dotx_" not in message, message
        assert "shadow.docx" not in message, message

    async def test_ad_070_dotx_has_inventory_docx_does_not(self, tmp_path):
        """AD-070: template_style_inventory is .dotx-only; absent on .docx."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        dotx_path = _build_template_fixture(tmp_path, "t.dotx")

        # Equivalent .docx with the same body content and custom styles
        doc = docx.Document()
        doc.add_paragraph("Intro", style="Heading 1")
        doc.add_paragraph("Body paragraph.")
        _add_custom_style(doc, "AppendixHeading", "Appendix Heading", "paragraph")
        docx_path = tmp_path / "t.docx"
        doc.save(str(docx_path))

        dotx_result = await adapter.project(dotx_path)
        docx_result = await adapter.project(docx_path)

        assert "template_style_inventory" in dotx_result.metadata
        assert isinstance(dotx_result.metadata["template_style_inventory"], list)
        assert len(dotx_result.metadata["template_style_inventory"]) > 0

        assert "template_style_inventory" not in docx_result.metadata

    async def test_ad_071_inventory_entries_have_required_shape(self, tmp_path):
        """AD-071: Every inventory entry carries exactly the six required fields."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        dotx_path = _build_template_fixture(tmp_path, "shape.dotx")

        result = await adapter.project(dotx_path)
        inventory = result.metadata["template_style_inventory"]

        required_keys = {
            "id",
            "name",
            "type",
            "based_on",
            "has_numbering",
            "is_custom",
            "numbering_detail",
        }
        allowed_types = {"paragraph", "character", "table", "numbering"}

        for entry in inventory:
            assert isinstance(entry, dict)
            assert set(entry.keys()) == required_keys, (
                f"entry keys {set(entry.keys())} != required {required_keys}"
            )
            assert isinstance(entry["id"], str) and entry["id"]
            assert isinstance(entry["name"], str) and entry["name"]
            assert entry["type"] in allowed_types
            assert entry["based_on"] is None or isinstance(entry["based_on"], str)
            assert isinstance(entry["has_numbering"], bool)
            assert isinstance(entry["is_custom"], bool)
            # numbering_detail internal consistency: dict iff has_numbering
            if entry["has_numbering"]:
                assert isinstance(entry["numbering_detail"], dict)
            else:
                assert entry["numbering_detail"] is None

        # Verify the fixture produced a mix of custom and built-in
        customs = [e for e in inventory if e["is_custom"]]
        builtins = [e for e in inventory if not e["is_custom"]]
        assert customs, "fixture should contain at least one custom style"
        assert builtins, "fixture should contain at least one built-in style"

        # Verify the AnnotationChar style is recognized as character type,
        # not paragraph. Regression guard against the str(enum).split(".")
        # type-detection bug.
        ann = next((e for e in inventory if e["id"] == "AnnotationChar"), None)
        assert ann is not None, "AnnotationChar custom style missing from inventory"
        assert ann["type"] == "character"
        assert ann["based_on"] == "Normal"

    async def test_ad_072_has_numbering_reflects_active_reference(self, tmp_path):
        """AD-072: has_numbering is True only for styles with an active numPr."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        dotx_path = _build_template_fixture(tmp_path, "numbering.dotx")

        result = await adapter.project(dotx_path)
        inventory = result.metadata["template_style_inventory"]
        by_id = {e["id"]: e for e in inventory}
        by_name = {e["name"]: e for e in inventory}

        assert by_id["DefinitionsHeader"]["has_numbering"] is True, (
            "custom paragraph with active numPr should have has_numbering=True"
        )
        assert by_id["AppendixHeading"]["has_numbering"] is False, (
            "custom paragraph with no numPr should have has_numbering=False"
        )
        assert by_id["AnnotationChar"]["has_numbering"] is False, (
            "character style should always have has_numbering=False"
        )
        # Built-in Heading 1 has XML id "Heading1" but human name "Heading 1"
        assert by_name["Heading 1"]["has_numbering"] is True, (
            "built-in Heading 1 wired to active numbering should be True"
        )

    async def test_ad_073_dotx_emits_tags_docx_does_not(self, tmp_path):
        """AD-073: .dotx emits adapter_tags with prescribed namespacing; .docx does not."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        dotx_path = _build_template_fixture(tmp_path, "tags.dotx")

        # Equivalent .docx (custom styles added but no template content type)
        doc = docx.Document()
        doc.add_paragraph("Intro", style="Heading 1")
        _add_custom_style(doc, "AppendixHeading", "Appendix Heading", "paragraph")
        docx_path = tmp_path / "tags.docx"
        doc.save(str(docx_path))

        dotx_result = await adapter.project(dotx_path)
        docx_result = await adapter.project(docx_path)

        tags = dotx_result.metadata["adapter_tags"]
        assert isinstance(tags, list)

        # Style-presence tags: custom styles only
        assert "template:style:Appendix Heading" in tags
        assert "template:style:Definitions Header" in tags
        assert "template:style:Annotation Char" in tags
        # Built-in styles must not appear in style-presence namespace
        assert "template:style:Heading 1" not in tags
        assert "template:style:Normal" not in tags

        # Numbering tags: any style with has_numbering=True
        assert "template:has_numbering:Definitions Header" in tags
        assert "template:has_numbering:Heading 1" in tags  # built-in wired
        assert "template:has_numbering:Appendix Heading" not in tags

        # Adapter declares its owned prefixes so ingestion can strip stale
        # adapter-owned tags on force re-ingest.
        assert dotx_result.metadata["adapter_tag_prefixes"] == ["template:"]

        # .docx does not emit adapter_tags
        assert "adapter_tags" not in docx_result.metadata
        assert "adapter_tag_prefixes" not in docx_result.metadata

    async def test_ad_074_dotx_synthesizes_non_empty_text(self, tmp_path):
        """AD-074: .dotx projection produces non-empty style-surface text."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()
        dotx_path = _build_template_fixture(tmp_path, "surface.dotx")

        result = await adapter.project(dotx_path)

        text = result.text
        assert text.strip(), "template projection must produce non-empty text"

        # First line identifies the artifact as a Word template and includes
        # the title (filename stem here; the helper does not inject a
        # Title-styled paragraph).
        first_line = text.splitlines()[0]
        assert "template" in first_line.lower()
        assert "surface" in first_line.lower() or "Surface" in first_line

        # Every custom style's human name appears in the text
        inventory = result.metadata["template_style_inventory"]
        custom_names = [e["name"] for e in inventory if e["is_custom"]]
        for name in custom_names:
            assert name in text, f"custom style {name!r} missing from synthesized text"

        # Built-in Heading 1 wiring is called out
        assert "auto-numbering" in text or "auto-numbered" in text
        assert "Heading 1" in text

        # Built-in unmodified styles (Normal, Header, Footer) are NOT listed
        # in the style-name sections -- they would flood every template's
        # text with identical keyword noise. (The text MAY mention them in
        # passing, e.g., via a basedOn chain, but the style-list sections
        # should not enumerate them.)
        styles_section_end = text.find("Built-in styles")
        styles_section = text[:styles_section_end] if styles_section_end >= 0 else text
        assert "Normal" not in styles_section
        assert ": Header," not in styles_section  # avoid matching "Header Char"
        assert ": Footer," not in styles_section

    async def test_ad_075_numbering_detail_resolved_from_abstract(self, tmp_path):
        """AD-075: numbering_detail carries num_id, abstract_num_id, ilvl,
        num_fmt, lvl_text, and suppressed sourced from the resolved
        numbering definition."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        # Build a fixture with distinct numbering definitions exercising
        # decimal at ilvl 0, upperRoman at ilvl 1, and a lvlOverride that
        # suppresses numbering (numFmt=none).
        doc = docx.Document()
        doc.add_paragraph("Placeholder", style="Heading 1")

        abstract_xml = """
        <w:abstractNum w:abstractNumId="300"
            xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
          <w:lvl w:ilvl="0">
            <w:start w:val="1"/>
            <w:numFmt w:val="decimal"/>
            <w:lvlText w:val="%1."/>
            <w:lvlJc w:val="left"/>
          </w:lvl>
          <w:lvl w:ilvl="1">
            <w:start w:val="1"/>
            <w:numFmt w:val="upperRoman"/>
            <w:lvlText w:val="%1.%2"/>
            <w:lvlJc w:val="left"/>
          </w:lvl>
        </w:abstractNum>
        """
        num_decimal = """
        <w:num w:numId="300"
            xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
          <w:abstractNumId w:val="300"/>
        </w:num>
        """
        num_roman = """
        <w:num w:numId="301"
            xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
          <w:abstractNumId w:val="300"/>
        </w:num>
        """
        num_suppressed = """
        <w:num w:numId="302"
            xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
          <w:abstractNumId w:val="300"/>
          <w:lvlOverride w:ilvl="0">
            <w:lvl w:ilvl="0">
              <w:start w:val="1"/>
              <w:numFmt w:val="none"/>
              <w:lvlText w:val=""/>
              <w:lvlJc w:val="left"/>
            </w:lvl>
          </w:lvlOverride>
        </w:num>
        """
        # Inject these into a fresh numbering part
        doc.add_paragraph("dummy", style="List Bullet")
        doc.element.body.remove(doc.element.body[-1])
        numbering_elm = doc.part.numbering_part.numbering_definitions._numbering
        for xml in (abstract_xml, num_decimal, num_roman, num_suppressed):
            numbering_elm.append(etree.fromstring(xml))

        _add_custom_style(doc, "DecimalHeading", "Decimal Heading", "paragraph", num_id=300)
        _add_custom_style(doc, "RomanSubheading", "Roman Subheading", "paragraph", num_id=301)
        _add_custom_style(doc, "SuppressedHeading", "Suppressed Heading", "paragraph", num_id=302)
        _add_custom_style(doc, "PlainBody", "Plain Body", "paragraph")

        # The default num_id=300 builds with ilvl=0 via _add_custom_style;
        # override RomanSubheading's ilvl to 1 by direct XML edit.
        roman_style = doc.styles["Roman Subheading"]
        numPr = roman_style.element.find(qn("w:pPr")).find(qn("w:numPr"))
        numPr.find(qn("w:ilvl")).set(qn("w:val"), "1")

        docx_tmp = tmp_path / "numdetail_source.docx"
        dotx_path = tmp_path / "numdetail.dotx"
        doc.save(str(docx_tmp))
        _convert_docx_to_dotx(docx_tmp, dotx_path)
        docx_tmp.unlink()

        result = await DocxAdapter().project(dotx_path)
        inventory = result.metadata["template_style_inventory"]
        by_id = {e["id"]: e for e in inventory}

        # Decimal heading
        dec = by_id["DecimalHeading"]
        assert dec["has_numbering"] is True
        detail = dec["numbering_detail"]
        assert set(detail.keys()) == {
            "num_id",
            "abstract_num_id",
            "ilvl",
            "num_fmt",
            "lvl_text",
            "suppressed",
        }
        assert detail["num_id"] == 300
        assert detail["abstract_num_id"] == 300
        assert detail["ilvl"] == 0
        assert detail["num_fmt"] == "decimal"
        assert detail["lvl_text"] == "%1."
        assert detail["suppressed"] is False

        # Roman subheading (same abstract, different ilvl)
        roman = by_id["RomanSubheading"]
        rdetail = roman["numbering_detail"]
        assert rdetail["num_id"] == 301
        assert rdetail["abstract_num_id"] == 300
        assert rdetail["ilvl"] == 1
        assert rdetail["num_fmt"] == "upperRoman"
        assert rdetail["lvl_text"] == "%1.%2"
        assert rdetail["suppressed"] is False

        # Suppressed heading: same abstract, lvlOverride forces numFmt=none
        sup = by_id["SuppressedHeading"]
        assert sup["has_numbering"] is True, (
            "style still references an active num; has_numbering remains True"
        )
        sdetail = sup["numbering_detail"]
        assert sdetail["num_id"] == 302
        assert sdetail["num_fmt"] == "none"
        assert sdetail["suppressed"] is True

        # Plain body has no numbering
        plain = by_id["PlainBody"]
        assert plain["has_numbering"] is False
        assert plain["numbering_detail"] is None

    async def test_ad_074_docx_projection_unchanged(self, tmp_path):
        """AD-074 (negative): .docx projection does not receive synthesized text."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        adapter = DocxAdapter()

        doc = docx.Document()
        doc.add_paragraph("Real Heading", style="Heading 1")
        doc.add_paragraph("Body paragraph content.")
        docx_path = tmp_path / "plain.docx"
        doc.save(str(docx_path))

        result = await adapter.project(docx_path)

        # Text contains only the body content, not template synthesis markers
        assert "Real Heading" in result.text
        assert "Body paragraph content." in result.text
        assert "Microsoft Word template" not in result.text
        assert "user-authored" not in result.text


# ── XLSX Adapter ──────────────────────────────────────────────────

try:
    import openpyxl

    _HAS_OPENPYXL = True
except ImportError:
    _HAS_OPENPYXL = False

requires_openpyxl = pytest.mark.skipif(not _HAS_OPENPYXL, reason="openpyxl not available")


def _make_xlsx(tmp_path: Path, filename: str = "test.xlsx") -> Path:
    """Create a minimal single-sheet workbook and return its path."""
    wb = openpyxl.Workbook()
    path = tmp_path / filename
    wb.save(str(path))
    wb.close()
    return path


def _make_multisheet_xlsx(
    tmp_path: Path,
    sheets_data: dict[str, list[list]],
    filename: str = "multi.xlsx",
) -> Path:
    """Create a workbook with named sheets and cell data.

    sheets_data: {"SheetName": [[row1_values], [row2_values], ...]}
    """
    wb = openpyxl.Workbook()
    # Remove default sheet
    wb.remove(wb.active)
    for sheet_name, rows in sheets_data.items():
        ws = wb.create_sheet(title=sheet_name)
        for row in rows:
            ws.append(row)
    path = tmp_path / filename
    wb.save(str(path))
    wb.close()
    return path


@requires_openpyxl
class TestXlsxAdapter:
    """AD-053 through AD-067: XLSX source adapter tests."""

    async def test_ad_053_basic_projection(self, tmp_path):
        """AD-053: Basic projection returns valid ProjectionResult."""
        from sage.source_adapters.xlsx_adapter import XlsxAdapter

        adapter = XlsxAdapter()
        path = _make_multisheet_xlsx(
            tmp_path,
            {"Sales": [["Product", "Revenue"], ["Widget", 100], ["Gadget", 200]]},
            filename="basic.xlsx",
        )

        result = await adapter.project(path)

        assert isinstance(result.text, str)
        assert len(result.text) > 0
        assert len(result.headings) == 1
        assert result.headings[0].text == "Sales"
        assert result.headings[0].level == 1
        assert isinstance(result.content_hash, str)
        assert len(result.content_hash) == 64  # SHA-256 hex
        assert result.adapter_version == XlsxAdapter.VERSION

    async def test_ad_054_multisheet_headings(self, tmp_path):
        """AD-054: Multiple sheets produce one level-1 HeadingNode each."""
        from sage.source_adapters.xlsx_adapter import XlsxAdapter

        adapter = XlsxAdapter()
        path = _make_multisheet_xlsx(
            tmp_path,
            {
                "Revenue": [["Q1", "Q2"], [100, 200]],
                "Expenses": [["Q1", "Q2"], [50, 80]],
                "Summary": [["Net"], [170]],
            },
        )

        result = await adapter.project(path)

        assert len(result.headings) == 3
        assert [h.text for h in result.headings] == ["Revenue", "Expenses", "Summary"]
        assert all(h.level == 1 for h in result.headings)

    async def test_ad_055_heading_paths_flat(self, tmp_path):
        """AD-055: Heading paths are sheet names only (no hierarchy)."""
        from sage.source_adapters.xlsx_adapter import XlsxAdapter

        adapter = XlsxAdapter()
        path = _make_multisheet_xlsx(
            tmp_path,
            {
                "Alpha": [["A"], [1]],
                "Beta": [["B"], [2]],
            },
        )

        result = await adapter.project(path)

        assert result.headings[0].path == "Alpha"
        assert result.headings[1].path == "Beta"
        assert " > " not in result.headings[0].path
        assert " > " not in result.headings[1].path

    async def test_ad_056_column_headers_in_content(self, tmp_path):
        """AD-056: First row cells retain their values and coordinates."""
        from sage.source_adapters.xlsx_adapter import XlsxAdapter

        adapter = XlsxAdapter()
        path = _make_multisheet_xlsx(
            tmp_path,
            {"Data": [["Name", "Age", "City"], ["Alice", 30, "NYC"]]},
            filename="headers.xlsx",
        )

        result = await adapter.project(path)

        assert all(
            value in result.headings[0].content
            for value in ("Name", "Age", "City", "A1", "B1", "C1")
        )

    async def test_ad_057_preview_rows_default(self, tmp_path):
        """AD-057: Default config includes all authored data rows."""
        from sage.source_adapters.xlsx_adapter import XlsxAdapter

        adapter = XlsxAdapter()
        rows = [["ID", "Value"]] + [[i, f"val_{i}"] for i in range(1, 9)]
        path = _make_multisheet_xlsx(tmp_path, {"Data": rows}, filename="preview.xlsx")

        result = await adapter.project(path)
        content = result.headings[0].content

        # Rows 1-5 present
        for i in range(1, 6):
            assert f"val_{i}" in content
        # The canonical projection includes all authored rows.
        for i in range(6, 9):
            assert f"val_{i}" in content

    async def test_ad_058_preview_rows_config(self, tmp_path):
        """AD-058: preview_rows remains accepted without truncating canonical data."""
        from sage.source_adapters.xlsx_adapter import XlsxAdapter

        adapter = XlsxAdapter()
        rows = [["ID", "Value"]] + [[i, f"val_{i}"] for i in range(1, 9)]
        path = _make_multisheet_xlsx(tmp_path, {"Data": rows}, filename="limited.xlsx")

        result = await adapter.project(path, config={"preview_rows": 2})
        content = result.headings[0].content

        assert "val_1" in content
        assert "val_2" in content
        assert "val_8" in content

    async def test_ad_059_dimensions_in_content(self, tmp_path):
        """AD-059: Stored dimensions describe the authored-cell envelope."""
        from sage.source_adapters.xlsx_adapter import XlsxAdapter

        adapter = XlsxAdapter()
        rows = [["A", "B", "C"]] + [[1, 2, 3]] * 20
        path = _make_multisheet_xlsx(tmp_path, {"Big": rows}, filename="dims.xlsx")

        result = await adapter.project(path)
        content = result.headings[0].content

        assert "C21" in content
        assert result.metadata["dimensions"]["Big"] == {"rows": 21, "columns": 3}

    async def test_ad_060_title_from_first_sheet(self, tmp_path):
        """AD-060: Title extracted from first sheet name."""
        from sage.source_adapters.xlsx_adapter import XlsxAdapter

        adapter = XlsxAdapter()
        path = _make_multisheet_xlsx(
            tmp_path,
            {"Quarterly Report": [["Q1"], [100]], "Details": [["X"], [1]]},
            filename="report.xlsx",
        )

        result = await adapter.project(path)
        assert result.title == "Quarterly Report"

    async def test_ad_061_title_fallback_to_filename(self, tmp_path):
        """AD-061: Default sheet name falls back to filename stem."""
        from sage.source_adapters.xlsx_adapter import XlsxAdapter

        adapter = XlsxAdapter()
        # openpyxl default sheet name is "Sheet"
        path = _make_xlsx(tmp_path, filename="my_data.xlsx")

        result = await adapter.project(path)
        assert result.title == "my_data"

    async def test_ad_062_content_hash_raw_bytes(self, tmp_path):
        """AD-062: content_hash is SHA-256 of raw .xlsx file bytes."""
        from sage.source_adapters.xlsx_adapter import XlsxAdapter

        adapter = XlsxAdapter()
        path = _make_multisheet_xlsx(
            tmp_path,
            {"Data": [["X"], [1]]},
            filename="hash_test.xlsx",
        )

        expected_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        result = await adapter.project(path)
        assert result.content_hash == expected_hash

    async def test_ad_063_source_modified_at(self, tmp_path):
        """AD-063: source_modified_at extracted from file mtime, timezone-aware."""
        from sage.source_adapters.xlsx_adapter import XlsxAdapter

        adapter = XlsxAdapter()
        path = _make_multisheet_xlsx(
            tmp_path,
            {"Data": [["X"], [1]]},
            filename="provenance.xlsx",
        )

        known_mtime = datetime(2023, 9, 1, 14, 0, 0, tzinfo=timezone.utc)
        os.utime(path, (path.stat().st_atime, known_mtime.timestamp()))

        result = await adapter.project(path)

        assert "source_modified_at" in result.metadata
        parsed = datetime.fromisoformat(result.metadata["source_modified_at"])
        assert parsed.tzinfo is not None
        assert abs((parsed - known_mtime).total_seconds()) < 1.0

    async def test_ad_064_empty_workbook(self, tmp_path):
        """AD-064: Empty workbook produces valid result with filename-stem title."""
        from sage.source_adapters.xlsx_adapter import XlsxAdapter

        adapter = XlsxAdapter()
        path = _make_xlsx(tmp_path, filename="empty_book.xlsx")

        result = await adapter.project(path)

        assert result.title == "empty_book"
        assert isinstance(result.text, str)
        assert isinstance(result.content_hash, str)
        assert len(result.content_hash) == 64

    async def test_ad_065_max_sheets_config(self, tmp_path):
        """AD-065: max_sheets config limits number of sheets projected."""
        from sage.source_adapters.xlsx_adapter import XlsxAdapter

        adapter = XlsxAdapter()
        sheets = {f"Sheet_{i}": [["Col"], [i]] for i in range(1, 6)}
        path = _make_multisheet_xlsx(tmp_path, sheets, filename="many.xlsx")

        result = await adapter.project(path, config={"max_sheets": 2})

        assert len(result.headings) == 2
        assert result.headings[0].text == "Sheet_1"
        assert result.headings[1].text == "Sheet_2"

    async def test_ad_066_sheet_metadata(self, tmp_path):
        """AD-066: metadata includes sheet_names, total_sheets, dimensions."""
        from sage.source_adapters.xlsx_adapter import XlsxAdapter

        adapter = XlsxAdapter()
        path = _make_multisheet_xlsx(
            tmp_path,
            {
                "Alpha": [["A", "B"], [1, 2], [3, 4]],
                "Beta": [["X"], [10]],
            },
        )

        result = await adapter.project(path)

        assert result.metadata["sheet_names"] == ["Alpha", "Beta"]
        assert result.metadata["total_sheets"] == 2
        assert "Alpha" in result.metadata["dimensions"]
        assert "Beta" in result.metadata["dimensions"]

    async def test_ad_067_full_text_concatenation(self, tmp_path):
        """AD-067: result.text concatenates all sheet projections with markdown headings."""
        from sage.source_adapters.xlsx_adapter import XlsxAdapter

        adapter = XlsxAdapter()
        path = _make_multisheet_xlsx(
            tmp_path,
            {
                "Revenue": [["Q1", "Q2"], [100, 200]],
                "Costs": [["Q1", "Q2"], [50, 80]],
            },
        )

        result = await adapter.project(path)

        # Sheet names appear as markdown headings in full text
        assert "# Revenue" in result.text
        assert "# Costs" in result.text
        # Content from both sheets present
        assert "100" in result.text
        assert "50" in result.text


# ── PDF Adapter ───────────────────────────────────────────────────

try:
    import pdfplumber as _pdfplumber  # noqa: F401
    import pypdf as _pypdf  # noqa: F401

    _HAS_PDFPLUMBER = True
except ImportError:
    _HAS_PDFPLUMBER = False

try:
    from reportlab.pdfgen import canvas as _rl_canvas  # noqa: F401

    _HAS_REPORTLAB = True
except ImportError:
    _HAS_REPORTLAB = False

try:
    from PIL import Image as _PilImage  # noqa: F401

    _HAS_PIL = True
except ImportError:
    _HAS_PIL = False

try:
    import ocrmypdf as _ocrmypdf  # noqa: F401

    _HAS_OCRMYPDF = True
except ImportError:
    _HAS_OCRMYPDF = False

import shutil as _shutil_for_ocr  # noqa: E402 -- grouped with PDF section

_HAS_OCR_BINARIES = bool(_shutil_for_ocr.which("tesseract") and _shutil_for_ocr.which("gs"))


requires_pdf = pytest.mark.skipif(
    not (_HAS_PDFPLUMBER and _HAS_REPORTLAB),
    reason="pdfplumber, pypdf, or reportlab not available",
)
requires_pdf_with_image = pytest.mark.skipif(
    not (_HAS_PDFPLUMBER and _HAS_REPORTLAB and _HAS_PIL),
    reason="pdfplumber, pypdf, reportlab, or Pillow not available",
)
requires_ocr = pytest.mark.skipif(
    not (_HAS_OCRMYPDF and _HAS_OCR_BINARIES),
    reason="ocrmypdf or tesseract/ghostscript not available",
)


def _draw_paragraph_lines(c, lines: list[str], start_y: int = 750) -> None:
    """Draw lines of text on the current page, top-down."""
    y = start_y
    for line in lines:
        c.drawString(72, y, line)
        y -= 14


def _make_pdf_with_pages(
    path: Path,
    pages: list[list[str]],
    info_title: str | None = None,
) -> Path:
    """Create a multi-page PDF with given lines per page.

    pages: [[line1, line2, ...], [line1, line2, ...], ...]
    Each inner list is the lines of one page.
    """
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas

    c = canvas.Canvas(str(path), pagesize=letter)
    # reportlab defaults /Info /Title to "untitled" if not set; explicitly
    # clear it when the caller wants no /Info /Title.
    c.setTitle(info_title if info_title is not None else "")
    for page_lines in pages:
        _draw_paragraph_lines(c, page_lines)
        c.showPage()
    c.save()
    return path


def _make_pdf_with_outline(
    path: Path,
    outline: list[tuple[int, str, int]],
    pages: list[list[str]],
    info_title: str | None = None,
) -> Path:
    """Create a multi-page PDF with a bookmark outline.

    outline: list of (level_1_indexed, title, page_index_0_indexed).
    pages: text lines per page.
    """
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas

    c = canvas.Canvas(str(path), pagesize=letter)
    # reportlab defaults /Info /Title to "untitled" if not set; explicitly
    # clear it when the caller wants no /Info /Title.
    c.setTitle(info_title if info_title is not None else "")

    bookmarks_per_page: dict[int, list[tuple[int, str, str]]] = {}
    for idx, (level, title, page_idx) in enumerate(outline):
        key = f"BM_{idx}"
        bookmarks_per_page.setdefault(page_idx, []).append((level, title, key))

    parent_keys: list[str] = []
    parent_levels: list[int] = []

    for page_idx, page_lines in enumerate(pages):
        for level, title, key in bookmarks_per_page.get(page_idx, []):
            c.bookmarkPage(key)
            while parent_levels and parent_levels[-1] >= level:
                parent_keys.pop()
                parent_levels.pop()
            c.addOutlineEntry(title, key, level=level - 1, closed=False)
            parent_keys.append(key)
            parent_levels.append(level)
        _draw_paragraph_lines(c, page_lines)
        c.showPage()

    c.showOutline()
    c.save()
    return path


def _make_scanned_pdf(path: Path, image_caption: str = "scanned text") -> Path:
    """Create a single-page PDF whose only content is a rasterized image.

    No text drawing operations are performed, so pdfplumber extracts an
    empty (or near-empty) text layer.
    """
    from PIL import Image, ImageDraw
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas

    img_path = path.with_suffix(".png")
    img = Image.new("RGB", (400, 100), color="white")
    draw = ImageDraw.Draw(img)
    draw.text((10, 40), image_caption, fill="black")
    img.save(img_path)

    c = canvas.Canvas(str(path), pagesize=letter)
    c.setTitle("")
    c.drawImage(str(img_path), 72, 600, width=400, height=100)
    c.showPage()
    c.save()
    img_path.unlink()
    return path


def _make_encrypted_pdf(path: Path, body_text: str = "encrypted content") -> Path:
    """Create a PDF and encrypt it with an owner password."""
    import pypdf
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas

    plain_path = path.with_suffix(".plain.pdf")
    c = canvas.Canvas(str(plain_path), pagesize=letter)
    c.drawString(72, 720, body_text)
    c.showPage()
    c.save()

    reader = pypdf.PdfReader(str(plain_path))
    writer = pypdf.PdfWriter(clone_from=reader)
    writer.encrypt(user_password="userpw", owner_password="ownerpw")
    with open(path, "wb") as f:
        writer.write(f)
    plain_path.unlink()
    return path


def _make_zero_page_pdf(path: Path) -> Path:
    """Create a structurally-valid PDF with zero pages."""
    import pypdf

    writer = pypdf.PdfWriter()
    with open(path, "wb") as f:
        writer.write(f)
    return path


def _make_corrupt_pdf(path: Path) -> Path:
    """Create a file that begins with a PDF header but is not a valid PDF."""
    path.write_bytes(b"%PDF-1.7\nthis is not a valid PDF body content\n")
    return path


def _make_malformed_xref_pdf(path: Path) -> Path:
    """Create a minimal PDF with intentionally-wrong xref offsets.

    pypdf reads such PDFs by falling back to an object scan; the recovery
    succeeds but emits stderr warnings ("incorrect startxref pointer",
    "parsing for Object Streams", or similar). The adapter is required to
    suppress these.
    """
    pdf_bytes = (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792]"
        b" /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n"
        b"4 0 obj\n<< /Length 55 >>\nstream\n"
        b"BT /F1 12 Tf 50 700 Td (MALFORMED_XREF_BODY) Tj ET\n"
        b"endstream\nendobj\n"
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n"
        b"xref\n0 6\n"
        b"0000000000 65535 f \n"
        b"0000000999 00000 n \n"
        b"0000000999 00000 n \n"
        b"0000000999 00000 n \n"
        b"0000000999 00000 n \n"
        b"0000000999 00000 n \n"
        b"trailer\n<< /Size 6 /Root 1 0 R >>\n"
        b"startxref\n500\n%%EOF\n"
    )
    path.write_bytes(pdf_bytes)
    return path


# Unit tests for the PDF adapter's CID safe-decode helper.


def test_decode_safe_cid_decodes_ascii_range():
    from sage.source_adapters.pdf_adapter import _decode_safe_cid

    cid_form = (
        "(cid:77)(cid:65)(cid:76)(cid:70)(cid:79)(cid:82)(cid:77)"
        "(cid:69)(cid:68)(cid:95)(cid:88)(cid:82)(cid:69)(cid:70)"
        "(cid:95)(cid:66)(cid:79)(cid:68)(cid:89)"
    )
    assert _decode_safe_cid(cid_form) == "MALFORMED_XREF_BODY"


def test_decode_safe_cid_preserves_non_ascii_cids():
    from sage.source_adapters.pdf_adapter import _decode_safe_cid

    assert _decode_safe_cid("(cid:200)(cid:300)") == "(cid:200)(cid:300)"


def test_decode_safe_cid_preserves_control_range_cids():
    from sage.source_adapters.pdf_adapter import _decode_safe_cid

    assert _decode_safe_cid("(cid:0)(cid:7)(cid:31)") == "(cid:0)(cid:7)(cid:31)"


def test_decode_safe_cid_passthrough_unicode():
    from sage.source_adapters.pdf_adapter import _decode_safe_cid

    assert _decode_safe_cid("Hello world") == "Hello world"


def test_decode_safe_cid_mixed_safe_and_unsafe():
    from sage.source_adapters.pdf_adapter import _decode_safe_cid

    assert _decode_safe_cid("(cid:65)hello(cid:200)world(cid:66)") == "Ahello(cid:200)worldB"


@requires_pdf
class TestPdfAdapter:
    """AD-076 through AD-094: PDF source adapter tests (v0.1, native-text only)."""

    # ── Section 8.1 — Registration & basic projection ────────────

    def test_ad_076_extension_registration(self):
        """AD-076: PdfAdapter registers .pdf as a supported extension."""
        import re

        from sage.source_adapters.pdf_adapter import PdfAdapter

        assert PdfAdapter.EXTENSIONS == [".pdf"]
        assert isinstance(PdfAdapter.VERSION, str)
        assert re.match(r"^\d+\.\d+\.\d+$", PdfAdapter.VERSION)

    async def test_ad_077_native_text_flat_projection(self, tmp_path):
        """AD-077: Native-text PDF without outline produces single flat heading."""
        from sage.source_adapters.pdf_adapter import PdfAdapter

        path = _make_pdf_with_pages(
            tmp_path / "flat.pdf",
            pages=[["UNIQUE_BODY_MARKER hello there", "second line"]],
        )
        adapter = PdfAdapter()
        result = await adapter.project(path)

        assert "UNIQUE_BODY_MARKER" in result.text
        assert len(result.headings) == 1
        assert result.headings[0].level == 1
        assert result.headings[0].path == result.title
        assert "UNIQUE_BODY_MARKER" in result.headings[0].content

    async def test_ad_078_content_hash_is_sha256_of_bytes(self, tmp_path):
        """AD-078: content_hash is SHA-256 hex of raw source bytes."""
        import hashlib

        from sage.source_adapters.pdf_adapter import PdfAdapter

        path = _make_pdf_with_pages(tmp_path / "hash.pdf", pages=[["hash test body"]])
        adapter = PdfAdapter()
        result = await adapter.project(path)

        expected = hashlib.sha256(path.read_bytes()).hexdigest()
        assert result.content_hash == expected
        assert len(result.content_hash) == 64
        assert result.content_hash == result.content_hash.lower()

    # ── Section 8.2 — Provenance & metadata ──────────────────────

    async def test_ad_079_source_modified_at_from_mtime(self, tmp_path):
        """AD-079: source_modified_at extracted from file mtime."""
        import os
        from datetime import datetime, timezone

        from sage.source_adapters.pdf_adapter import PdfAdapter

        path = _make_pdf_with_pages(tmp_path / "mtime.pdf", pages=[["mtime test"]])
        # Set a known mtime
        target_ts = datetime(2025, 6, 15, 12, 30, 0, tzinfo=timezone.utc).timestamp()
        os.utime(path, (target_ts, target_ts))

        adapter = PdfAdapter()
        result = await adapter.project(path)

        assert isinstance(result.metadata["source_modified_at"], str)
        parsed = datetime.fromisoformat(result.metadata["source_modified_at"])
        assert parsed.tzinfo is not None
        assert (
            abs((parsed - datetime.fromtimestamp(target_ts, tz=timezone.utc)).total_seconds()) < 1
        )

    async def test_ad_080_page_count_metadata(self, tmp_path):
        """AD-080: page_count metadata reflects actual page count."""
        from sage.source_adapters.pdf_adapter import PdfAdapter

        path = _make_pdf_with_pages(
            tmp_path / "multipage.pdf",
            pages=[[f"page {i} body"] for i in range(7)],
        )
        adapter = PdfAdapter()
        result = await adapter.project(path)

        assert result.metadata["page_count"] == 7
        assert result.metadata["pages_extracted"] == 7
        assert "pdf:truncated" not in result.metadata.get("adapter_tags", [])

    # ── Section 8.3 — Title priority chain ───────────────────────

    async def test_ad_081_title_from_info_title(self, tmp_path):
        """AD-081: Title resolves from /Info /Title when present (priority 1)."""
        from sage.source_adapters.pdf_adapter import PdfAdapter

        path = _make_pdf_with_outline(
            tmp_path / "info_title.pdf",
            outline=[(1, "Outline Heading 1", 0)],
            pages=[["First Line Title", "more body"]],
            info_title="Set Via Info",
        )
        adapter = PdfAdapter()
        result = await adapter.project(path)

        assert result.title == "Set Via Info"

    async def test_ad_082_title_from_first_outline_entry(self, tmp_path):
        """AD-082: Title falls back to first outline entry when /Info absent."""
        from sage.source_adapters.pdf_adapter import PdfAdapter

        path = _make_pdf_with_outline(
            tmp_path / "outline_title.pdf",
            outline=[(1, "Outline Heading 1", 0)],
            pages=[["First Line Title", "more body"]],
            info_title=None,
        )
        adapter = PdfAdapter()
        result = await adapter.project(path)

        assert result.title == "Outline Heading 1"

    async def test_ad_083_title_from_first_body_line(self, tmp_path):
        """AD-083: Title falls back to first body line <=120 chars."""
        from sage.source_adapters.pdf_adapter import PdfAdapter

        path = _make_pdf_with_pages(
            tmp_path / "body_title.pdf",
            pages=[["First Line Title", "more content here"]],
            info_title=None,
        )
        adapter = PdfAdapter()
        result = await adapter.project(path)

        assert result.title == "First Line Title"

    async def test_ad_084_title_falls_back_to_filename(self, tmp_path):
        """AD-084: Title falls back to filename stem when no usable line."""
        from sage.source_adapters.pdf_adapter import PdfAdapter

        long_line = "X" * 200
        path = _make_pdf_with_pages(
            tmp_path / "long-leading-line.pdf",
            pages=[[long_line]],
            info_title=None,
        )
        adapter = PdfAdapter()
        result = await adapter.project(path)

        assert result.title == "long-leading-line"

    # ── Section 8.4 — Outline handling ───────────────────────────

    async def test_ad_085_outline_produces_nested_headings(self, tmp_path):
        """AD-085: Outlined PDF produces HeadingNodes mirroring outline structure."""
        from sage.source_adapters.pdf_adapter import PdfAdapter

        path = _make_pdf_with_outline(
            tmp_path / "outlined.pdf",
            outline=[
                (1, "Intro", 0),
                (2, "Background", 1),
                (3, "Prior Art", 2),
            ],
            pages=[
                ["INTRO_BODY"],
                ["BACKGROUND_BODY"],
                ["PRIOR_ART_BODY"],
            ],
            info_title="Outlined Doc",
        )
        adapter = PdfAdapter()
        result = await adapter.project(path)

        assert len(result.headings) == 3
        assert result.headings[0].level == 1
        assert result.headings[0].text == "Intro"
        assert result.headings[0].path == "Intro"
        assert "INTRO_BODY" in result.headings[0].content

        assert result.headings[1].level == 2
        assert result.headings[1].path == "Intro > Background"
        assert "BACKGROUND_BODY" in result.headings[1].content

        assert result.headings[2].level == 3
        assert result.headings[2].path == "Intro > Background > Prior Art"
        assert "PRIOR_ART_BODY" in result.headings[2].content

    async def test_ad_086_has_outline_metadata_and_tag(self, tmp_path):
        """AD-086: has_outline=True and pdf:has_outline tag emitted with outline."""
        from sage.source_adapters.pdf_adapter import PdfAdapter

        outlined = _make_pdf_with_outline(
            tmp_path / "with_outline.pdf",
            outline=[(1, "Section 1", 0)],
            pages=[["body"]],
            info_title="With Outline",
        )
        no_outline = _make_pdf_with_pages(
            tmp_path / "no_outline.pdf",
            pages=[["body"]],
            info_title="No Outline",
        )
        adapter = PdfAdapter()

        outlined_result = await adapter.project(outlined)
        no_outline_result = await adapter.project(no_outline)

        assert outlined_result.metadata["has_outline"] is True
        assert "pdf:has_outline" in outlined_result.metadata.get("adapter_tags", [])
        assert no_outline_result.metadata["has_outline"] is False
        assert "pdf:has_outline" not in no_outline_result.metadata.get("adapter_tags", [])

    async def test_ad_087_outline_depth_cap_drops_deeper_entries(self, tmp_path):
        """AD-087: Outline depth cap (10) drops deeper entries; text preserved in ancestor."""
        from sage.source_adapters.pdf_adapter import PdfAdapter

        outline = [(level, f"Level{level}", level - 1) for level in range(1, 13)]
        pages = [[f"BODY_L{level}"] for level in range(1, 13)]

        path = _make_pdf_with_outline(
            tmp_path / "deep.pdf",
            outline=outline,
            pages=pages,
            info_title="Deep Outline",
        )
        adapter = PdfAdapter()
        result = await adapter.project(path)

        assert max(node.level for node in result.headings) == 10
        heading_texts = [node.text for node in result.headings]
        assert "Level11" not in heading_texts
        assert "Level12" not in heading_texts

        level10_node = next(n for n in result.headings if n.level == 10)
        assert "BODY_L11" in level10_node.content
        assert "BODY_L12" in level10_node.content

    # ── Section 8.5 — Scanned-PDF OCR pre-pass ────────────────────

    @requires_pdf_with_image
    @requires_ocr
    async def test_ad_088_scanned_pdf_produces_text_with_ocr_applied_tag(self, tmp_path):
        """AD-088: Scanned PDF gets inline OCR; projection has text and pdf:ocr_applied."""
        from sage.source_adapters.pdf_adapter import PdfAdapter

        path = _make_scanned_pdf(tmp_path / "scanned-doc.pdf")
        adapter = PdfAdapter()
        result = await adapter.project(path)

        assert result.text != "", "OCR pre-pass must produce non-empty text"
        adapter_tags = result.metadata.get("adapter_tags", [])
        assert "pdf:ocr_applied" in adapter_tags
        assert "pdf:scanned" not in adapter_tags
        assert "pdf:ocr_no_text" not in adapter_tags

    @requires_pdf_with_image
    @requires_ocr
    async def test_ad_089_adapter_tag_prefixes_declared(self, tmp_path):
        """AD-089: adapter_tag_prefixes declares ['pdf:'] for the OCR'd path too."""
        from sage.source_adapters.pdf_adapter import PdfAdapter

        outlined = _make_pdf_with_outline(
            tmp_path / "outlined_for_prefixes.pdf",
            outline=[(1, "Section 1", 0)],
            pages=[["body"]],
            info_title="With Outline",
        )
        scanned = _make_scanned_pdf(tmp_path / "scanned_for_prefixes.pdf")
        adapter = PdfAdapter()

        outlined_result = await adapter.project(outlined)
        scanned_result = await adapter.project(scanned)

        assert outlined_result.metadata.get("adapter_tag_prefixes") == ["pdf:"]
        assert scanned_result.metadata.get("adapter_tag_prefixes") == ["pdf:"]

    @requires_pdf_with_image
    async def test_ad_ocr_offloaded_to_worker_thread(self, tmp_path, monkeypatch):
        """OCR runs on the dedicated ``sage-ocr`` executor thread, not the event
        loop. The blocking pre-pass must be dispatched via run_in_executor like
        the embedding/abstraction stages, so a large scan cannot stall the loop
        (and the container liveness probe) mid-ingest. Monkeypatching the OCR
        step lets this run without the real toolchain."""
        import threading

        from sage.source_adapters import pdf_adapter as pdf_adapter_mod
        from sage.source_adapters.pdf_adapter import PdfAdapter

        recorded: dict[str, threading.Thread] = {}

        def _spy_ocr(source_path):
            # Record the thread the OCR pre-pass runs on, then hand back a PDF
            # carrying known text so the post-OCR re-extraction yields a real
            # pdf:ocr_applied projection (proving the offload is transparent).
            recorded["thread"] = threading.current_thread()
            out = tmp_path / "ocr-output.pdf"
            _make_pdf_with_pages(out, [["OCRDONE marker text"]])
            return out

        monkeypatch.setattr(pdf_adapter_mod, "_ocr_to_tempfile", _spy_ocr)

        path = _make_scanned_pdf(tmp_path / "scanned-offload.pdf")
        result = await PdfAdapter().project(path)

        worker = recorded.get("thread")
        assert worker is not None, "the OCR pre-pass never ran"
        assert worker is not threading.main_thread(), (
            "OCR ran on the main thread (still on the loop)"
        )
        assert worker.name.startswith("sage-ocr"), (
            f"OCR ran off the dedicated executor: thread={worker.name!r}"
        )
        # Offload is transparent to projection output.
        assert "pdf:ocr_applied" in result.metadata.get("adapter_tags", [])
        assert "OCRDONE" in result.text

    @requires_pdf_with_image
    async def test_ad_ocr_bounds_passed_to_ocrmypdf(self, tmp_path, monkeypatch):
        """The OCR call is bounded for the cor-prod container (2 vCPU / 4 GiB
        alongside the resident embedder): ``ocrmypdf.ocr`` receives an explicit
        ``jobs`` worker cap and a per-page ``tesseract_timeout``. A future edit
        that drops the bounds would let a large scan fan out unbounded."""
        import sys
        import types
        from pathlib import Path

        from sage.source_adapters import pdf_adapter as pdf_adapter_mod
        from sage.source_adapters.pdf_adapter import PdfAdapter

        captured: dict[str, object] = {}

        def _capturing_ocr(input_path, output_path, *args, **kwargs):
            captured.update(kwargs)
            Path(output_path).write_bytes(b"%PDF-1.4\n%%EOF\n")

        fake_ocrmypdf = types.ModuleType("ocrmypdf")
        fake_ocrmypdf.ocr = _capturing_ocr
        monkeypatch.setitem(sys.modules, "ocrmypdf", fake_ocrmypdf)

        # First extraction (against the source) trips is_scanned; the second
        # (against the OCR output) returns empty so we do not need a real OCR'd
        # PDF -- the assertion is on the kwargs the OCR call received.
        original_extract = pdf_adapter_mod._extract_from_path
        calls = {"n": 0}

        def _stub_extract(p, max_pages):
            calls["n"] += 1
            return original_extract(p, max_pages) if calls["n"] == 1 else ([""], [], None, 1, 1)

        monkeypatch.setattr(pdf_adapter_mod, "_extract_from_path", _stub_extract)

        path = _make_scanned_pdf(tmp_path / "scanned-bounds.pdf")
        await PdfAdapter().project(path)

        assert "jobs" in captured, "ocrmypdf.ocr must receive an explicit jobs worker cap"
        assert captured["jobs"] == 1, f"jobs not bounded to 1: {captured.get('jobs')!r}"
        assert "tesseract_timeout" in captured, "ocrmypdf.ocr must receive a per-page timeout"
        assert isinstance(captured["tesseract_timeout"], (int, float))
        assert captured["tesseract_timeout"] > 0

    @requires_pdf_with_image
    async def test_ad_095_scanned_pdf_without_ocrmypdf_raises(self, tmp_path, monkeypatch):
        """AD-095: Scanned PDF with ocrmypdf unimportable raises ValueError naming [ocr] extra."""
        import sys

        from sage.source_adapters.pdf_adapter import PdfAdapter

        # Force the lazy `import ocrmypdf` inside the OCR helper to fail.
        monkeypatch.setitem(sys.modules, "ocrmypdf", None)

        path = _make_scanned_pdf(tmp_path / "scanned-noocr.pdf")
        adapter = PdfAdapter()

        with pytest.raises(ValueError) as exc_info:
            await adapter.project(path)

        message = str(exc_info.value)
        assert "[ocr]" in message
        assert "tesseract" in message
        assert "ghostscript" in message

    @requires_pdf_with_image
    async def test_ad_096_ocrmypdf_runtime_error_raises_and_cleans_tempfile(
        self, tmp_path, monkeypatch
    ):
        """AD-096: ocrmypdf.ocr raising mid-call → ValueError; tempfile is unlinked."""
        import sys
        import tempfile as _tempfile
        import types
        from pathlib import Path

        from sage.source_adapters import pdf_adapter as pdf_adapter_mod
        from sage.source_adapters.pdf_adapter import PdfAdapter

        # Fake ocrmypdf module whose .ocr() raises mid-call.
        fake_ocrmypdf = types.ModuleType("ocrmypdf")

        def _failing_ocr(*args, **kwargs):
            raise RuntimeError("simulated tesseract failure")

        fake_ocrmypdf.ocr = _failing_ocr
        monkeypatch.setitem(sys.modules, "ocrmypdf", fake_ocrmypdf)

        # Capture the tempfile path the helper creates so we can assert
        # it has been unlinked after the raise propagates.
        captured_paths: list[str] = []
        real_named_tempfile = _tempfile.NamedTemporaryFile

        def _spy_named_tempfile(*args, **kwargs):
            handle = real_named_tempfile(*args, **kwargs)
            captured_paths.append(handle.name)
            return handle

        monkeypatch.setattr(pdf_adapter_mod.tempfile, "NamedTemporaryFile", _spy_named_tempfile)

        path = _make_scanned_pdf(tmp_path / "scanned-runtime-error.pdf")
        adapter = PdfAdapter()

        with pytest.raises(ValueError, match="OCR failed for"):
            await adapter.project(path)

        assert captured_paths, "OCR helper must allocate a tempfile before invoking ocrmypdf"
        for p in captured_paths:
            assert not Path(p).exists(), f"tempfile {p} leaked after OCR failure"

    @requires_pdf_with_image
    async def test_ad_097_ocr_yields_no_text_emits_ocr_no_text_tag(self, tmp_path, monkeypatch):
        """AD-097: OCR succeeds but yields no extractable text → pdf:ocr_no_text tag."""
        import sys
        import types

        from sage.source_adapters import pdf_adapter as pdf_adapter_mod
        from sage.source_adapters.pdf_adapter import PdfAdapter

        # Stub ocrmypdf so the OCR call is a no-op (succeeds without touching the file).
        fake_ocrmypdf = types.ModuleType("ocrmypdf")

        def _noop_ocr(input_path, output_path, *args, **kwargs):
            # Make the output path a valid (if empty) PDF so any unlink in
            # the success path succeeds; content is irrelevant because we
            # also stub the post-OCR extraction.
            from pathlib import Path

            Path(output_path).write_bytes(b"%PDF-1.4\n%%EOF\n")

        fake_ocrmypdf.ocr = _noop_ocr
        monkeypatch.setitem(sys.modules, "ocrmypdf", fake_ocrmypdf)

        # Wrap _extract_from_path: first call (against the source) runs the
        # real extraction so is_scanned trips; second call (against the
        # OCR tempfile) returns empty page texts to simulate a blank scan.
        original_extract = pdf_adapter_mod._extract_from_path
        call_count = {"n": 0}

        def _stub_extract(path, max_pages):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return original_extract(path, max_pages)
            return ([""], [], None, 1, 1)

        monkeypatch.setattr(pdf_adapter_mod, "_extract_from_path", _stub_extract)

        path = _make_scanned_pdf(tmp_path / "scanned-blank.pdf")
        adapter = PdfAdapter()
        result = await adapter.project(path)

        assert call_count["n"] == 2, "OCR path must invoke _extract_from_path twice"
        assert result.text == ""
        assert result.headings == []
        adapter_tags = result.metadata.get("adapter_tags", [])
        assert "pdf:ocr_no_text" in adapter_tags
        assert "pdf:ocr_applied" not in adapter_tags
        assert "pdf:scanned" not in adapter_tags

    @pytest.mark.parametrize(
        "tempdir, env_tmpdir, expected_kind",
        [
            ("/tmp", "/tmp/x", "cache"),  # (A) under /tmp, $TMPDIR under /tmp -> ~/.cache
            ("/tmp", "/var/folders/safe", "env"),  # (B) under /tmp, $TMPDIR off /tmp -> $TMPDIR
            ("/var/folders/zz", "/tmp/x", "none"),  # (C) already off /tmp -> no-op (None)
        ],
    )
    async def test_ad_107_safe_ocr_tempdir_selection(
        self, monkeypatch, tempdir, env_tmpdir, expected_kind
    ):
        """AD-107: safe_ocr_tempdir picks a non-/tmp base only when the process
        temp dir resolves under /tmp; otherwise it is a no-op."""
        import os
        import tempfile

        from sage.source_adapters import _ocr as ocr_mod

        # Keep the selector hermetic: never touch the real filesystem.
        monkeypatch.setattr(ocr_mod.os, "makedirs", lambda *a, **k: None)
        monkeypatch.setattr(tempfile, "tempdir", tempdir, raising=False)
        monkeypatch.setenv("TMPDIR", env_tmpdir)

        result = ocr_mod.safe_ocr_tempdir()

        if expected_kind == "cache":
            assert result == os.path.expanduser("~/.cache")
            assert not result.startswith(("/tmp", "/private/tmp"))
        elif expected_kind == "env":
            assert result == env_tmpdir
            assert not result.startswith(("/tmp", "/private/tmp"))
        else:
            assert result is None

    async def test_ad_108_ocr_intermediate_raster_routed_off_tmp(self, tmp_path, monkeypatch):
        """AD-108: _ocr_to_tempfile routes the OCR intermediate raster and the
        output tempfile off /tmp when the process temp dir resolves under /tmp
        (leptonica cannot read a /tmp-rooted raster on macOS)."""
        import sys
        import tempfile
        import types
        from pathlib import Path

        from sage.source_adapters import pdf_adapter as pdf_adapter_mod

        # Force the failure precondition: process temp dir under /tmp.
        monkeypatch.setattr(tempfile, "tempdir", "/tmp", raising=False)
        monkeypatch.setenv("TMPDIR", "/tmp/cas-regress")

        # Positive control: prove the precondition is real, so a pass below
        # reflects the adapter's rerouting, not a coincidentally-safe env.
        assert tempfile.gettempdir().startswith("/tmp")

        # Fake ocrmypdf records the effective tempdir at the moment ocr() runs.
        seen: dict[str, str] = {}
        fake_ocrmypdf = types.ModuleType("ocrmypdf")

        def _spy_ocr(input_path, output_path, *args, **kwargs):
            seen["tempdir"] = tempfile.gettempdir()
            Path(output_path).write_bytes(b"%PDF-1.4\n%%EOF\n")

        fake_ocrmypdf.ocr = _spy_ocr
        monkeypatch.setitem(sys.modules, "ocrmypdf", fake_ocrmypdf)

        src = tmp_path / "scanned.pdf"
        src.write_bytes(b"%PDF-1.4 dummy")

        out = pdf_adapter_mod._ocr_to_tempfile(src)
        try:
            assert "tempdir" in seen, "ocrmypdf.ocr must have been invoked"
            assert not seen["tempdir"].startswith(("/tmp", "/private/tmp")), (
                "OCR intermediates must be routed off /tmp"
            )
            assert not str(out).startswith(("/tmp", "/private/tmp")), (
                "OCR output tempfile must be routed off /tmp"
            )
        finally:
            out.unlink(missing_ok=True)

    @requires_pdf_with_image
    async def test_ad_129_post_ocr_extraction_failure_names_the_source_pdf(
        self, tmp_path, monkeypatch
    ):
        """A re-extraction that fails on the OCR output names the caller's file.

        The scanned branch OCRs to a tempfile and re-extracts from it through
        the same helper the native-text path uses, so that helper names the
        tempfile -- in the message prefix, not merely inside a nested library
        text. The projection seam cannot repair it: the seam substitutes the
        path it handed the adapter, and this one was created afterwards.

        Anti-coincidental-pass: the stub writes an unreadable PDF and lets the
        real extractor fail, rather than stubbing the extractor to raise. Only
        the real path reaches the four raises that interpolate the file, so a
        stubbed raise would leave them unverified. Asserting pypdf's own
        wording survives pins that the location was substituted rather than the
        message replaced; the tempfile assertion is the discriminator, since
        the caller's path also appears in the disclosing form.
        """
        import sys
        import tempfile as _tempfile
        import types
        from pathlib import Path

        from sage.source_adapters import pdf_adapter as pdf_adapter_mod
        from sage.source_adapters.pdf_adapter import PdfAdapter

        created: list[str] = []
        real_named_tempfile = _tempfile.NamedTemporaryFile

        def _spy_named_tempfile(*args, **kwargs):
            handle = real_named_tempfile(*args, **kwargs)
            created.append(handle.name)
            return handle

        monkeypatch.setattr(pdf_adapter_mod.tempfile, "NamedTemporaryFile", _spy_named_tempfile)

        fake_ocrmypdf = types.ModuleType("ocrmypdf")

        def _ocr_to_garbage(input_path, output_path, *args, **kwargs):
            Path(output_path).write_bytes(b"%PDF-1.4 truncated and unreadable")

        fake_ocrmypdf.ocr = _ocr_to_garbage
        monkeypatch.setitem(sys.modules, "ocrmypdf", fake_ocrmypdf)

        path = _make_scanned_pdf(tmp_path / "scanned-bad-ocr-output.pdf")

        with pytest.raises(ValueError) as excinfo:
            await PdfAdapter().project(path)
        message = str(excinfo.value)

        # The precondition the test rests on: OCR really ran and allocated the
        # tempfile whose spelling is at issue.
        assert created, "the scanned branch must allocate an OCR tempfile"
        assert "Failed to open PDF" in message, message
        assert str(path) in message, message
        for scratch in created:
            assert scratch not in message, message

    @requires_pdf_with_image
    async def test_ad_130_ocr_tool_failure_names_the_source_not_its_output(
        self, tmp_path, monkeypatch
    ):
        """An OCR tool error naming its own output file is respelled.

        The prefix names the caller's file by construction, so the disclosure
        rides in the tool's interpolated text. AD-096 pins the same branch for
        tempfile cleanup with a message that names nothing; this pins the
        spelling for one that does.

        Anti-coincidental-pass: the stub's message embeds the output path it
        was handed, read off the argument at raise time rather than written as
        a fixed string, so a message that never named the tempfile could not
        discriminate. The surviving-diagnosis assertion fails an implementation
        that drops the tool's text instead of substituting the path. And the
        marker is asserted absent, which is what separates this from the
        sibling redaction: the output file sits under the temp base, so
        redaction alone satisfies the leak assertion, and without this the
        respell could be deleted with the test still green.
        """
        import sys
        import tempfile as _tempfile
        import types

        from sage.source_adapters import pdf_adapter as pdf_adapter_mod
        from sage.source_adapters.base import TEMP_LOCATION_MARKER
        from sage.source_adapters.pdf_adapter import PdfAdapter

        created: list[str] = []
        real_named_tempfile = _tempfile.NamedTemporaryFile

        def _spy_named_tempfile(*args, **kwargs):
            handle = real_named_tempfile(*args, **kwargs)
            created.append(handle.name)
            return handle

        monkeypatch.setattr(pdf_adapter_mod.tempfile, "NamedTemporaryFile", _spy_named_tempfile)

        fake_ocrmypdf = types.ModuleType("ocrmypdf")

        def _failing_ocr(input_path, output_path, *args, **kwargs):
            raise RuntimeError(f"tesseract exited 1 while writing {output_path}")

        fake_ocrmypdf.ocr = _failing_ocr
        monkeypatch.setitem(sys.modules, "ocrmypdf", fake_ocrmypdf)

        path = _make_scanned_pdf(tmp_path / "scanned-tool-error.pdf")

        with pytest.raises(ValueError) as excinfo:
            await PdfAdapter().project(path)
        message = str(excinfo.value)

        assert created, "the scanned branch must allocate an OCR tempfile"
        assert "tesseract exited 1" in message, message
        assert str(path) in message, message
        for scratch in created:
            assert scratch not in message, message
        # The output file is a path the adapter created, so it is respelled as
        # the caller's own rather than redacted. Without this the sibling
        # redaction -- which also covers anything under the temp base -- would
        # satisfy the leak assertion above on its own, and dropping the respell
        # entirely would leave this test green.
        assert TEMP_LOCATION_MARKER not in message, message

    @requires_pdf_with_image
    async def test_ad_134_ocr_intermediates_are_redacted_not_respelled(self, tmp_path, monkeypatch):
        """An OCR intermediate the tool built is redacted out of the message.

        The tool writes its rasters under the base directory the adapter routes
        it to, and the raster failure that motivated that routing names one.
        Those files the adapter located rather than created, so they correspond
        to no path the caller sent; substituting the caller's file for the
        directory would manufacture a path naming a file that never existed.

        Anti-coincidental-pass: four assertions, none sufficient alone. Absence
        of the raster is satisfied by discarding the tool's text wholesale, so
        the surviving fragment is asserted too. The marker is asserted present,
        which fails an implementation that respells the directory into a
        fabricated path -- that one satisfies both of the others. And the
        caller's path is asserted *inside the tool's text*, which is what fails
        a blunt replacement: the message prefix is composed after the redaction
        runs and carries the caller's path whatever the hold-out does, so an
        assertion reading the prefix would exclude nothing. The base and the
        raster are read off the adapter's own choice at call time rather than
        computed here, because the adapter reroutes its temp directory for the
        duration of the call on platforms whose temp dir sits under /tmp -- a
        base guessed outside that window names a directory nothing redacts, and
        the precondition would be comparing the test's guess against itself.
        """
        import sys
        import tempfile as _tempfile
        import types

        from sage.source_adapters.base import TEMP_LOCATION_MARKER
        from sage.source_adapters.pdf_adapter import PdfAdapter

        seen: dict[str, str] = {}
        fake_ocrmypdf = types.ModuleType("ocrmypdf")

        def _raster_failure(input_path, output_path, *args, **kwargs):
            # The raster is built from the temp dir *in effect at call time*,
            # which is what the real tool sees: the adapter reroutes off /tmp
            # for the duration of this call, so a base read outside it names a
            # directory the adapter is not redacting on platforms where the
            # reroute fires. Reading it here also names the caller's own input,
            # so the hold-out is in the causal path of the assertions below.
            seen["base"] = _tempfile.gettempdir()
            raster = f"{seen['base']}/ocrmypdf.io.abc123/000001_ocr.png"
            seen["raster"] = raster
            raise RuntimeError(f"leptonica cannot read {raster} for input {input_path}")

        fake_ocrmypdf.ocr = _raster_failure
        monkeypatch.setitem(sys.modules, "ocrmypdf", fake_ocrmypdf)

        path = _make_scanned_pdf(tmp_path / "scanned-raster-error.pdf")

        with pytest.raises(ValueError) as excinfo:
            await PdfAdapter().project(path)
        message = str(excinfo.value)

        # The precondition the test rests on: the tool really ran, and its
        # raster really does sit under the base the adapter chose. Both are read
        # off the adapter's own choice rather than guessed, which is what makes
        # the assertions below meaningful on every platform.
        assert seen, "the scanned branch must have invoked the tool"
        assert seen["base"] in seen["raster"], seen

        assert "leptonica cannot read" in message, message
        assert seen["raster"] not in message, message
        assert TEMP_LOCATION_MARKER in message, message
        # Asserted inside the tool's own text, not via the message prefix: the
        # prefix is composed after the redaction and survives it whatever the
        # hold-out does, so only this occurrence excludes a blunt replacement.
        assert f"for input {path}" in message, message

    @requires_pdf_with_image
    async def test_ad_135_a_source_under_the_temp_base_keeps_its_own_spelling(
        self, tmp_path, monkeypatch
    ):
        """A caller file staged under the temp base survives the redaction whole.

        The base and the caller's file are independent in the ordinary case but
        not when the bytes were staged into the temp area, and a redaction that
        replaced the base wherever it appeared would eat the leading part of the
        spelling the message exists to carry. The projection seam respells a
        staged path; this must not corrupt it first.

        Anti-coincidental-pass: the source path is asserted whole rather than by
        basename, which is what fails a redaction that ate its prefix -- a
        basename assertion passes against exactly the defect under test. The
        overlap that makes that assertion load-bearing is itself checked, and
        against the base the adapter reports at call time rather than the one
        this test staged under: the adapter reroutes its temp directory on
        platforms whose temp dir sits under /tmp, and if the staged file lands
        somewhere the adapter is not redacting then nothing can be mangled and
        every assertion here is satisfied by any implementation.
        """
        import sys
        import tempfile as _tempfile
        import types

        # The base the adapter will actually use, derived the way it derives it
        # rather than guessed: on a platform whose temp dir sits under /tmp the
        # adapter reroutes, and a file staged under the un-rerouted directory
        # would not overlap the base at all -- leaving this test green over a
        # hazard it never reached.
        from sage.source_adapters._ocr import safe_ocr_tempdir
        from sage.source_adapters.pdf_adapter import PdfAdapter

        base = safe_ocr_tempdir() or _tempfile.gettempdir()
        staged_dir = Path(_tempfile.mkdtemp(dir=base))
        try:
            path = _make_scanned_pdf(staged_dir / "staged.pdf")
            # The precondition: this fixture really is the under-the-base case.
            assert str(path).startswith(base), (path, base)

            seen: dict[str, str] = {}
            fake_ocrmypdf = types.ModuleType("ocrmypdf")

            def _raster_failure(input_path, output_path, *args, **kwargs):
                # Names the input it was handed, which on this fixture is the
                # staged file under the base. A message carrying no path at all
                # cannot discriminate: the prefix names the source either way,
                # so every assertion below would pass against a redaction that
                # eats the base wherever it appears.
                seen["base"] = _tempfile.gettempdir()
                raise RuntimeError(f"leptonica cannot read input {input_path}")

            fake_ocrmypdf.ocr = _raster_failure
            monkeypatch.setitem(sys.modules, "ocrmypdf", fake_ocrmypdf)

            with pytest.raises(ValueError) as excinfo:
                await PdfAdapter().project(path)
            message = str(excinfo.value)

            # Asserted as the tool's own text with the path inside it, not as a
            # bare containment: the message prefix names the source whatever the
            # redaction does, so only the occurrence inside the tool's text
            # discriminates.
            assert f"leptonica cannot read input {path}" in message, message
            # The precondition that makes the assertion above mean anything, and
            # it is read off the adapter rather than derived here. Comparing the
            # staged path against the base this test chose would compare a guess
            # with itself: if the adapter redacts a different directory the two
            # never overlap, the hold-out is never exercised, and the test passes
            # over the hazard it was written for.
            assert seen, "the scanned branch must have invoked the tool"
            assert str(path).startswith(seen["base"]), (path, seen["base"])
        finally:
            _shutil_for_ocr.rmtree(staged_dir, ignore_errors=True)

    async def test_ad_136_a_resolved_spelling_of_the_temp_base_is_also_redacted(self, tmp_path):
        """The base is matched in its resolved spelling as well as its literal one.

        A tool reports whichever spelling it was handed, and a temp directory
        commonly reaches one through a symlink -- on macOS the process temp
        directory resolves from ``/var`` to ``/private/var``, so the two forms
        name the same location and only one of them is the string the adapter
        holds. Matching a single spelling leaves the other disclosed.

        Anti-coincidental-pass: the symlink is built here rather than relying on
        the platform's own, so the two spellings differ on every platform; where
        they happen to coincide the test would be satisfied by a
        single-spelling implementation and would pin nothing. The literal arm is
        asserted alongside the resolved one, so a fix that swapped one for the
        other rather than covering both still reds.
        """
        from sage.source_adapters.base import TEMP_LOCATION_MARKER, redact_temp_base

        real = tmp_path / "real_base"
        real.mkdir()
        link = tmp_path / "link_base"
        link.symlink_to(real, target_is_directory=True)
        assert str(link.resolve()) != str(link), (link, link.resolve())

        source = tmp_path / "caller.pdf"
        text = f"cannot read {link}/work/raster.png and cannot read {real}/work/other.png"

        redacted = redact_temp_base(text, link, source)

        assert str(link) not in redacted, redacted
        assert str(real) not in redacted, redacted
        assert redacted.count(TEMP_LOCATION_MARKER) == 2, redacted
        assert "cannot read" in redacted, redacted

    # ── Section 8.6 — Failure modes ──────────────────────────────

    async def test_ad_090_encrypted_pdf_raises(self, tmp_path):
        """AD-090: Encrypted PDF raises ValueError."""
        import re

        from sage.source_adapters.pdf_adapter import PdfAdapter

        path = _make_encrypted_pdf(tmp_path / "encrypted.pdf")
        adapter = PdfAdapter()
        with pytest.raises(ValueError, match=re.compile(r"encrypted", re.IGNORECASE)):
            await adapter.project(path)

    async def test_ad_091_corrupt_pdf_raises(self, tmp_path):
        """AD-091: Corrupt PDF raises ValueError."""
        from sage.source_adapters.pdf_adapter import PdfAdapter

        bad_header = _make_corrupt_pdf(tmp_path / "garbage.pdf")
        empty = tmp_path / "empty.pdf"
        empty.write_bytes(b"")

        adapter = PdfAdapter()

        with pytest.raises(ValueError):
            await adapter.project(bad_header)
        with pytest.raises(ValueError):
            await adapter.project(empty)

    async def test_ad_092_malformed_pdf_no_stderr_leakage(self, tmp_path, caplog):
        """AD-092: Malformed-but-readable PDF projects without log/stderr leakage.

        Asserts via ``caplog`` rather than ``contextlib.redirect_stderr``:
        in production, pypdf/pdfminer emit malformed-xref warnings through
        ``logging`` (not direct ``sys.stderr`` writes); the adapter's
        suppression sets those loggers to ERROR so WARN records never
        propagate to any handler. ``caplog`` intercepts records before
        any handler, so it correctly observes whether the level filter
        is doing its job. Under pytest's logging plugin, the records
        would never have reached ``sys.stderr`` anyway, which made the
        old ``redirect_stderr``-based assertion non-load-bearing.
        """
        import logging

        from sage.source_adapters.pdf_adapter import PdfAdapter

        path = _make_malformed_xref_pdf(tmp_path / "malformed.pdf")
        adapter = PdfAdapter()

        with (
            caplog.at_level(logging.WARNING, logger="pypdf"),
            caplog.at_level(logging.WARNING, logger="pdfminer"),
        ):
            result = await adapter.project(path)

        assert "MALFORMED_XREF_BODY" in result.text
        log_messages = " ".join(record.getMessage() for record in caplog.records)
        assert "incorrect startxref" not in log_messages
        assert "Ignoring wrong pointing object" not in log_messages
        assert "parsing for Object Streams" not in log_messages

    async def test_ad_093_zero_page_pdf_empty_projection(self, tmp_path):
        """AD-093: Empty (zero-page) PDF produces empty projection without error."""
        from sage.source_adapters.pdf_adapter import PdfAdapter

        path = _make_zero_page_pdf(tmp_path / "zero-pages.pdf")
        adapter = PdfAdapter()
        result = await adapter.project(path)

        assert result.text == ""
        assert result.headings == []
        assert result.metadata["page_count"] == 0
        assert result.metadata["pages_extracted"] == 0
        assert result.title == "zero-pages"

    # ── Section 8.7 — Configuration ──────────────────────────────

    async def test_ad_094_max_pages_truncation(self, tmp_path):
        """AD-094: max_pages truncates; pages_extracted and pdf:truncated tag
        distinguish source vs. projection."""
        from sage.source_adapters.pdf_adapter import PdfAdapter

        path = _make_pdf_with_pages(
            tmp_path / "ten_pages.pdf",
            pages=[[f"PAGE_{i}_BODY"] for i in range(1, 11)],
        )
        adapter = PdfAdapter()

        truncated = await adapter.project(path, config={"max_pages": 3})
        no_truncation = await adapter.project(path, config={"max_pages": 10})
        above_actual = await adapter.project(path, config={"max_pages": 100})

        # Truncation case
        assert truncated.metadata["page_count"] == 10
        assert truncated.metadata["pages_extracted"] == 3
        assert "pdf:truncated" in truncated.metadata.get("adapter_tags", [])
        assert "PAGE_1_BODY" in truncated.text
        assert "PAGE_2_BODY" in truncated.text
        assert "PAGE_3_BODY" in truncated.text
        assert "PAGE_4_BODY" not in truncated.text
        assert "PAGE_10_BODY" not in truncated.text

        # No-truncation case
        assert no_truncation.metadata["page_count"] == 10
        assert no_truncation.metadata["pages_extracted"] == 10
        assert "pdf:truncated" not in no_truncation.metadata.get("adapter_tags", [])

        # Limit-above-actual case
        assert above_actual.metadata["page_count"] == 10
        assert above_actual.metadata["pages_extracted"] == 10
        assert "pdf:truncated" not in above_actual.metadata.get("adapter_tags", [])


# ── PPTX Adapter ──────────────────────────────────────────────────

try:
    import pptx as _pptx  # noqa: F401

    _HAS_PPTX = True
except ImportError:
    _HAS_PPTX = False


requires_pptx = pytest.mark.skipif(not _HAS_PPTX, reason="python-pptx not available")
requires_pptx_with_image = pytest.mark.skipif(
    not (_HAS_PPTX and _HAS_PIL), reason="python-pptx or Pillow not available"
)

# Layout indices in python-pptx's default template.
_LAYOUT_TITLE_ONLY = 5
_LAYOUT_BLANK = 6

# OPC main-part content types for the presentation and template flavors.
_PPTX_MAIN_TYPE = (
    "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"
)
_POTX_MAIN_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.template.main+xml"


def _new_presentation():
    from pptx import Presentation

    return Presentation()


def _add_slide(prs, title: str | None):
    """Add a slide, using the blank layout when no title is wanted."""
    layout = prs.slide_layouts[_LAYOUT_TITLE_ONLY if title is not None else _LAYOUT_BLANK]
    slide = prs.slides.add_slide(layout)
    if title is not None:
        slide.shapes.title.text = title
    return slide


def _add_textbox(slide, text: str, top_in: float = 2.0, left_in: float = 1.0):
    from pptx.util import Inches

    box = slide.shapes.add_textbox(Inches(left_in), Inches(top_in), Inches(3), Inches(1))
    box.text_frame.text = text
    return box


def _make_pptx(tmp_path, slides: list[dict], filename: str = "test.pptx") -> Path:
    """Build a .pptx from a compact slide spec.

    Each entry of ``slides`` is a dict with optional keys:

    - ``title``: title-placeholder text; omit or pass None for a blank
      layout with no title placeholder at all.
    - ``body``: list of strings, each rendered as its own text box,
      stacked top-down so authoring order matches visual order.
    - ``notes``: speaker-notes text.
    - ``table``: list of rows (each a list of cell strings).
    """
    prs = _new_presentation()
    for spec in slides:
        slide = _add_slide(prs, spec.get("title"))
        top = 2.0
        for line in spec.get("body", []):
            _add_textbox(slide, line, top_in=top)
            top += 1.0
        if "table" in spec:
            _add_pptx_table(slide, spec["table"], top_in=top)
        if spec.get("notes"):
            slide.notes_slide.notes_text_frame.text = spec["notes"]
    path = tmp_path / filename
    prs.save(str(path))
    return path


def _add_pptx_table(slide, rows: list[list[str]], top_in: float = 4.0):
    from pptx.util import Inches

    frame = slide.shapes.add_table(
        len(rows), len(rows[0]), Inches(1), Inches(top_in), Inches(5), Inches(1)
    )
    for r, row in enumerate(rows):
        for c, cell in enumerate(row):
            frame.table.cell(r, c).text = cell
    return frame


def _make_empty_pptx(tmp_path, filename: str = "empty.pptx") -> Path:
    """A presentation carrying zero slides."""
    prs = _new_presentation()
    path = tmp_path / filename
    prs.save(str(path))
    return path


def _make_potx(tmp_path, slides: list[dict], filename: str = "template.potx") -> Path:
    """Build a .pptx then rewrite its main content type to the template flavor."""
    import zipfile as _zipfile

    source = _make_pptx(tmp_path, slides, filename="__potx_source.pptx")
    path = tmp_path / filename
    with _zipfile.ZipFile(source, "r") as z_in:
        with _zipfile.ZipFile(path, "w", _zipfile.ZIP_DEFLATED) as z_out:
            for item in z_in.namelist():
                data = z_in.read(item)
                if item == "[Content_Types].xml":
                    data = data.replace(
                        _PPTX_MAIN_TYPE.encode("utf-8"), _POTX_MAIN_TYPE.encode("utf-8")
                    )
                z_out.writestr(item, data)
    source.unlink()
    return path


def _make_corrupt_pptx(path: Path) -> Path:
    """ZIP magic bytes followed by garbage: valid header, unreadable package."""
    path.write_bytes(b"PK\x03\x04this is not a valid OPC package at all\n")
    return path


def _make_encrypted_pptx(path: Path) -> Path:
    """OLE2 compound-file magic, which is how password-protected OOXML is stored."""
    path.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64)
    return path


def _strip_position(shape) -> None:
    """Remove a shape's explicit geometry so ``top``/``left`` report None."""
    ns = "{http://schemas.openxmlformats.org/drawingml/2006/main}xfrm"
    xfrm = shape._element.spPr.find(ns)
    shape._element.spPr.remove(xfrm)


def _set_alt_text(shape, text: str) -> None:
    shape._element._nvXxPr.cNvPr.set("descr", text)


def _slide_heading(result, n: int):
    """Return the level-1 heading whose text starts with ``Slide {n}``."""
    for heading in result.headings:
        if heading.level == 1 and heading.text.startswith(f"Slide {n}"):
            return heading
    raise AssertionError(f"no level-1 heading for slide {n} in {[h.text for h in result.headings]}")


@requires_pptx
class TestPptxAdapter:
    """AD-098 through AD-128: PPTX source adapter tests."""

    # ── Section 11.1 — Registration and projection shape ──────────

    async def test_ad_098_extensions_and_version(self):
        """AD-098: Adapter declares its extensions and a semver VERSION."""
        import re

        from sage.source_adapters.pptx_adapter import PptxAdapter

        assert PptxAdapter.EXTENSIONS == [".pptx", ".potx"]
        assert isinstance(PptxAdapter.VERSION, str)
        assert re.match(r"^\d+\.\d+\.\d+$", PptxAdapter.VERSION)

    async def test_ad_099_basic_projection(self, tmp_path):
        """AD-099: Basic projection returns a valid ProjectionResult."""
        from sage.source_adapters.pptx_adapter import PptxAdapter

        path = _make_pptx(
            tmp_path,
            [
                {"title": "Alpha", "body": ["BODY_ONE"]},
                {"title": "Beta", "body": ["BODY_TWO"]},
                {"title": "Gamma", "body": ["BODY_THREE"]},
            ],
            filename="basic.pptx",
        )

        result = await PptxAdapter().project(path)

        assert isinstance(result.text, str)
        assert len(result.text) > 0
        assert len([h for h in result.headings if h.level == 1]) == 3
        assert isinstance(result.content_hash, str)
        assert len(result.content_hash) == 64  # SHA-256 hex
        assert result.adapter_version == PptxAdapter.VERSION
        assert result.metadata["slide_count"] == 3
        assert result.metadata["slides_projected"] == 3

    # ── Section 11.2 — Heading synthesis ──────────────────────────

    async def test_ad_100_one_heading_per_slide_in_deck_order(self, tmp_path):
        """AD-100: One level-1 heading per slide, numbered, in deck order."""
        from sage.source_adapters.pptx_adapter import PptxAdapter

        path = _make_pptx(
            tmp_path,
            [{"title": "Alpha"}, {"title": "Beta"}, {"title": "Gamma"}],
            filename="ordered.pptx",
        )

        result = await PptxAdapter().project(path)
        top_level = [h for h in result.headings if h.level == 1]

        assert [h.text for h in top_level] == [
            "Slide 1: Alpha",
            "Slide 2: Beta",
            "Slide 3: Gamma",
        ]
        for heading in top_level:
            assert heading.path == heading.text
            assert " > " not in heading.path
        # The title placeholder is consumed by the heading, so a title-only
        # slide projects an empty body rather than repeating its own title.
        assert [h.content for h in top_level] == ["", "", ""]

    async def test_ad_101_untitled_slide_does_not_disturb_numbering(self, tmp_path):
        """AD-101: A slide with no title placeholder does not shift its neighbours' numbers.

        Originally this asserted a bare ``Slide 2`` heading for the untitled
        slide. Title inference (AD-124) intentionally changed that: an untitled
        slide carrying title-shaped body text now takes its heading from that
        text. The bare-placeholder path is still asserted, on the inputs where
        inference correctly declines -- AD-102 (no text at all), AD-125 (line
        too long), AD-126 (a table). What this case still owns is the numbering
        invariant, which no other test covers with a titled/untitled mix.
        """
        from sage.source_adapters.pptx_adapter import PptxAdapter

        path = _make_pptx(
            tmp_path,
            [{"title": "Alpha"}, {"body": ["ORPHAN_BODY"]}, {"title": "Gamma"}],
            filename="untitled.pptx",
        )

        result = await PptxAdapter().project(path)
        top_level = [h for h in result.headings if h.level == 1]

        assert [h.text for h in top_level] == [
            "Slide 1: Alpha",
            "Slide 2: ORPHAN_BODY",
            "Slide 3: Gamma",
        ]

    async def test_ad_102_empty_slide_still_projects_its_heading(self, tmp_path):
        """AD-102: A slide with no shapes keeps its heading so numbering stays contiguous."""
        from sage.source_adapters.pptx_adapter import PptxAdapter

        path = _make_pptx(
            tmp_path,
            [{"title": "Alpha", "body": ["BODY_ONE"]}, {}, {"title": "Gamma"}],
            filename="gap.pptx",
        )

        result = await PptxAdapter().project(path)
        top_level = [h for h in result.headings if h.level == 1]

        assert len(top_level) == 3
        assert top_level[1].text == "Slide 2"
        assert top_level[1].content == ""
        # Numbering after the gap must not shift.
        assert top_level[2].text == "Slide 3: Gamma"

    # ── Section 11.3 — Speaker notes ──────────────────────────────

    async def test_ad_103_notes_project_under_a_subheading(self, tmp_path):
        """AD-103: Speaker notes project as a level-2 heading addressable via its path."""
        from sage.source_adapters.pptx_adapter import PptxAdapter

        path = _make_pptx(
            tmp_path,
            [
                {"title": "Alpha"},
                {"title": "Beta", "body": ["BODY_TWO"], "notes": "NOTES_FOR_BETA"},
            ],
            filename="notes.pptx",
        )

        result = await PptxAdapter().project(path)
        notes = [h for h in result.headings if h.text == "Notes"]

        assert len(notes) == 1
        assert notes[0].level == 2
        assert notes[0].path == "Slide 2: Beta > Notes"
        assert notes[0].content == "NOTES_FOR_BETA"
        # The slide body stays on the slide heading, not the notes heading.
        assert "BODY_TWO" in _slide_heading(result, 2).content
        assert "BODY_TWO" not in notes[0].content
        assert result.metadata["notes_count"] == 1

    async def test_ad_104_no_notes_emits_no_subheading(self, tmp_path):
        """AD-104: A deck with no speaker notes emits no Notes heading."""
        from sage.source_adapters.pptx_adapter import PptxAdapter

        path = _make_pptx(
            tmp_path,
            [{"title": "Alpha", "body": ["BODY_ONE"]}, {"title": "Beta"}],
            filename="nonotes.pptx",
        )

        result = await PptxAdapter().project(path)

        assert [h for h in result.headings if h.text == "Notes"] == []
        assert result.metadata["notes_count"] == 0

    async def test_ad_105_has_notes_tag_tracks_notes_presence(self, tmp_path):
        """AD-105: pptx:has_notes is emitted iff at least one slide carries notes."""
        from sage.source_adapters.pptx_adapter import PptxAdapter

        adapter = PptxAdapter()
        with_notes = _make_pptx(
            tmp_path, [{"title": "Alpha", "notes": "SOME_NOTES"}], filename="withnotes.pptx"
        )
        without_notes = _make_pptx(tmp_path, [{"title": "Alpha"}], filename="withoutnotes.pptx")

        assert "pptx:has_notes" in (await adapter.project(with_notes)).metadata["adapter_tags"]
        assert (
            "pptx:has_notes" not in (await adapter.project(without_notes)).metadata["adapter_tags"]
        )

    # ── Section 11.4 — Content recovery ───────────────────────────

    async def test_ad_106_table_projects_as_markdown(self, tmp_path):
        """AD-106: Tables project as Markdown tables."""
        from sage.source_adapters.pptx_adapter import PptxAdapter

        path = _make_pptx(
            tmp_path,
            [{"title": "Alpha", "table": [["Name", "Role"], ["Ada", "Engineer"]]}],
            filename="table.pptx",
        )

        content = _slide_heading(await PptxAdapter().project(path), 1).content

        assert "| Name | Role |" in content
        assert "| --- | --- |" in content
        assert "| Ada | Engineer |" in content

    async def test_ad_107_group_shape_text_is_recovered(self, tmp_path):
        """AD-107: Text inside a grouped shape is recovered, not dropped."""
        from pptx.util import Inches

        from sage.source_adapters.pptx_adapter import PptxAdapter

        prs = _new_presentation()
        slide = _add_slide(prs, "Alpha")
        group = slide.shapes.add_group_shape()
        member = group.shapes.add_textbox(Inches(1), Inches(3), Inches(2), Inches(1))
        member.text_frame.text = "GROUPED_TEXT"
        path = tmp_path / "group.pptx"
        prs.save(str(path))

        content = _slide_heading(await PptxAdapter().project(path), 1).content

        assert "GROUPED_TEXT" in content

    async def test_ad_108_nested_group_text_is_recovered(self, tmp_path):
        """AD-108: Text inside a group nested within a group is recovered."""
        from pptx.util import Inches

        from sage.source_adapters.pptx_adapter import PptxAdapter

        prs = _new_presentation()
        slide = _add_slide(prs, "Alpha")
        outer = slide.shapes.add_group_shape()
        inner = outer.shapes.add_group_shape()
        member = inner.shapes.add_textbox(Inches(1), Inches(3), Inches(2), Inches(1))
        member.text_frame.text = "DEEPLY_NESTED_TEXT"
        path = tmp_path / "nested.pptx"
        prs.save(str(path))

        content = _slide_heading(await PptxAdapter().project(path), 1).content

        assert "DEEPLY_NESTED_TEXT" in content

    @requires_pptx_with_image
    async def test_ad_109_alt_text_contributes_but_filenames_do_not(self, tmp_path):
        """AD-109: Authored alt text contributes; a default filename descr does not."""
        import io

        from PIL import Image
        from pptx.util import Inches

        from sage.source_adapters.pptx_adapter import PptxAdapter

        prs = _new_presentation()
        slide = _add_slide(prs, "Alpha")
        buf = io.BytesIO()
        Image.new("RGB", (20, 20), "white").save(buf, format="PNG")

        buf.seek(0)
        described = slide.shapes.add_picture(buf, Inches(1), Inches(2), Inches(1), Inches(1))
        _set_alt_text(described, "AUTHORED_ALT_TEXT")

        buf.seek(0)
        undescribed = slide.shapes.add_picture(buf, Inches(1), Inches(4), Inches(1), Inches(1))
        _set_alt_text(undescribed, "diagram_v2.png")

        path = tmp_path / "altext.pptx"
        prs.save(str(path))

        content = _slide_heading(await PptxAdapter().project(path), 1).content

        assert "AUTHORED_ALT_TEXT" in content
        # PowerPoint defaults descr to the image filename; that is not alt text.
        assert "diagram_v2.png" not in content

    # ── Section 11.5 — Reading order ──────────────────────────────

    async def test_ad_110_shapes_read_top_down_then_left_right(self, tmp_path):
        """AD-110: Shapes project in visual reading order, not shape-tree order."""
        from sage.source_adapters.pptx_adapter import PptxAdapter

        prs = _new_presentation()
        slide = _add_slide(prs, "Alpha")
        # Authored bottom-first, and right-before-left within the shared row,
        # so shape-tree order is the exact reverse of reading order.
        _add_textbox(slide, "ZULU_BOTTOM", top_in=5.0, left_in=1.0)
        _add_textbox(slide, "MIKE_ROW_RIGHT", top_in=3.0, left_in=6.0)
        _add_textbox(slide, "MIKE_ROW_LEFT", top_in=3.05, left_in=1.0)
        _add_textbox(slide, "ALFA_TOP", top_in=1.5, left_in=1.0)
        path = tmp_path / "order.pptx"
        prs.save(str(path))

        content = _slide_heading(await PptxAdapter().project(path), 1).content
        positions = [
            content.index(marker)
            for marker in ("ALFA_TOP", "MIKE_ROW_LEFT", "MIKE_ROW_RIGHT", "ZULU_BOTTOM")
        ]

        assert positions == sorted(positions), content

    async def test_ad_111_unresolved_position_sorts_last_in_tree_order(self, tmp_path):
        """AD-111: Shapes with no resolvable position sort last, keeping tree order."""
        from sage.source_adapters.pptx_adapter import PptxAdapter

        prs = _new_presentation()
        slide = _add_slide(prs, "Alpha")
        floating_first = _add_textbox(slide, "FLOATING_ONE", top_in=1.0)
        floating_second = _add_textbox(slide, "FLOATING_TWO", top_in=1.5)
        _add_textbox(slide, "POSITIONED_BODY", top_in=5.0)
        _strip_position(floating_first)
        _strip_position(floating_second)
        path = tmp_path / "unpositioned.pptx"
        prs.save(str(path))

        content = _slide_heading(await PptxAdapter().project(path), 1).content

        # Positioned shape wins despite sitting lowest on the slide...
        assert content.index("POSITIONED_BODY") < content.index("FLOATING_ONE")
        # ...and the unpositioned pair keeps its shape-tree order.
        assert content.index("FLOATING_ONE") < content.index("FLOATING_TWO")

    # ── Section 11.6 — Provenance and title ───────────────────────

    async def test_ad_112_content_hash_is_sha256_of_source_bytes(self, tmp_path):
        """AD-112: content_hash is the SHA-256 of the raw source bytes."""
        import hashlib

        from sage.source_adapters.pptx_adapter import PptxAdapter

        path = _make_pptx(tmp_path, [{"title": "Alpha", "body": ["BODY"]}], filename="hash.pptx")

        result = await PptxAdapter().project(path)

        assert result.content_hash == hashlib.sha256(path.read_bytes()).hexdigest()

    async def test_ad_113_source_modified_at_from_mtime(self, tmp_path):
        """AD-113: source_modified_at is the file mtime as a timezone-aware ISO string."""
        from datetime import datetime, timezone

        from sage.source_adapters.pptx_adapter import PptxAdapter

        path = _make_pptx(tmp_path, [{"title": "Alpha"}], filename="mtime.pptx")
        expected = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)

        result = await PptxAdapter().project(path)
        parsed = datetime.fromisoformat(result.metadata["source_modified_at"])

        assert parsed == expected
        assert parsed.tzinfo is not None

    async def test_ad_114_title_prefers_first_slide_title(self, tmp_path):
        """AD-114: Title comes from the first slide's title, else the filename stem."""
        from sage.source_adapters.pptx_adapter import PptxAdapter

        adapter = PptxAdapter()
        titled = _make_pptx(
            tmp_path, [{"title": "Deck Headline"}, {"title": "Second"}], filename="titled.pptx"
        )
        untitled = _make_pptx(tmp_path, [{"body": ["BODY"]}], filename="fallback-name.pptx")

        assert (await adapter.project(titled)).title == "Deck Headline"
        assert (await adapter.project(untitled)).title == "fallback-name"

    # ── Section 11.7 — Adapter tags ───────────────────────────────

    async def test_ad_115_tag_prefix_declared_unconditionally(self, tmp_path):
        """AD-115: adapter_tag_prefixes is declared even when no tags are emitted."""
        from sage.source_adapters.pptx_adapter import PptxAdapter

        path = _make_pptx(
            tmp_path, [{"title": "Alpha", "body": ["BODY_ONE"]}], filename="notags.pptx"
        )

        result = await PptxAdapter().project(path)

        # A deck with text and no notes emits no tags at all...
        assert result.metadata["adapter_tags"] == []
        # ...but the namespace must still be declared, or a stale pptx: tag
        # from a prior ingest survives the re-ingest strip.
        assert result.metadata["adapter_tag_prefixes"] == ["pptx:"]

    async def test_ad_116_truncation_emits_tag_and_stops_projecting(self, tmp_path):
        """AD-116: max_slides truncates projection and emits pptx:truncated."""
        from sage.source_adapters.pptx_adapter import PptxAdapter

        path = _make_pptx(
            tmp_path,
            [{"title": f"Slide{i}", "body": [f"BODY_{i}"]} for i in range(1, 6)],
            filename="long.pptx",
        )
        adapter = PptxAdapter()

        truncated = await adapter.project(path, config={"max_slides": 2})
        full = await adapter.project(path, config={"max_slides": 5})

        assert len([h for h in truncated.headings if h.level == 1]) == 2
        assert truncated.metadata["slide_count"] == 5
        assert truncated.metadata["slides_projected"] == 2
        assert "pptx:truncated" in truncated.metadata["adapter_tags"]
        assert "BODY_2" in truncated.text
        assert "BODY_3" not in truncated.text

        assert "pptx:truncated" not in full.metadata["adapter_tags"]
        assert "BODY_5" in full.text

    @requires_pptx_with_image
    async def test_ad_117_no_text_tag_when_a_slide_yields_nothing(self, tmp_path):
        """AD-117: A slide with no recoverable text emits pptx:no_text and keeps its heading."""
        import io

        from PIL import Image
        from pptx.util import Inches

        from sage.source_adapters.pptx_adapter import PptxAdapter

        prs = _new_presentation()
        _add_slide(prs, "Alpha")
        bare = prs.slides.add_slide(prs.slide_layouts[_LAYOUT_BLANK])
        buf = io.BytesIO()
        Image.new("RGB", (20, 20), "white").save(buf, format="PNG")
        buf.seek(0)
        picture = bare.shapes.add_picture(buf, Inches(1), Inches(2), Inches(1), Inches(1))
        _set_alt_text(picture, "screenshot.png")
        path = tmp_path / "imageonly.pptx"
        prs.save(str(path))

        result = await PptxAdapter().project(path)

        assert "pptx:no_text" in result.metadata["adapter_tags"]
        assert _slide_heading(result, 2).content == ""
        assert len([h for h in result.headings if h.level == 1]) == 2

    # ── Section 11.8 — Degenerate and error paths ─────────────────

    async def test_ad_118_zero_slide_deck_projects_empty(self, tmp_path):
        """AD-118: A deck with no slides projects empty rather than raising."""
        from sage.source_adapters.pptx_adapter import PptxAdapter

        path = _make_empty_pptx(tmp_path, filename="no-slides.pptx")

        result = await PptxAdapter().project(path)

        assert result.text == ""
        assert result.headings == []
        assert result.title == "no-slides"
        assert result.metadata["slide_count"] == 0

    async def test_ad_119_potx_template_is_accepted(self, tmp_path):
        """AD-119: A .potx template opens via the content-type rewrite and projects."""
        from sage.source_adapters.pptx_adapter import PptxAdapter

        path = _make_potx(
            tmp_path, [{"title": "Template Deck", "body": ["TEMPLATE_BODY"]}], filename="deck.potx"
        )

        result = await PptxAdapter().project(path)

        assert _slide_heading(result, 1).text == "Slide 1: Template Deck"
        assert "TEMPLATE_BODY" in result.text

    async def test_ad_120_corrupt_source_raises(self, tmp_path):
        """AD-120: A corrupt or empty deck raises ValueError with no partial output."""
        from sage.source_adapters.pptx_adapter import PptxAdapter

        garbage = _make_corrupt_pptx(tmp_path / "garbage.pptx")
        empty = tmp_path / "empty-bytes.pptx"
        empty.write_bytes(b"")
        adapter = PptxAdapter()

        with pytest.raises(ValueError):
            await adapter.project(garbage)
        with pytest.raises(ValueError):
            await adapter.project(empty)

    async def test_ad_121_locked_source_raises_naming_the_reason(self, tmp_path):
        """AD-121: A password-protected deck raises ValueError naming the reason.

        The source path is stripped from the message before matching. Every
        adapter interpolates the path into its diagnostics, and pytest names
        ``tmp_path`` after the test function, so a test whose own name
        contains the token being matched would pass on the directory name no
        matter what the adapter said.
        """
        import re

        from sage.source_adapters.pptx_adapter import PptxAdapter

        path = _make_encrypted_pptx(tmp_path / "locked.pptx")

        with pytest.raises(ValueError) as excinfo:
            await PptxAdapter().project(path)

        diagnostic = str(excinfo.value).replace(str(path), "")
        assert re.search(r"password|encrypt", diagnostic, re.IGNORECASE), diagnostic

    # ── Section 11.9 — Scratch-path spelling ──────────────────────

    async def test_ad_131_unopenable_template_names_the_source_not_the_shadow(self, tmp_path):
        """A template the library rejects names the caller's file, not the shadow.

        The template branch writes a content-type-rewritten copy under a temp
        directory and hands *that* to python-pptx, which names whichever file it
        was given. Gating the branch on the package's real content type rather
        than the filename suffix narrows what can reach the library, but does
        not keep the shadow out of its hands.

        Anti-coincidental-pass: the fixture is built to reach the single
        python-pptx failure that names its argument -- the content-type check,
        which fires only after the package opens cleanly. A malformed package
        cannot reach it: the library dies earlier naming nothing, so a shadow
        assertion over that input is satisfied by any implementation, including
        one that interpolates the shadow verbatim. Hence a real package whose
        main part carries a third template flavor, with the plain template type
        declared on an unrelated part so the branch is still entered.
        """
        from sage.source_adapters.pptx_adapter import (
            _POTX_MAIN_TYPE,
            _PPTX_MAIN_TYPE,
            PptxAdapter,
        )

        built = _make_pptx(tmp_path, [{"title": "Deck", "body": ["one"]}], filename="built.pptx")
        decoy = decoy_potx_package(
            built, tmp_path / "decoy_template.pptx", _PPTX_MAIN_TYPE, _POTX_MAIN_TYPE
        )

        with pytest.raises(ValueError) as excinfo:
            await PptxAdapter().project(decoy)
        message = str(excinfo.value)

        # The precondition: this input really did reach the content-type check,
        # the only python-pptx failure here that names a path.
        assert "is not a PowerPoint file" in message, message
        assert str(decoy) in message, message
        assert "sage_potx_" not in message, message
        assert "shadow.pptx" not in message, message

    async def test_ad_132_shadow_write_failure_is_wrapped_and_names_the_source(
        self, tmp_path, monkeypatch
    ):
        """A failure writing the shadow copy surfaces naming the caller's file.

        The write sits between opening the caller's package and handing the
        library its copy, so an OSError there names the scratch file and is the
        one failure on this branch that reaches a caller unwrapped.

        Anti-coincidental-pass: the stub fails write-mode opens only, so the
        caller's package still opens and the adapter genuinely reaches the
        shadow write; failing every open would raise earlier, against the
        caller's own path, and pin nothing. Asserting the raise is a ValueError
        fails an implementation that leaves the OSError to propagate, and the
        surviving-diagnosis assertion fails one that discards the reason.
        """
        from sage.source_adapters import pptx_adapter as pptx_adapter_mod
        from sage.source_adapters.pptx_adapter import PptxAdapter

        path = _make_potx(tmp_path, [{"title": "Deck", "body": ["one"]}])

        fail_zip_writes(monkeypatch, pptx_adapter_mod)

        with pytest.raises(ValueError) as excinfo:
            await PptxAdapter().project(path)
        message = str(excinfo.value)

        assert "No space left on device" in message, message
        assert str(path) in message, message
        assert "sage_potx_" not in message, message
        assert "shadow.pptx" not in message, message

    # ── Section 11.10 — Wiring ────────────────────────────────────

    async def test_ad_122_pptx_is_a_binary_container_source(self):
        """AD-122: pptx is classified as a binary-container source type."""
        from sage.models.enums import BINARY_CONTAINER_SOURCE_TYPES, SourceType

        assert SourceType.PPTX in BINARY_CONTAINER_SOURCE_TYPES

    async def test_ad_123_adapter_is_registered_for_the_pptx_source_type(self):
        """AD-123: The pptx adapter is wired into the runtime adapter registry."""
        from sage.mcp_init import build_source_adapter_registry
        from sage.models.enums import SourceType
        from sage.source_adapters.pptx_adapter import PptxAdapter

        registry = build_source_adapter_registry()

        assert isinstance(registry[SourceType.PPTX], PptxAdapter)

    # ── Section 11.11 — Title inference for placeholder-free decks ──

    async def test_ad_124_untitled_slide_infers_title_from_first_body_line(self, tmp_path):
        """AD-124: A slide with no title placeholder takes its heading from the topmost text."""
        from sage.source_adapters.pptx_adapter import PptxAdapter

        path = _make_pptx(
            tmp_path,
            [{"body": ["The problem: knowledge is scattered", "Supporting detail."]}],
            filename="inferred.pptx",
        )

        result = await PptxAdapter().project(path)
        heading = _slide_heading(result, 1)

        assert heading.text == "Slide 1: The problem: knowledge is scattered"
        assert heading.path == heading.text
        # Promoted to the heading, so it must not also remain in the body.
        assert heading.content == "Supporting detail."

    async def test_ad_125_overlong_first_line_is_not_promoted(self, tmp_path):
        """AD-125: A first line too long to be a title leaves the heading as the placeholder."""
        from sage.source_adapters.pptx_adapter import PptxAdapter

        paragraph = (
            "This is a full sentence of body prose that runs on well past any "
            "reasonable title length and therefore must not be promoted into the "
            "slide heading where it would be unusable as an address."
        )
        assert len(paragraph) > 120
        path = _make_pptx(tmp_path, [{"body": [paragraph]}], filename="longline.pptx")

        result = await PptxAdapter().project(path)
        heading = _slide_heading(result, 1)

        assert heading.text == "Slide 1"
        # Not promoted, so it stays in the body rather than being lost.
        assert paragraph in heading.content

    async def test_ad_126_table_row_is_not_promoted_as_a_title(self, tmp_path):
        """AD-126: A slide whose topmost content is a table keeps the placeholder heading."""
        from sage.source_adapters.pptx_adapter import PptxAdapter

        path = _make_pptx(
            tmp_path,
            [{"table": [["Mode", "Returns"], ["semantic", "ranked hits"]]}],
            filename="tabletop.pptx",
        )

        result = await PptxAdapter().project(path)
        heading = _slide_heading(result, 1)

        assert heading.text == "Slide 1"
        assert "| Mode | Returns |" in heading.content

    async def test_ad_127_title_placeholder_wins_over_inference(self, tmp_path):
        """AD-127: A real title placeholder takes precedence; no body line is consumed."""
        from sage.source_adapters.pptx_adapter import PptxAdapter

        path = _make_pptx(
            tmp_path,
            [{"title": "Authored Title", "body": ["FIRST_BODY_LINE", "SECOND_BODY_LINE"]}],
            filename="authored.pptx",
        )

        result = await PptxAdapter().project(path)
        heading = _slide_heading(result, 1)

        assert heading.text == "Slide 1: Authored Title"
        # Inference must not fire, so the first body line survives in the body.
        assert heading.content == "FIRST_BODY_LINE\nSECOND_BODY_LINE"

    async def test_ad_128_document_title_still_falls_back_to_the_filename_stem(self, tmp_path):
        """AD-128: Heading inference does not change the document-title chain."""
        from sage.source_adapters.pptx_adapter import PptxAdapter

        path = _make_pptx(
            tmp_path, [{"body": ["Inferred Heading Text"]}], filename="stem-name.pptx"
        )

        result = await PptxAdapter().project(path)

        # The heading infers...
        assert _slide_heading(result, 1).text == "Slide 1: Inferred Heading Text"
        # ...but the document title stays on the placeholder-or-stem chain.
        assert result.title == "stem-name"


# ── Text before the first heading ──────────────────────────────────────
#
# Text above a document's first heading belongs to no heading. Each adapter
# reports it as ``preamble``, apart from the headings, which keep exactly the
# content they had without it.


def _heading_shape(result) -> list[tuple[int, str, str, str]]:
    return [(h.level, h.text, h.path, h.content) for h in result.headings]


class TestMarkdownPreamble:
    async def test_ad_137_text_before_the_first_heading_is_the_preamble(self, tmp_path):
        """AD-137: Markdown text before the first heading is the preamble."""
        from sage.source_adapters.markdown_adapter import MarkdownAdapter

        body = "# Guide\n\nGuide body.\n\n## Part\n\nPart body.\n"
        lead = "Opening sentinel alpha.\n\n| Site | Room |\n|---|---|\n| Larkspur | 12 |\n\n"
        with_lead = tmp_path / "with_lead.md"
        with_lead.write_text(lead + body)
        without_lead = tmp_path / "without_lead.md"
        without_lead.write_text(body)

        result = await MarkdownAdapter().project(with_lead)
        twin = await MarkdownAdapter().project(without_lead)

        assert result.preamble.startswith("Opening sentinel alpha.")
        assert result.preamble.index("alpha") < result.preamble.index("Larkspur")
        assert "# Guide" not in result.preamble
        assert _heading_shape(result) == _heading_shape(twin)
        assert [h.path for h in result.headings] == ["Guide", "Guide > Part"]

    async def test_ad_138_front_matter_is_not_part_of_the_preamble(self, tmp_path):
        """AD-138: Markdown front matter is not part of the preamble."""
        from sage.source_adapters.markdown_adapter import MarkdownAdapter

        path = tmp_path / "front.md"
        path.write_text("---\nname: x\n---\n\nIntro beta.\n\n# H\n\nBody.\n")

        result = await MarkdownAdapter().project(path)

        assert result.preamble == "Intro beta."
        assert [h.path for h in result.headings] == ["H"]

    async def test_ad_139_front_matter_directly_before_a_heading_leaves_no_preamble(self, tmp_path):
        """AD-139: Front matter directly before the first heading leaves no preamble."""
        from sage.source_adapters.markdown_adapter import MarkdownAdapter

        path = tmp_path / "front_only.md"
        path.write_text("---\nname: x\n---\n# H\n\nBody.\n")

        result = await MarkdownAdapter().project(path)

        assert [h.path for h in result.headings] == ["H"], "control: the heading must parse"
        assert result.preamble == ""

    async def test_ad_140_a_headingless_document_reports_no_preamble(self, tmp_path):
        """AD-140: A markdown document with no headings reports no preamble."""
        from sage.source_adapters.markdown_adapter import MarkdownAdapter

        path = tmp_path / "flat.md"
        path.write_text("Just a paragraph.\n\nAnd another.\n")

        result = await MarkdownAdapter().project(path)

        assert result.headings == []
        assert result.preamble == ""
        assert "And another." in result.text

    async def test_ad_141_rows_above_a_setext_heading_formed_by_a_table_rule_are_kept(
        self, tmp_path
    ):
        """AD-141: Rows above a setext heading formed by a table rule are kept."""
        from sage.source_adapters.markdown_adapter import MarkdownAdapter

        path = tmp_path / "pandoc.md"
        # Read as GFM, a rule with internal spaces is a thematic break; only the
        # unbroken closing rule under the second table's last row is a setext
        # underline. Read as Pandoc, the tables hold no heading (AD-163).
        path.write_text(
            "Locations\n\n"
            "  Site        Room\n"
            "  ----------- ------\n"
            "  Larkspur    12\n\n"
            "  Service     Host\n"
            "  ----------- ------\n"
            "  Tamarack    nas01\n"
            "-------------------\n\n"
            "Below the table.\n"
        )

        result = await MarkdownAdapter().project(path, {"dialect": "gfm"})

        assert [h.text for h in result.headings] == ["Tamarack    nas01"], (
            "control: the closing rule must form a setext heading"
        )
        assert "Larkspur" in result.preamble
        assert "Service" in result.preamble
        assert result.headings[0].content == "Below the table."


@requires_docx
class TestDocxPreamble:
    async def test_ad_142_paragraphs_and_tables_before_the_first_heading_are_the_preamble(
        self, tmp_path
    ):
        """AD-142: DOCX paragraphs and tables before the first heading are the preamble."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        def build(name: str, with_lead: bool) -> Path:
            doc = docx.Document()
            if with_lead:
                doc.add_paragraph("Handbook Title", style="Title")
                doc.add_paragraph("Opening paragraph gamma.")
                _add_table(doc, [["Site", "Room"], ["Larkspur", "12"]])
            doc.add_paragraph("Overview", style="Heading 1")
            doc.add_paragraph("Overview body.")
            path = tmp_path / name
            doc.save(str(path))
            return path

        result = await DocxAdapter().project(build("lead.docx", True))
        twin = await DocxAdapter().project(build("plain.docx", False))

        preamble = result.preamble
        assert preamble.index("Handbook Title") < preamble.index("gamma")
        assert preamble.index("gamma") < preamble.index("Larkspur")
        assert _heading_shape(result) == _heading_shape(twin)
        assert result.headings[0].content == "Overview body."


@requires_pdf
class TestPdfPreamble:
    async def test_ad_143_pages_before_the_first_outline_entry_are_the_preamble(self, tmp_path):
        """AD-143: PDF pages before the first outline entry are the preamble."""
        from sage.source_adapters.pdf_adapter import PdfAdapter

        pages = [["COVER_PAGE_DELTA"], ["INTRO_BODY"], ["DETAIL_BODY"]]
        outline = [(1, "Intro", 1), (2, "Detail", 2)]
        led = _make_pdf_with_outline(tmp_path / "led.pdf", outline=outline, pages=pages)
        result = await PdfAdapter().project(led)

        assert [h.path for h in result.headings] == ["Intro", "Intro > Detail"]
        assert result.preamble == "COVER_PAGE_DELTA"
        assert "COVER_PAGE_DELTA" not in "".join(h.content for h in result.headings)
        assert [h.content for h in result.headings] == ["INTRO_BODY", "DETAIL_BODY"]

    async def test_ad_144_a_pdf_without_an_outline_reports_no_preamble(self, tmp_path):
        """AD-144: A PDF without an outline reports no preamble."""
        from sage.source_adapters.pdf_adapter import PdfAdapter

        path = _make_pdf_with_pages(tmp_path / "flat.pdf", [["PAGE_ONE"], ["PAGE_TWO"]], "Flat")

        result = await PdfAdapter().project(path)

        assert len(result.headings) == 1
        assert "PAGE_ONE" in result.headings[0].content
        assert result.preamble == ""


class TestSlideAndSheetPreamble:
    @requires_pptx
    async def test_ad_145_slides_leave_nothing_before_the_first_heading(self, tmp_path):
        """AD-145: Slides leave nothing before the first heading."""
        from sage.source_adapters.pptx_adapter import PptxAdapter

        path = _make_pptx(
            tmp_path,
            [{"title": None, "body": ["UNTITLED_SLIDE_BODY"]}, {"title": "Second"}],
        )

        result = await PptxAdapter().project(path)

        # An untitled slide's heading is inferred from its text.
        assert result.headings[0].path == "Slide 1: UNTITLED_SLIDE_BODY"
        assert result.preamble == ""

    @requires_openpyxl
    async def test_ad_145_sheets_leave_nothing_before_the_first_heading(self, tmp_path):
        """AD-145: Sheets leave nothing before the first heading."""
        from sage.source_adapters.xlsx_adapter import XlsxAdapter

        path = _make_multisheet_xlsx(tmp_path, {"First": [["FIRST_CELL"]], "Second": [["x"]]})

        result = await XlsxAdapter().project(path)

        assert "FIRST_CELL" in result.headings[0].content
        assert result.preamble == ""


@requires_docx
class TestDotxPreamble:
    async def test_ad_146_a_templates_style_surface_precedes_its_first_heading(self, tmp_path):
        """AD-146: A template's style-surface description precedes its first heading."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        path = _build_template_fixture(tmp_path, "styled.dotx")

        result = await DocxAdapter().project(path)

        assert [h.path for h in result.headings] == ["Intro"], "control: the template has a heading"
        assert "Appendix Heading" in result.preamble
        assert result.text.startswith(result.preamble)
        assert result.headings[0].content.startswith("Body paragraph.")
        assert "Appendix Heading" not in result.headings[0].content


# ── Untitled headings ───────────────────────────────────────────────
#
# A heading whose text is empty or only whitespace addresses nothing: a path built
# from it would be the empty path that addresses text under no heading, or a path
# with an empty segment. It is not a heading. Its content joins the section before
# it, or the text before the first heading when no named heading precedes it, and a
# heading nested under it attaches to the nearest named ancestor.


def _markdown_untitled_heading_count(source: str) -> int:
    from markdown_it import MarkdownIt

    tokens = MarkdownIt("commonmark").parse(source)
    return sum(
        1
        for i, tok in enumerate(tokens)
        if tok.type == "heading_open" and not tokens[i + 1].content.strip()
    )


def _docx_untitled_heading_count(path: Path) -> int:
    return sum(
        1
        for p in docx.Document(str(path)).paragraphs
        if p.style.name.startswith("Heading") and not p.text.strip()
    )


def _pdf_untitled_outline_count(path: Path) -> int:
    import pypdf

    def walk(items: list) -> int:
        return sum(
            walk(item) if isinstance(item, list) else int(not str(item.title).strip())
            for item in items
        )

    return walk(pypdf.PdfReader(str(path)).outline)


def _no_path_names_an_untitled_heading(result) -> bool:
    from sage.adapters.interfaces import HEADING_PATH_SEPARATOR

    return all(
        h.text.strip() and "" not in [s.strip() for s in h.path.split(HEADING_PATH_SEPARATOR)]
        for h in result.headings
    )


class TestMarkdownUntitledHeadings:
    async def _project(self, tmp_path: Path, source: str, untitled: int):
        from sage.source_adapters.markdown_adapter import MarkdownAdapter

        assert _markdown_untitled_heading_count(source) == untitled, (
            "control: the source must hold the untitled headings"
        )
        path = tmp_path / "untitled.md"
        path.write_text(source)
        return await MarkdownAdapter().project(path)

    async def test_ad_147_an_untitled_heading_joins_the_section_before_it(self, tmp_path):
        """AD-147: An untitled markdown heading joins the section before it."""
        source = "Lead.\n\n# Named\n\nN body.\n\n#\n\nOrphan body.\n\n# After\n\nA body.\n"

        result = await self._project(tmp_path, source, untitled=1)

        assert [(h.path, h.content) for h in result.headings] == [
            ("Named", "N body.\n\nOrphan body."),
            ("After", "A body."),
        ]
        assert result.preamble == "Lead."

    async def test_ad_148_an_untitled_heading_before_any_named_one_joins_the_preamble(
        self, tmp_path
    ):
        """AD-148: An untitled heading before any named one joins the preamble."""
        source = "Lead.\n\n#\n\nUnder.\n\n# Named\n\nN body.\n"

        result = await self._project(tmp_path, source, untitled=1)

        assert result.preamble == "Lead.\n\nUnder."
        assert [(h.path, h.content) for h in result.headings] == [("Named", "N body.")]

    async def test_ad_149_a_heading_under_an_untitled_one_nests_under_the_named_ancestor(
        self, tmp_path
    ):
        """AD-149: A heading under an untitled one nests under the nearest named ancestor."""
        nested = await self._project(
            tmp_path, "# A\n\nA body.\n\n##\n\nx\n\n## B\n\nB body.\n", untitled=1
        )
        top = await self._project(
            tmp_path, "# A\n\nA body.\n\n#\n\ny\n\n## B\n\nB body.\n", untitled=1
        )

        assert [(h.path, h.content) for h in nested.headings] == [
            ("A", "A body.\n\nx"),
            ("A > B", "B body."),
        ]
        assert [(h.path, h.content) for h in top.headings] == [
            ("A", "A body.\n\ny"),
            ("A > B", "B body."),
        ]

    async def test_ad_150_closing_sequence_and_whitespace_headings_are_untitled(self, tmp_path):
        """AD-150: Closing-sequence-only and whitespace-only headings are untitled."""
        source = "# Named\n\nN body.\n\n# #\n\nOne.\n\n#   \n\nTwo.\n"

        result = await self._project(tmp_path, source, untitled=2)

        assert [(h.path, h.content) for h in result.headings] == [
            ("Named", "N body.\n\nOne.\n\nTwo.")
        ]

    async def test_ad_151_an_untitled_first_heading_does_not_title_the_document(self, tmp_path):
        """AD-151: An untitled first heading does not title the document."""
        result = await self._project(tmp_path, "#\n\n# Real\n\nBody.\n", untitled=1)

        assert result.title == "Real"

    async def test_ad_152_a_document_whose_only_heading_is_untitled_has_no_headings(self, tmp_path):
        """AD-152: A document whose only heading is untitled has no headings."""
        result = await self._project(tmp_path, "Lead.\n\n#\n\nUnder.\n", untitled=1)

        assert result.headings == []
        assert result.preamble == ""
        assert "Under." in result.text


@requires_docx
class TestDocxUntitledHeadings:
    async def _project(self, tmp_path: Path, doc, untitled: int):
        from sage.source_adapters.docx_adapter import DocxAdapter

        path = tmp_path / "untitled.docx"
        doc.save(str(path))
        assert _docx_untitled_heading_count(path) == untitled, (
            "control: the document must hold the untitled headings"
        )
        return await DocxAdapter().project(path)

    async def test_ad_153_an_untitled_heading_joins_the_section_before_it(self, tmp_path):
        """AD-153: An untitled DOCX heading joins the section before it."""
        doc = docx.Document()
        doc.add_paragraph("Named", style="Heading 1")
        doc.add_paragraph("N body.")
        doc.add_paragraph("", style="Heading 1")
        doc.add_paragraph("Orphan body.")
        doc.add_paragraph("After", style="Heading 1")
        doc.add_paragraph("A body.")

        result = await self._project(tmp_path, doc, untitled=1)

        assert [(h.path, h.content) for h in result.headings] == [
            ("Named", "N body.\nOrphan body."),
            ("After", "A body."),
        ]

    async def test_ad_154_an_untitled_heading_before_any_named_one_joins_the_preamble(
        self, tmp_path
    ):
        """AD-154: An untitled DOCX heading before any named one joins the preamble."""
        doc = docx.Document()
        doc.add_paragraph("Lead.")
        doc.add_paragraph("", style="Heading 1")
        doc.add_paragraph("Under.")
        _add_table(doc, [["Site", "Room"], ["Larkspur", "12"]])
        doc.add_paragraph("Named", style="Heading 1")
        doc.add_paragraph("N body.")

        result = await self._project(tmp_path, doc, untitled=1)

        assert result.preamble.startswith("Lead.\nUnder.\n")
        assert "Larkspur" in result.preamble
        assert [(h.path, h.content) for h in result.headings] == [("Named", "N body.")]

    async def test_ad_155_a_whitespace_heading_is_untitled(self, tmp_path):
        """AD-155: A whitespace-only DOCX heading is untitled."""
        doc = docx.Document()
        doc.add_paragraph("Named", style="Heading 1")
        doc.add_paragraph("N body.")
        doc.add_paragraph("   ", style="Heading 2")
        doc.add_paragraph("Orphan body.")

        result = await self._project(tmp_path, doc, untitled=1)

        assert [(h.path, h.content) for h in result.headings] == [
            ("Named", "N body.\nOrphan body.")
        ]

    @pytest.mark.parametrize("blank", ["", "   ", "\t"], ids=["empty", "spaces", "tab"])
    async def test_ad_156_a_numbered_heading_without_text_keeps_its_number(self, tmp_path, blank):
        """AD-156: A numbered DOCX heading without text is titled by its number."""
        doc = docx.Document()
        _inject_numbering(doc, DECIMAL_ABSTRACT_NUM_XML, DECIMAL_NUM_XML)
        first = doc.add_paragraph("Named", style="Heading 1")
        _set_paragraph_numbering(first, num_id=100, ilvl=0)
        numbered = doc.add_paragraph(blank, style="Heading 1")
        _set_paragraph_numbering(numbered, num_id=100, ilvl=0)
        doc.add_paragraph("Numbered body.")

        result = await self._project(tmp_path, doc, untitled=1)

        assert [(h.text, h.path) for h in result.headings] == [("1 Named", "1 Named"), ("2", "2")]
        assert result.headings[1].content == "Numbered body."

    async def test_ad_157_a_heading_under_an_untitled_one_nests_under_the_named_ancestor(
        self, tmp_path
    ):
        """AD-157: A DOCX heading under an untitled one nests under the nearest named ancestor."""
        doc = docx.Document()
        doc.add_paragraph("A", style="Heading 1")
        doc.add_paragraph("", style="Heading 1")
        doc.add_paragraph("Child", style="Heading 2")
        doc.add_paragraph("Child body.")

        result = await self._project(tmp_path, doc, untitled=1)

        assert [(h.path, h.content) for h in result.headings] == [
            ("A", ""),
            ("A > Child", "Child body."),
        ]


@requires_pdf
class TestPdfUntitledOutline:
    async def _project(self, tmp_path: Path, outline, pages, untitled: int):
        from sage.source_adapters.pdf_adapter import PdfAdapter

        path = _make_pdf_with_outline(tmp_path / "untitled.pdf", outline=outline, pages=pages)
        assert _pdf_untitled_outline_count(path) == untitled, (
            "control: the outline must hold the untitled entries"
        )
        return await PdfAdapter().project(path)

    async def test_ad_158_an_untitled_entry_joins_the_entry_before_it(self, tmp_path):
        """AD-158: An untitled PDF outline entry's pages join the entry before it."""
        result = await self._project(
            tmp_path,
            outline=[(1, "Named", 0), (1, "", 1), (1, "After", 2)],
            pages=[["NAMED_BODY"], ["ORPHAN_BODY"], ["AFTER_BODY"]],
            untitled=1,
        )

        assert [(h.path, h.content) for h in result.headings] == [
            ("Named", "NAMED_BODY\n\nORPHAN_BODY"),
            ("After", "AFTER_BODY"),
        ]

    async def test_ad_159_an_untitled_first_entry_joins_the_preamble(self, tmp_path):
        """AD-159: An untitled first PDF outline entry's pages join the preamble."""
        result = await self._project(
            tmp_path,
            outline=[(1, "", 1), (1, "Named", 2)],
            pages=[["COVER_BODY"], ["ORPHAN_BODY"], ["NAMED_BODY"]],
            untitled=1,
        )

        assert result.preamble == "COVER_BODY\n\nORPHAN_BODY"
        assert [(h.path, h.content) for h in result.headings] == [("Named", "NAMED_BODY")]

    async def test_ad_160_a_whitespace_entry_is_untitled(self, tmp_path):
        """AD-160: A whitespace-only PDF outline entry is untitled."""
        result = await self._project(
            tmp_path,
            outline=[(1, "Named", 0), (2, "   ", 1), (2, "Child", 2)],
            pages=[["NAMED_BODY"], ["ORPHAN_BODY"], ["CHILD_BODY"]],
            untitled=1,
        )

        assert [(h.path, h.content) for h in result.headings] == [
            ("Named", "NAMED_BODY\n\nORPHAN_BODY"),
            ("Named > Child", "CHILD_BODY"),
        ]

    async def test_ad_161_an_outline_of_untitled_entries_is_no_outline(self, tmp_path):
        """AD-161: A PDF outline holding only untitled entries is no outline."""
        result = await self._project(
            tmp_path,
            outline=[(1, "", 0), (1, " ", 1)],
            pages=[["PAGE_ONE"], ["PAGE_TWO"]],
            untitled=2,
        )

        assert len(result.headings) == 1
        assert "PAGE_ONE" in result.headings[0].content
        assert "PAGE_TWO" in result.headings[0].content
        assert result.metadata["has_outline"] is False
        assert "pdf:has_outline" not in result.metadata.get("adapter_tags", [])
        assert result.preamble == ""


class TestNoPathNamesAnUntitledHeading:
    async def test_ad_162_markdown(self, tmp_path):
        """AD-162: No markdown heading path names an untitled heading."""
        from sage.source_adapters.markdown_adapter import MarkdownAdapter

        source = "#\n\nLead.\n\n# A\n\n##\n\n### B\n\n#  #\n\nTail.\n"
        assert _markdown_untitled_heading_count(source) == 3, "control: untitled headings"
        path = tmp_path / "inv.md"
        path.write_text(source)

        result = await MarkdownAdapter().project(path)

        assert [h.path for h in result.headings] == ["A", "A > B"]
        assert _no_path_names_an_untitled_heading(result)

    @requires_docx
    async def test_ad_162_docx(self, tmp_path):
        """AD-162: No DOCX heading path names an untitled heading."""
        from sage.source_adapters.docx_adapter import DocxAdapter

        doc = docx.Document()
        doc.add_paragraph("", style="Heading 1")
        doc.add_paragraph("A", style="Heading 1")
        doc.add_paragraph(" ", style="Heading 2")
        doc.add_paragraph("B", style="Heading 3")
        path = tmp_path / "inv.docx"
        doc.save(str(path))
        assert _docx_untitled_heading_count(path) == 2, "control: untitled headings"

        result = await DocxAdapter().project(path)

        assert [h.path for h in result.headings] == ["A", "A > B"]
        assert _no_path_names_an_untitled_heading(result)

    @requires_pdf
    async def test_ad_162_pdf(self, tmp_path):
        """AD-162: No PDF heading path names an untitled outline entry."""
        from sage.source_adapters.pdf_adapter import PdfAdapter

        path = _make_pdf_with_outline(
            tmp_path / "inv.pdf",
            outline=[(1, "A", 0), (2, "", 1), (3, "B", 2)],
            pages=[["P1"], ["P2"], ["P3"]],
        )
        assert _pdf_untitled_outline_count(path) == 1, "control: untitled entry"

        result = await PdfAdapter().project(path)

        assert [h.path for h in result.headings] == ["A", "A > B"]
        assert _no_path_names_an_untitled_heading(result)

    @requires_pptx
    async def test_ad_162_pptx(self, tmp_path):
        """AD-162: No slide heading path names an untitled heading."""
        from sage.source_adapters.pptx_adapter import PptxAdapter

        path = _make_pptx(tmp_path, [{"title": None}, {"title": "Second", "notes": "N"}])

        result = await PptxAdapter().project(path)

        assert result.headings[0].path == "Slide 1", "control: an untitled slide"
        assert _no_path_names_an_untitled_heading(result)

    @requires_openpyxl
    async def test_ad_162_xlsx(self, tmp_path):
        """AD-162: No sheet heading path names an untitled heading."""
        from sage.source_adapters.xlsx_adapter import XlsxAdapter

        path = _make_multisheet_xlsx(tmp_path, {"First": [["x"]], "Second": [[None]]})

        result = await XlsxAdapter().project(path)

        assert [h.path for h in result.headings] == ["First", "Second"]
        assert _no_path_names_an_untitled_heading(result)


# ── Markdown dialects ───────────────────────────────────────────────
#
# A markdown document is read in the dialect it was written in. Pandoc Markdown
# rules its tables with dash lines, which CommonMark reads as thematic breaks and
# setext heading underlines; read as CommonMark, a table's last row becomes a
# heading. Every Pandoc source below was checked against `pandoc -f markdown`.

_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]

_PANDOC_MULTILINE = (
    "  -----------------------------------------------------------------\n"
    "  **Code**      **Site**                      **Details**\n"
    "  ------------- ----------------------------- ---------------------\n"
    "  NTH           North Campus                  Two buildings\n"
    "\n"
    "  STH           South Campus\n"
    "\n"
    "  EST           East Office\n"
    "  -----------------------------------------------------------------\n"
    "\n"
    "Support Hours\n"
    "\n"
    "The help desk is staffed on weekdays.\n"
)

_PANDOC_AMONG_HEADINGS = (
    "# Framework\n"
    "\n"
    "## Appendix\n"
    "\n"
    "  ---------------------------------------------------\n"
    "  **Dimension**     **People**        **Tools**\n"
    "  ----------------- ----------------- ---------------\n"
    "  **1. Origin**     Called by name    Built for use\n"
    "\n"
    "  **2. Ending**      Held in hope      Retired when\n"
    "                                      obsolete\n"
    "  ---------------------------------------------------\n"
    "\n"
    "## Notes\n"
    "\n"
    "Closing remarks.\n"
)

_AFTER = "\n\n## After\n\nBody after the table.\n"

# (name, table source, whether CommonMark reads a heading out of the table)
_PANDOC_TABLE_FORMS = [
    (
        "headed simple",
        "Code   Site\n-----  ------------\nNTH    North Campus\n-------------------",
        True,
    ),
    (
        "headerless simple",
        "-----  ------------\nNTH    North Campus\n-------------------",
        True,
    ),
    (
        "headerless multiline",
        "-------------------\nNTH    North Campus\n\nSTH    South Campus\n-------------------",
        True,
    ),
    (
        "grid",
        "+-------+--------------+\n| Code  | Site         |\n+=======+==============+\n"
        "| NTH   | North Campus |\n+-------+--------------+",
        False,
    ),
]

_PANDOC_TITLE_BLOCK = (
    "% Team Handbook\n"
    "% Operations\n"
    "\n"
    "-------------------\n"
    "NTH    North Campus\n"
    "\n"
    "STH    South Campus\n"
    "-------------------\n"
    "\n"
    "# Real\n"
    "\n"
    "Body.\n"
)

# A dash rule, a line and a dash rule: a table to Pandoc, a heading to CommonMark.
_DASH_RULED_LINE = "Intro.\n\n---\nCell\n---\n\n# Real\n\nBody.\n"

_COLUMN_RULE_TABLE = "Code   Site\n-----  ------------\nNTH    North Campus\n"

_MARKER_IN_CODE = {
    "fenced": f"```\n{_COLUMN_RULE_TABLE}```\n\n{_DASH_RULED_LINE}",
    "indented": "".join(f"    {line}\n" for line in _COLUMN_RULE_TABLE.splitlines())
    + f"\n{_DASH_RULED_LINE}",
    "raw HTML": f"<div>\n{_COLUMN_RULE_TABLE}</div>\n\n{_DASH_RULED_LINE}",
    "front matter": "---\ntitle: T\nnote: |\n"
    + "".join(f"  {line}\n" for line in _COLUMN_RULE_TABLE.splitlines())
    + f"---\n\n{_DASH_RULED_LINE}",
}

# (name, source, expected heading paths)
_GFM_SHAPES = [
    (
        "aligned pipe table",
        "# Top\n\n| a | b |\n|:--|--:|\n| 1 | 2 |\n\n## Next\n\nText.\n",
        ["Top", "Top > Next"],
    ),
    (
        "pipe table set off from a thematic break",
        "| a | b |\n|---|---|\n| c | d |\n\n---\n\n# Real\n\nBody.\n",
        ["Real"],
    ),
    ("setext headings", "Title\n=====\n\nBody.\n\nSub\n---\n\nMore.\n", ["Title", "Title > Sub"]),
    ("front matter", "---\ntitle: x\n---\n\n# Heading\n\nBody.\n", ["Heading"]),
    ("heading mark in fenced code", "# A\n\n```\n# not a heading\n```\n", ["A"]),
    # Shapes near a Pandoc marker that are not one, so the dash-ruled line below
    # each is still read as a heading.
    (
        "spaced thematic break set off by blank lines",
        f"Before.\n\n-----  -----\n\n{_DASH_RULED_LINE}",
        ["Cell", "Real"],
    ),
    ("grid border without a row", f"+-------+\nplain text\n\n{_DASH_RULED_LINE}", ["Cell", "Real"]),
    (
        "percent line after the first",
        f"Rates\n% of users rose.\n\n{_DASH_RULED_LINE}",
        ["Cell", "Real"],
    ),
    # A heading or rule directly over a spaced thematic break is not a table row, so
    # the break beside it is no column rule.
    (
        "ATX heading directly over a spaced thematic break",
        "# Title\n-----  -----\n\nBody.\n\n## Sub\n\nMore.\n",
        ["Title", "Title > Sub"],
    ),
    (
        "quoted ATX heading directly over a spaced thematic break",
        "> # Title\n> -----  -----\n\nBody.\n\n## Sub\n\nMore.\n",
        ["Title", "Title > Sub"],
    ),
    (
        "setext heading directly over a spaced thematic break",
        f"Title\n=====\n-----  -----\n\n{_DASH_RULED_LINE}",
        ["Title", "Title > Cell", "Real"],
    ),
]

# A Pandoc block opened by a rule inside a list item, left unclosed there: its reach
# ends with the item, so a heading after the list stays a heading.
# (name, source, expected heading paths)
_UNCLOSED_TABLE_IN_A_LIST_ITEM = [
    (
        "bullet item, setext heading after the list",
        "- item\n\n    -----  -----\n    NTH    North\n\n"
        "Title\n=====\n\nBody.\n\n---------\n\n## After\n\nMore.\n",
        ["Title", "Title > After"],
    ),
    (
        "ordered item, setext heading after the list",
        "1. item\n\n   -----  -----\n   NTH    North\n\n   More item text.\n\nSub\n---\n\nBody.\n",
        ["Sub"],
    ),
    (
        "control: table closed inside the item",
        "- item\n\n    -----  -----\n    NTH    North\n    -----  -----\n\n"
        "Title\n=====\n\nBody.\n\n---------\n\n## After\n\nMore.\n",
        ["Title", "Title > After"],
    ),
]

# An ATX heading directly over a column rule: pandoc reads the heading first, so
# the line under it is never a table header.
_HEADING_OVER_COLUMN_RULE = {
    "no row": "# Title\n-----  -----\n\nBody.\n\n## Sub\n\nMore.\n",
    "a row under the rule": "# Title\n-----  -----\nNTH   North\n\n## Sub\n\nMore.\n",
}

_PIPE_TABLE_THEN_RULE = "| a | b |\n|---|---|\n| c | d |\n---\n\n# Real\n\nBody.\n"

_NESTED_TABLE = (
    "-------------------------------",
    "**Code**    **Site**",
    "----------- -------------------",
    "NTH         North Campus",
    "",
    "EST         East Office",
    "-------------------------------",
)


def _nested(opening: str, prefix: str) -> str:
    """A Pandoc multiline table under ``opening``, each line carrying ``prefix``."""
    body = "".join((prefix + line if line else prefix.rstrip()) + "\n" for line in _NESTED_TABLE)
    return f"{opening}{body}\nClosing text.\n"


# A Pandoc multiline table nested in each kind of container block.
_NESTED_PANDOC_TABLES = {
    "blockquote": _nested("> Site Codes\n>\n", ">   "),
    "bullet list item": _nested("- Site Codes\n\n", "    "),
    "list item in a blockquote": _nested("> - Site Codes\n>\n", ">     "),
}


def _commonmark_reference():
    """The markdown adapter reading every document as CommonMark."""
    from markdown_it import MarkdownIt
    from mdit_py_plugins.front_matter import front_matter_plugin

    from sage.source_adapters.markdown_adapter import MarkdownAdapter

    class CommonMarkReference(MarkdownAdapter):
        def _tokens(self, text: str, config: dict | None) -> list:
            return MarkdownIt("commonmark").use(front_matter_plugin).parse(text)

    return CommonMarkReference()


def _markdown_heading_count(source: str) -> int:
    from markdown_it import MarkdownIt

    tokens = MarkdownIt("commonmark").parse(source)
    return sum(
        1
        for i, tok in enumerate(tokens)
        if tok.type == "heading_open" and tokens[i + 1].content.strip()
    )


def _repository_markdown() -> list[Path]:
    import subprocess

    listed = subprocess.run(
        ["git", "ls-files", "*.md"],
        cwd=_REPOSITORY_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    return [_REPOSITORY_ROOT / name for name in listed]


def _dialect_sources() -> list[str]:
    return [
        _PANDOC_MULTILINE,
        _PANDOC_AMONG_HEADINGS,
        *(table + _AFTER for _, table, _ in _PANDOC_TABLE_FORMS),
        _PANDOC_TITLE_BLOCK,
        _DASH_RULED_LINE,
        *_MARKER_IN_CODE.values(),
        *(source for _, source, _ in _GFM_SHAPES),
        _PIPE_TABLE_THEN_RULE,
        *_NESTED_PANDOC_TABLES.values(),
        *_HEADING_OVER_COLUMN_RULE.values(),
        *(source for _, source, _ in _UNCLOSED_TABLE_IN_A_LIST_ITEM),
    ]


def _is_subsequence(part: list, whole: list) -> bool:
    remaining = iter(whole)
    return all(item in remaining for item in part)


class TestMarkdownDialect:
    async def _project(self, tmp_path: Path, source: str, config: dict | None = None, adapter=None):
        from sage.source_adapters.markdown_adapter import MarkdownAdapter

        path = tmp_path / "dialect.md"
        path.write_text(source)
        return await (adapter or MarkdownAdapter()).project(path, config)

    async def test_ad_163_a_pandoc_multiline_table_produces_no_heading(self, tmp_path):
        """AD-163: A Pandoc multiline table produces no heading."""
        reference = await self._project(
            tmp_path, _PANDOC_MULTILINE, adapter=_commonmark_reference()
        )
        assert [(h.text, h.content) for h in reference.headings] == [
            ("EST           East Office", "Support Hours\n\nThe help desk is staffed on weekdays.")
        ], "control: CommonMark reads the last row as a heading holding the text after it"

        result = await self._project(tmp_path, _PANDOC_MULTILINE)

        assert result.headings == []
        assert result.preamble == ""
        assert result.text == _PANDOC_MULTILINE

    async def test_ad_164_a_pandoc_table_among_real_headings_leaves_only_them(self, tmp_path):
        """AD-164: A Pandoc table among real headings leaves only the real headings."""
        reference = await self._project(
            tmp_path, _PANDOC_AMONG_HEADINGS, adapter=_commonmark_reference()
        )
        assert len(reference.headings) == 4, "control: CommonMark reads the last row as a heading"

        result = await self._project(tmp_path, _PANDOC_AMONG_HEADINGS)

        assert [h.path for h in result.headings] == [
            "Framework",
            "Framework > Appendix",
            "Framework > Notes",
        ]
        appendix = result.headings[1].content
        assert appendix.startswith("---") and appendix.endswith("---")
        assert "**2. Ending**" in appendix and "obsolete" in appendix
        assert result.headings[2].content == "Closing remarks."

    @pytest.mark.parametrize(
        ("table", "commonmark_heading"),
        [(table, heading) for _, table, heading in _PANDOC_TABLE_FORMS],
        ids=[name for name, _, _ in _PANDOC_TABLE_FORMS],
    )
    async def test_ad_165_no_pandoc_table_form_produces_a_heading(
        self, tmp_path, table, commonmark_heading
    ):
        """AD-165: No Pandoc table form produces a heading."""
        source = f"Before.\n\n{table}{_AFTER}"
        assert (_markdown_heading_count(source) > 1) is commonmark_heading, (
            "control: whether CommonMark reads a heading out of the table"
        )

        result = await self._project(tmp_path, source, {"dialect": "pandoc"})

        assert [h.path for h in result.headings] == ["After"]
        assert table in result.preamble

    @pytest.mark.parametrize(
        "source", _HEADING_OVER_COLUMN_RULE.values(), ids=_HEADING_OVER_COLUMN_RULE.keys()
    )
    async def test_ad_165_a_heading_is_never_a_pandoc_table_header(self, tmp_path, source):
        """AD-165: Read as Pandoc, an ATX heading over a column rule stays a heading."""
        result = await self._project(tmp_path, source, {"dialect": "pandoc"})

        assert [h.path for h in result.headings] == ["Title", "Title > Sub"]

    async def test_ad_166_a_pandoc_title_block_marks_a_document_as_pandoc(self, tmp_path):
        """AD-166: A Pandoc title block marks a document as Pandoc."""
        assert _markdown_heading_count(_PANDOC_TITLE_BLOCK) == 2, (
            "control: CommonMark reads the table's last row as a heading"
        )

        result = await self._project(tmp_path, _PANDOC_TITLE_BLOCK)

        assert [h.path for h in result.headings] == ["Real"]
        assert result.preamble.startswith("% Team Handbook\n% Operations")

    async def test_ad_167_the_dialect_is_detected_when_none_is_declared(self, tmp_path):
        """AD-167: The dialect is detected when none is declared."""
        declared = await self._project(tmp_path, _PANDOC_MULTILINE, {"dialect": "gfm"})
        assert len(declared.headings) == 1, "control: read as GFM, the table yields a heading"

        result = await self._project(tmp_path, _PANDOC_MULTILINE, None)

        assert result.headings == []

    @pytest.mark.parametrize(
        "source", _NESTED_PANDOC_TABLES.values(), ids=_NESTED_PANDOC_TABLES.keys()
    )
    async def test_ad_167_a_pandoc_table_in_a_container_block_is_detected(self, tmp_path, source):
        """AD-167: The dialect is detected from a table nested in a container block."""
        declared = await self._project(tmp_path, source, {"dialect": "gfm"})
        assert [h.text for h in declared.headings] == ["EST         East Office"], (
            "control: read as GFM, the nested table yields a heading"
        )

        result = await self._project(tmp_path, source)

        assert result.headings == []

    @pytest.mark.parametrize("dialect", [None, "pandoc"])
    @pytest.mark.parametrize(
        ("source", "paths"),
        [(source, paths) for _, source, paths in _UNCLOSED_TABLE_IN_A_LIST_ITEM],
        ids=[name for name, _, _ in _UNCLOSED_TABLE_IN_A_LIST_ITEM],
    )
    async def test_ad_167_a_pandoc_block_ends_with_its_list_item(
        self, tmp_path, source, paths, dialect
    ):
        """AD-167: A Pandoc block opened inside a list item reaches no further than the item."""
        config = {"dialect": dialect} if dialect else None
        as_gfm = await self._project(tmp_path, source, {"dialect": "gfm"})
        assert [h.path for h in as_gfm.headings] == paths, "control: the GFM reading"

        result = await self._project(tmp_path, source, config)

        assert [h.path for h in result.headings] == paths

    async def test_ad_168_a_declared_dialect_takes_precedence_over_detection(self, tmp_path):
        """AD-168: A declared dialect takes precedence over detection."""
        as_gfm = await self._project(tmp_path, _PANDOC_MULTILINE, {"dialect": "gfm"})
        undeclared = await self._project(tmp_path, _DASH_RULED_LINE)
        as_pandoc = await self._project(tmp_path, _DASH_RULED_LINE, {"dialect": "pandoc"})

        assert [h.text for h in as_gfm.headings] == ["EST           East Office"]
        assert [h.path for h in undeclared.headings] == ["Cell", "Real"]
        assert [h.path for h in as_pandoc.headings] == ["Real"]

    @pytest.mark.parametrize("source", _MARKER_IN_CODE.values(), ids=_MARKER_IN_CODE.keys())
    async def test_ad_169_a_marker_in_code_or_front_matter_does_not_make_a_document_pandoc(
        self, tmp_path, source
    ):
        """AD-169: A marker in code or front matter does not make a document Pandoc."""
        as_pandoc = await self._project(tmp_path, source, {"dialect": "pandoc"})
        assert [h.path for h in as_pandoc.headings] == ["Real"], (
            "control: read as Pandoc, the dash-ruled line is a table"
        )

        result = await self._project(tmp_path, source)

        assert [h.path for h in result.headings] == ["Cell", "Real"]

    async def test_ad_170_an_unrecognized_dialect_is_refused(self, tmp_path):
        """AD-170: An unrecognized dialect is refused."""
        with pytest.raises(ValueError, match="gfm") as refused:
            await self._project(tmp_path, _DASH_RULED_LINE, {"dialect": "pandc"})
        assert "pandoc" in str(refused.value)

    @pytest.mark.parametrize(
        "path", _repository_markdown(), ids=lambda p: str(p.relative_to(_REPOSITORY_ROOT))
    )
    async def test_ad_172_every_repository_markdown_document_projects_as_it_did(self, path):
        """AD-172: Every markdown document in the repository projects as it did."""
        from sage.source_adapters.markdown_adapter import MarkdownAdapter

        reference = await _commonmark_reference().project(path)
        result = await MarkdownAdapter().project(path)

        assert _heading_shape(result) == _heading_shape(reference)
        assert result.preamble == reference.preamble

    @pytest.mark.parametrize(
        ("source", "paths"),
        [(source, paths) for _, source, paths in _GFM_SHAPES],
        ids=[name for name, _, _ in _GFM_SHAPES],
    )
    async def test_ad_173_gfm_and_commonmark_shapes_project_as_they_did(
        self, tmp_path, source, paths
    ):
        """AD-173: GFM and CommonMark shapes project as they did."""
        result = await self._project(tmp_path, source)

        assert [h.path for h in result.headings] == paths

    async def test_ad_173_a_pipe_table_directly_followed_by_a_rule_is_a_table(self, tmp_path):
        """AD-173: A pipe table directly followed by a dash rule is a GFM table."""
        reference = await self._project(
            tmp_path, _PIPE_TABLE_THEN_RULE, adapter=_commonmark_reference()
        )
        assert len(reference.headings) == 2, "control: CommonMark reads the rows as a heading"

        result = await self._project(tmp_path, _PIPE_TABLE_THEN_RULE)

        assert [h.path for h in result.headings] == ["Real"]

    async def test_ad_174_reading_a_dialect_never_adds_a_heading(self, tmp_path):
        """AD-174: Reading a dialect never adds a heading."""
        sources = [path.read_text() for path in _repository_markdown()] + _dialect_sources()
        removed = 0
        for source in sources:
            reference = await self._project(tmp_path, source, adapter=_commonmark_reference())
            for config in (None, {"dialect": "gfm"}, {"dialect": "pandoc"}):
                result = await self._project(tmp_path, source, config)
                shape = [(h.level, h.text) for h in result.headings]
                whole = [(h.level, h.text) for h in reference.headings]
                assert _is_subsequence(shape, whole), source
                removed += len(whole) - len(shape)
        assert removed > 0, "control: some reading removed a heading"

    async def test_ad_175_the_markdown_adapter_reports_version_0_8_0(self, tmp_path):
        """AD-175: The markdown adapter reports version 0.8.0."""
        from sage.source_adapters.markdown_adapter import MarkdownAdapter

        result = await self._project(tmp_path, "# A\n\nBody.\n")

        assert MarkdownAdapter.VERSION == "0.8.0"
        assert result.adapter_version == "0.8.0"


# ── Adapter config refusal (AD-177 to AD-180) ───────────────────────


def _config_source(kind: str, tmp_path: Path) -> tuple[object, Path]:
    """A readable source of ``kind`` and the adapter that projects it."""
    if kind == "markdown":
        from sage.source_adapters.markdown_adapter import MarkdownAdapter

        path = tmp_path / "config.md"
        path.write_text("# A\n\nBody.\n")
        return MarkdownAdapter(), path
    if kind == "pdf":
        from sage.source_adapters.pdf_adapter import PdfAdapter

        path = _make_pdf_with_pages(tmp_path / "config.pdf", [["PAGE_1_BODY"], ["PAGE_2_BODY"]])
        return PdfAdapter(), path
    if kind == "pptx":
        from sage.source_adapters.pptx_adapter import PptxAdapter

        path = _make_pptx(
            tmp_path,
            [{"title": "One", "body": ["BODY_1"]}, {"title": "Two", "body": ["BODY_2"]}],
            filename="config.pptx",
        )
        return PptxAdapter(), path
    if kind == "xlsx":
        from sage.source_adapters.xlsx_adapter import XlsxAdapter

        rows = [["ID", "Value"], [1, "val_1"], [2, "val_2"]]
        path = _make_multisheet_xlsx(
            tmp_path, {"First": rows, "Second": rows}, filename="config.xlsx"
        )
        return XlsxAdapter(), path
    if kind == "docx":
        from sage.source_adapters.docx_adapter import DocxAdapter

        doc = docx.Document()
        doc.add_paragraph("My Title", style="Title")
        doc.add_paragraph("Body under title.")
        path = tmp_path / "config.docx"
        doc.save(str(path))
        return DocxAdapter(), path
    if kind == "structured_data":
        from sage.source_adapters.structured_data_adapter import StructuredDataAdapter

        path = tmp_path / "config.json"
        path.write_text('{"entries": [{"id": "A"}, {"id": "B"}]}')
        return StructuredDataAdapter(), path
    raise AssertionError(kind)


_REFUSED_CONFIG = [
    ("markdown", "dialect", "pandc"),
    ("pdf", "max_pages", "ten"),
    ("pdf", "max_pages", 0),
    ("pdf", "max_pages", True),
    ("pptx", "max_slides", "ten"),
    ("pptx", "max_slides", 0),
    ("xlsx", "preview_rows", "ten"),
    ("xlsx", "preview_rows", 0),
    ("xlsx", "max_sheets", "ten"),
    ("xlsx", "max_sheets", 0),
    ("docx", "heading_style_map", "Title"),
    ("docx", "heading_style_map", {"Title": 12}),
    ("docx", "heading_style_map", {"Title": "one"}),
    ("docx", "heading_style_map", {"Title": True}),
]


@requires_pdf
@requires_pptx
@requires_openpyxl
@requires_docx
class TestAdapterConfigRefusal:
    @pytest.mark.parametrize(("kind", "key", "value"), _REFUSED_CONFIG)
    async def test_ad_177_each_adapter_refuses_a_config_value_it_cannot_use(
        self, tmp_path, kind, key, value
    ):
        """AD-177: Each adapter refuses a config value it cannot use."""
        from sage.source_adapters.base import AdapterConfigError

        adapter, path = _config_source(kind, tmp_path)

        with pytest.raises(AdapterConfigError) as refused:
            await adapter.project(path, {key: value})

        assert (refused.value.key, refused.value.value) == (key, value)

        # Refused before the source is read: a source that does not exist would
        # otherwise fail first, with an error that is not a config refusal.
        with pytest.raises(AdapterConfigError):
            await adapter.project(path.with_name(f"absent{path.suffix}"), {key: value})

        # The service refuses through check_config before retaining anything, so
        # it must refuse every case project does.
        with pytest.raises(AdapterConfigError) as checked:
            adapter.check_config({key: value})
        assert (checked.value.key, checked.value.value) == (key, value)

    async def test_ad_178_config_values_the_schema_accepts_still_take_effect(self, tmp_path):
        """AD-178: Config values the schema accepts still take effect."""
        pdf, pdf_path = _config_source("pdf", tmp_path)
        one_page = await pdf.project(pdf_path, {"max_pages": 1})
        assert one_page.metadata["pages_extracted"] == 1
        assert "PAGE_2_BODY" not in one_page.text

        pptx, pptx_path = _config_source("pptx", tmp_path)
        one_slide = await pptx.project(pptx_path, {"max_slides": 1})
        assert one_slide.metadata["slides_projected"] == 1
        assert "BODY_2" not in one_slide.text

        xlsx, xlsx_path = _config_source("xlsx", tmp_path)
        one_row = await xlsx.project(xlsx_path, {"preview_rows": 1})
        assert "val_1" in one_row.headings[0].content
        assert "val_2" in one_row.headings[0].content
        every_sheet = await xlsx.project(xlsx_path, {"max_sheets": None})
        assert [h.text for h in every_sheet.headings] == ["First", "Second"]

        docx_adapter, docx_path = _config_source("docx", tmp_path)
        level_nine = await docx_adapter.project(docx_path, {"heading_style_map": {"Title": 9}})
        assert [(h.level, h.text) for h in level_nine.headings] == [(9, "My Title")]

        markdown, markdown_path = _config_source("markdown", tmp_path)
        pandoc = await markdown.project(markdown_path, {"dialect": "pandoc"})
        assert [h.text for h in pandoc.headings] == ["A"]

        for adapter, config in [
            (pdf, {"max_pages": 1}),
            (pptx, {"max_slides": 1}),
            (xlsx, {"preview_rows": 1, "max_sheets": None}),
            (docx_adapter, {"heading_style_map": {"Title": 9}}),
            (markdown, {"dialect": "pandoc"}),
        ]:
            adapter.check_config(config)

    @pytest.mark.parametrize("kind", ["markdown", "pdf", "pptx", "xlsx", "docx", "structured_data"])
    async def test_ad_179_an_unrecognized_config_key_is_ignored_not_refused(self, tmp_path, kind):
        """AD-179: An unrecognized config key is ignored, not refused."""
        adapter, path = _config_source(kind, tmp_path)

        plain = await adapter.project(path, None)
        with_unknown = await adapter.project(path, {"no_such_key": "x"})

        assert with_unknown.text == plain.text
        assert [(h.level, h.path, h.content) for h in with_unknown.headings] == [
            (h.level, h.path, h.content) for h in plain.headings
        ]

    @pytest.mark.parametrize("kind", ["pptx", "docx"])
    async def test_ad_180_a_malformed_source_is_not_reported_as_a_config_refusal(
        self, tmp_path, kind
    ):
        """AD-180: A malformed source is not reported as a config refusal.

        It is reported as the read failure it is, which is what the request
        surfaces translate to ``source_unreadable``.
        """
        from sage.source_adapters.base import AdapterConfigError, SourceReadError

        adapter, _ = _config_source(kind, tmp_path)
        corrupt = tmp_path / f"corrupt.{kind}"
        corrupt.write_bytes(b"PK\x03\x04this is not a valid OPC package at all\n")

        with pytest.raises(ValueError) as failed:
            await adapter.project(corrupt, None)

        assert type(failed.value) is SourceReadError
        assert not isinstance(failed.value, AdapterConfigError)


# ── Structured-data source adapter (AD-190 to AD-214, AD-221) ───────────────


def _ledger(count: int = 13) -> dict:
    """An envelope holding an array of flat records: the common data-file shape."""
    return {
        "schema": 2,
        "updated": "2026-09-24",
        "entries": [
            {
                "id": f"REC-{i:04d}",
                "title": f"Record title {i}",
                "date_proposed": "2026-09-17",
                "status": "opened" if i % 2 else "closed",
                "reviewed": "2026-09-17",
                "category": f"Category {i}",
                "serial": str(731187000 + i),
                "note": f"Distinct note number {i} explaining the record in prose.",
                "reconciled": bool(i % 3),
            }
            for i in range(1, count + 1)
        ],
    }


_YAML_LEDGER = """\
# A ledger of records
schema: 2
entries:
  # the first record
  - id: A
    note: one
  # the second record
  - id: B
    note: two
  - id: C
    note: three
"""

_TOML_LEDGER = """\
# A ledger of records
schema = 2
[[entries]]
id = "A"
note = "one"
[[entries]]
id = "B"
note = "two"
"""


def _parse_structured(suffix: str, text: str) -> object:
    import json
    import tomllib

    import yaml

    if suffix == ".json":
        return json.loads(text)
    if suffix == ".jsonl":
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    if suffix in (".yaml", ".yml"):
        return list(yaml.safe_load_all(text))
    if suffix == ".xml":
        return _xml_tree(text)
    if suffix in (".csv", ".tsv"):
        return _delimited_rows(suffix, text)
    return tomllib.loads(text)


def _delimited_rows(suffix: str, text: str) -> list[list[str]]:
    """``text``'s rows under the delimiter its extension names, empty rows excluded."""
    import csv
    import io

    delimiter = "\t" if suffix == ".tsv" else ","
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
    return [row for row in reader if row]


def _csv_ledger(count: int = 13, delimiter: str = ",") -> str:
    """A header row and ``count`` data rows, CRLF-terminated as spreadsheet exports are.

    One field is quoted around the delimiter and a doubled quote; the note is
    quoted around a line break, so a division at a line rather than a row
    boundary separates a row's id from the note's second line.
    """
    rows = [delimiter.join(["id", "title", "serial", "note"])]
    for i in range(1, count + 1):
        rows.append(
            delimiter.join(
                [
                    f"REC-{i:04d}",
                    f'"Record {i}{delimiter} ""quoted"" title"',
                    str(731187000 + i),
                    f'"Distinct note number {i}\r\nexplaining the record in prose."',
                ]
            )
        )
    return "\r\n".join(rows) + "\r\n"


def _xml_tree(text: str) -> tuple:
    """``text``'s element tree as nested tuples, whitespace-only text dropped."""
    import defusedxml.ElementTree as ET

    def canonical(element) -> tuple:
        return (
            element.tag,
            sorted(element.attrib.items()),
            (element.text or "").strip() and element.text,
            [(canonical(child), (child.tail or "").strip() and child.tail) for child in element],
        )

    return canonical(ET.fromstring(text.encode("utf-8")))


def _scan_report(prefix: str = "192.168.4", ports: tuple[int, ...] = (22, 80, 443)) -> str:
    """A network scan report: every fact is an attribute, three hosts of three ports."""

    def port_lines(octet: int) -> str:
        return "".join(
            f'      <port protocol="tcp" portid="{port + octet}">'
            f'<state state="open" reason="syn-ack"/><service name="svc{port}"/></port>\n'
            for port in ports
        )

    hosts = "".join(
        f"""  <host starttime="1758700000" endtime="1758700009">
    <status state="up" reason="arp-response"/>
    <address addr="{prefix}.{octet}" addrtype="ipv4"/>
    <ports>
      <extraports state="closed" count="997"/>
      <!-- open ports -->
{port_lines(octet)}    </ports>
  </host>
"""
        for octet in (11, 12, 13)
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE nmaprun>
<?xml-stylesheet href="file:///usr/share/nmap/nmap.xsl" type="text/xsl"?>
<!-- Scan initiated as: nmap -oX scan.xml 192.168.4.0/24 -->
<nmaprun scanner="nmap" args="nmap -oX scan.xml" version="7.95">
  <scaninfo type="syn" protocol="tcp" numservices="1000"/>
{hosts}  <runstats><finished elapsed="9.12" exit="success"/></runstats>
</nmaprun>
"""


def _structured_source(suffix: str) -> str:
    import json

    if suffix == ".json":
        return json.dumps(_ledger(3), separators=(",", ":"))
    if suffix == ".jsonl":
        return "\n".join(json.dumps(record) for record in _ledger(3)["entries"]) + "\n"
    if suffix in (".yaml", ".yml"):
        return _YAML_LEDGER
    if suffix == ".xml":
        return _scan_report()
    if suffix in (".csv", ".tsv"):
        return _csv_ledger(3, "\t" if suffix == ".tsv" else ",")
    return _TOML_LEDGER


def _without_added_blank_lines(text: str, source: str) -> str:
    """``text`` with each blank line that ``source`` lacks at that point removed."""
    out: list[str] = []
    wanted = source.split("\n")
    for line in text.split("\n"):
        if line == "" and (len(out) >= len(wanted) or wanted[len(out)] != ""):
            continue
        out.append(line)
    return "\n".join(out)


class TestStructuredDataAdapter:
    """AD-190 to AD-214, AD-221: JSON, JSON Lines, YAML, TOML and XML, projected headingless."""

    async def _project(self, tmp_path, name: str, body: str | bytes):
        from sage.source_adapters.structured_data_adapter import StructuredDataAdapter

        path = tmp_path / name
        if isinstance(body, bytes):
            path.write_bytes(body)
        else:
            path.write_text(body, encoding="utf-8")
        return path, await StructuredDataAdapter().project(path)

    async def test_ad_190_each_record_is_one_paragraph(self, tmp_path):
        """AD-190: A record set projects one blank-line paragraph per record, no headings."""
        import json

        data = _ledger()
        _, result = await self._project(tmp_path, "ledger.json", json.dumps(data, indent=4))

        assert result.headings == []
        assert result.preamble == ""
        assert json.loads(result.text) == data
        units = result.text.split("\n\n")
        assert len(units) == len(data["entries"])
        for record in data["entries"]:
            holding = [unit for unit in units if record["id"] in unit]
            assert len(holding) == 1, (record["id"], holding)
            assert record["note"] in holding[0]
        assert '"schema": 2' in units[0], "the envelope travels with the first record"

    async def test_ad_191_minified_json_projects_as_the_indented_form_does(self, tmp_path):
        """AD-191: The projection is independent of the source's formatting."""
        import json

        data = _ledger()
        _, indented = await self._project(tmp_path, "a.json", json.dumps(data, indent=4))
        _, minified = await self._project(
            tmp_path, "b.json", json.dumps(data, separators=(",", ":"))
        )

        assert minified.text == indented.text
        assert minified.text.count("\n") > len(data["entries"])

    async def test_ad_192_only_a_container_of_containers_is_separated(self, tmp_path):
        """AD-192: A record with scalar fields keeps its fields together.

        Its nested list of objects is separated, because every member of that
        list is a container; the record itself is not, because its members are
        mixed.
        """
        import json

        data = {
            "items": [
                {"id": "A", "kind": "x", "parts": [{"p": 1}, {"p": 2}]},
                {"id": "B", "kind": "y", "parts": [{"p": 3}]},
            ]
        }
        _, result = await self._project(tmp_path, "nested.json", json.dumps(data))

        assert json.loads(result.text) == data
        assert '"id": "A",\n' in result.text
        assert '"id": "A",\n\n' not in result.text, "a mixed record's fields stay together"
        assert '"p": 1\n' in result.text
        between_parts = result.text.split('"p": 1', 1)[1].split('"p": 2', 1)[0]
        assert "\n\n" in between_parts, "a list of objects is separated"
        between_records = result.text.split('"id": "A"', 1)[1].split('"id": "B"', 1)[0]
        assert "\n\n" in between_records

    async def test_ad_193_json_lines_project_one_paragraph_per_line(self, tmp_path):
        """AD-193: Each JSON Lines record is its own paragraph."""
        import json

        records = _ledger(3)["entries"]
        source = "\n".join(json.dumps(record) for record in records) + "\n"
        _, result = await self._project(tmp_path, "ledger.jsonl", source)

        assert result.headings == []
        units = [unit for unit in result.text.split("\n\n") if unit.strip()]
        assert [json.loads(unit) for unit in units] == records

    async def test_ad_194_yaml_keeps_comments_and_separates_records(self, tmp_path):
        """AD-194: YAML keeps its text and comments, with a blank line between records.

        The blank line goes above a record's leading comment, so the comment
        stays with the record it describes.
        """
        import yaml

        _, result = await self._project(tmp_path, "ledger.yaml", _YAML_LEDGER)

        assert list(yaml.safe_load_all(result.text)) == list(yaml.safe_load_all(_YAML_LEDGER))
        for line in _YAML_LEDGER.splitlines():
            assert line in result.text.splitlines()
        assert "\n\n  # the second record\n  - id: B" in result.text
        assert "\n\n  - id: C" in result.text
        assert "  # the first record\n  - id: A" in result.text
        assert "entries:\n\n" not in result.text, "no blank line before the first record"

    async def test_ad_195_yaml_separates_records_in_every_document_of_a_stream(self, tmp_path):
        """AD-195: A multi-document stream is separated document by document."""
        import yaml

        source = "- id: A\n- id: B\n---\n- id: C\n- id: D\n"
        _, result = await self._project(tmp_path, "stream.yml", source)

        assert list(yaml.safe_load_all(result.text)) == list(yaml.safe_load_all(source))
        assert "- id: A\n\n- id: B" in result.text
        assert "- id: C\n\n- id: D" in result.text

    async def test_ad_196_a_yaml_insertion_that_would_change_the_data_is_not_made(self, tmp_path):
        """AD-196: A blank line that would change the data leaves the source as written.

        A kept-chomping block scalar (``|+``) holds trailing blank lines as
        content, so a separating blank line after it would lengthen the string.
        """
        import yaml

        source = "- id: A\n  text: |+\n    line\n- id: B\n"
        _, result = await self._project(tmp_path, "keep.yaml", source)

        assert list(yaml.safe_load_all(result.text)) == list(yaml.safe_load_all(source))
        assert result.text == source

    async def test_ad_207_one_refused_yaml_insertion_leaves_the_others(self, tmp_path):
        """AD-207: Only the insertion that would change the data is dropped.

        The blank line after the kept-chomping scalar would lengthen it, so the
        record after it stays joined; every later record is still separated.
        """
        import yaml

        source = "- id: A\n  text: |+\n    line\n- id: B\n- id: C\n- id: D\n"
        _, result = await self._project(tmp_path, "some.yaml", source)

        assert list(yaml.safe_load_all(result.text)) == list(yaml.safe_load_all(source))
        assert "    line\n- id: B\n" in result.text
        assert "- id: B\n\n- id: C\n\n- id: D" in result.text

    async def test_ad_197_toml_separates_tables_and_keeps_comments(self, tmp_path):
        """AD-197: TOML keeps its text and comments, with a blank line before each table."""
        import tomllib

        _, result = await self._project(tmp_path, "ledger.toml", _TOML_LEDGER)

        assert tomllib.loads(result.text) == tomllib.loads(_TOML_LEDGER)
        assert "# A ledger of records" in result.text
        assert result.text.count("\n\n[[entries]]") == 2

    async def test_ad_198_a_toml_insertion_that_would_change_the_data_is_not_made(self, tmp_path):
        """AD-198: A header-shaped line inside a multi-line string is not separated.

        The table after the string still is: an insertion that would change the
        data is dropped on its own, not with every other one in the file.
        """
        import tomllib

        source = '[[entries]]\nid = "A"\nnote = """\n[not a header]\n"""\n[[entries]]\nid = "B"\n'
        _, result = await self._project(tmp_path, "string.toml", source)

        assert tomllib.loads(result.text) == tomllib.loads(source)
        assert '"""\n[not a header]' in result.text
        assert '"""\n\n[[entries]]\nid = "B"' in result.text

    @pytest.mark.parametrize(
        "suffix", [".json", ".jsonl", ".yaml", ".yml", ".toml", ".xml", ".csv", ".tsv"]
    )
    async def test_ad_199_the_projection_parses_to_the_source_data(self, tmp_path, suffix):
        """AD-199: Parsing the projection yields the data parsing the source does."""
        source = _structured_source(suffix)
        _, result = await self._project(tmp_path, f"data{suffix}", source)

        assert _parse_structured(suffix, result.text) == _parse_structured(suffix, source)
        assert result.headings == []

    @pytest.mark.parametrize(
        ("name", "body"),
        [
            ("broken.json", b'{"a": '),
            ("broken.jsonl", b'{"a": 1}\n{"a": \n'),
            ("broken.yaml", b"a: [1, 2\n"),
            ("broken.toml", b"a = \n"),
            ("latin1.json", b'{"a": "caf\xe9"}'),
            ("data.txt", b'{"a": 1}'),
            ("broken.xml", b"<a><b></a>"),
            ("latin1.xml", b'<?xml version="1.0" encoding="ISO-8859-1"?><a>caf\xe9</a>'),
            ("broken.csv", b'id,note\nA,"unterminated\n'),
            ("latin1.csv", b"id,note\nA,caf\xe9\n"),
            ("broken.tsv", b'id\tnote\nA\t"unterminated\n'),
            ("latin1.tsv", b"id\tnote\nA\tcaf\xe9\n"),
            ("huge-cell.csv", b"id,note\nA," + b"x" * (2**17 + 1) + b"\n"),
        ],
        ids=[
            "json",
            "jsonl",
            "yaml",
            "toml",
            "not-utf8",
            "unclaimed-extension",
            "xml",
            "xml-not-utf8",
            "csv",
            "csv-not-utf8",
            "tsv",
            "tsv-not-utf8",
            "cell-over-field-limit",
        ],
    )
    async def test_ad_200_an_unparseable_source_is_a_read_error(self, tmp_path, name, body):
        """AD-200: An unparseable, non-UTF-8 or unclaimed-extension source is a read error.

        The extension selects the parser, so a file ingested as structured data
        under an extension none of the formats uses is refused rather than guessed.
        """
        from sage.source_adapters.base import SourceReadError

        with pytest.raises(SourceReadError) as caught:
            await self._project(tmp_path, name, body)

        assert str(tmp_path / name) in str(caught.value)
        if name != "data.txt":
            # A claimed extension reaches its parser: refusing it as unclaimed
            # would pass here without the format being read at all.
            assert "none of the extensions" not in str(caught.value)

    async def test_ad_206_an_unclaimed_extension_is_refused_rather_than_guessed(self, tmp_path):
        """AD-206: The refusal of an unclaimed extension names the extensions that select a parser.

        The body parses as JSON and the file name is its only defect, so an
        adapter that guessed a parser would either succeed or fail with that
        parser's own complaint; neither names the extensions.
        """
        from sage.source_adapters.base import SourceReadError
        from sage.source_adapters.structured_data_adapter import StructuredDataAdapter

        with pytest.raises(SourceReadError) as caught:
            await self._project(tmp_path, "data.txt", b'{"a": 1}')

        for extension in StructuredDataAdapter.EXTENSIONS:
            assert extension in str(caught.value), extension

    async def test_ad_201_yaml_is_read_without_constructing_objects(self, tmp_path):
        """AD-201: A YAML tag naming a Python object is refused, not constructed."""
        from sage.source_adapters.base import SourceReadError

        marker = tmp_path / "constructed"
        source = f'!!python/object/apply:os.system ["touch {marker}"]\n'

        with pytest.raises(SourceReadError):
            await self._project(tmp_path, "unsafe.yaml", source)

        assert not marker.exists()

    @pytest.mark.parametrize(
        ("data", "title"),
        [
            ({"title": "Named by title", "name": "Not this"}, "Named by title"),
            ({"name": "Named by name"}, "Named by name"),
            ({"info": {"title": "Named by info"}}, "Named by info"),
            ([{"title": "Inside a list"}], "fallback"),
            ({"title": 5}, "fallback"),
            ({"title": "  "}, "fallback"),
        ],
        ids=["title", "name", "info-title", "root-array", "non-string", "blank"],
    )
    async def test_ad_202_title_comes_from_the_data_or_the_filename(self, tmp_path, data, title):
        """AD-202: The title is a top-level title, name or info.title, else the stem."""
        import json

        _, result = await self._project(tmp_path, "fallback.json", json.dumps(data))

        assert result.title == title

    async def test_ad_203_an_adr_filename_contributes_its_id(self, tmp_path):
        """AD-203: The ADR filename convention applies as it does to other adapters."""
        _, result = await self._project(tmp_path, "cas-adr-012_example.json", "{}")

        assert result.metadata["adapter_tier3_metadata"] == {"adr_id": "012"}
        assert "source_modified_at" in result.metadata

    async def test_ad_204_structured_data_is_a_registered_text_source(self):
        """AD-204: The adapter is registered, and its type is not a binary container."""
        from sage.mcp_init import build_source_adapter_registry
        from sage.models.enums import BINARY_CONTAINER_SOURCE_TYPES, SourceType
        from sage.source_adapters.structured_data_adapter import StructuredDataAdapter

        registry = build_source_adapter_registry()

        assert isinstance(registry[SourceType.STRUCTURED_DATA], StructuredDataAdapter)
        assert SourceType.STRUCTURED_DATA not in BINARY_CONTAINER_SOURCE_TYPES

    async def test_ad_205_records_are_not_divided_across_passages(
        self, tmp_path, ingestion_service
    ):
        """AD-205: A record set longer than the embedder bound divides between records.

        The bound admits a few records but not the whole set, so the section is
        divided; each record's id and note share one passage, and the passages
        join back to the projection exactly.
        """
        import json

        from sage.adapters.stubs import StubEmbeddingProvider
        from sage.services.passage_split import join_passages

        data = _ledger()
        _, result = await self._project(tmp_path, "ledger.json", json.dumps(data))
        record_bytes = len(result.text.encode("utf-8")) // len(data["entries"])
        ingestion_service._embedding = StubEmbeddingProvider(max_input_tokens=record_bytes * 3)

        chunks = ingestion_service._chunk_projection("doc_ledger", result)

        assert len(chunks) > 1
        for record in data["entries"]:
            holding = [chunk for chunk in chunks if record["id"] in chunk.content]
            assert len(holding) == 1, (record["id"], [c.chunk_index for c in holding])
            # The id opens the record and the note closes it but for one field, so
            # a cut inside the record leaves them in different passages.
            assert record["note"] in holding[0].content, record["id"]
        # The bound, not a default, sets how many records a passage packs.
        assert (
            max(
                sum(record["id"] in chunk.content for record in data["entries"]) for chunk in chunks
            )
            <= 3
        )
        assert join_passages(chunks) == result.text

    @pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
    async def test_ad_221_xml_records_are_not_divided_across_passages(
        self, tmp_path, ingestion_service, ending
    ):
        """AD-221: An XML record set divides between records whatever its line endings.

        Each record spans several lines and the inserted blank lines take the
        file's own terminator, so a splitter that sees a blank line only as two
        consecutive line feeds packs lines of the next record into a passage.
        LF is the control.
        """
        from sage.adapters.stubs import StubEmbeddingProvider
        from sage.services.passage_split import embedding_input, join_passages

        entries = _ledger()["entries"]
        lines = ["<ledger>"]
        for entry in entries:
            lines.append(f'  <entry id="{entry["id"]}">')
            lines.extend(f"    <{key}>{entry[key]}</{key}>" for key in ("title", "status", "note"))
            lines.append("  </entry>")
        lines.append("</ledger>")
        source = ending.join(lines) + ending
        _, result = await self._project(tmp_path, "ledger.xml", source.encode("utf-8"))
        assert result.text.count(ending * 2) == len(entries) - 1
        record_bytes = len(result.text.encode("utf-8")) // len(entries)
        # Three and a half records: packing lines alone would carry half of the
        # fourth record into a passage.
        bound = record_bytes * 3 + record_bytes // 2
        ingestion_service._embedding = StubEmbeddingProvider(max_input_tokens=bound)

        chunks = ingestion_service._chunk_projection("doc_xml_ledger", result)

        assert len(chunks) > 1
        counted = ingestion_service._embedding.count_tokens
        assert all(counted(embedding_input(c.heading_path, c.content)) <= bound for c in chunks)
        for entry in entries:
            opening = f'<entry id="{entry["id"]}">'
            holding = [chunk for chunk in chunks if opening in chunk.content]
            assert len(holding) == 1, (entry["id"], [c.chunk_index for c in holding])
            # A cut inside the record leaves its closing tag in the next passage.
            record = holding[0].content[holding[0].content.index(opening) :]
            assert entry["note"] in record and "</entry>" in record, entry["id"]
        assert not any(chunk.content.startswith("\n") for chunk in chunks)
        assert join_passages(chunks) == result.text

    async def test_ad_208_xml_keeps_its_text_and_separates_repeated_records(self, tmp_path):
        """AD-208: A scan report keeps every byte and puts each port in its own paragraph."""
        source = _scan_report()
        _, result = await self._project(tmp_path, "scan.xml", source)

        assert result.headings == []
        assert _without_added_blank_lines(result.text, source) == source
        units = result.text.split("\n\n")
        for octet in (11, 12, 13):
            address = f'addr="192.168.4.{octet}"'
            assert sum(address in unit for unit in units) == 1, address
            for port in (22, 80, 443):
                portid = f'portid="{port + octet}"'
                holding = [unit for unit in units if portid in unit]
                assert len(holding) == 1, portid
                assert holding[0].count("<port ") == 1, portid
                assert 'state="open"' in holding[0]
        for kept in (
            '<?xml version="1.0" encoding="UTF-8"?>',
            "<!DOCTYPE nmaprun>",
            '<?xml-stylesheet href="file:///usr/share/nmap/nmap.xsl" type="text/xsl"?>',
            "<!-- Scan initiated as: nmap -oX scan.xml 192.168.4.0/24 -->",
        ):
            assert kept in result.text, kept

    async def test_ad_209_document_style_xml_projects_as_its_source(self, tmp_path):
        """AD-209: Mixed-content paragraphs gain no insertions; the title is the <title> child."""
        source = (
            "<article>\n"
            "  <title>Field Notes</title>\n"
            "  <body>Opening text before any paragraph.\n"
            "    <p>The first <em>paragraph</em> runs on.\n"
            "      <em>Still</em> the first.\n"
            "    </p>\n"
            "    <p>The second <em>one</em>.</p>\n"
            "    Text between paragraphs.\n"
            "    <p>A third, with <b>bold</b>\n"
            "      <b>and more</b> text.</p>\n"
            "  </body>\n"
            "</article>\n"
        )
        _, result = await self._project(tmp_path, "notes.xml", source)

        assert result.text == source
        assert result.headings == []
        assert result.title == "Field Notes"

    async def test_ad_210_only_line_leading_repeats_in_element_only_content_are_separated(
        self, tmp_path
    ):
        """AD-210: Blank lines go only above line-leading repeats inside element-only parents."""
        source = (
            "<root>\n"
            '  <address a="1"/>\n'
            "  <ports/>\n"
            '  <item n="1"/>\n'
            "  <!-- the second item -->\n"
            '  <item n="2"/>\n'
            '  <item n="3"/><item n="4"/>\n'
            "  <para>Mixed\n"
            "    <em>one</em>\n"
            "    <em>two</em>\n"
            "  </para>\n"
            "  <rec>\n"
            "    <x/>\n"
            "  </rec><rec>\n"
            "    <x/>\n"
            "  </rec>\n"
            "</root>\n"
        )
        expected = source.replace(
            "  <!-- the second item -->", "\n  <!-- the second item -->"
        ).replace('  <item n="3"/>', '\n  <item n="3"/>')

        _, result = await self._project(tmp_path, "rule.xml", source)
        _, crlf = await self._project(
            tmp_path, "rule_crlf.xml", source.replace("\n", "\r\n").encode("utf-8")
        )

        _, cr = await self._project(
            tmp_path, "rule_cr.xml", source.replace("\n", "\r").encode("utf-8")
        )

        assert result.text == expected
        assert crlf.text == expected.replace("\n", "\r\n")
        assert cr.text == expected.replace("\n", "\r")

    async def test_ad_210_a_lone_carriage_return_in_content_does_not_shift_records(self, tmp_path):
        """AD-210: Lines are counted as the parser counts them, a lone CR included.

        The parser ends a line at a lone carriage return as well as at a line
        feed, so a text node or attribute carrying one, in an otherwise
        LF-terminated file, must not move the blank lines onto the wrong records.
        """
        source = (
            "<root>\n"
            "  <note>first\rsecond</note>\n"
            '  <item n="1" memo="a\rb"/>\n'
            '  <item n="2"/>\n'
            '  <item n="3"/>\n'
            '  <item n="4"/>\n'
            "</root>\n"
        )
        _, result = await self._project(tmp_path, "cr_in_text.xml", source.encode("utf-8"))

        expected = source
        for n in ("2", "3", "4"):
            expected = expected.replace(f'  <item n="{n}"', f'\n  <item n="{n}"')
        assert result.text == expected

    async def test_ad_210_a_multi_line_comment_stays_with_the_record_below_it(self, tmp_path):
        """AD-210: The blank line goes above a comment block, not inside or below it."""
        source = (
            "<root>\n"
            '  <item n="1"/>\n'
            "  <!-- the second\n"
            "       item -->\n"
            '  <item n="2"/>\n'
            "</root>\n"
        )
        trailing = (
            '<root>\n  <item n="1"/> <!-- a trailing\n  comment -->\n  <item n="2"/>\n</root>\n'
        )
        _, result = await self._project(tmp_path, "block_comment.xml", source)
        _, shared = await self._project(tmp_path, "trailing_comment.xml", trailing)

        assert result.text == source.replace("  <!-- the second", "\n  <!-- the second")
        # A comment opening on a line that holds anything else is not a comment
        # block: the blank line goes directly above the element.
        assert shared.text == trailing.replace('  <item n="2"/>', '\n  <item n="2"/>')

    async def test_ad_211_entities_and_external_references_are_refused_unfetched(self, tmp_path):
        """AD-211: Entity and external-reference payloads are read errors and fetch nothing."""
        import http.server
        import threading
        import urllib.request

        from sage.source_adapters.base import SourceReadError

        hits: list[str] = []

        class Counting(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                hits.append(self.path)
                body = b'<!ENTITY leak "fetched">'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args: object) -> None:
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Counting)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        laughs = "".join(f'<!ENTITY l{i} "{("&l" + str(i - 1) + ";") * 10}">' for i in range(1, 10))
        # Each payload is refused for its own reason: a small internal entity by
        # the entity rule alone, since expat's amplification guard admits it;
        # nested entities by both; the two external references by the external
        # rule, before any fetch.
        payloads = {
            "entity.xml": '<!DOCTYPE a [<!ENTITY x "expanded">]><a>&x;</a>',
            "laughs.xml": f'<!DOCTYPE a [<!ENTITY l0 "lol">{laughs}]><a>&l9;</a>',
            "external.xml": f'<!DOCTYPE a [<!ENTITY x SYSTEM "{base}/entity">]><a>&x;</a>',
            "dtd.xml": f'<!DOCTYPE a SYSTEM "{base}/schema.dtd"><a/>',
        }
        try:
            for name, body in payloads.items():
                with pytest.raises(SourceReadError) as caught:
                    await self._project(tmp_path, name, body)
                assert str(tmp_path / name) in str(caught.value), name
            assert hits == []
            # The loopback server started above; the URL is not caller-supplied.
            with urllib.request.urlopen(f"{base}/control") as response:  # noqa: S310
                response.read()
            assert hits == ["/control"]
        finally:
            server.shutdown()
            server.server_close()

    async def test_ad_212_a_document_type_without_entities_is_accepted(self, tmp_path):
        """AD-212: An internal subset declaring no entity is accepted and kept."""
        doctype = "<!DOCTYPE a [<!ELEMENT a ANY>]>"
        _, result = await self._project(tmp_path, "typed.xml", f"{doctype}\n<a>text</a>\n")

        assert doctype in result.text

    async def test_ad_213_one_insertion_that_would_change_the_tree_is_dropped_alone(
        self, tmp_path, monkeypatch
    ):
        """AD-213: A proposed insertion inside a text node is dropped; the others stand.

        No line-leading element in element-only content sits anywhere but in
        ignorable whitespace, so the tree check is reached only by injecting an
        insertion the rule would never propose.
        """
        from sage.source_adapters import structured_data_adapter as module

        source = (
            "<root>\n"
            "  <note>first line\n"
            "second line</note>\n"
            '  <rec id="1"/>\n'
            '  <rec id="2"/>\n'
            '  <rec id="3"/>\n'
            '  <rec id="4"/>\n'
            "</root>\n"
        )
        proposed = module._xml_starts

        def with_a_bad_one(*args, **kwargs) -> set[int]:
            return proposed(*args, **kwargs) | {2}

        monkeypatch.setattr(module, "_xml_starts", with_a_bad_one)
        _, result = await self._project(tmp_path, "faulty.xml", source)

        assert "first line\nsecond line" in result.text
        assert result.text == source.replace('  <rec id="2"', '\n  <rec id="2"').replace(
            '  <rec id="3"', '\n  <rec id="3"'
        ).replace('  <rec id="4"', '\n  <rec id="4"')

    @pytest.mark.parametrize(
        ("body", "title"),
        [
            ('<doc title="From attribute"><title>Not this</title></doc>', "From attribute"),
            ("<doc><meta/><title> From child </title><title>Second</title></doc>", "From child"),
            ('<doc title=" "><title>Child after blank</title></doc>', "Child after blank"),
            ("<doc><title>  </title></doc>", "fallback"),
            ("<doc><section><title>Nested</title></section></doc>", "fallback"),
            # The file is UTF-8 whatever its declaration names, so the title is
            # not decoded a second time as Latin-1.
            ('<?xml version="1.0" encoding="ISO-8859-1"?><doc title="Café"/>', "Café"),
            ("<doc><title>The <em>Big</em>\n  Book</title></doc>", "The Big Book"),
        ],
        ids=[
            "attribute",
            "child",
            "blank-attribute",
            "blank-child",
            "nested-only",
            "declared-encoding-overridden",
            "nested-markup",
        ],
    )
    async def test_ad_214_an_xml_title_comes_from_the_root_or_the_filename(
        self, tmp_path, body, title
    ):
        """AD-214: The root's title attribute, then its first <title> child, else the stem."""
        _, result = await self._project(tmp_path, "fallback.xml", body)

        assert result.title == title

    async def test_ad_215_each_delimited_row_is_one_paragraph(self, tmp_path):
        """AD-215: A CSV projects one blank-line paragraph per row, no headings."""
        source = _csv_ledger()
        _, result = await self._project(tmp_path, "ledger.csv", source)

        assert result.headings == []
        assert result.preamble == ""
        assert result.title == "ledger"
        rows = _delimited_rows(".csv", source)
        units = [unit for unit in result.text.split("\n\n") if unit.strip()]
        assert len(units) == len(rows) == 14
        assert units[0].startswith("id,title,serial,note")
        for row in rows[1:]:
            holding = [unit for unit in units if row[0] in unit]
            assert len(holding) == 1, (row[0], holding)
            assert row[3] in holding[0]

    async def test_ad_216_a_quoted_field_spanning_lines_stays_with_its_row(self, tmp_path):
        """AD-216: Blank lines go at row starts, never between the lines of one field."""
        source = (
            "id,body,tail\n"
            "A,plain,end-a\n"
            'B,"first line\nsecond line\nthird line",end-b\n'
            "# not a comment,plain,end-h\n"
            "C,plain,end-c\n"
        )
        _, result = await self._project(tmp_path, "notes.csv", source)

        assert _delimited_rows(".csv", result.text) == _delimited_rows(".csv", source)
        assert '"first line\nsecond line\nthird line",end-b' in result.text
        units = result.text.split("\n\n")
        holding = [unit for unit in units if unit.startswith("B,")]
        assert len(holding) == 1, units
        assert "third line" in holding[0]
        # A row opening with "#" is a row: delimited text has no comments, so it
        # is separated from the rows on both sides of it.
        assert "# not a comment,plain,end-h" in units
        assert len(units) == 5

    async def test_ad_217_the_extension_selects_the_delimiter(self, tmp_path):
        """AD-217: ``.tsv`` is read tab-delimited; the same bytes as ``.csv`` are not.

        The middle row's second field is quoted around a line break. Tab-delimited,
        the quote opens the field, so the row spans two lines and takes no blank
        line inside it. Comma-delimited, the quote sits mid-field and opens
        nothing, so the break ends a row and a blank line goes above the next.
        """
        source = 'id\tnote\tend\nA\tone, two\tend-a\nB\t"three\nfour"\tend-b\nC\tfive\tend-c\n'
        _, as_tsv = await self._project(tmp_path, "data.tsv", source)
        _, as_csv = await self._project(tmp_path, "data.csv", source)

        assert _delimited_rows(".tsv", as_tsv.text) == [
            ["id", "note", "end"],
            ["A", "one, two", "end-a"],
            ["B", "three\nfour", "end-b"],
            ["C", "five", "end-c"],
        ]
        assert '"three\nfour"' in as_tsv.text
        assert len(as_tsv.text.split("\n\n")) == 4
        # No sniffing: read comma-delimited, the quote is literal and the row breaks.
        assert '"three\n\nfour"' in as_csv.text

    @pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
    async def test_ad_219_rows_are_separated_whatever_the_line_endings(self, tmp_path, ending):
        """AD-219: LF, CRLF and CR sources each gain a paragraph break above every row.

        The reader ends a line at CRLF, a lone CR or a lone LF, so a split at
        line feeds alone would disagree with it about where a CR-terminated row
        begins. The paragraph break is two consecutive line feeds in every case,
        which is what the passage splitter looks for.
        """
        source = ending.join(["id,note", "A,one", 'B,"two', 'lines"', "C,three"]) + ending
        _, result = await self._project(tmp_path, "rows.csv", source)

        assert _delimited_rows(".csv", result.text) == _delimited_rows(".csv", source)
        units = result.text.split("\n\n")
        assert [unit.lstrip("\r\n")[:2] for unit in units] == ["id", "A,", "B,", "C,"]

    @pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
    async def test_ad_220_a_blank_line_already_in_the_source_still_separates(
        self, tmp_path, ending
    ):
        """AD-220: A source's own blank line is kept, and is a paragraph break in every ending.

        Under LF the blank line is already two consecutive line feeds, so nothing
        is added above the row after it. Under CRLF it is not, so one line feed
        is added; under CR, two, since the reader takes CR LF as a single line
        end. A line holding only a space is a row, not a blank line, and is
        separated like any other row.
        """
        source = ending.join(["id,note", "A,one", "", "B,two", " ", "C,three"]) + ending
        _, result = await self._project(tmp_path, "gap.csv", source)

        assert _delimited_rows(".csv", result.text) == _delimited_rows(".csv", source)
        units = [unit.strip("\r\n") for unit in result.text.split("\n\n")]
        assert units == ["id,note", "A,one", "B,two", " ", "C,three"], units
        expected = {
            "\n": "id,note\n\nA,one\n\nB,two\n\n \n\nC,three\n",
            "\r\n": "id,note\r\n\nA,one\r\n\r\n\nB,two\r\n\n \r\n\nC,three\r\n",
            "\r": "id,note\r\n\nA,one\r\r\n\nB,two\r\n\n \r\n\nC,three\r",
        }
        assert result.text == expected[ending]

    async def test_ad_218_rows_are_not_divided_across_passages(self, tmp_path, ingestion_service):
        """AD-218: A CSV longer than the embedder bound divides between rows."""
        from sage.adapters.stubs import StubEmbeddingProvider
        from sage.services.passage_split import join_passages

        source = _csv_ledger()
        rows = _delimited_rows(".csv", source)[1:]
        _, result = await self._project(tmp_path, "ledger.csv", source)
        row_bytes = len(result.text.encode("utf-8")) // (len(rows) + 1)
        ingestion_service._embedding = StubEmbeddingProvider(max_input_tokens=row_bytes * 3)

        chunks = ingestion_service._chunk_projection("doc_csv_ledger", result)

        assert len(chunks) > 1
        for row in rows:
            holding = [chunk for chunk in chunks if row[0] in chunk.content]
            assert len(holding) == 1, (row[0], [c.chunk_index for c in holding])
            assert row[3] in holding[0].content, row[0]
        assert join_passages(chunks) == result.text

"""Revision and pooling guards for the pinned Nomic embedding snapshot."""

import re

import pytest

from sage.adapters.embedding_nomic import (
    MAX_INPUT_TOKENS,
    MODEL_REVISIONS,
    NOMIC_MODEL_NAME,
    NomicEmbeddingProvider,
)


def test_pins_are_full_commit_hashes_and_digests():
    """Every model revision is an immutable full commit hash."""
    commit = re.compile(r"[0-9a-f]{40}")
    assert MODEL_REVISIONS
    assert all(commit.fullmatch(revision) for revision in MODEL_REVISIONS.values())


@pytest.fixture(scope="module")
def provider():
    return NomicEmbeddingProvider()


def test_pooling_matches_the_pinned_snapshot(provider):
    """The pipeline is the pinned snapshot's Transformer + mean Pooling."""
    modules = list(provider._model)
    assert [type(module).__name__ for module in modules] == ["Transformer", "Pooling"]
    assert modules[1].get_config_dict()["pooling_mode"] == "mean"
    assert provider._model.max_seq_length == MAX_INPUT_TOKENS


def test_unavailable_model_revision_refuses_the_load(monkeypatch):
    """A valid repository at an absent revision must fail through the loader."""
    monkeypatch.setitem(MODEL_REVISIONS, NOMIC_MODEL_NAME, "0" * 40)
    with pytest.raises(
        RuntimeError, match=f"Failed to load embedding model '{NOMIC_MODEL_NAME}'"
    ) as error:
        NomicEmbeddingProvider()
    assert isinstance(error.value.__cause__, OSError)


def test_unpinned_model_name_refuses_before_any_hub_access(monkeypatch):
    """A model with no pin is refused without contacting the Hub."""
    import huggingface_hub

    hub_calls: list[object] = []
    monkeypatch.setattr(huggingface_hub, "hf_hub_download", lambda *a, **k: hub_calls.append(a))
    with pytest.raises(RuntimeError, match="some-org/unpinned-model.*no pinned revision"):
        NomicEmbeddingProvider(model_name="some-org/unpinned-model")
    assert hub_calls == []

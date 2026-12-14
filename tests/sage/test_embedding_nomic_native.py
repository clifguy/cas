"""The real pinned checkpoint loads with installed Transformers code."""

import os
import subprocess
import sys
from textwrap import dedent

from sage.adapters.embedding_nomic import NOMIC_MODEL_NAME, NomicEmbeddingProvider

_REVISION = "e9b6763023c676ca8431644204f50c2b100d9aab"
_SNAPSHOT_FILES = (
    "1_Pooling/config.json",
    "config.json",
    "model.safetensors",
    "tokenizer.json",
    "tokenizer_config.json",
)


def test_native_model_and_configuration_load_cleanly(monkeypatch):
    """Capture loading info from the provider's real model construction."""
    from transformers import NomicBertConfig, NomicBertModel

    monkeypatch.setenv("USE_HUB_KERNELS", "YES")
    real_load = NomicBertModel.from_pretrained
    loads = []

    def record_load(*args, **kwargs):
        model, info = real_load(*args, **kwargs, output_loading_info=True)
        loads.append((model, args[0], kwargs.get("revision"), info))
        return model

    monkeypatch.setattr(NomicBertModel, "from_pretrained", record_load)
    provider = NomicEmbeddingProvider()
    model = provider._model[0].auto_model
    assert type(model) is NomicBertModel
    assert type(model.config) is NomicBertConfig
    [(loaded, repo, revision, info)] = loads
    assert loaded is model
    assert (repo, revision) == (NOMIC_MODEL_NAME, _REVISION)
    assert not info["missing_keys"]
    assert not info["unexpected_keys"]
    assert not info["mismatched_keys"]
    assert model.device.type == "cpu"
    assert model.use_kernels is False


def test_provider_never_resolves_remote_code(monkeypatch):
    """The real Hub config advertises dynamic code. No resolution may run."""
    from transformers import dynamic_module_utils
    from transformers.models.auto.configuration_auto import AutoConfig
    from transformers.models.auto.modeling_auto import AutoModel
    from transformers.models.auto.processing_auto import AutoProcessor

    def refuse_dynamic_module(*args, **kwargs):
        raise AssertionError(f"Attempted to resolve remote code: {args!r}")

    for module in (
        dynamic_module_utils,
        sys.modules[AutoConfig.__module__],
        sys.modules[AutoModel.from_pretrained.__module__],
        sys.modules[AutoProcessor.__module__],
    ):
        monkeypatch.setattr(module, "get_class_from_dynamic_module", refuse_dynamic_module)
    # Catch downloads by the provider outside Transformers' dynamic loader, too.
    import huggingface_hub

    download = huggingface_hub.hf_hub_download

    def guarded_download(repo_id, filename, *args, **kwargs):
        assert repo_id == NOMIC_MODEL_NAME and not filename.endswith(".py"), (
            f"Attempted to download remote code: {repo_id}/{filename}"
        )
        return download(repo_id, filename, *args, **kwargs)

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", guarded_download)
    assert NomicEmbeddingProvider().dimensions == 768


def test_model_only_cache_starts_offline(tmp_path):
    """A fresh process can auto-select offline and load only the model snapshot."""
    from huggingface_hub import try_to_load_from_cache

    hub = tmp_path / "hub"
    repo = hub / f"models--{NOMIC_MODEL_NAME.replace('/', '--')}"
    snapshot = repo / "snapshots" / _REVISION
    for name in _SNAPSHOT_FILES:
        source = try_to_load_from_cache(NOMIC_MODEL_NAME, name, revision=_REVISION)
        assert isinstance(source, str), f"Pre-cache the pinned Nomic snapshot: {name}"
        path = snapshot / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(source)

    env = dict(os.environ, HF_HOME=str(tmp_path), HF_HUB_CACHE=str(hub))
    for var in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "HF_MODULES_CACHE"):
        env.pop(var, None)
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            dedent("""
                import os
                import sys

                from sage.adapters.hub_cache import prefer_offline_when_pinned_models_cached
                from sage.config import SageCoreConfig, StackAbstractionConfig

                stack = SageCoreConfig(abstraction=StackAbstractionConfig(provider="stub"))
                assert "HF_HUB_OFFLINE" not in os.environ
                assert prefer_offline_when_pinned_models_cached(stack), (
                    "the model-only snapshot did not qualify for offline startup"
                )
                assert os.environ["HF_HUB_OFFLINE"] == "1"
                from huggingface_hub.constants import HF_HUB_OFFLINE
                assert HF_HUB_OFFLINE

                from sage.adapters.embedding_nomic import NomicEmbeddingProvider
                provider = NomicEmbeddingProvider()
                assert provider.dimensions == 768
                assert not any(name.startswith("transformers_modules.") for name in sys.modules)
                """),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    output = child.stdout + child.stderr
    assert child.returncode == 0, output
    # Transformers deduplicates warnings per process. Inspect a fresh load.
    assert "get_extended_attention_mask" not in output
    assert "All keys matched successfully" not in output

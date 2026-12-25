"""Tests for vault discovery and lifespan integration.

Covers:
  - sage.vault_discovery.discover_vault_configs
  - sage.app.create_app(vault_root=...) lifespan behavior

The lifespan tests monkeypatch ``sage.app._initialize_vault`` with a
recorder so the tests do not pull in heavy provider initialization
(NomicEmbeddingProvider, Qwen3, LanceDB). The contract under test is
discovery → load → initialize, not the per-vault service construction.
"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from fastapi import FastAPI

from sage.app import create_app

# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------


def _config_for(root: Path, vault_id: str, base_config: dict) -> dict:
    config = copy.deepcopy(base_config)
    config["vault"].update(
        id=vault_id,
        name=vault_id.replace("_", " ").title(),
        storage_root=str(root / vault_id / "sources"),
        brain_root=str(root / vault_id / "brain"),
    )
    return config


@pytest.fixture
def vault_root(tmp_path) -> Path:
    """Empty vault root directory."""
    root = tmp_path / "vault_root"
    root.mkdir()
    return root


# ---------------------------------------------------------------------------
# Surface 1: discover_vault_configs
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Surface 2: lifespan integration
# ---------------------------------------------------------------------------


class _FakeGraphStore:
    async def close(self) -> None:  # pragma: no cover - trivial
        pass


class _FakeIngestionService:
    """Stub abstraction-queue hooks the FastAPI lifespan calls."""

    async def recover_incomplete_documents(self) -> int:
        return 0

    async def stop_worker(self, *, restamp: bool = True) -> None:
        pass


class _FakeServices:
    """Stand-in for SAGEServices in lifespan tests."""

    def __init__(self, vault_id: str) -> None:
        self.vault_id = vault_id
        self.graph_store = _FakeGraphStore()
        self.ingestion_service = _FakeIngestionService()
        self.streamed_runs = set()

    def close_timing(self) -> None:
        # SAGEServices.close_timing stops the timing flusher and releases the
        # timing.log handle on teardown; the fake owns neither, so it no-ops.
        pass

    async def close_storage(self) -> None:
        # Every teardown path calls services.close_storage(); the fake
        # mirrors the real contract (graph store closed, no storage handle).
        await self.graph_store.close()


def _patch_initialize_vault(monkeypatch, *, fail_for: set[str] | None = None):
    """Replace sage.app._initialize_vault with a recorder.

    Returns the call-record list. If a config's vault.id is in
    ``fail_for``, the fake raises RuntimeError to simulate init failure.
    """
    calls: list[str] = []
    fail_for = fail_for or set()

    async def fake_init(app: FastAPI, config, **kwargs) -> None:
        vault_id = config.vault.id
        calls.append(vault_id)
        if vault_id in fail_for:
            raise RuntimeError(f"simulated init failure for {vault_id}")
        app.state.vault_registry[vault_id] = _FakeServices(vault_id)

    monkeypatch.setattr("sage.app._initialize_vault", fake_init)
    return calls


async def test_lifespan_populates_registry_from_discovered_vaults(
    vault_root, minimal_vault_config_dict, monkeypatch, declare_vault
):
    """#8: With vault_root set, the lifespan discovers and initializes each vault."""
    await declare_vault(_config_for(vault_root, "vault_a", minimal_vault_config_dict))
    await declare_vault(_config_for(vault_root, "vault_b", minimal_vault_config_dict))
    calls = _patch_initialize_vault(monkeypatch)

    app = create_app(vault_root=vault_root)
    async with app.router.lifespan_context(app):
        assert set(app.state.vault_registry.keys()) == {"vault_a", "vault_b"}

    assert set(calls) == {"vault_a", "vault_b"}


async def test_lifespan_publishes_and_clears_vault_root(
    vault_root, minimal_vault_config_dict, monkeypatch, declare_vault
):
    """The FastAPI lifespan publishes the resolved root to mcp_init so the
    config write paths honor it, and clears it on teardown.

    Trap (anti-coincidental): without ``set_vault_root(vault_root)`` after
    ``set_stack_config``, ``get_vault_root()`` stays None inside the lifespan;
    without the teardown clear, it stays set after exit.
    """
    from sage import mcp_init

    await declare_vault(_config_for(vault_root, "vault_a", minimal_vault_config_dict))
    _patch_initialize_vault(monkeypatch)
    monkeypatch.setattr("sage.mcp_init._vault_root", None)

    app = create_app(vault_root=vault_root)
    assert mcp_init.get_vault_root() is None
    async with app.router.lifespan_context(app):
        assert mcp_init.get_vault_root() == vault_root
    assert mcp_init.get_vault_root() is None


async def test_lifespan_with_empty_vault_root_starts_clean(vault_root, monkeypatch):
    """#9: Empty discovery yields an empty registry; app still starts."""
    calls = _patch_initialize_vault(monkeypatch)

    app = create_app(vault_root=vault_root)
    async with app.router.lifespan_context(app):
        assert app.state.vault_registry == {}

    assert calls == []


async def test_lifespan_isolates_malformed_vault_config(
    vault_root, minimal_vault_config_dict, monkeypatch, caplog, declare_vault
):
    """#10: An invalid stored configuration is logged and skipped; healthy vaults load."""
    await declare_vault(_config_for(vault_root, "good_vault", minimal_vault_config_dict))
    from sage.mcp_init import get_stack_config, resolve_stack_storage_provisioner

    provisioner = resolve_stack_storage_provisioner(get_stack_config())
    await declare_vault(_config_for(vault_root, "broken_vault", minimal_vault_config_dict))
    read_config = provisioner.read_vault_config

    async def invalid_config(vault_id, *, include_definitions=False):
        assert include_definitions
        if vault_id == "broken_vault":
            return {"vault": {"id": vault_id}}, 1, []
        return await read_config(vault_id, include_definitions=True)

    monkeypatch.setattr(provisioner, "read_vault_config", invalid_config)
    monkeypatch.setattr("sage.mcp_init.resolve_stack_storage_provisioner", lambda _: provisioner)
    calls = _patch_initialize_vault(monkeypatch)

    app = create_app(vault_root=vault_root)
    with caplog.at_level("ERROR"):
        async with app.router.lifespan_context(app):
            assert "good_vault" in app.state.vault_registry
            assert "broken_vault" not in app.state.vault_registry

    assert "good_vault" in calls
    assert "broken_vault" not in calls
    assert any("broken_vault" in r.message or "broken" in r.message.lower() for r in caplog.records)


async def test_lifespan_isolates_failed_service_init(
    vault_root, minimal_vault_config_dict, monkeypatch, caplog, declare_vault
):
    """#11: A vault whose initialization raises is logged and skipped; healthy vaults load."""
    await declare_vault(_config_for(vault_root, "good_vault", minimal_vault_config_dict))
    await declare_vault(_config_for(vault_root, "broken_vault", minimal_vault_config_dict))
    calls = _patch_initialize_vault(monkeypatch, fail_for={"broken_vault"})

    app = create_app(vault_root=vault_root)
    with caplog.at_level("ERROR"):
        async with app.router.lifespan_context(app):
            assert "good_vault" in app.state.vault_registry
            assert "broken_vault" not in app.state.vault_registry

    assert "good_vault" in calls
    assert "broken_vault" in calls  # init was attempted
    assert any("broken_vault" in r.message for r in caplog.records)


async def test_create_app_with_in_memory_config_still_works(minimal_config, monkeypatch):
    """#12: Single in-memory config injection (test path) is preserved."""
    _patch_initialize_vault(monkeypatch)

    app = create_app(config=minimal_config)
    async with app.router.lifespan_context(app):
        assert minimal_config.vault.id in app.state.vault_registry


async def test_lifespan_forwards_declaration_provenance_to_initialize_services(
    vault_root, minimal_vault_config_dict, monkeypatch, declare_vault
):
    """Discovery marks each vault as declared so a later reload reads its declaration."""
    await declare_vault(_config_for(vault_root, "vault_a", minimal_vault_config_dict))
    await declare_vault(_config_for(vault_root, "vault_b", minimal_vault_config_dict))

    captured: dict[str, dict] = {}

    async def recording_init(app: FastAPI, config, **kwargs) -> None:
        captured[config.vault.id] = kwargs
        app.state.vault_registry[config.vault.id] = _FakeServices(config.vault.id)

    monkeypatch.setattr("sage.app._initialize_vault", recording_init)

    app = create_app(vault_root=vault_root)
    async with app.router.lifespan_context(app):
        pass

    assert captured["vault_a"]["generation"] == 1
    assert captured["vault_b"]["generation"] == 1


async def test_lifespan_in_memory_config_is_not_declared(minimal_config, monkeypatch):
    """A supplied config stays in memory on reload."""
    captured: dict[str, dict] = {}

    async def recording_init(app: FastAPI, config, **kwargs) -> None:
        captured[config.vault.id] = kwargs
        app.state.vault_registry[config.vault.id] = _FakeServices(config.vault.id)

    monkeypatch.setattr("sage.app._initialize_vault", recording_init)

    app = create_app(config=minimal_config)
    async with app.router.lifespan_context(app):
        pass

    assert captured[minimal_config.vault.id].get("generation") is None


async def test_create_app_with_in_memory_configs_list_still_works(
    minimal_vault_config_dict, monkeypatch, tmp_path
):
    """#13: List-of-configs in-memory injection (test path) is preserved."""
    from sage.config import VaultConfig

    cfg1_dict = copy.deepcopy(minimal_vault_config_dict)
    cfg1_dict["vault"]["id"] = "vault_one"
    cfg1_dict["vault"]["brain_root"] = str(tmp_path / "one_brain")
    cfg1_dict["vault"]["storage_root"] = str(tmp_path / "one_src")
    cfg2_dict = copy.deepcopy(minimal_vault_config_dict)
    cfg2_dict["vault"]["id"] = "vault_two"
    cfg2_dict["vault"]["brain_root"] = str(tmp_path / "two_brain")
    cfg2_dict["vault"]["storage_root"] = str(tmp_path / "two_src")
    cfg1 = VaultConfig.model_validate(cfg1_dict)
    cfg2 = VaultConfig.model_validate(cfg2_dict)

    _patch_initialize_vault(monkeypatch)

    app = create_app(configs=[cfg1, cfg2])
    async with app.router.lifespan_context(app):
        assert set(app.state.vault_registry.keys()) == {"vault_one", "vault_two"}


async def test_reload_rereads_an_edited_declaration_under_the_bound_root(
    vault_root,
    minimal_vault_config_dict,
    monkeypatch,
    declare_vault,
):
    """Reload picks up a row changed by another process and preserves the adapter factory."""
    from sage.adapters.stubs import StubContentStore
    from sage.config import VaultConfig
    from sage.mcp_init import get_stack_config, resolve_stack_storage_provisioner
    from sage.mcp_server import get_vault_config, reload_vault

    monkeypatch.setenv("SAGE_TEST_STUB_PROVIDERS", "1")
    vault_id = "reload_vault"
    config = _config_for(vault_root, vault_id, minimal_vault_config_dict)
    await declare_vault(config)
    provisioner = resolve_stack_storage_provisioner(get_stack_config())
    app = create_app(vault_root=vault_root, content_store_factory=lambda _root: StubContentStore())

    async with app.router.lifespan_context(app):
        old = app.state.vault_registry[vault_id]
        assert isinstance(old.content_store, StubContentStore)
        assert old.content_store_factory is not None
        sentinel_name = "Reload Sentinel"
        config["vault"]["name"] = sentinel_name
        updated = await provisioner.update_vault_config(
            vault_id, VaultConfig.model_validate(config), 1
        )
        assert updated[:2] == (True, 2)
        assert (await get_vault_config(vault_id))["vault"]["name"] != sentinel_name
        result = await reload_vault(vault_id)
        assert result.get("reloaded") is True, result
        assert (await get_vault_config(vault_id))["vault"]["name"] == sentinel_name
        rebuilt = app.state.vault_registry[vault_id]
        assert isinstance(rebuilt.content_store, StubContentStore)
        assert rebuilt.content_store_factory is not None


async def test_load_vault_config_by_id_returns_none_without_a_declaration(
    vault_root, minimal_vault_config_dict, declare_vault
):
    from sage.vault_management import load_vault_config_by_id

    vault_id = "test_vault"
    assert await load_vault_config_by_id(vault_id) is None
    expected = _config_for(vault_root, vault_id, minimal_vault_config_dict)
    await declare_vault(expected)
    loaded = await load_vault_config_by_id(vault_id)
    assert loaded.vault.id == expected["vault"]["id"]
    assert loaded.vault.name == expected["vault"]["name"]

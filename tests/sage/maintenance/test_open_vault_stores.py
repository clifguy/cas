"""Vault configuration resolution for the out-of-band purge tooling."""

from types import SimpleNamespace

import pytest

from sage.maintenance._internal import open_vault_stores


class _StubSink:
    async def append(self, record):  # pragma: no cover - never appended here
        raise AssertionError("resolution must not append audit records")


class _ProvisionerDouble:
    def __init__(self, config, *, vault_id="test_vault"):
        self.config = config
        self.vault_id = vault_id
        self.read_ids = []
        self.sink = _StubSink()
        self.opened: list[str] = []
        self.handle = SimpleNamespace(graph_store=object(), content_store=object())

    async def read_vault_config(self, vault_id):
        self.read_ids.append(vault_id)
        if vault_id == self.vault_id and self.config is not None:
            return self.config, 1
        return None

    def purge_audit_sink(self, vault_id):
        return self.sink

    async def open_vault_storage(self, vault_id, brain_root, *, need_graph, need_content):
        self.opened.append(vault_id)
        assert need_graph and need_content
        return self.handle


async def test_resolves_under_filesystem_binding(minimal_vault_config_dict):
    """Read the stored row and return the provisioner's graph, content and audit interfaces."""
    provisioner = _ProvisionerDouble(minimal_vault_config_dict)

    opened = await open_vault_stores("test_vault", provisioner=provisioner)

    assert opened is not None
    graph, content, audit, handle = opened
    assert graph is provisioner.handle.graph_store
    assert content is provisioner.handle.content_store
    assert audit is provisioner.sink
    assert handle is provisioner.handle
    assert provisioner.opened == ["test_vault"]


async def test_malformed_sibling_vault_cannot_break_resolution(
    minimal_vault_config_dict, monkeypatch
):
    """Only the named vault's row may be read."""
    provisioner = _ProvisionerDouble(minimal_vault_config_dict)
    read = provisioner.read_vault_config

    async def guarded(vault_id):
        assert vault_id != "broken", "attempted to read the sibling vault"
        return await read(vault_id)

    monkeypatch.setattr(provisioner, "read_vault_config", guarded)
    assert await open_vault_stores("test_vault", provisioner=provisioner) is not None
    assert provisioner.read_ids == ["test_vault"]


async def test_returns_none_when_no_discovered_vault_matches(minimal_vault_config_dict):
    """No row returns None and never opens storage."""
    provisioner = _ProvisionerDouble(minimal_vault_config_dict)

    assert await open_vault_stores("missing", provisioner=provisioner) is None
    assert provisioner.opened == []


async def test_default_path_resolves_from_the_stack_singleton(
    monkeypatch, minimal_vault_config_dict
):
    """The default local CLI path reads the stack config and resolves its provisioner."""
    provisioner = _ProvisionerDouble(minimal_vault_config_dict)
    sentinel_cfg = object()
    monkeypatch.setattr("sage.mcp_init.load_stack_config_or_default", lambda: sentinel_cfg)
    monkeypatch.setattr(
        "sage.mcp_init.resolve_stack_storage_provisioner",
        lambda cfg: provisioner if cfg is sentinel_cfg else pytest.fail("wrong stack config"),
    )

    opened = await open_vault_stores("test_vault")

    assert opened is not None
    assert opened[2] is provisioner.sink

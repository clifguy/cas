"""Stand-alone vault scripts must use configured storage throughout."""

import ast
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sage import mcp_init

SCRIPTS = (
    "audit_abstraction_cardinals",
    "audit_abstraction_glosses",
    "audit_abstraction_type_openers",
    "audit_abstraction_truncation",
    "benchmark_abstraction",
    "failure_metrics",
    "probe_catalog_index_latency",
    "probe_semantic_tier3_latency",
    "probe_tag_filter_latency",
    "reabstract_deferred",
    "reindex_chunks_with_heading_context",
    "repair_abstraction_glosses",
    "repair_abstraction_type_openers",
)


class StorageReached(Exception):
    pass


@pytest.fixture
def addresses(monkeypatch, minimal_vault_config_dict):
    selected = []

    class Provisioner:
        async def read_vault_config(self, vault_id):
            return minimal_vault_config_dict, 1

        async def open_vault_storage(self, *args, **kwargs):
            raise StorageReached

    def resolve(stack):
        pg = stack.postgres
        selected.append((pg.host, pg.port, pg.database))
        return Provisioner()

    monkeypatch.setattr(mcp_init, "_stack_config", None)
    monkeypatch.setattr(mcp_init, "resolve_stack_storage_provisioner", resolve)
    return selected


@pytest.mark.parametrize("script", SCRIPTS)
async def test_script_opens_storage_on_the_configured_stack(
    script, tmp_path, monkeypatch, addresses
):
    stack = tmp_path / "stack.yaml"
    stack.write_text(
        "postgres:\n  host: 127.0.0.1\n  port: 56879\n  database: scratch\n"
        "abstraction:\n  provider: stub\n  model: example/model\n"
    )
    monkeypatch.setenv("SAGE_CONFIG_PATH", str(stack))
    module = import_module(f"scripts.{script}")
    vault_id = "test_vault"
    args = SimpleNamespace(vault_id=vault_id)
    if script == "audit_abstraction_type_openers":
        args.lifecycle = args.manifest = None
    elif script == "audit_abstraction_truncation":
        monkeypatch.setattr(module, "_load_tokenizer", Mock(return_value=object()))
    elif script == "benchmark_abstraction":
        args.output_dir = tmp_path / "bench"
    elif script == "failure_metrics":
        args.window, args.span_days, args.history_ref = ("base", "tip"), 1, "x"
        monkeypatch.setattr(module, "SubprocessGitRepo", Mock())
        monkeypatch.setattr(module, "build_window", Mock(return_value=object()))
    elif script.startswith("repair_"):
        args.apply, args.lifecycle = False, "active"
    with pytest.raises(StorageReached):
        if script.startswith("probe_"):
            await module._run_probes("x", 1)
        elif script == "audit_abstraction_truncation":
            await module.run(vault_id, window=None, manifest=None, lifecycle=None)
        elif script == "reabstract_deferred":
            await module.run(
                vault_id, include_all_statuses=False, include_pdf=False, poll_interval=0
            )
        elif script == "reindex_chunks_with_heading_context":
            await module.reindex_vault(vault_id, execute=False, batch_size=1)
        else:
            await module.run(args)
    assert len(addresses) >= 2
    assert set(addresses) == {("127.0.0.1", 56879, "scratch")}


def test_every_script_that_opens_vault_services_binds_the_stack():
    root = Path(__file__).resolve().parents[2]
    callers, missing = set(), []
    for path in sorted((root / "scripts").rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        names = {
            node.func.attr
            if isinstance(node.func, ast.Attribute)
            else getattr(node.func, "id", None)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
        }
        if "initialize_services" in names:
            relative = str(path.relative_to(root))
            callers.add(relative)
            if "bind_process_stack_config" not in names:
                missing.append(relative)
    expected = (*SCRIPTS, "backfill_references_mentions", "reproject_active_documents")
    assert {f"scripts/{name}.py" for name in expected} <= callers
    assert not missing, "Unbound scripts: " + ", ".join(missing)


async def test_script_with_a_missing_stack_file_opens_nothing(tmp_path, monkeypatch, addresses):
    from scripts import audit_abstraction_glosses

    monkeypatch.setenv("SAGE_CONFIG_PATH", str(tmp_path / "missing.yaml"))
    with pytest.raises(FileNotFoundError):
        await audit_abstraction_glosses.run(SimpleNamespace(vault_id="test_vault"))
    assert addresses == []
    assert mcp_init._stack_config is None

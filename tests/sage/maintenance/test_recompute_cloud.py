"""Cloud command validation, routing and cleanup with synthetic bindings."""

import pytest

from sage.maintenance import cloud_job
from tests.sage.maintenance import test_reabstract_cloud as helpers


def configure(monkeypatch, **values):
    from sage.maintenance import recompute_cloud as entry

    monkeypatch.setattr(helpers, "rc", entry)
    monkeypatch.setenv("SAGE_MAINTENANCE_COMMAND", "recompute")
    monkeypatch.setenv("ABSTRACTION_MODEL", "test")
    for name, value in {
        "VAULT_ID": "example",
        "CONFIRM": "example",
        "APPLY": "",
        "REASON": "",
        "TYPES": "pdf,docx before=2026-12-24",
        "LIMIT": "7",
        **values,
    }.items():
        monkeypatch.setenv("SAGE_RECOMPUTE_" + name, value)
    return entry, helpers._patch_resolution(monkeypatch)


@pytest.mark.parametrize(
    "bad",
    [
        {"VAULT_ID": ""},
        {"CONFIRM": "wrong"},
        {"REASON": "x" * 513},
        {"TYPES": "pdf,zip"},
        {"TYPES": ""},
        {"TYPES": "pdf before=bad"},
        {"TYPES": "pdf before= "},
        {"APPLY": "true", "REASON": ""},
        {"LIMIT": "0"},
    ],
)
def test_refused_before_open(monkeypatch, bad):
    entry, fakes = configure(monkeypatch, **bad)
    assert entry.main() == 2 and not fakes.opened


@pytest.mark.parametrize("apply,fail", [(False, False), (True, False), (True, True)])
def test_mapping_and_cleanup(monkeypatch, apply, fail):
    entry, fakes = configure(monkeypatch, APPLY=str(apply), REASON="  checked  ")
    calls = []

    async def capture(**kwargs):
        calls.append(kwargs)
        if fail:
            raise RuntimeError("failure")
        return 1

    monkeypatch.setattr(entry, "recompute_bulk", capture)
    if fail:
        with pytest.raises(RuntimeError, match="failure"):
            cloud_job.main()
    else:
        assert cloud_job.main() == 1
    assert fakes.opened == ["example"] and helpers._torn_down(fakes)
    assert calls[0]["apply"] is apply and calls[0]["reason"] == "checked"
    assert calls[0]["source_types"] == {"pdf", "docx"}
    assert str(calls[0]["read_before"]) == "2026-12-24" and calls[0]["limit"] == 7
    assert calls[0]["counter"].calls == 0


async def test_local_preview_uses_no_model(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from sage.adapters.stubs import StubAbstractionProvider, StubEmbeddingProvider
    from scripts import recompute_documents as script

    args = SimpleNamespace(
        vault_id="test",
        execute=False,
        source_type=["pdf"],
        limit=None,
        read_before=None,
        reason=None,
    )
    monkeypatch.setattr(script, "bind_process_stack_config", lambda: object())
    monkeypatch.setattr(script, "load_vault_config_by_id", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        script, "resolve_stack_abstraction_provider", lambda *a: pytest.fail("model")
    )

    async def init(config, *, embedding_provider, abstraction_provider):
        assert isinstance(embedding_provider, StubEmbeddingProvider)
        assert isinstance(abstraction_provider.provider, StubAbstractionProvider)
        return SimpleNamespace(graph_store=None, ingestion_service=None)

    monkeypatch.setattr(script, "initialize_services", init)
    monkeypatch.setattr(script, "close_vault_services", AsyncMock())
    monkeypatch.setattr(script, "recompute_bulk", AsyncMock(return_value=0))
    assert await script.run(args) == 0


@pytest.mark.parametrize("model", [None, "   "])
def test_missing_model_precedes_vault_lookup(monkeypatch, model):
    entry, fakes = configure(monkeypatch)
    from unittest.mock import AsyncMock

    monkeypatch.setattr(entry, "recompute_bulk", AsyncMock(return_value=0))
    if model is None:
        monkeypatch.delenv("ABSTRACTION_MODEL")
    else:
        monkeypatch.setenv("ABSTRACTION_MODEL", model)
    assert entry.main() == 2 and not fakes.opened


def test_provider_calls_reach_the_counter(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    entry, fakes = configure(monkeypatch)
    provider = SimpleNamespace(generate_abstract=AsyncMock(return_value="ok"))
    monkeypatch.setattr("sage.mcp_init.resolve_stack_abstraction_provider", lambda stack: provider)
    given = []

    async def init(config, *, abstraction_provider, **kwargs):
        given.append(abstraction_provider)
        return SimpleNamespace(graph_store=None, ingestion_service=None)

    monkeypatch.setattr("sage.mcp_init.initialize_services", init)
    monkeypatch.setattr("sage.mcp_init.close_vault_services", AsyncMock())

    async def work(*, counter, **kwargs):
        await given[0].generate_abstract("body", 20, None)
        return counter.calls

    monkeypatch.setattr(entry, "recompute_bulk", work)
    assert entry.main() == 1

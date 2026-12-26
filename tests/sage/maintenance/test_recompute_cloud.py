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

"""Cloud command validation, routing and cleanup with synthetic bindings."""

import pytest

from sage.maintenance import cloud_job
from tests.sage.maintenance import test_reabstract_cloud as helpers


def configure(monkeypatch, **values):
    from sage.maintenance import source_baseline_cloud as entry

    monkeypatch.setattr(helpers, "rc", entry)
    monkeypatch.setenv("SAGE_MAINTENANCE_COMMAND", "source_baseline")
    monkeypatch.delenv("ABSTRACTION_MODEL", raising=False)
    for name, value in {
        "VAULT_ID": "example",
        "CONFIRM": "example",
        "APPLY": "",
        "REASON": "",
        "ACCEPT_CHANGED": "accept-changed",
        **values,
    }.items():
        monkeypatch.setenv("SAGE_BASELINE_" + name, value)
    return entry, helpers._patch_resolution(monkeypatch)


@pytest.mark.parametrize(
    "bad",
    [
        {"VAULT_ID": ""},
        {"CONFIRM": "wrong"},
        {"REASON": "x" * 513},
        {"ACCEPT_CHANGED": "other"},
        {"REASON": ""},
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

    monkeypatch.setattr(entry, "record_baseline", capture)
    if fail:
        with pytest.raises(RuntimeError, match="failure"):
            cloud_job.main()
    else:
        assert cloud_job.main() == 1
    assert fakes.opened == ["example"] and helpers._torn_down(fakes)
    assert calls[0]["apply"] is apply and calls[0]["reason"] == "checked"
    assert calls[0]["accept_changed"]

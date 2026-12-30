"""The cloud maintenance-job dispatcher (``sage.maintenance.cloud_job``).

One generalized in-VNet job routes every out-of-band cloud maintenance
operation by the ``SAGE_MAINTENANCE_COMMAND`` override. The dispatcher only
routes — each entrypoint owns its own env contract and envelope — so these
tests pin exact command→entrypoint routing and the unknown-command refusal.
"""

import sys
from types import SimpleNamespace

from sage.maintenance.cloud_job import main


def test_routes_delete_vault_to_the_teardown_entrypoint(monkeypatch):
    calls = []
    monkeypatch.setattr("sage.maintenance.delete_vault_cloud.main", lambda: calls.append("d") or 0)
    monkeypatch.setattr(
        "sage.maintenance.purge_cloud.main",
        lambda: (_ for _ in ()).throw(AssertionError("purge must not run")),
    )
    monkeypatch.setenv("SAGE_MAINTENANCE_COMMAND", "delete_vault")

    assert main() == 0
    assert calls == ["d"]


def test_routes_each_purge_mode_to_the_purge_entrypoint(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "sage.maintenance.delete_vault_cloud.main",
        lambda: (_ for _ in ()).throw(AssertionError("delete must not run")),
    )
    monkeypatch.setattr("sage.maintenance.purge_cloud.main", lambda: calls.append("p") or 0)

    for command in ("purge_document", "purge_chain", "purge_batch"):
        monkeypatch.setenv("SAGE_MAINTENANCE_COMMAND", command)
        assert main() == 0
    assert calls == ["p", "p", "p"]


def test_unknown_or_missing_command_refuses(monkeypatch):
    monkeypatch.delenv("SAGE_MAINTENANCE_COMMAND", raising=False)
    assert main() == 2
    monkeypatch.setenv("SAGE_MAINTENANCE_COMMAND", "optimize_everything")
    assert main() == 2


def test_exit_code_passes_through(monkeypatch):
    """The dispatcher surfaces the routed entrypoint's exit code unchanged."""
    monkeypatch.setattr("sage.maintenance.purge_cloud.main", lambda: 3)
    monkeypatch.setenv("SAGE_MAINTENANCE_COMMAND", "purge_document")
    assert main() == 3


def test_routes_reabstract_to_the_bulk_reabstract_entrypoint(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "sage.maintenance.delete_vault_cloud.main",
        lambda: (_ for _ in ()).throw(AssertionError("delete must not run")),
    )
    monkeypatch.setattr(
        "sage.maintenance.purge_cloud.main",
        lambda: (_ for _ in ()).throw(AssertionError("purge must not run")),
    )
    monkeypatch.setattr("sage.maintenance.reabstract_cloud.main", lambda: calls.append("r") or 0)
    monkeypatch.setenv("SAGE_MAINTENANCE_COMMAND", "reabstract")

    assert main() == 0
    assert calls == ["r"]


def test_the_refusal_names_every_known_command(monkeypatch, capsys):
    """An operator who mistypes must be able to read the full command set back."""
    monkeypatch.setenv("SAGE_MAINTENANCE_COMMAND", "optimize_everything")

    assert main() == 2
    err = capsys.readouterr().err
    for command in (
        "delete_vault",
        "purge_document",
        "purge_chain",
        "purge_batch",
        "reabstract",
        "source_baseline",
        "recompute",
        "grant_evaluation_reader",
        "revoke_evaluation_reader",
    ):
        assert command in err


def test_routes_both_reader_commands_to_the_reader_entrypoint(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "sage.maintenance.evaluation_reader_cloud.main", lambda: calls.append("e") or 0
    )
    for command in ("grant_evaluation_reader", "revoke_evaluation_reader"):
        monkeypatch.setenv("SAGE_MAINTENANCE_COMMAND", command)
        assert main() == 0
    assert calls == ["e", "e"]


def test_cloud_job_refuses_convert_vault_as_unknown(monkeypatch, capsys):
    monkeypatch.setenv("SAGE_MAINTENANCE_COMMAND", "arbitrary_unknown")
    assert main() == 2
    unknown = capsys.readouterr().err
    reason, separator, echoed = unknown.partition("; got ")
    assert separator and echoed == "'arbitrary_unknown'.\n"

    monkeypatch.setitem(
        sys.modules, "sage.maintenance.convert_vault_cloud", SimpleNamespace(main=lambda: 7)
    )
    monkeypatch.setenv("SAGE_MAINTENANCE_COMMAND", "convert_vault")
    assert main() == 2
    assert capsys.readouterr().err == f"{reason}; got 'convert_vault'.\n"
    assert "convert_vault" not in reason

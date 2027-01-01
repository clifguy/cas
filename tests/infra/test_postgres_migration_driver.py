"""Exercise the actual deployment driver with an Azure command boundary."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]


def driver() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "migration_driver", ROOT / "deploy/postgres-migration.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Azure:
    def __init__(self) -> None:
        self.calls = []
        self.job_drift = {}
        self.image_drift = None
        self.active_job = False
        self.status = "Succeeded"
        self.copy_status = "Succeeded"
        self.execution_mode = None
        self.fence = ""
        self.revisions = '{"sage":["sage-rev"],"bff":["bff-rev"]}'
        self.outputs = {
            key: {"value": value}
            for key, value in {
                "postgresServerFqdn": "source.postgres.database.azure.com",
                "postgresDatabaseName": "sage",
                "bootstrapJobName": "bootstrap",
                "maintenanceJobName": "maintenance",
                "sageContainerAppName": "sage",
                "bffContainerAppName": "bff",
            }.items()
        }
        self.env = {
            key: value
            for key, value in {
                "PG_SOURCE_FQDN": "source.postgres.database.azure.com",
                "PG_TARGET_FQDN": "target.postgres.database.azure.com",
                "PG_MIGRATION_RUN_ID": "g17",
                "PG_SOURCE_MAJOR": "16",
                "PG_TARGET_MAJOR": "17",
                "PG_ADMIN_USER": "id-bootstrap",
                "AZURE_CLIENT_ID": "client",
                "SAGE_DB_ROLE": "id-sage",
                "BFF_DB_ROLE": "id-bff",
                "PG_DATABASE": "sage",
            }.items()
        }

    def __call__(self, *args: Any) -> Any:
        self.calls.append(args)
        prefix = args[:3]
        if prefix == ("deployment", "sub", "show"):
            return {"properties": {"outputs": self.outputs}}
        if prefix == ("deployment", "group", "show"):
            return {
                "properties": {
                    "outputs": {
                        "postgresServerFqdn": {"value": "target.postgres.database.azure.com"},
                        "postgresServerName": {"value": "target"},
                    }
                }
            }
        if prefix == ("containerapp", "job", "show"):
            migration = args[args.index("--name") + 1].startswith("job-pg-migration-")
            env = {**self.env, **(self.job_drift if migration else {})}
            return {
                "identity": {"userAssignedIdentities": {"identity-id": {}}},
                "location": "eastus",
                "properties": {
                    "environmentId": "environment-id",
                    "template": {
                        "containers": [
                            {
                                "image": self.image_drift
                                if migration and self.image_drift
                                else "registry/sage:1.0-abcdef",
                                "env": [{"name": k, "value": v} for k, v in env.items()],
                            }
                        ]
                    },
                    "configuration": {"registries": [{"server": "registry"}]},
                },
            }
        if prefix == ("containerapp", "job", "execution"):
            if args[3] == "list":
                return [{"properties": {"status": "Running"}}] if self.active_job else []
            return {
                "properties": {
                    "status": self.copy_status if self.execution_mode == "migrate" else self.status
                }
            }
        if prefix == ("containerapp", "revision", "list"):
            return [
                {"name": args[args.index("--name") + 1] + "-rev", "properties": {"active": True}}
            ]
        if prefix == ("containerapp", "job", "update"):
            self.execution_mode = args[args.index("--args") + 1]
        if prefix == ("containerapp", "job", "start"):
            assert not any(
                flag in args
                for flag in ("--args", "--command", "--env-vars", "--image", "--container-name")
            ), "execution overrides discard the deployed template"
            return {"name": "execution"}
        if prefix == ("postgres", "flexible-server", "show"):
            name = args[args.index("--name") + 1]
            return {
                "name": name,
                "version": "16" if name == "source" else "17",
                "state": "Ready",
                "backup": {
                    "backupRetentionDays": 35,
                    "geoRedundantBackup": "Disabled" if name == "source" else "Enabled",
                },
                "network": {
                    "delegatedSubnetResourceId": "/vnets/main/subnets/postgres",
                    "privateDnsZoneArmResourceId": "dns",
                },
                "location": "eastus",
            }
        if args[:2] == ("identity", "show"):
            return {"principalId": "principal"}
        if args[:2] == ("group", "show"):
            return {
                "id": "group-id",
                "tags": {
                    "casPostgresMigration": self.fence,
                    "casPostgresMigrationRevisions": self.revisions,
                },
            }
        if args[:2] == ("lock", "list"):
            return [{"level": "CanNotDelete"}]
        if args[:2] == ("tag", "update"):
            value = args[args.index("--tags") + 1]
            if value.startswith("casPostgresMigration="):
                self.fence = "" if "Delete" in args else value.split("=", 1)[1]
            else:
                self.revisions = value.split("=", 1)[1]
        return {}


def test_migrate_orders_fence_stop_copy_and_verification() -> None:
    az = Azure()
    driver().migrate(az, "prod", "group", "g17", "g17", sleep=lambda _: None)
    mutations = [
        call
        for call in az.calls
        if call[:2] == ("tag", "update")
        or call[:3]
        in [("containerapp", "revision", "deactivate"), ("containerapp", "job", "start")]
    ]
    assert [c[:3] for c in mutations] == [
        ("containerapp", "job", "start"),
        ("tag", "update", "--resource-id"),
        ("containerapp", "revision", "deactivate"),
        ("containerapp", "revision", "deactivate"),
        ("containerapp", "job", "start"),
        ("tag", "update", "--resource-id"),
    ]
    assert "casPostgresMigration=copying:g17" in mutations[1]
    assert "casPostgresMigration=verified:g17" in mutations[-1]
    assert "--env-vars" not in mutations[-2]


@pytest.mark.parametrize("failure", ["confirmation", "running_job", "copy_failed"])
def test_migration_fails_closed(failure: str | None) -> None:
    az = Azure()
    az.active_job = failure == "running_job"
    az.copy_status = "Failed" if failure == "copy_failed" else "Succeeded"
    with pytest.raises(
        ValueError,
        match={
            "confirmation": "confirmation",
            "running_job": "still active",
            "copy_failed": "job failed",
        }[failure],
    ):
        driver().migrate(
            az,
            "prod",
            "group",
            "g17",
            "wrong" if failure == "confirmation" else "g17",
            sleep=lambda _: None,
        )
    assert az.fence != "verified:g17"
    if failure == "copy_failed":
        assert az.fence == "copying:g17"
    else:
        assert not any(c[:2] == ("tag", "update") for c in az.calls)
    assert not any(c[:3] == ("containerapp", "revision", "activate") for c in az.calls)


def test_prepare_provisions_only_replacement_and_migration_job() -> None:
    az = Azure()
    driver().prepare(az, "prod", "group", "g17")
    writes = [c for c in az.calls if c[:3] == ("deployment", "group", "create")]
    assert len(writes) == 2
    assert any("infra/postgres-replacement.bicep" in c for c in writes)
    assert any("infra/modules/postgres-migration-job.bicep" in c for c in writes)
    assert not any(
        c[:2] == ("tag", "update") or c[:2] == ("containerapp", "revision") for c in az.calls
    )


@pytest.mark.parametrize(
    "state,allowed",
    [("copying:g17", True), ("verified:g17", True), ("cutover:g17", False), ("serving:g17", False)],
)
def test_rollback_only_before_cutover(state: str, allowed: bool) -> None:
    az = Azure()
    az.fence = state
    az.revisions = '{"sage":["sage-rev"],"bff":["bff-rev"]}'
    if allowed:
        driver().rollback(az, "prod", "group", "g17", "g17", sleep=lambda _: None)
        assert az.fence == ""
        assert [
            c[c.index("--revision") + 1]
            for c in az.calls
            if c[:3] == ("containerapp", "revision", "activate")
        ] == ["sage-rev", "bff-rev"]
    else:
        with pytest.raises(ValueError, match="cutover"):
            driver().rollback(az, "prod", "group", "g17", "g17", sleep=lambda _: None)
        assert not any(c[:3] == ("containerapp", "job", "start") for c in az.calls)


@pytest.mark.parametrize("state", ["copying:g17", "serving:g17"])
def test_prepare_refuses_to_reconfigure_a_fenced_migration(state: str) -> None:
    az = Azure()
    az.fence = state
    with pytest.raises(ValueError, match="fence"):
        driver().prepare(az, "prod", "group", "g17")
    assert not any(c[:3] == ("deployment", "group", "create") for c in az.calls)


def test_initial_migration_records_source_revisions_before_stopping() -> None:
    az = Azure()
    az.revisions = ""
    driver().migrate(az, "prod", "group", "g17", "g17", sleep=lambda _: None)
    import json

    assert json.loads(az.revisions) == {"sage": ["sage-rev"], "bff": ["bff-rev"]}
    record = next(
        i
        for i, c in enumerate(az.calls)
        if any(a.startswith("casPostgresMigrationRevisions=") for a in c)
    )
    stop = next(
        i for i, c in enumerate(az.calls) if c[:3] == ("containerapp", "revision", "deactivate")
    )
    assert record < stop


@pytest.mark.parametrize("drift", ["database", "image"])
def test_migration_rejects_stale_prepared_job(drift: str) -> None:
    az = Azure()
    if drift == "database":
        az.job_drift = {"PG_DATABASE": "different"}
    else:
        az.image_drift = "registry/sage:old-image"
    with pytest.raises(ValueError, match="prepared"):
        driver().migrate(az, "prod", "group", "g17", "g17", sleep=lambda _: None)
    assert not any(c[:2] == ("tag", "update") for c in az.calls)


def test_failed_permission_preflight_keeps_serving_apps_and_fence_unchanged() -> None:
    az = Azure()
    az.status = "Failed"
    with pytest.raises(ValueError, match="job failed"):
        driver().migrate(az, "prod", "group", "g17", "g17", sleep=lambda _: None)
    assert az.fence == ""
    assert not any(c[:2] == ("tag", "update") for c in az.calls)
    assert not any(c[:3] == ("containerapp", "revision", "deactivate") for c in az.calls)
    starts = [c for c in az.calls if c[:3] == ("containerapp", "job", "start")]
    assert len(starts) == 1
    updates = [c for c in az.calls if c[:3] == ("containerapp", "job", "update")]
    assert len(updates) == 1
    assert updates[0][-2:] == ("--args", "preflight")


def test_prepare_waits_for_successful_permission_preflight() -> None:
    az = Azure()
    az.status = "Failed"
    with pytest.raises(ValueError, match="job failed"):
        driver().prepare(az, "prod", "group", "g17")
    assert az.fence == ""
    assert not any(c[:3] == ("containerapp", "revision", "deactivate") for c in az.calls)


def test_migration_modes_update_then_inherit_template() -> None:
    az = Azure()
    driver().migrate(az, "prod", "group", "g17", "g17", sleep=lambda _: None)
    dispatch = [
        c
        for c in az.calls
        if c[:3] in [("containerapp", "job", "update"), ("containerapp", "job", "start")]
    ]
    assert [c[2] for c in dispatch] == ["update", "start", "update", "start"]
    for update, start, mode in (
        (dispatch[0], dispatch[1], "preflight"),
        (dispatch[2], dispatch[3], "migrate"),
    ):
        assert update == (
            "containerapp",
            "job",
            "update",
            "--resource-group",
            "group",
            "--name",
            "job-pg-migration-prod",
            "--container-name",
            "migration",
            "--args",
            mode,
        )
        assert start == (
            "containerapp",
            "job",
            "start",
            "--resource-group",
            "group",
            "--name",
            "job-pg-migration-prod",
        )


def test_failed_mode_update_never_starts_or_stops_apps() -> None:
    az = Azure()

    def fail_update(*args: Any) -> Any:
        if args[:3] == ("containerapp", "job", "update"):
            raise RuntimeError("mode update failed")
        return az(*args)

    with pytest.raises(RuntimeError, match="mode update failed"):
        driver().migrate(fail_update, "prod", "group", "g17", "g17", sleep=lambda _: None)
    assert not any(
        c[:3] in [("containerapp", "job", "start"), ("containerapp", "revision", "deactivate")]
        for c in az.calls
    )
    assert az.fence == ""


def test_every_azure_call_renews_a_stale_federated_sign_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real Azure boundary renews the sign-in before each az call.

    The driver waits on in-VNet jobs for longer than a federated sign-in's
    assertion is accepted, so the call that follows a long wait must not depend
    on the job's first sign-in. The renewal helper is a no-op until the sign-in
    is stale, which makes calling it before every az invocation cheap.
    """
    module = driver()
    calls: list[list[str]] = []

    class Done:
        stdout = '{"ok": true}'

    def record(argv: list[str], **_: Any) -> Done:
        calls.append(list(argv))
        return Done()

    monkeypatch.setattr(module.shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(module.subprocess, "run", record)
    assert module.azure("group", "show", "--name", "group") == {"ok": True}
    assert module.azure("monitor", "log-analytics", "query") == {"ok": True}
    renew = ["/fake/bash", str(ROOT / "deploy/azure-federated-signin.sh"), "--if-stale"]
    assert calls == [
        renew,
        ["/fake/az", "group", "show", "--name", "group", "--output", "json", "--only-show-errors"],
        renew,
        ["/fake/az", "monitor", "log-analytics", "query", "--output", "json", "--only-show-errors"],
    ]


def test_a_failed_sign_in_renewal_stops_before_the_azure_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = driver()
    calls: list[list[str]] = []

    def record(argv: list[str], **kwargs: Any) -> Any:
        calls.append(list(argv))
        if argv[1].endswith("azure-federated-signin.sh"):
            assert kwargs.get("check") is True, "a failed renewal must raise"
            raise module.subprocess.CalledProcessError(1, argv)
        raise AssertionError("az ran after a failed renewal")

    monkeypatch.setattr(module.shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(module.subprocess, "run", record)
    with pytest.raises(module.subprocess.CalledProcessError):
        module.azure("group", "show", "--name", "group")
    assert len(calls) == 1


def test_a_failed_azure_call_names_the_operation_and_no_tenant_value(tmp_path: Path) -> None:
    """The workflow log is public, and a command line carries server, identity and
    workspace names. The operator still learns which call failed and why."""
    outputs = {"logAnalyticsCustomerId": {"value": "zebra-workspace"}}
    fake = tmp_path / "az"
    fake.write_text(
        f"""#!{sys.executable}
import json, sys
if sys.argv[1:4] == ["deployment", "sub", "show"]:
    print(json.dumps({{"properties": {{"outputs": {outputs!r}}}}}))
    raise SystemExit
print("ERROR: (AuthorizationFailed) zebra-client cannot read zebra-workspace", file=sys.stderr)
raise SystemExit(3)
"""
    )
    fake.chmod(0o755)
    record = {"job": "zebra-job", "execution": "zebra-execution", "run_id": "r1"}
    (tmp_path / "rehearsal-execution.json").write_text(json.dumps(record))
    result = subprocess.run(
        [sys.executable, str(ROOT / "deploy/postgres-migration.py")],
        cwd=tmp_path,
        env={
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "ENVIRONMENT_NAME": "zebra-env",
            "RESOURCE_GROUP_NAME": "zebra-rg",
            "GENERATION": "g17",
            "MIGRATION_ACTION": "collect-report",
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 1
    shown = result.stdout + result.stderr
    assert "az monitor log-analytics query" in shown and "AuthorizationFailed" in shown
    assert "zebra" not in shown


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            subprocess.TimeoutExpired(["/x/az", "group", "show", "--name", "zebra"], 5),
            "az group show timed out",
        ),
        (
            subprocess.CalledProcessError(1, ["/bin/bash", "/zebra/signin.sh", "--if-stale"]),
            "the Azure sign-in renewal failed",
        ),
        (
            subprocess.CalledProcessError(
                1, ["/x/az", "deployment", "group", "create", "--name", "zebra"], stderr=""
            ),
            "az deployment group create failed: no error code",
        ),
        (
            subprocess.CalledProcessError(
                1,
                ["/x/az", "deployment", "group", "create", "--name", "zebra"],
                stderr='{"code": "InvalidTemplate", "message": "zebra"}',
            ),
            "az deployment group create failed: InvalidTemplate",
        ),
        (ValueError("another database job is still active"), "another database job is"),
        (json.JSONDecodeError("bad", "zebra", 0), "JSONDecodeError"),
        (KeyError("zebra"), "KeyError"),
    ],
)
def test_every_failure_is_described_without_its_values(error: Exception, expected: str) -> None:
    message = driver().describe(error)
    assert expected in message
    assert "zebra" not in message

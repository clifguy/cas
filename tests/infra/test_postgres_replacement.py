"""Transition gates: creating a replacement must not move serving consumers."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.helpers.bicep import UNAVAILABLE_REASON, bicep_command, bicep_unavailable

ROOT = Path(__file__).resolve().parents[2]


def test_replacement_configuration_preserves_incumbent() -> None:
    from tests.infra.test_postgres_module import _resource_block, _strip_line_comments

    module = _strip_line_comments((ROOT / "infra/modules/postgres.bicep").read_text())
    assert "param serverGeneration string = ''" in module
    assert "empty(serverGeneration)" in module
    server = _resource_block(module, "server")
    assert "backupRetentionDays: backupRetentionDays" in server
    assert "param backupRetentionDays int = 35" in module
    assert "backupRetentionDays:" not in (ROOT / "infra/postgres-replacement.bicep").read_text()
    assert "geoRedundantBackup: geoRedundantBackup" in server
    assert "param geoRedundantBackup string = 'Disabled'" in module
    replacement = _strip_line_comments((ROOT / "infra/postgres-replacement.bicep").read_text())
    assert "'modules/postgres.bicep'" in replacement
    assert "postgresVersion: versions.postgres.migration.target_major" in replacement
    assert "geoRedundantBackup: 'Enabled'" in replacement
    assert "serverGeneration: serverGeneration" in replacement
    assert "@minLength(1)" in replacement


def test_provisioning_does_not_switch_consumers() -> None:
    from tests.infra.test_postgres_module import _strip_line_comments

    main = _strip_line_comments((ROOT / "infra/main.bicep").read_text())
    assert "param postgresGeneration string = ''" in main
    assert "serverGeneration: postgresGeneration" in main
    assert "empty(postgresGeneration) ? 'Disabled' : 'Enabled'" in main
    assert "postgresServerName" in main
    assert "postgresServerMajor" in main
    # Every standing consumer uses the SAME selected module, not a second name formula.
    assert main.count("postgresServerFqdn: postgresServerFqdn") == 3


@pytest.mark.skipif(bicep_unavailable(), reason=UNAVAILABLE_REASON)
def test_compiled_rollback_reuses_the_serving_database(tmp_path: Path) -> None:
    """Check the generated ARM conditions and each consumer's two lazy branches."""
    target = tmp_path / "main.json"
    command = bicep_command("build", ROOT / "infra/main.bicep", target)
    assert command is not None
    subprocess.run(command, check=True, capture_output=True, text=True)
    template = json.loads(target.read_text())
    resources = {item["name"]: item for item in template["resources"]}
    assert template["variables"]["imageRollback"] == (
        "[not(empty(parameters('rollbackPostgresServerName')))]"
    )
    assert resources["postgres"]["condition"] == "[not(variables('imageRollback'))]"
    assert resources["[parameters('resourceGroupName')]"]["tags"].startswith(
        "[if(or(variables('imageRollback'), parameters('preserveMigrationFence')), "
        "parameters('rollbackResourceGroupTags'), "
    )

    # Bicep lifts each conditional outside the parameter's value object.
    prefix = "[if(variables('imageRollback'), createObject('value', "
    for name in ("container-apps", "maintenance-job", "postgres-bootstrap"):
        inputs = resources[name]["properties"]["parameters"]
        for key in ("postgresServerFqdn", "postgresDatabaseName"):
            expression = inputs[key]
            assert expression.startswith(prefix), (name, key)
            rollback, separator, forward = expression[len(prefix) :].partition(
                "), createObject('value', "
            )
            assert separator and "'Microsoft.Resources/deployments', 'postgres'" in forward
            assert forward.endswith(f".outputs.{key}.value))]")
            if key == "postgresDatabaseName":
                assert rollback == "parameters('rollbackPostgresDatabaseName')"
            else:
                assert rollback.startswith("reference(extensionResourceId(")
                assert "parameters('resourceGroupName')" in rollback
                assert (
                    "'Microsoft.DBforPostgreSQL/flexibleServers', "
                    "parameters('rollbackPostgresServerName')" in rollback
                )
                assert rollback.endswith(".fullyQualifiedDomainName")
        if name == "postgres-bootstrap":
            image = inputs["imageDigest"]["value"]
            assert image.startswith("[format('{0}/sage@{1}', ")
            assert image.endswith(".outputs.acrLoginServer.value, parameters('sageDigest'))]")
        else:
            assert inputs["sageDigest"]["value"] == "[parameters('sageDigest')]"
        if name == "container-apps":
            assert inputs["bffDigest"]["value"] == "[parameters('bffDigest')]"


def test_mutating_workflows_share_tenant_serialization() -> None:
    for filename in ("infra.yml", "maintenance.yml", "postgres-migration.yml"):
        workflow = yaml.safe_load((ROOT / ".github/workflows" / filename).read_text())
        expected_group = (
            "cas-tenant-${{ inputs.environment || github.ref }}"
            if filename == "infra.yml"
            else "cas-tenant-${{ inputs.environment }}"
        )
        assert workflow["concurrency"]["group"] == expected_group, filename
        assert workflow["concurrency"]["cancel-in-progress"] is False
        text = (ROOT / ".github/workflows" / filename).read_text()
        assert "postgres-migration-guard.sh" in text, filename


@pytest.mark.parametrize("answer,code,expected", [("17", 0, "17"), ("", 0, ""), ("17", 1, "")])
def test_version_probe_targets_selected_server(
    tmp_path: Path, answer: str, code: int, expected: str
) -> None:
    az = tmp_path / "az"
    az.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" > "$CALLS"\nprintf "%s" "$ANSWER"\nexit "$CODE"\n'
    )
    az.chmod(0o755)
    calls = tmp_path / "calls"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:/usr/bin:/bin",
        "CALLS": str(calls),
        "ANSWER": answer,
        "CODE": str(code),
        "PREFLIGHT_POSTGRES_SERVER_NAME": "selected-server",
    }
    result = subprocess.run(
        ["bash", str(ROOT / "deploy/postgres-version-probe.sh"), "group"],
        env=env,
        text=True,
        capture_output=True,
    )
    assert "flexible-server show" in calls.read_text()
    assert "--name selected-server" in calls.read_text()
    if expected:
        assert result.returncode == 0 and result.stdout.strip() == expected
    else:
        assert result.returncode != 0 and not result.stdout.strip()


def test_migration_client_covers_both_declared_majors() -> None:
    from tests.deploy.test_sage_container_image import _runtime_stage_text
    from tests.helpers.versions import postgres_client_major

    major = postgres_client_major()
    assert f"postgresql-client-{major}" in _runtime_stage_text()


@pytest.mark.parametrize(
    "exists,state,generation,serving,code,allowed",
    [
        ("false", "", "", "", 0, True),
        ("false", "", "g17", "", 0, False),
        ("true", "", "g17", "psql-prod-old", 0, False),
        ("true", "", "g17", "psql-prod-old-g17", 0, True),
        ("true", "copying:g17", "g17", "", 0, False),
        ("true", "verified:g17", "g17", "", 0, True),
        ("true", "cutover:g17", "g17", "", 0, True),
        ("true", "serving:g17", "", "", 0, False),
        ("true", "serving:g17", "g17", "", 0, True),
        ("true", "verified:other", "g17", "", 0, False),
        ("true", "", "", "", 1, False),
        ("true", "", "", "psql-prod-old-g17", 0, False),
        ("true", "", "", "psql-prod-old", 0, True),
        ("true", "", "", "psql-prod-old-pg17", 0, False),
    ],
)
def test_deployment_guard(
    tmp_path: Path, exists: str, state: str, generation: str, serving: str, code: int, allowed: bool
) -> None:
    result = _run_deploy_guard(tmp_path, exists, state, generation, serving, code)
    assert (result.returncode == 0) is allowed, result.stderr
    if serving.startswith("psql-prod-old-") and not generation:
        # Refused by the generation check itself, not by an unexpected az call.
        assert "empty generation would create a new server" in result.stderr


@pytest.mark.parametrize(
    "serving,allowed", [("psql-cor-prod-old", True), ("psql-cor-prod-old-g17", False)]
)
def test_empty_generation_guard_reads_past_a_hyphenated_environment(
    tmp_path: Path, serving: str, allowed: bool
) -> None:
    # Counting hyphens in the server name would pass the fixed-environment table
    # above and misjudge both of these; only stripping the environment prefix
    # separates the original name from a generation-suffixed one.
    result = _run_deploy_guard(tmp_path, "true", "", "", serving, 0, environment="cor-prod")
    assert (result.returncode == 0) is allowed, result.stderr


def test_empty_generation_guard_fails_closed_when_deployments_cannot_be_read(
    tmp_path: Path,
) -> None:
    # An unreadable deployment history is not evidence of a first deploy.
    result = _run_deploy_guard(tmp_path, "true", "", "", "psql-prod-old", 0, list_code=1)
    assert result.returncode != 0


@pytest.mark.parametrize(
    "serving,servers,allowed",
    [
        # A failed apply leaves the record without outputs; the roster still shows
        # the generation that serves.
        ("", "psql-prod-old\npsql-prod-old-pg17", False),
        ("", "psql-prod-old-pg17", False),
        # A failed first deploy, and a genuine first deploy.
        ("", "psql-prod-old", True),
        ("", "", True),
        # A rollback before cutover keeps the replacement server, but the record
        # still names the original, so the roster must not be consulted.
        ("psql-prod-old", "psql-prod-old\npsql-prod-old-pg17", True),
    ],
)
def test_empty_generation_guard_falls_back_to_the_server_roster(
    tmp_path: Path, serving: str, servers: str, allowed: bool
) -> None:
    result = _run_deploy_guard(tmp_path, "true", "", "", serving, 0, servers=servers)
    assert (result.returncode == 0) is allowed, result.stderr
    if not allowed:
        # The refusal names what it read: a roster, not a serving deployment.
        assert "deployment record has no outputs" in result.stderr
        assert "empty generation would create a new server" in result.stderr


@pytest.mark.parametrize(
    "servers,allowed",
    [
        # The suffixed server listed first: inspecting only the last line allows it.
        ("psql-cor-prod-old-pg17\npsql-cor-prod-old", False),
        # The original alone: counting hyphens instead of stripping the prefix refuses it.
        ("psql-cor-prod-old", True),
    ],
)
def test_roster_fallback_reads_every_server_past_a_hyphenated_environment(
    tmp_path: Path, servers: str, allowed: bool
) -> None:
    result = _run_deploy_guard(
        tmp_path, "true", "", "", "", 0, environment="cor-prod", servers=servers
    )
    assert (result.returncode == 0) is allowed, result.stderr
    if not allowed:
        assert "deployment record has no outputs" in result.stderr


def test_empty_generation_guard_fails_closed_when_servers_cannot_be_read(
    tmp_path: Path,
) -> None:
    result = _run_deploy_guard(tmp_path, "true", "", "", "", 0, roster_code=1)
    assert result.returncode != 0


def _run_deploy_guard(
    tmp_path: Path,
    exists: str,
    state: str,
    generation: str,
    serving: str,
    code: int,
    environment: str = "prod",
    list_code: int = 0,
    servers: str = "",
    roster_code: int = 0,
) -> subprocess.CompletedProcess[str]:
    az = tmp_path / "az"
    az.write_text("""#!/bin/sh
[ "$CODE" = 0 ] || exit "$CODE"
case "$*" in
  "containerapp job list "*) exit 0 ;;
  "group exists "*) printf '%s' "$EXISTS" ;;
  "group show "*) [ "$EXISTS" = true ] || exit 1; printf '%s' "$STATE" ;;
  "deployment sub show "*) printf '%s' "$SERVING" ;;
  "deployment sub list "*) [ "$LIST_CODE" = 0 ] || exit "$LIST_CODE"; printf '%s' "$SERVING" ;;
  "postgres flexible-server list "*)
    [ "$ROSTER_CODE" = 0 ] || exit "$ROSTER_CODE"; printf '%s' "$SERVERS" ;;
  *) exit 99 ;;
esac
""")
    az.chmod(0o755)
    return subprocess.run(
        ["bash", str(ROOT / "deploy/postgres-migration-guard.sh"), "deploy", "group", generation],
        env={
            **os.environ,
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "EXISTS": exists,
            "STATE": state,
            "SERVING": serving,
            "CODE": str(code),
            "ENVIRONMENT_NAME": environment,
            "LIST_CODE": str(list_code),
            "SERVERS": servers,
            "ROSTER_CODE": str(roster_code),
        },
        capture_output=True,
        text=True,
    )


def test_cutover_fence_survives_resource_group_redeployment() -> None:
    from tests.infra.test_postgres_module import _resource_block, _strip_line_comments

    main = _strip_line_comments((ROOT / "infra/main.bicep").read_text())
    group = _resource_block(main, "rg")
    assert "casPostgresMigration: 'cutover:${postgresGeneration}'" in group
    assert "union(tags," in group


@pytest.mark.parametrize(
    "ref,allowed",
    [("refs/heads/main", True), ("refs/heads/v4", False), ("refs/heads/feature", False)],
)
def test_migration_dispatch_checks_main_before_login(ref: str, allowed: bool) -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/postgres-migration.yml").read_text())
    job = workflow["jobs"]["migration"]
    assert "if" not in job, "wrong-branch dispatch must fail rather than report a skipped success"
    guard = job["steps"][0]
    assert guard["name"] == "Require main"
    result = subprocess.run(
        ["bash", "-e", "-c", guard["run"]],
        env={**os.environ, "GITHUB_REF": ref},
        capture_output=True,
    )
    assert (result.returncode == 0) is allowed

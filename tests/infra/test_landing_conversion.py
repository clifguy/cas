"""The landing workflow orders and reports the opted-in conversion."""

import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
REPORT = ROOT / "deploy" / "convert-vault-report.sh"
CONVERT = "convert"


def workflow(name):
    return yaml.safe_load((ROOT / ".github" / "workflows" / f"{name}.yml").read_text())


def deploy():
    return workflow("infra")["jobs"]["deploy"]


def step(job, *, step_id=None, command=None):
    matches = [
        s
        for s in job["steps"]
        if (s.get("id") == step_id if step_id is not None else command in s.get("run", ""))
    ]
    assert len(matches) == 1
    return matches[0]


def dispatch_inputs():
    # PyYAML's YAML 1.1 loader parses the workflow key "on" as true.
    return workflow("infra")[True]["workflow_dispatch"]["inputs"]


def test_convert_input_is_an_optional_boolean_defaulting_to_false():
    assert (
        dispatch_inputs()["convert_legacy_vaults"].items()
        >= {"type": "boolean", "required": False, "default": False}.items()
    )


def test_first_vaults_input_is_an_optional_string_defaulting_to_empty():
    assert (
        dispatch_inputs()["convert_first_vaults"].items()
        >= {"type": "string", "required": False, "default": ""}.items()
    )


def test_convert_input_reaches_the_step_through_the_environment_only():
    job = deploy()
    convert = step(job, step_id=CONVERT)
    for name in ("convert_legacy_vaults", "convert_first_vaults"):
        expression = f"${{{{ inputs.{name} }}}}"
        assert job["env"][name.upper()] == expression
        assert all(expression not in s.get("run", "") for s in job["steps"])
        assert all(name.upper() not in s.get("run", "") for s in job["steps"] if s is not convert)
    assert '"SAGE_CONVERT_FIRST=$CONVERT_FIRST_VAULTS"' in convert["run"]
    assert "PREFLIGHT_EXPECTED_VAULTS" not in convert["run"]


def test_conversion_step_sits_between_bootstrap_and_convergence():
    job = deploy()
    boot = step(job, step_id="bootstrap")
    convert = step(job, step_id=CONVERT)
    converge = step(job, command="python3 deploy/converge-apps.py")
    assert job["steps"].index(boot) < job["steps"].index(convert) < job["steps"].index(converge)
    assert "env.CONVERT_LEGACY_VAULTS == 'true'" in convert["if"]
    assert "continue-on-error" not in convert


def test_conversion_step_renews_sign_in_then_guards_then_updates_then_starts():
    run = step(deploy(), step_id=CONVERT)["run"]
    ordered = (
        "bash deploy/azure-federated-signin.sh\n",
        "az deployment sub show",
        "sageContainerAppName",
        "sageContainerAppRevision",
        "az containerapp revision list",
        "maintenanceJobName",
        "az containerapp job update",
        "az containerapp job start",
        'echo "execution=$EXECUTION" >> "$GITHUB_OUTPUT"',
    )
    positions = [run.index(marker) for marker in ordered]
    assert positions == sorted(positions) and run.index("az ") == positions[1]
    guard = run[positions[4] : positions[5]]
    assert "properties.active" in run and "exit 1" in guard
    assert re.search(r"GUARD_DEADLINE=.+\b300\b", run)
    assert re.search(r'\[ "\$ACTIVE_REVISIONS" = "\$SAGE_REVISION" \]', guard)
    assert '--replica-retry-limit "$RETRY_LIMIT"' in run
    assert "RETRY_LIMIT=0" in run


def test_every_conversion_dispatch_writes_the_whole_request_family():
    entry = (ROOT / "sage" / "maintenance" / "convert_vault_cloud.py").read_text()
    read = set(re.findall(r"""["'](SAGE_CONVERT_[A-Z_]+)["']""", entry))
    expected = {
        "SAGE_CONVERT_" + suffix
        for suffix in ("VAULT_ID", "CONFIRM", "APPLY", "DEFINE", "ALL", "FIRST")
    }
    assert read == expected
    infra = step(deploy(), step_id=CONVERT)["run"]
    maintenance = step(
        workflow("maintenance")["jobs"]["maintenance"], command="az containerapp job update"
    )["run"]
    case = re.search(r"^\s+convert_vault\)(.*?)\) ;;", maintenance, re.M | re.S)[1]
    assert all(f"{var}=" in infra and f"{var}=" in case for var in expected)
    for setting in (
        "SAGE_CONVERT_ALL=true",
        "SAGE_CONVERT_APPLY=true",
        "SAGE_CONVERT_CONFIRM=all",
        "SAGE_CONVERT_VAULT_ID=",
        "SAGE_CONVERT_DEFINE=",
    ):
        assert f'"{setting}"' in infra
    assert '"SAGE_CONVERT_ALL=false"' in case and '"SAGE_CONVERT_FIRST="' in case
    assert "bash deploy/convert-vault-report.sh" in maintenance


def test_deploy_job_timeout_covers_both_poll_budgets():
    job = deploy()
    assert job["timeout-minutes"] == 150
    assert job["timeout-minutes"] * 60 > 1500 + 3900


def test_conversion_report_step_cannot_fail_the_deploy():
    job = deploy()
    preflight = step(job, command="bash deploy/cloud-preflight.sh")
    fence = step(job, command="casPostgresMigration=serving:")
    report = step(job, command="bash deploy/convert-vault-report.sh")
    pgvector = step(job, command="bash deploy/pgvector-version-report.sh")
    assert job["steps"].index(preflight) < job["steps"].index(fence) < job["steps"].index(report)
    assert job["steps"].index(report) + 1 == job["steps"].index(pgvector)
    assert report["continue-on-error"] is True
    assert 0 < report["timeout-minutes"] <= 5
    assert "!cancelled()" in report["if"]
    assert "steps.convert.outcome == 'success'" in report["if"]
    assert "steps.convert.outcome == 'failure'" in report["if"]
    assert report["env"]["CONVERT_EXECUTION"] == "${{ steps.convert.outputs.execution }}"


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("workspace", "bad'job", "run"),
        ("workspace", "job", "bad'run"),
        ("workspace", "job", "run"),
    ],
)
def test_convert_vault_report_script_always_exits_zero(args, tmp_path, monkeypatch):
    fake = tmp_path / "az"
    calls = tmp_path / "calls"
    fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{calls}"\nexit 1\n')
    fake.chmod(0o755)
    monkeypatch.setenv("CONVERT_REPORT_ATTEMPTS", "1")
    monkeypatch.setenv("CONVERT_REPORT_INTERVAL", "0")
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    result = subprocess.run(
        ["bash", str(REPORT), *args], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    if args == ("workspace", "job", "run"):
        assert "query failed" in result.stdout
        query = calls.read_text()
        assert "ContainerJobName_s == 'job'" in query
        assert "ContainerGroupName_s startswith 'run-'" in query
        assert "order by TimeGenerated asc" in query
        assert "| take 1" not in query and "where Log_s" not in query
    else:
        assert not calls.exists()

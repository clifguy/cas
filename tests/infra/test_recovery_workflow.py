"""Run the deployment workflow's recovery steps with only external commands replaced."""

import copy
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from deploy import recovery_images, release_images
from tests.infra._workflow import workflow

ROOT = Path(__file__).resolve().parents[2]
SERVICES = ("sage", "bff")


def test_operator_watch_budget_covers_deploy_and_build() -> None:
    """The operator's monitor allows the deploy timeout plus time for the image build."""
    doc = (ROOT / "docs" / "development" / "operations" / "deploy.md").read_text()
    monitor = doc.split("### Step 4 — Monitor to completion", 1)[1].split("### Step 5", 1)[0]
    limit = re.search(r"monitor ceiling to (\d+) minutes \((\d+) seconds\)", monitor)
    assert limit, "the deploy procedure must give the monitor's executable deadline"
    minutes, seconds = (int(value) for value in limit.groups())
    assert minutes == workflow("infra")["jobs"]["deploy"]["timeout-minutes"] + 5
    assert seconds == minutes * 60


def test_recovery_workflow_binds_dispatch_inputs_and_outputs():
    infra = workflow("infra")
    input_bindings = {
        "DEPLOY_ENVIRONMENT": "environment",
        "PREPARE_ONLY": "prepare_images_only",
        "VECTOR_UPDATE": "update_pgvector_extension",
        "ALLOW_RED_MAIN": "allow_red_main",
        "RECOVERY_RUN": "recovery_run",
        "RECOVERY_ATTEMPT": "recovery_attempt",
        "RECOVERY_PREPARATION": "recovery_preparation",
        "REBUILD_RECOVERY": "rebuild_recovery",
    }
    inputs = infra[True]["workflow_dispatch"]["inputs"]
    assert set(input_bindings.values()) <= inputs.keys()
    for variable, input_name in input_bindings.items():
        assert infra["env"][variable] == f"${{{{ inputs.{input_name} }}}}"
    # Deploying a commit CI has not passed is asked for, never the default.
    allow = inputs["allow_red_main"]
    assert (allow["type"], allow["required"], allow["default"]) == ("boolean", False, False)

    dispatch = infra["jobs"]["dispatch"]
    assert dispatch["if"] == "github.event_name == 'workflow_dispatch'"
    step = dispatch["steps"][-1]
    assert step["id"] == "inputs"
    assert step["run"] == "python3 deploy/recovery_images.py dispatch"
    assert dispatch["outputs"]["mode"] == "${{ steps.inputs.outputs.mode }}"

    deploy = infra["jobs"]["deploy"]
    for variable, input_name in {
        "UPDATE_PGVECTOR_EXTENSION": "update_pgvector_extension",
    }.items():
        assert deploy["env"][variable] == f"${{{{ inputs.{input_name} }}}}"
    for variable in ("POSTGRES_GENERATION", "PREFLIGHT_VAULT_SOURCE"):
        assert deploy["env"][variable] == f"${{{{ vars.{variable} }}}}"
    vaults = deploy["env"]["PREFLIGHT_EXPECTED_VAULTS"]
    assert vaults == "${{ secrets.PREFLIGHT_EXPECTED_VAULTS }}"

    for name in ("dispatch", "prepare", "deploy"):
        job = infra["jobs"][name]
        assert not input_bindings.keys() & job.get("env", {}).keys()
        protected = input_bindings.keys() | job.get("env", {}).keys()
        for step in job["steps"]:
            assert not protected & step.get("env", {}).keys(), (name, step.get("name"))


def test_recovery_jobs_read_mode_and_build_outputs():
    jobs = workflow("infra")["jobs"]
    shared = {
        "DEPLOYMENT_MODE": "${{ needs.dispatch.outputs.mode }}",
        "ENVIRONMENT_NAME": "${{ vars.ENVIRONMENT_NAME }}",
        "RESOURCE_GROUP_NAME": "${{ secrets.RESOURCE_GROUP_NAME }}",
        "ACR": "${{ secrets.ACR_LOGIN_SERVER }}",
        "SAGE_ROOT": "${{ needs.build.outputs.sage_root }}",
        "BFF_ROOT": "${{ needs.build.outputs.bff_root }}",
        "IMAGE_TAG": "${{ needs.build.outputs.image_tag }}",
    }
    for name in ("prepare", "deploy"):
        assert jobs[name]["environment"] == "${{ inputs.environment }}"
        assert shared.items() <= jobs[name]["env"].items(), name

    build = jobs["build"]
    assert build["uses"] == "./.github/workflows/build-images.yml"
    assert build["with"] == {"push": True, "environment": "${{ inputs.environment }}"}
    upstream = workflow("build-images")
    passed_outputs = upstream[True]["workflow_call"]["outputs"]
    for output, step_output in {
        "sage_root": "roots.outputs.sage",
        "bff_root": "roots.outputs.bff",
        "image_tag": "ver.outputs.image_tag",
    }.items():
        assert passed_outputs[output]["value"] == f"${{{{ jobs.build.outputs.{output} }}}}"
        assert upstream["jobs"]["build"]["outputs"][output] == f"${{{{ steps.{step_output} }}}}"


def test_recovery_job_and_step_gates():
    jobs = workflow("infra")["jobs"]
    assert set(jobs["build"]["needs"]) == {"validate", "dispatch", "settings"}
    assert jobs["build"]["if"] == "needs.dispatch.outputs.mode == 'forward'"
    job_conditions = {
        "prepare": (
            "!cancelled() && inputs.prepare_images_only "
            "&& needs.validate.result == 'success' && needs.dispatch.result == 'success' "
            "&& needs.settings.result == 'success' "
            "&& (needs.build.result == 'success' || needs.dispatch.outputs.mode == 'prepare')"
        ),
        "deploy": (
            "!cancelled() && !inputs.prepare_images_only "
            "&& needs.validate.result == 'success' && needs.dispatch.result == 'success' "
            "&& needs.settings.result == 'success' "
            "&& (needs.build.result == 'success' || needs.dispatch.outputs.mode == 'rollback')"
        ),
    }
    for name, condition in job_conditions.items():
        assert set(jobs[name]["needs"]) == {"validate", "dispatch", "settings", "build"}
        assert " ".join(jobs[name]["if"].split()) == condition

    prep_steps = jobs["prepare"]["steps"]
    (buildx,) = [
        step
        for step in prep_steps
        if step.get("uses", "").startswith("docker/setup-buildx-action@")
    ]
    assert buildx["if"] == "needs.dispatch.outputs.mode == 'prepare' && inputs.rebuild_recovery"
    for name, mode in (
        ("Prepare and scan the selected recovery pair", "prepare"),
        ("Scan final production images", "forward"),
    ):
        (step,) = [step for step in prep_steps if step.get("name") == name]
        assert step["if"] == f"needs.dispatch.outputs.mode == '{mode}'"
        assert not step.get("continue-on-error")
        if mode == "prepare":
            assert step["env"]["GH_TOKEN"] == "${{ github.token }}"

    deploy_steps = {step.get("name"): step for step in jobs["deploy"]["steps"]}
    for name in (
        "Check database migration fence",
        "Select deployment images and verify recovery eligibility",
        "Scan final production images",
        "What-if gate (preview; blocks on a Bicep error)",
        "Verify both scan receipts before apply",
        "Deploy (Bicep apply)",
    ):
        assert "if" not in deploy_steps[name]
        assert not deploy_steps[name].get("continue-on-error")
    for name, condition, step_id in (
        (
            "Run the in-VNet Postgres bootstrap job",
            "env.DEPLOYMENT_MODE != 'rollback'",
            "bootstrap",
        ),
        (
            "Release verified migration fence after preflight",
            "env.DEPLOYMENT_MODE != 'rollback'",
            None,
        ),
    ):
        assert deploy_steps[name]["if"] == condition
        assert deploy_steps[name].get("id") == step_id
    assert (
        deploy_steps["Select deployment images and verify recovery eligibility"]["env"]["GH_TOKEN"]
        == "${{ github.token }}"
    )
    assert deploy_steps["Deploy (Bicep apply)"]["id"] == "apply"
    assert (
        deploy_steps["Compare serving revisions to private scan receipts"]["if"]
        == "!cancelled() && steps.apply.outcome == 'success'"
    )


def pair(a, b):
    return {
        service: f"sha256:{letter * 64}" for service, letter in zip(SERVICES, (a, b), strict=True)
    }


class RecoveryRunner:
    def __init__(self, temp, *, source=recovery_images.REBUILD_SOURCE):
        self.temp = temp
        self.runner = temp / "runner"
        self.runner.mkdir()
        self.jobs = workflow("infra")["jobs"]
        self.state = {
            "source": source,
            "main": "f" * 40,
            "registry": "test.azurecr.io",
            "scanner": release_images.VERSION,
            "original": pair("a", "b"),
            "patched": pair("c", "d"),
            "images": dict(
                zip(
                    (*pair("a", "b").values(), *pair("c", "d").values()),
                    (*pair("1", "2").values(), *pair("3", "4").values()),
                    strict=True,
                )
            ),
            "evidence": {
                "15-1-scan": "sha256:" + "7" * 64,
                "15-1-serving": "sha256:" + "8" * 64,
                "20-1-recovery": "sha256:" + "9" * 64,
            },
            "major": json.loads((ROOT / "versions.json").read_text())["postgres"]["migration"][
                "target_major"
            ],
        }
        (temp / "fixture.json").write_text(json.dumps(self.state))
        bin_dir = temp / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "fake"
        source_path = Path(__file__).with_name("_fake_recovery_commands.py")
        fake.write_text(f"#!{sys.executable}\n" + source_path.read_text())
        fake.chmod(0o755)
        for name in ("az", "docker", "gh", "git", "curl", "sha256sum", "timeout"):
            (bin_dir / name).symlink_to(fake)
        (bin_dir / "python3").symlink_to(sys.executable)
        with tarfile.open(temp / "scanner.tar.gz", "w:gz") as archive:
            archive.add(fake, arcname="trivy")
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_COMMAND_STATE": str(temp),
            "RUNNER_TEMP": str(self.runner),
            "GITHUB_ENV": str(self.runner / "env"),
            "GITHUB_OUTPUT": str(self.runner / "output"),
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_SHA": self.state["main"],
            "GITHUB_REPOSITORY": "example/cas",
            "GITHUB_RUN_ATTEMPT": "1",
            "ACR": self.state["registry"],
            "ACR_LOGIN_SERVER": self.state["registry"],
            "AZURE_CLIENT_ID": "aaaaaaaa-0000-4000-8000-000000000001",
            "AZURE_TENANT_ID": "aaaaaaaa-0000-4000-8000-000000000002",
            "AZURE_SUBSCRIPTION_ID": "aaaaaaaa-0000-4000-8000-000000000003",
            "PREFLIGHT_EXPECTED_VAULTS": "cafe,evidence,zebra_notes",
            "SETTINGS_LEFT_BLANK": "FOUNDRY_ORGANIZATION_NAME",
            "DEPLOY_ENVIRONMENT": "test-prod",
            "ENVIRONMENT_NAME": "test",
            "RESOURCE_GROUP_NAME": "tenant-test",
            "POSTGRES_GENERATION": "pg17",
            "LOCATION": "test",
            "SAGE_AUDIENCE": "test",
            "PUBLISHER_EMAIL": "test",
            "BFF_OIDC_CLIENT_ID": "test",
            "MCP_CLIENT_ID": "test",
            "DEPLOY_CLIENT_ID": "test",
            "BASE_DOMAIN": "example.test",
            "POSTGRES_AAD_ADMIN_OBJECT_ID": "test",
            "POSTGRES_AAD_ADMIN_PRINCIPAL_NAME": "test",
            "SHAREPOINT_SITE_ID": "test",
            "SHAREPOINT_DRIVE_ID": "test",
            "ABSTRACTION_PROVIDER": "anthropic",
            "FOUNDRY_ORGANIZATION_NAME": "",
            "FOUNDRY_COUNTRY_CODE": "US",
            "FOUNDRY_INDUSTRY": "other",
            "FOUNDRY_CAPACITY": "40",
            "UPDATE_PGVECTOR_EXTENSION": "false",
        }
        self.env.pop("ACTIONS_ID_TOKEN_REQUEST_URL", None)
        scans = [
            {
                "service": service,
                "registry": self.state["registry"],
                "tag": f"1.0.0-{source[:7]}",
                "sha": source,
                "run": "15",
                "attempt": "1",
                "platform": "linux/amd64",
                "root": root,
                "digest": self.state["images"][root],
                "scanner": "trivy " + self.state["scanner"],
                "policy": {
                    "flags": release_images.FLAGS,
                    "ignore_sha256": hashlib.sha256(
                        (ROOT / ".trivyignore.yaml").read_bytes()
                    ).hexdigest(),
                },
                "result": "pass",
            }
            for service, root in self.state["original"].items()
        ]
        serving = copy.deepcopy(scans)
        for row in serving:
            app = "ca-sage-test" if row["service"] == "sage" else "ca-cas-bff-test"
            row["approval"] = {"app": app, "revision": app + "--old"}
            row["serving"] = {
                "status": "match",
                "revision": app + "--old",
                "trafficWeight": 100,
                "image": f"{self.state['registry']}/{row['service']}@{row['digest']}",
            }
        (temp / "15-1-scan").write_text(json.dumps(scans))
        (temp / "15-1-serving").write_text(json.dumps(serving))

    def run_step(self, step):
        result = subprocess.run(
            ["bash", "-e", "-c", step["run"]],
            cwd=ROOT,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=25,
            check=False,
        )
        assert "run 20 preparation log marker" not in result.stdout + result.stderr
        for line in (
            Path(self.env["GITHUB_ENV"]).read_text().splitlines()
            if Path(self.env["GITHUB_ENV"]).exists()
            else []
        ):
            key, value = line.split("=", 1)
            self.env[key] = value
        return result

    def event(self, action, case):
        self.env.update(
            FAKE_CASE=case,
            GITHUB_RUN_ID="20" if action == "prepare" else "30",
            PREPARE_ONLY=str(action == "prepare").lower(),
            REBUILD_RECOVERY=str(action == "prepare").lower(),
            VECTOR_UPDATE="false",
            ALLOW_RED_MAIN="false",
            RECOVERY_RUN="15",
            RECOVERY_ATTEMPT="1",
            RECOVERY_PREPARATION="20-1" if action == "rollback" else "",
            IMAGE_TAG="",
            SAGE_ROOT="",
            BFF_ROOT="",
        )
        for path in (self.runner / "env", self.runner / "output"):
            path.unlink(missing_ok=True)
        if case == "incompatible":
            self.env["VECTOR_UPDATE"] = "true"
        dispatch = self.run_step(self.jobs["dispatch"]["steps"][-1])
        if dispatch.returncode:
            return "dispatch", dispatch
        output = (self.runner / "output").read_text().splitlines()
        assert output == [f"mode={action}"]
        mode = output[0].removeprefix("mode=")
        job = "prepare" if mode == "prepare" else "deploy"
        assert self.jobs[job]["env"]["DEPLOYMENT_MODE"] == "${{ needs.dispatch.outputs.mode }}"
        self.env["DEPLOYMENT_MODE"] = mode
        masks = []
        for step in self.jobs[job]["steps"]:
            if step.get("name") == "Converge the app tier":
                break
            if "run" not in step:
                continue  # Actions supply checkout, Azure auth and BuildKit.
            condition = step.get("if")
            if condition:
                match = re.fullmatch(r"env\.(\w+) (==|!=) '([^']+)'", condition)
                if match:
                    key, operator, expected = match.groups()
                    if (self.env[key] == expected) != (operator == "=="):
                        continue
                elif condition != f"needs.dispatch.outputs.mode == '{mode}'":
                    continue
            result = self.run_step(step)
            if result.returncode:
                return step["name"], result
            masks += re.findall(r"^::add-mask::(.+)$", result.stdout, re.M)
            if step.get("name") in ("Protect tenant settings", "Hide the signed-in identity"):
                continue
            if mode == "prepare":
                assert {"zebra_notes", "22222222-2222-4222-8222-222222222222"} <= set(masks)
                # Recovery reads the log as the runner leaves it.
                log = result.stdout
                for mask in masks:
                    log = log.replace(mask, "***")
                match = re.search(r"Recovery evidence commitment ([a-f0-9]{64})", log)
                assert match, log
                (self.temp / "commitment").write_text(match[1])
        return None, None

    def forward_preview_and_apply(self, case):
        """Run a forward deployment's preview, its storage and the apply."""
        self.env.update(
            FAKE_CASE=case, GITHUB_RUN_ID="40", DEPLOYMENT_MODE="forward", IMAGE_TAG="1.0.0-a"
        )
        self.env.update(SAGE_DIGEST="sha256:1", BFF_DIGEST="sha256:2")
        names = (
            "What-if gate (preview; blocks on a Bicep error)",
            "Keep the preview in the tenant's private registry",
            "Deploy (Bicep apply)",
        )
        steps = [s for s in self.jobs["deploy"]["steps"] if s.get("name") in names]
        assert tuple(s["name"] for s in steps) == names
        log = ""
        for step in steps:
            result = self.run_step(step)
            log += result.stdout + result.stderr
            if result.returncode:
                return step["name"], log
        return None, log

    def calls(self):
        return [json.loads(line) for line in (self.temp / "calls").read_text().splitlines()]


@pytest.fixture(scope="module")
def preparation(tmp_path_factory):
    runner = RecoveryRunner(tmp_path_factory.mktemp("recovery-proof"))
    failed, process = runner.event("prepare", "ok")
    assert failed is None, process
    assert not (runner.temp / "what-if").exists() and not (runner.temp / "create").exists()
    assert sum(call[:3] == ["docker", "buildx", "build"] for call in runner.calls()) == 2
    assert sum(call[0] == "trivy" for call in runner.calls()) == 2
    return [(name, (runner.temp / name).read_bytes()) for name in ("20-1-recovery", "commitment")]


@pytest.mark.parametrize(("action", "case"), [("rollback", "ok"), ("rollback", "unchanged-group")])
def test_prepared_pair_in_preview_apply_and_jobs(tmp_path, preparation, action, case):
    runner = RecoveryRunner(tmp_path)
    for name, content in preparation:
        (tmp_path / name).write_bytes(content)
    failed, result = runner.event(action, case)
    assert failed is None, (failed, result)
    apply = json.loads((tmp_path / "create").read_text())
    preview = json.loads((tmp_path / "what-if").read_text())
    assert apply["params"] == preview["params"]
    assert apply["params"] == {
        "rollbackResourceGroupTags": {
            "value": {"project": "CAS", "casPostgresMigration": "serving:pg17"}
        },
        "rollbackPostgresServerName": {"value": "psql-test-pg17"},
        "rollbackPostgresDatabaseName": {"value": "sage"},
    }
    selected = runner.state["patched"]
    for service, root in selected.items():
        parameter = f"{service}Digest={runner.state['images'][root]}"
        assert parameter in apply["args"] and parameter in preview["args"]
    for parameter in ("abstractionProvider=anthropic", "foundryCapacity=40"):
        assert parameter in apply["args"] and parameter in preview["args"]
    calls = runner.calls()
    starts = [
        call[call.index("--name") + 1]
        for call in calls
        if call[:4] == ["az", "containerapp", "job", "start"]
    ]
    assert starts == []
    scans = [call[-1] for call in calls if call[0] == "trivy"]
    assert len(scans) == 2
    assert {scan.split("@")[1] for scan in scans[:2]} == {
        runner.state["images"][root] for root in runner.state["patched"].values()
    }


def test_forward_preview_is_kept_privately_and_never_printed(tmp_path):
    runner = RecoveryRunner(tmp_path)
    failed, log = runner.forward_preview_and_apply("ok")
    assert failed is None, log
    assert (tmp_path / "create").exists()
    (kept,) = json.loads((tmp_path / "40-1-preview").read_text())
    assert "/subscriptions/test/resourceGroups/tenant-test" in kept["text"]
    for planted in ("tenant-test", "subscriptions", "zebra-output", runner.state["registry"]):
        assert planted not in log


def test_malformed_template_stops_the_apply_with_a_readable_error(tmp_path):
    runner = RecoveryRunner(tmp_path)
    failed, log = runner.forward_preview_and_apply("malformed-template")
    assert failed == "What-if gate (preview; blocks on a Bicep error)"
    assert not (tmp_path / "create").exists()
    assert "infra/main.bicep(12,3)" in log and "BCP057" in log
    assert "InvalidTemplateDeployment" in log
    assert "tenant-test" not in log and "aaaaaaaa" not in log


@pytest.mark.parametrize(
    ("action", "case", "step"),
    [
        ("prepare", "unreviewed-source", "Prepare and scan the selected recovery pair"),
        ("prepare", "preparation-scan-failed", "Prepare and scan the selected recovery pair"),
        ("rollback", "wrong-tenant", "Select deployment images and verify recovery eligibility"),
        (
            "rollback",
            "missing-evidence",
            "Select deployment images and verify recovery eligibility",
        ),
        ("rollback", "serving-drift", "Select deployment images and verify recovery eligibility"),
        (
            "rollback",
            "missing-commitment",
            "Select deployment images and verify recovery eligibility",
        ),
        (
            "rollback",
            "wrong-commitment",
            "Select deployment images and verify recovery eligibility",
        ),
        (
            "rollback",
            "duplicate-commitment",
            "Select deployment images and verify recovery eligibility",
        ),
        (
            "rollback",
            "stale-preparation",
            "Select deployment images and verify recovery eligibility",
        ),
        (
            "rollback",
            "active-maintenance",
            "Select deployment images and verify recovery eligibility",
        ),
        (
            "rollback",
            "active-bootstrap",
            "Select deployment images and verify recovery eligibility",
        ),
        ("rollback", "unknown-job", "Select deployment images and verify recovery eligibility"),
        ("rollback", "missing-job", "Select deployment images and verify recovery eligibility"),
        (
            "rollback",
            "job-query-failed",
            "Select deployment images and verify recovery eligibility",
        ),
        ("rollback", "fence-drift", "What-if gate (preview; blocks on a Bicep error)"),
        ("rollback", "delete-group", "What-if gate (preview; blocks on a Bicep error)"),
        ("rollback", "incompatible", "dispatch"),
        ("rollback", "mixed-pair", "Select deployment images and verify recovery eligibility"),
        ("rollback", "scan-failed", "Scan final production images"),
        ("rollback", "unknown-group", "What-if gate (preview; blocks on a Bicep error)"),
        ("rollback", "contradictory-group", "What-if gate (preview; blocks on a Bicep error)"),
    ],
)
def test_recovery_workflow_refuses_before_apply(tmp_path, preparation, action, case, step):
    source = "a" * 40 if case == "unreviewed-source" else recovery_images.REBUILD_SOURCE
    runner = RecoveryRunner(tmp_path, source=source)
    if action != "prepare":
        for name, content in preparation:
            (tmp_path / name).write_bytes(content)
    failed, result = runner.event(action, case)
    assert failed == step, (failed, result)
    assert not (tmp_path / "create").exists()
    if case in {"missing-commitment", "wrong-commitment", "duplicate-commitment"}:
        assert result.stderr.strip() == (
            "Recovery selection or eligibility failed. No rollout was approved by this step."
        )
    if case == "unreviewed-source":
        assert not any(call[:3] == ["docker", "buildx", "build"] for call in runner.calls())
    if case == "preparation-scan-failed":
        assert not (tmp_path / "20-1-recovery").exists()
        assert sum(call[0] == "trivy" for call in runner.calls()) == 2


def test_rollback_to_an_image_without_the_selected_route_stops_at_selection(tmp_path, preparation):
    """The prepared pair is otherwise eligible; only its age is the obstacle."""
    runner = RecoveryRunner(tmp_path)
    for name, content in preparation:
        (tmp_path / name).write_bytes(content)
    runner.env.update(ABSTRACTION_PROVIDER="foundry", FOUNDRY_ORGANIZATION_NAME="An Organization")

    failed, result = runner.event("rollback", "ok")

    assert failed == "Select deployment images and verify recovery eligibility"
    assert "predates this environment's ABSTRACTION_PROVIDER" in result.stderr
    assert not (tmp_path / "create").exists()

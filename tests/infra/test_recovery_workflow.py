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
from tests.infra.test_landing_conversion import workflow

ROOT = Path(__file__).resolve().parents[2]
SERVICES = ("sage", "bff")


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
            "forward": pair("e", "f"),
            "images": dict(
                zip(
                    (*pair("a", "b").values(), *pair("c", "d").values(), *pair("e", "f").values()),
                    (*pair("1", "2").values(), *pair("3", "4").values(), *pair("5", "6").values()),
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
            LANDING_CONVERSION=str(action == "landing").lower(),
            CONVERT_LEGACY_VAULTS=str(action == "landing").lower(),
            REBUILD_RECOVERY=str(action == "prepare").lower(),
            LANDING_ORDER="",
            CONVERT_FIRST_VAULTS="",
            VECTOR_UPDATE="false",
            RECOVERY_RUN="15",
            RECOVERY_ATTEMPT="1",
            RECOVERY_PREPARATION="20-1" if action in {"rollback", "landing"} else "",
            IMAGE_TAG="1.0.0-fffffff" if action == "landing" else "",
            SAGE_ROOT=self.state["forward"]["sage"] if action == "landing" else "",
            BFF_ROOT=self.state["forward"]["bff"] if action == "landing" else "",
        )
        for path in (self.runner / "env", self.runner / "output"):
            path.unlink(missing_ok=True)
        if case == "incompatible":
            self.env["VECTOR_UPDATE"] = "true"
        dispatch = self.run_step(self.jobs["dispatch"]["steps"][-1])
        if dispatch.returncode:
            return "dispatch", dispatch
        mode = (self.runner / "output").read_text().strip().split("=", 1)[1]
        assert mode == action
        self.env["DEPLOYMENT_MODE"] = mode
        job = "prepare" if mode == "prepare" else "deploy"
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
            if mode == "prepare":
                match = re.search(r"Recovery evidence commitment ([a-f0-9]{64})", result.stdout)
                assert match, result.stdout
                (self.temp / "commitment").write_text(match[1])
        return None, None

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


@pytest.mark.parametrize(
    ("action", "case"), [("rollback", "ok"), ("rollback", "unchanged-group"), ("landing", "ok")]
)
def test_prepared_pair_in_preview_apply_and_jobs(tmp_path, preparation, action, case):
    runner = RecoveryRunner(tmp_path)
    for name, content in preparation:
        (tmp_path / name).write_bytes(content)
    failed, result = runner.event(action, case)
    assert failed is None, (failed, result)
    apply = json.loads((tmp_path / "create").read_text())
    preview = json.loads((tmp_path / "what-if").read_text())
    assert apply["params"] == preview["params"]
    assert (
        apply["params"]["rollbackResourceGroupTags"]["value"]["casPostgresMigration"]
        == "serving:pg17"
    )
    selected = runner.state["patched" if action == "rollback" else "forward"]
    for service, root in selected.items():
        parameter = f"{service}Digest={runner.state['images'][root]}"
        assert parameter in apply["args"] and parameter in preview["args"]
    calls = runner.calls()
    starts = [
        call[call.index("--name") + 1]
        for call in calls
        if call[:4] == ["az", "containerapp", "job", "start"]
    ]
    if action == "rollback":
        assert apply["params"]["rollbackPostgresServerName"] == {"value": "psql-test-pg17"}
        assert apply["params"]["rollbackPostgresDatabaseName"] == {"value": "sage"}
        assert starts == []
    else:
        assert apply["params"]["preserveMigrationFence"] == {"value": True}
        assert "rollbackPostgresServerName" not in apply["params"]
        assert starts == ["job-pg-bootstrap-test", "job-maintenance-test"]
    scans = [call[-1] for call in calls if call[0] == "trivy"]
    assert len(scans) == (2 if action == "rollback" else 4)
    assert {scan.split("@")[1] for scan in scans[:2]} == {
        runner.state["images"][root] for root in runner.state["patched"].values()
    }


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
            "wrong-commitment",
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
        ("landing", "wrong-ci", "Select deployment images and verify recovery eligibility"),
        ("rollback", "incompatible", "dispatch"),
        ("rollback", "mixed-pair", "Select deployment images and verify recovery eligibility"),
        ("rollback", "scan-failed", "Scan final production images"),
        ("rollback", "unknown-group", "What-if gate (preview; blocks on a Bicep error)"),
        ("rollback", "contradictory-group", "What-if gate (preview; blocks on a Bicep error)"),
        ("landing", "skipped-smoke", "Select deployment images and verify recovery eligibility"),
        ("landing", "scan-failed", "Select deployment images and verify recovery eligibility"),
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
    if case == "unreviewed-source":
        assert not any(call[:3] == ["docker", "buildx", "build"] for call in runner.calls())
    if case == "preparation-scan-failed":
        assert not (tmp_path / "20-1-recovery").exists()
        assert sum(call[0] == "trivy" for call in runner.calls()) == 2

"""Exercise deployment decisions with synthetic BuildKit indexes and Azure revisions."""

import copy
import importlib.util
from pathlib import Path

import pytest
import yaml

EXPECTED_FLAGS = [
    "--scanners",
    "vuln",
    "--pkg-types",
    "os",
    "--severity",
    "HIGH,CRITICAL",
    "--ignore-unfixed",
    "--ignorefile",
    ".trivyignore.yaml",
    "--exit-code",
    "1",
    "--no-progress",
]
ROOT = Path(__file__).resolve().parents[2]
D = ["sha256:" + c * 64 for c in "abcd"]


def test_gate_order() -> None:
    steps = yaml.safe_load((ROOT / ".github/workflows/infra.yml").read_text())["jobs"]["deploy"][
        "steps"
    ]
    runs = [step.get("run", "") for step in steps]

    def position(pattern: str) -> int:
        matches = [i for i, run in enumerate(runs) if pattern in run]
        assert len(matches) == 1
        return matches[0]

    assert (
        position("release_images.py scan")
        < position("deployment sub what-if")
        < position("release_images.py verify")
        < position("deployment sub create")
        < position("cloud-preflight.sh")
        < position("release_images.py observe")
    )
    for action in ["scan", "verify", "observe"]:
        gate = steps[position("release_images.py " + action)]
        assert "continue-on-error" not in gate
        if action == "observe":
            assert steps[position("deployment sub create")]["id"] == "apply"
            assert gate["if"] == "!cancelled() && steps.apply.outcome == 'success'"
            fence = steps[position("casPostgresMigration=serving")]
            assert fence["if"] == "env.DEPLOYMENT_MODE != 'rollback'"
            assert steps.index(fence) > steps.index(gate)
        else:
            assert "if" not in gate
        assert gate["run"].strip().endswith("python3 deploy/release_images.py " + action)
    assert "release-approval.json" in runs[position("deployment sub create")]
    for name in ("sage", "bff"):
        assert sum(f'{name}Digest="${name.upper()}_DIGEST"' in run for run in runs) == 2


@pytest.fixture
def release(monkeypatch: pytest.MonkeyPatch):
    path = ROOT / "deploy/release_images.py"
    assert path.exists(), "production rollout has no scan verification"
    spec = importlib.util.spec_from_file_location("release_images", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for key, value in dict(
        GITHUB_SHA="1" * 40,
        GITHUB_RUN_ID="22",
        GITHUB_RUN_ATTEMPT="3",
        ACR="tenant.azurecr.io",
        IMAGE_TAG="v1-abc",
        SAGE_ROOT=D[0],
        BFF_ROOT=D[1],
    ).items():
        monkeypatch.setenv(key, value)
    return module


@pytest.mark.parametrize(
    "bad",
    [
        "sage",
        "bff",
        "swap",
        "missing",
        "attempt",
        "result",
        "policy",
        "sha",
        "platform",
        "run",
        "scanner",
        "registry",
    ],
)
def test_pair(release, bad: str) -> None:
    images = {"sage": D[2], "bff": D[3]}
    receipts = [release.receipt(k, d, "pass") for k, d in images.items()]
    assert release.verify(receipts, images) == images
    changed = copy.deepcopy(receipts)
    if bad in images:
        images[bad] = D[0]
    elif bad == "swap":
        changed[0]["service"], changed[1]["service"] = "bff", "sage"
    elif bad == "missing":
        changed.pop()
    else:
        assert bad in changed[1]
        changed[1][bad] = "failed"
    with pytest.raises(ValueError):
        release.verify(changed, images)


def test_index(release) -> None:
    item = {"digest": D[2], "platform": {"os": "linux", "architecture": "amd64"}}
    other = {"digest": D[3], "platform": {"os": "unknown", "architecture": "unknown"}}
    assert release.platform_digest({"manifests": [other, item]}) == D[2]
    with pytest.raises(ValueError):
        release.platform_digest({"config": {"digest": D[0]}})
    for rows in ([item, item], [other], []):
        with pytest.raises(ValueError):
            release.platform_digest({"manifests": rows})


def test_observation(release) -> None:
    ref = "tenant.azurecr.io/sage@" + D[2]
    row = {
        "name": "app--one",
        "properties": {
            "active": True,
            "trafficWeight": 100,
            "template": {"containers": [{"image": ref}]},
        },
    }
    assert release.compare([row], "app--one", ref)["status"] == "match"
    assert release.compare([row], "app--two", ref)["status"] == "mismatch"
    assert release.compare([row], "app--one", ref + "0")["status"] == "mismatch"
    del row["properties"]["trafficWeight"]
    assert release.compare([row], "app--one", ref)["status"] == "pending"
    row["properties"]["trafficWeight"] = 20
    second = copy.deepcopy(row)
    second["name"] = "app--two"
    second["properties"]["trafficWeight"] = 80
    split = release.compare([row, second], "app--one", ref)
    assert split["status"] == "mismatch"
    assert split["revisions"] == [
        {"revision": "app--one", "images": [ref], "trafficWeight": 20},
        {"revision": "app--two", "images": [ref], "trafficWeight": 80},
    ]
    assert release.compare([row], "app--one", ref)["status"] == "mismatch"
    assert release.compare([], "app--one", ref)["status"] == "pending"


@pytest.mark.parametrize(
    "defect",
    [
        "none",
        "retag",
        "source-change",
        "run-change",
        "failed",
        "private",
        "attempt",
        "pending",
        "drift",
        "registry",
        "push",
        "historical",
        "missing-output",
        "broken-output",
        "partial-output",
        "blank-output",
        "private-after",
        "registry-after",
    ],
)
def test_pipeline(release, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, defect: str) -> None:
    import json
    import subprocess

    environment = tmp_path / "env"
    for key, value in dict(
        RUNNER_TEMP=str(tmp_path),
        GITHUB_ENV=str(environment),
        RESOURCE_GROUP_NAME="group",
        ENVIRONMENT_NAME="prod",
    ).items():
        monkeypatch.setenv(key, value)
    after_scan = False
    saved = []
    scans = []
    roots = D[:2]
    pushed = []
    approval = {
        k + "ContainerApp" + part: {"value": k + suffix}
        for k in ("sage", "bff")
        for part, suffix in [("Name", ""), ("Revision", "--1")]
    }
    (tmp_path / "release-approval.json").write_text(json.dumps(approval))

    def command(*args: str, cwd: Path | None = None) -> str:
        if args[:4] == ("az", "deployment", "group", "list"):
            return '["foundation"]'
        if args[:4] == ("az", "deployment", "group", "show"):
            return json.dumps(
                {
                    "state": "Succeeded",
                    "host": "second.azurecr.io"
                    if defect == "registry" or (after_scan and defect == "registry-after")
                    else "tenant.azurecr.io",
                }
            )
        if args[:3] == ("az", "acr", "show"):
            return json.dumps(
                {
                    "anonymousPullEnabled": defect == "private"
                    or (after_scan and defect == "private-after"),
                    "loginServer": "tenant.azurecr.io",
                }
            )
        if args[:3] == ("az", "acr", "repository"):
            return roots[int("bff:v1-abc" in args)]
        if args[:3] == ("docker", "buildx", "imagetools"):
            idx = D.index(args[-1].split("@")[1])
            return json.dumps(
                {
                    "manifests": [
                        {"platform": {"os": "linux", "architecture": "amd64"}, "digest": D[idx + 2]}
                    ]
                }
            )
        if args[0].endswith("/trivy"):
            assert args[args.index("--exit-code") + 1] == "1"
            assert args[args.index("--severity") + 1] == "HIGH,CRITICAL"
            assert args[args.index("--pkg-types") + 1] == "os"
            assert "--ignore-unfixed" in args and ".trivyignore.yaml" in args
            assert args[args.index("--scanners") + 1] == "vuln"
            assert args[args.index("--image-src") + 1] == "remote"
            assert args[args.index("--platform") + 1] == "linux/amd64"
            assert args[args.index("--ignorefile") + 1] == ".trivyignore.yaml"
            scans.append(args[-1])
            if defect == "failed" and "bff@" in args[-1]:
                raise subprocess.CalledProcessError(1, args, output="private report")
            return ""
        if args[:2] == ("docker", "build"):
            assert set(p.name for p in cwd.iterdir()) == {"Dockerfile", "receipts.json"}
            assert (cwd / "Dockerfile").read_text().splitlines() == [
                "FROM scratch",
                "COPY receipts.json /receipts.json",
            ]
            assert args[-1] == "."
            saved.append(json.loads((cwd / "receipts.json").read_text()))
            return ""
        if args[:2] == ("docker", "push"):
            if defect == "push":
                raise subprocess.CalledProcessError(1, args)
            pushed.append(args[-1])
            return ""
        assert args[:4] == ("az", "containerapp", "revision", "list")
        if defect == "pending":
            raise OSError
        k = args[args.index("--name") + 1]
        image = scans[int(k == "bff")]
        if defect == "drift" and k == "sage":
            image = scans[1]
        return json.dumps(
            [
                {
                    "name": k + "--1",
                    "properties": {
                        "active": True,
                        "trafficWeight": 100,
                        "template": {"containers": [{"image": image}]},
                    },
                }
            ]
        )

    monkeypatch.setattr(release, "run", command)
    if defect == "push":
        with pytest.raises(subprocess.CalledProcessError):
            release.main("scan")
        assert not environment.exists()
        return
    if defect in ("private", "failed", "registry"):
        with pytest.raises(ValueError):
            release.main("scan")
        assert not environment.exists()
        if defect == "failed":
            assert saved[0][1]["result"] == "failed"
        else:
            assert not saved
        return
    release.main("scan")
    assert scans == ["tenant.azurecr.io/sage@" + D[2], "tenant.azurecr.io/bff@" + D[3]]
    import hashlib

    for i, service in enumerate(("sage", "bff")):
        assert saved[0][i] == {
            "service": service,
            "registry": "tenant.azurecr.io",
            "tag": "v1-abc",
            "sha": "1" * 40,
            "run": "22",
            "attempt": "3",
            "platform": "linux/amd64",
            "root": D[i],
            "digest": D[i + 2],
            "result": "pass",
            "scanner": "trivy " + release.VERSION,
            "policy": {
                "flags": EXPECTED_FLAGS,
                "ignore_sha256": hashlib.sha256(
                    (ROOT / ".trivyignore.yaml").read_bytes()
                ).hexdigest(),
            },
        }
    for line in environment.read_text().splitlines():
        monkeypatch.setenv(*line.split("=", 1))
    after_scan = True
    if defect in ("private-after", "registry-after"):
        with pytest.raises(ValueError):
            release.main("verify")
        return
    if defect in ("source-change", "run-change"):
        if defect == "source-change":
            monkeypatch.setenv("GITHUB_SHA", "9" * 40)
        else:
            monkeypatch.setenv("GITHUB_RUN_ID", "99")
        with pytest.raises(ValueError, match="receipt mismatch"):
            release.main("verify")
        return
    if defect in ("retag", "attempt"):
        if defect == "retag":
            roots[1] = D[0]
        else:
            monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "4")
        with pytest.raises(ValueError):
            release.main("verify")
        return
    release.main("verify")
    if defect.endswith("-output"):
        output = tmp_path / "release-approval.json"
        if defect == "missing-output":
            output.unlink()
        elif defect == "broken-output":
            output.write_text("{")
        else:
            if defect == "partial-output":
                del approval["sageContainerAppName"]
            else:
                approval["sageContainerAppRevision"]["value"] = " "
            output.write_text(json.dumps(approval))
        with pytest.raises(ValueError, match="serving evidence incomplete"):
            release.main("observe")
        expected = "match" if defect in ("partial-output", "blank-output") else "pending"
        assert [r["serving"]["status"] for r in saved[1]] == ["pending", expected]
        assert pushed[-1].endswith("-serving")
        return
    if defect in ("none", "historical"):
        release.main("observe")
        assert [r["serving"]["status"] for r in saved[1]] == ["match", "match"]
        assert pushed == [
            "tenant.azurecr.io/cas-release-evidence:22-3-" + stage for stage in ("scan", "serving")
        ]
        (tmp_path / "release-receipts.json").write_text(json.dumps(saved[1]))
        (tmp_path / "release-approval.json").unlink()
        for prefix in ("SAGE", "BFF"):
            monkeypatch.delenv(prefix + "_ROOT")
            monkeypatch.delenv(prefix + "_DIGEST")
        monkeypatch.delenv("IMAGE_TAG")
        if defect == "historical":
            saved[1][0]["approval"]["revision"] = "sage--older"
            (tmp_path / "release-receipts.json").write_text(json.dumps(saved[1]))
            with pytest.raises(ValueError):
                release.main("check")
        else:
            release.main("check")
        assert len(saved) == len(pushed) == 2
    else:
        with pytest.raises(ValueError):
            release.main("observe")
        assert saved[1][0]["serving"]["status"] == (
            "pending" if defect == "pending" else "mismatch"
        )


def test_buildkit_outputs(tmp_path: Path) -> None:
    import json
    import os
    import subprocess

    build = yaml.safe_load((ROOT / ".github/workflows/build-images.yml").read_text())
    job = build["jobs"]["build"]
    step = next(s for s in job["steps"] if s.get("id") == "roots")
    out = tmp_path / "output"
    env = {**os.environ, "RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(out)}
    for i, k in enumerate(("sage", "bff")):
        (tmp_path / f"{k}.json").write_text(json.dumps({"containerimage.digest": D[i]}))
        assert job["outputs"][k + "_root"] == "${{ steps.roots.outputs." + k + " }}"
    subprocess.run(["bash", "-c", step["run"]], check=True, env=env)
    assert out.read_text().splitlines() == ["sage=" + D[0], "bff=" + D[1]]
    (tmp_path / "bff.json").write_text('{"containerimage.digest":"latest"}')
    assert subprocess.run(["bash", "-c", step["run"]], env=env).returncode != 0


def test_preparation_cannot_apply() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/infra.yml").read_text())
    jobs = workflow["jobs"]
    assert workflow[True]["workflow_dispatch"]["inputs"]["prepare_images_only"]["default"] is False
    for job in ("prepare", "deploy"):
        gate = jobs[job]["if"]
        assert "needs.dispatch.result == 'success'" in gate
        assert "needs.validate.result == 'success'" in gate
        assert "needs.build.result == 'success'" in gate
    assert "&& inputs.prepare_images_only" in jobs["prepare"]["if"]
    assert "&& !inputs.prepare_images_only" in jobs["deploy"]["if"]
    assert "needs.dispatch.outputs.mode == 'prepare'" in jobs["prepare"]["if"]
    assert "needs.dispatch.outputs.mode == 'rollback'" in jobs["deploy"]["if"]
    steps = jobs["prepare"]["steps"]
    assert steps[-1]["run"].strip().endswith("python3 deploy/release_images.py scan")
    assert not any("deployment sub create" in step.get("run", "") for step in steps)


@pytest.mark.parametrize("case", ["retry", "conflict", "failed", "missing"])
def test_registry_recovery(release, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    import json

    monkeypatch.setenv("RESOURCE_GROUP_NAME", "group")

    def command(*args: str) -> str:
        assert args[:3] == ("az", "deployment", "group")
        if args[3] == "list":
            return json.dumps(["foundation", "tenant-registry"])
        name = args[args.index("--name") + 1]
        if name == "foundation":
            return json.dumps(
                {"state": "Failed", "host": "other.azurecr.io" if case == "conflict" else None}
            )
        return json.dumps(
            {
                "state": "Failed" if case == "failed" else "Succeeded",
                "host": None if case == "missing" else "tenant.azurecr.io",
            }
        )

    monkeypatch.setattr(release, "run", command)
    if case == "retry":
        release.check_target()
    else:
        with pytest.raises(ValueError):
            release.check_target()


def test_digest_delivery() -> None:
    """Trace the two distinct build roots and every app and job input."""
    build = yaml.safe_load((ROOT / ".github/workflows/build-images.yml").read_text())
    jobs = yaml.safe_load((ROOT / ".github/workflows/infra.yml").read_text())["jobs"]
    assert jobs["build"]["uses"] == "./.github/workflows/build-images.yml"
    for service in ("sage", "bff"):
        key = service + "_root"
        assert (
            build[True]["workflow_call"]["outputs"][key]["value"]
            == "${{ jobs.build.outputs." + key + " }}"
        )
        for job in ("prepare", "deploy"):
            assert jobs[job]["env"][key.upper()] == "${{ needs.build.outputs." + key + " }}"
    main = (ROOT / "infra/main.bicep").read_text()
    for module, params in {
        "container-apps": ["sageDigest: sageDigest", "bffDigest: bffDigest"],
        "maintenance-job": ["sageDigest: sageDigest"],
        "postgres-bootstrap": [
            "imageDigest: '${foundation.outputs.acrLoginServer}/sage@${sageDigest}'"
        ],
    }.items():
        block = main.split(f"'modules/{module}.bicep' = {{", 1)[1].split("\n}", 1)[0]
        for param in params:
            assert param in [line.strip() for line in block.splitlines()]
    for module, image in {
        "postgres-bootstrap": "imageDigest",
        "maintenance-job": "'${acrLoginServer}/sage@${sageDigest}'",
    }.items():
        body = (ROOT / f"infra/modules/{module}.bicep").read_text()
        assert [
            line.strip() for line in body.splitlines() if line.strip().startswith("image:")
        ] == ["image: " + image]


def test_command_failure_is_not_scan_success(release, capsys: pytest.CaptureFixture[str]) -> None:
    import subprocess
    import sys

    assert release.run(sys.executable, "-c", "print('ok')") == "ok"
    with pytest.raises(subprocess.CalledProcessError) as exc:
        release.run(sys.executable, "-c", "import sys; print('private'); sys.exit(7)")
    assert exc.value.returncode == 7
    assert exc.value.stdout.strip() == "private"
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("push", [False, True])
@pytest.mark.parametrize("service", ["sage", "bff"])
def test_build_emits_metadata_for_its_own_image(service: str, push: bool, tmp_path: Path) -> None:
    import os
    import subprocess

    build = yaml.safe_load((ROOT / ".github/workflows/build-images.yml").read_text())
    steps = build["jobs"]["build"]["steps"]
    step = next(s for s in steps if s.get("name") == f"Build {service.upper()} image")
    env = dict(
        os.environ,
        RUNNER_TEMP=str(tmp_path),
        ACR="tenant.azurecr.io",
        SAGE_BUILD_VERSION="1.0.0",
        SAGE_BUILD_IDENTITY="1234567",
        IMAGE_TAG="v1-abc",
        PUSH_TO_REGISTRY=str(push).lower(),
        WRITE_CACHE="true",
    )
    command = r"""docker() {
    printf '%s\n' "$@"
    while [ "$#" -gt 0 ]; do
        if [ "$1" = --metadata-file ]; then
            printf '{"containerimage.digest":"%s"}' "$TEST_ROOT" > "$2"
        fi
        shift
    done
}
""" + step["run"]
    env["TEST_ROOT"] = D[int(service == "bff")]
    args = subprocess.run(
        ["bash", "-c", command], env=env, check=True, text=True, capture_output=True
    ).stdout.splitlines()
    assert args[:2] == ["buildx", "build"]
    metadata = tmp_path / f"{service}.json"
    if not push:
        assert "--load" in args and f"cas-{service}:ci" in args
        assert "--push" not in args and "--metadata-file" not in args
        assert not metadata.exists()
        return
    import json

    assert json.loads(metadata.read_text()) == {"containerimage.digest": env["TEST_ROOT"]}
    assert "--push" in args and "--provenance=mode=min" in args
    assert args[args.index("--platform") + 1] == "linux/amd64"
    assert args.count("--metadata-file") == 1
    assert args[args.index("--metadata-file") + 1] == str(tmp_path / f"{service}.json")
    assert f"tenant.azurecr.io/{service}:v1-abc" in args
    assert ("Dockerfile.bff" in args) == (service == "bff")


def test_receipt_tracks_the_actual_inputs(
    release, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import hashlib

    monkeypatch.chdir(tmp_path)
    ignore = Path(".trivyignore.yaml")
    for i, service in enumerate(("sage", "bff")):
        rules = f"# policy {i}\nvulnerabilities: []\n".encode()
        ignore.write_bytes(rules)
        sha = str(i + 2) * 40
        monkeypatch.setenv("GITHUB_SHA", sha)
        monkeypatch.setenv("GITHUB_RUN_ID", str(120 + i))
        monkeypatch.setenv("GITHUB_RUN_ATTEMPT", str(i + 1))
        monkeypatch.setattr(release, "VERSION", f"1.2.{i}")
        record = release.receipt(service, D[i + 2], "pass")
        assert record == {
            "service": service,
            "registry": "tenant.azurecr.io",
            "tag": "v1-abc",
            "sha": sha,
            "run": str(120 + i),
            "attempt": str(i + 1),
            "platform": "linux/amd64",
            "root": D[i],
            "digest": D[i + 2],
            "scanner": f"trivy 1.2.{i}",
            "result": "pass",
            "policy": {"ignore_sha256": hashlib.sha256(rules).hexdigest(), "flags": EXPECTED_FLAGS},
        }


@pytest.mark.parametrize("failure", ["none", "checksum", "download", "cas-sage:ci", "cas-bff:ci"])
def test_local_workflow_scans_verified_archive(release, tmp_path: Path, failure: str) -> None:
    """Run the actual non-push scan step offline, including checksum verification."""
    import hashlib
    import os
    import shutil
    import subprocess
    import sys
    import tarfile

    build = yaml.safe_load((ROOT / ".github/workflows/build-images.yml").read_text())
    steps = build["jobs"]["build"]["steps"]
    step = next(s for s in steps if s.get("name") == "Scan images for OS-package vulnerabilities")
    assert step["if"] == "${{ !inputs.push && inputs.scan }}" and "continue-on-error" not in step

    def executable(name: str, body: str) -> Path:
        path = tmp_path / name
        path.write_text("#!/bin/bash\nset -eu\n" + body)
        path.chmod(0o700)
        return path

    scanner = executable(
        "fake-trivy",
        r"""printf '%s\n' "$*" >> "$RUNNER_TEMP/calls"
test "${!#}" != "$FAILURE"
""",
    )
    archive = tmp_path / "archive.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(scanner, arcname="trivy")
    checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
    (tmp_path / "deploy").mkdir()
    shutil.copy(ROOT / "deploy/install-trivy.sh", tmp_path / "deploy")
    source = (ROOT / "deploy/release_images.py").read_text()
    (tmp_path / "deploy/release_images.py").write_text(source.replace(release.CHECKSUM, checksum))
    (tmp_path / "python3").symlink_to(sys.executable)
    executable(
        "curl",
        r"""test "$FAILURE" != download
test "$2" = "$EXPECTED_URL"
cp "$RUNNER_TEMP/archive.tar.gz" "$4"
if [ "$FAILURE" = checksum ]; then printf x >> "$4"; fi
""",
    )
    env = dict(
        os.environ,
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        RUNNER_TEMP=str(tmp_path),
        FAILURE=failure,
        EXPECTED_URL=f"https://github.com/aquasecurity/trivy/releases/download/v{release.VERSION}/trivy_{release.VERSION}_Linux-64bit.tar.gz",
    )
    result = subprocess.run(
        ["bash", "-e", "-c", step["run"]], cwd=tmp_path, env=env, text=True, capture_output=True
    )
    assert (result.returncode == 0) == (failure == "none"), result.stderr
    calls = tmp_path / "calls"
    if failure in ("checksum", "download"):
        assert not calls.exists() and not (tmp_path / "trivy/trivy").exists()
        return
    images = ["cas-sage:ci", "cas-bff:ci"]
    assert calls.read_text().splitlines() == [
        " ".join(["image", *EXPECTED_FLAGS, image]) for image in images
    ]
    if failure != "none":
        assert "private tenant" not in result.stderr

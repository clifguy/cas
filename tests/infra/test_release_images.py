"""Exercise deployment decisions with synthetic BuildKit indexes and Azure revisions."""

import copy
import importlib.util
from pathlib import Path

import pytest
import yaml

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
        assert "if" not in gate and "continue-on-error" not in gate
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
    row["properties"]["trafficWeight"] = 20
    assert release.compare([row], "app--one", ref)["status"] == "mismatch"
    assert release.compare([], "app--one", ref)["status"] == "pending"


@pytest.mark.parametrize(
    "defect",
    [
        "none",
        "retag",
        "failed",
        "private",
        "attempt",
        "pending",
        "drift",
        "registry",
        "push",
        "historical",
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
                    "host": "second.azurecr.io" if defect == "registry" else "tenant.azurecr.io",
                }
            )
        if args[:3] == ("az", "acr", "show"):
            return json.dumps(
                {"anonymousPullEnabled": defect == "private", "loginServer": "tenant.azurecr.io"}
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
            scans.append(args[-1])
            if defect == "failed" and "bff@" in args[-1]:
                raise subprocess.CalledProcessError(1, args, output="private report")
            return ""
        if args[:2] == ("docker", "build"):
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
    for line in environment.read_text().splitlines():
        monkeypatch.setenv(*line.split("=", 1))
    if defect in ("retag", "attempt"):
        if defect == "retag":
            roots[1] = D[0]
        else:
            monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "4")
        with pytest.raises(ValueError):
            release.main("verify")
        return
    release.main("verify")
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
    assert (
        jobs["prepare"]["if"]
        == "github.event_name == 'workflow_dispatch' && inputs.prepare_images_only"
    )
    assert (
        jobs["deploy"]["if"]
        == "github.event_name == 'workflow_dispatch' && !inputs.prepare_images_only"
    )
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

"""Scan immutable release images, gate apply and record serving evidence privately."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

SERVICES = ("sage", "bff")
PLATFORM = "linux/amd64"
VERSION = "0.75.0"
CHECKSUM = "c6e65abddb348e25f10549df887045629cf28cc72453cd1c63acb717316b3f3f"
FLAGS = [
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
env = os.environ


def run(*args: str, cwd: Path | None = None, timeout: int = 600) -> str:
    return subprocess.run(  # noqa: S603 - fixed tools, argv only, no shell
        args, cwd=cwd, capture_output=True, check=True, text=True, timeout=timeout
    ).stdout.strip()


def digest(value: str) -> str:
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
        raise ValueError("invalid digest")
    return value


def platform_digest(manifest: dict) -> str:
    if "manifests" not in manifest:
        raise ValueError("index with platform evidence required")
    matches = [
        m["digest"]
        for m in manifest["manifests"]
        if (m.get("platform", {}).get("os"), m.get("platform", {}).get("architecture"))
        == tuple(PLATFORM.split("/"))
    ]
    if len(matches) != 1:
        raise ValueError("missing or ambiguous platform")
    return digest(matches[0])


def reference(service: str, value: str) -> str:
    return f"{env['ACR']}/{service}@{digest(value)}"


def inspect_platform(service: str, root: str) -> str:
    raw = run("docker", "buildx", "imagetools", "inspect", "--raw", reference(service, root))
    return platform_digest(json.loads(raw))


def resolve() -> dict[str, str]:
    # A historical root has already been independently corroborated. Resolve
    # that immutable index without touching any lookup tag.
    if env.get("RELEASE_HISTORICAL") == "true":
        return {
            service: inspect_platform(service, env[service.upper() + "_ROOT"])
            for service in SERVICES
        }

    if not env["IMAGE_TAG"]:
        raise ValueError("forward release has no build lookup tag")
    images = {}
    for service in SERVICES:
        root = digest(env[service.upper() + "_ROOT"])
        current = run(
            "az",
            "acr",
            "repository",
            "show",
            "--name",
            env["ACR"].removesuffix(".azurecr.io"),
            "--image",
            f"{service}:{env['IMAGE_TAG']}",
            "--query",
            "digest",
            "-o",
            "tsv",
        )
        if current != root:
            raise ValueError("build and registry disagree")
        images[service] = inspect_platform(service, root)
    return images


def receipt(service: str, value: str, result: str) -> dict:
    return dict(
        service=service,
        registry=env["ACR"],
        tag=env["IMAGE_TAG"],
        sha=env["GITHUB_SHA"],
        run=env["GITHUB_RUN_ID"],
        attempt=env["GITHUB_RUN_ATTEMPT"],
        platform=PLATFORM,
        root=digest(env[service.upper() + "_ROOT"]),
        digest=digest(value),
        scanner="trivy " + VERSION,
        policy=dict(
            flags=FLAGS,
            ignore_sha256=hashlib.sha256(Path(".trivyignore.yaml").read_bytes()).hexdigest(),
        ),
        result=result,
    )


def verify(receipts: list[dict], images: dict[str, str]) -> dict[str, str]:
    if receipts != [receipt(k, images[k], "pass") for k in SERVICES]:
        raise ValueError("receipt mismatch")
    return images


def check_target() -> None:
    # Existing tenants have the foundation deployment. Before the first apply
    # the standalone registry deployment is the only authority for its host.
    group = env["RESOURCE_GROUP_NAME"]
    names = json.loads(
        run(
            "az",
            "deployment",
            "group",
            "list",
            "--resource-group",
            group,
            "--query",
            "[].name",
            "-o",
            "json",
        )
    )
    confirmed = False
    for name in ("foundation", "tenant-registry"):
        if name not in names:
            continue
        deployment = json.loads(
            run(
                "az",
                "deployment",
                "group",
                "show",
                "--resource-group",
                group,
                "--name",
                name,
                "--query",
                "{state:properties.provisioningState,host:properties.outputs.acrLoginServer.value}",
                "-o",
                "json",
            )
        )
        host = deployment["host"]
        if host and host != env["ACR"]:
            raise ValueError("registry differs from the tenant deployment")
        if host and deployment["state"] == "Succeeded":
            confirmed = True
    if not confirmed:
        raise ValueError("no successful registry deployment")


def check_registry() -> None:
    registry = json.loads(
        run(
            "az",
            "acr",
            "show",
            "--name",
            env["ACR"].removesuffix(".azurecr.io"),
            "--resource-group",
            env["RESOURCE_GROUP_NAME"],
            "-o",
            "json",
        )
    )
    if registry["loginServer"] != env["ACR"] or registry.get("anonymousPullEnabled") is not False:
        raise ValueError("private tenant registry required")


def retain(records: list[dict], stage: str) -> None:
    # Dedicated empty context. No checkout, scanner output or Docker credentials.
    check_registry()
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        (folder / "receipts.json").write_text(json.dumps(records, sort_keys=True))
        (folder / "Dockerfile").write_text("FROM scratch\nCOPY receipts.json /receipts.json\n")
        attempt = f"{env['GITHUB_RUN_ID']}-{env['GITHUB_RUN_ATTEMPT']}"
        tag = f"{env['ACR']}/cas-release-evidence:{attempt}-{stage}"
        run("docker", "build", "-t", tag, ".", cwd=folder)
        run("docker", "push", tag)


def scan_records(folder: Path, images: dict[str, str], stage: str) -> list[dict]:
    binary = str(folder / "trivy/trivy")
    records = []
    for service, value in images.items():
        try:
            run(
                binary,
                "image",
                "--image-src",
                "remote",
                "--platform",
                PLATFORM,
                *FLAGS,
                reference(service, value),
            )
            result = "pass"
        except (OSError, subprocess.SubprocessError):  # fmt: skip
            result = "failed"
        records.append(receipt(service, value, result))
    retain(records, stage)
    verify(records, images)
    return records


def scan(path: Path) -> None:
    check_registry()
    check_target()
    images = resolve()
    records = scan_records(path.parent, images, "scan")
    path.write_text(json.dumps(records))
    with Path(env["GITHUB_ENV"]).open("a") as out:
        for k, v in images.items():
            print(f"{k.upper()}_DIGEST={v}", file=out)


def compare(rows: list[dict], expected: str, image: str) -> dict:
    active = [r for r in rows if r["properties"]["active"] is True]
    if not active:
        return {"status": "pending"}
    revisions = [
        {
            "revision": row["name"],
            "images": [c["image"] for c in row["properties"]["template"]["containers"]],
            "trafficWeight": row["properties"].get("trafficWeight"),
        }
        for row in active
    ]
    if len(active) != 1 or len(revisions[0]["images"]) != 1:
        return {"status": "mismatch", "revisions": revisions}
    row = active[0]
    props = row["properties"]
    containers = props["template"]["containers"]
    actual = containers[0]["image"]
    status = "match" if row["name"] == expected and actual == image else "mismatch"
    if status == "match" and props.get("trafficWeight") != 100:
        status = "pending" if props.get("trafficWeight") is None else "mismatch"
    return dict(
        status=status, revision=row["name"], image=actual, trafficWeight=props.get("trafficWeight")
    )


def readback(approval: dict, image: str) -> dict:
    app = approval["app"]
    revision = approval["revision"]
    if not all(isinstance(v, str) and v.strip() for v in (app, revision)):
        raise ValueError("missing approval")
    rows = json.loads(
        run(
            "az",
            "containerapp",
            "revision",
            "list",
            "--name",
            app,
            "--resource-group",
            env["RESOURCE_GROUP_NAME"],
            "-o",
            "json",
        )
    )
    return compare(rows, revision, image)


def main(action: str, *arguments: str) -> None:
    if action == "local":
        results = [
            subprocess.run(  # noqa: S603 - fixed tools, argv only, no shell
                [str(Path(env["RUNNER_TEMP"]) / "trivy/trivy"), "image", *FLAGS, image], check=False
            ).returncode
            for image in ("cas-sage:ci", "cas-bff:ci")
        ]
        if any(results):
            raise ValueError("one or more local images failed the scan")
        return
    if action == "scanner":
        print(VERSION, CHECKSUM)
        return
    if action == "retain":
        # Keep files that must not reach the log: retain STAGE FILE...
        stage, *names = arguments
        retain([{"name": Path(n).name, "text": Path(n).read_text()} for n in names], stage)
        print(f"Kept in the tenant registry as the {stage} evidence of this run.")
        return
    path = Path(env["RUNNER_TEMP"]) / "release-receipts.json"
    if action == "scan":
        scan(path)
        return
    records = json.loads(path.read_text())
    approvals = {}
    if action == "check":
        for record in records:
            approvals[record["service"]] = record.pop("approval", {})
            record.pop("serving", None)
        # A historical comparison needs no tag lookup: the tag can legitimately move.
        env["IMAGE_TAG"] = records[0]["tag"]
        for service, record in zip(SERVICES, records, strict=True):
            env[service.upper() + "_ROOT"] = digest(record["root"])
        images = {r["service"]: digest(r["digest"]) for r in records}
    else:
        images = {k: digest(env[k.upper() + "_DIGEST"]) for k in SERVICES}
    verify(records, images)
    if action == "verify":
        check_registry()
        check_target()
        verify(records, resolve())
        return
    if action not in ("observe", "check"):
        raise ValueError("unknown action")
    if action == "observe":
        # Capture the actual apply response. The environment deployment name
        # will be reused on the next rollout.
        try:
            outputs = json.loads((path.parent / "release-approval.json").read_text())
        except (OSError, ValueError):  # fmt: skip
            outputs = {}
        for service in SERVICES:
            approvals[service] = {}
            for key, suffix in (("app", "Name"), ("revision", "Revision")):
                try:
                    value = outputs[service + "ContainerApp" + suffix]["value"]
                except (KeyError, TypeError):  # fmt: skip
                    continue
                if isinstance(value, str) and value.strip():
                    approvals[service][key] = value
    for record in records:
        k = record["service"]
        record["approval"] = approvals[k]
        try:
            observation = readback(approvals[k], reference(k, images[k]))
        except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):  # fmt: skip
            observation = {"status": "pending"}
        record["serving"] = observation
        print(k, observation["status"])
    if action == "observe":
        retain(records, "serving")
    if any(r["serving"]["status"] != "match" for r in records):
        raise ValueError("serving evidence incomplete")


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except Exception:
        if sys.argv[1:] == ["local"]:
            sys.exit("Local image scan failed. See the scanner output in this CI step.")
        sys.exit("Release image verification incomplete. Check private tenant evidence.")

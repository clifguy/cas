"""External command fixtures for the offline release workflow exercise."""

import io
import json
import os
import re
import shutil
import sys
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

commands = Path(os.environ["FAKE_COMMAND_STATE"])
state = json.loads((commands / "fixture.json").read_text())
case = os.environ["FAKE_CASE"]
cmd, *args = sys.argv
tool = Path(cmd).name


def dump(value):
    print(json.dumps(value))


def option(name):
    return args[args.index(name) + 1]


def step(name, start="2026-01-01T00:00:00Z", end="2026-01-01T00:00:05Z"):
    return dict(name=name, conclusion="success", started_at=start, completed_at=end)


def job(name, number, steps):
    return dict(
        name=name,
        id=number,
        html_url=f"https://example.test/job/{number}",
        conclusion="success",
        steps=steps,
    )


def github():
    path = args[1].split("/", 3)[3]
    if path != "actions/jobs/2/logs":
        assert "--allow-escape-sequences" not in args
    if path.startswith("deployments?"):
        sha = re.search(r"sha=([0-9a-f]+)", path)[1]
        return dump([dict(id=1 if sha == state["source"] else 2, environment="test-prod", sha=sha)])
    if path.startswith("deployments/"):
        number = int(path.split("/")[1])
        url = f"https://example.test/job/{number}"
        if case == "wrong-tenant" and number == 1:
            url = "https://example.test/job/99"
        return dump([dict(environment="test-prod", state="success", log_url=url)])
    if path == "actions/jobs/2/logs":
        log = "\x1b[36mrun 20 preparation log marker\x1b[0m\n"
        if case != "missing-commitment":
            commitment = (
                "0" * 64 if case == "wrong-commitment" else (commands / "commitment").read_text()
            )
            line = f"Recovery evidence commitment {commitment}\n"
            log += line * (2 if case == "duplicate-commitment" else 1)
        if "\x1b" in log and "--allow-escape-sequences" not in args:
            print("response contains terminal escape sequences", file=sys.stderr)
            raise SystemExit(1)
        assert args[2:] == ["--allow-escape-sequences"]
        sys.stdout.write(log)
        return
    if path.startswith("actions/workflows/ci.yml/runs?"):
        sha = os.environ["GITHUB_SHA"] if case != "wrong-ci" else "9" * 40
        return dump(
            {
                "workflow_runs": [
                    dict(
                        id=44,
                        run_attempt=1,
                        head_sha=sha,
                        conclusion="success",
                        head_branch="main",
                        event="push",
                    )
                ]
            }
        )
    match = re.fullmatch(r"actions/runs/(\d+)/attempts/(\d+)(/jobs\?per_page=100)?", path)
    assert match, path
    run_id, attempt, jobs = match.groups()
    historical = run_id == "15"
    if jobs:
        if run_id == "44":
            return dump(
                {
                    "jobs": [
                        job(
                            "container / build",
                            44,
                            [
                                step("Scan images for OS-package vulnerabilities"),
                                {
                                    **step("Run container smoke tests (SAGE + BFF)"),
                                    "conclusion": "skipped"
                                    if case == "skipped-smoke"
                                    else "success",
                                },
                                step(
                                    "Real embedding contention and interrupted recovery "
                                    "at production allocation"
                                ),
                            ],
                        )
                    ]
                }
            )
        if historical:
            return dump(
                {
                    "jobs": [
                        job(
                            "deploy",
                            1,
                            [
                                step(name)
                                for name in (
                                    "Scan final production images",
                                    "Verify both scan receipts before apply",
                                    "Deploy (Bicep apply)",
                                    "Post-deploy preflight gate",
                                    "Compare serving revisions to private scan receipts",
                                )
                            ],
                        ),
                        job(
                            "build / build",
                            3,
                            [
                                step(name)
                                for name in (
                                    "Build SAGE image",
                                    "Build BFF image",
                                    "Capture pushed manifests",
                                )
                            ],
                        ),
                    ]
                }
            )
        return dump(
            {
                "jobs": [
                    job(
                        "Prepare initial tenant images only (no rollout)",
                        2,
                        [
                            step("Prepare and scan the selected recovery pair"),
                        ],
                    )
                ]
            }
        )
    age = 8 if case == "stale-preparation" else 0
    dump(
        dict(
            id=int(run_id),
            run_attempt=1,
            repository={"full_name": "example/cas"},
            head_repository={"full_name": "example/cas"},
            path=".github/workflows/infra.yml",
            head_branch="main",
            event="workflow_dispatch",
            status="completed",
            conclusion="success",
            head_sha=state["source"] if historical else state["main"],
            updated_at=(datetime.now(UTC) - timedelta(days=age, minutes=1)).isoformat(),
        )
    )


def azure():
    prefix = tuple(args[:3])
    if args[:2] == ["group", "exists"]:
        print("true")
    elif args[:2] == ["group", "show"]:
        tags = {"project": "CAS", "casPostgresMigration": "serving:pg17"}
        query = option("--query")
        if query == "tags":
            dump(tags)
        elif query == "tags.casPostgresMigration":
            print(tags["casPostgresMigration"])
        else:
            raise AssertionError(args)
    elif args[:2] == ["acr", "login"]:
        pass
    elif args[:2] == ["acr", "show"]:
        dump({"loginServer": state["registry"], "anonymousPullEnabled": False})
    elif prefix == ("acr", "repository", "show"):
        image = option("--image")
        if image.startswith("cas-release-evidence:"):
            suffix = image.split(":")[1]
            digest = state["evidence"].get(suffix)
            if not digest or (case == "missing-evidence" and suffix == "15-1-serving"):
                raise SystemExit(1)
            dump(
                {
                    "digest": digest,
                    "createdTime": "2026-01-01T00:00:01Z",
                    "lastUpdateTime": "2026-01-01T00:00:02Z",
                }
            )
        else:
            print(state["forward"][image.split(":")[0]])
    elif prefix == ("deployment", "group", "list"):
        dump(["foundation"])
    elif prefix == ("deployment", "group", "show"):
        dump({"host": state["registry"], "state": "Succeeded"})
    elif prefix == ("deployment", "sub", "show"):
        query = option("--query")
        if query.startswith("properties.{server:"):
            dump(
                {
                    "server": "psql-test-pg17",
                    "database": "sage",
                    "major": state["major"],
                    "parameters": {
                        "resourceGroupName": {"value": "tenant-test"},
                        "postgresGeneration": {"value": "pg17"},
                    },
                }
            )
        elif "bootstrapJobName" in query:
            print("job-pg-bootstrap-test")
        elif "maintenanceJobName" in query:
            print("job-maintenance-test")
        elif "sageContainerAppName" in query:
            print("ca-sage-test")
        elif "sageContainerAppRevision" in query:
            print("ca-sage-test--active")
        else:
            raise AssertionError(args)
    elif prefix == ("postgres", "flexible-server", "show"):
        print(state["major"])
    elif prefix in {("deployment", "sub", "what-if"), ("deployment", "sub", "create")}:
        files = [Path(value[1:]) for value in args if value.startswith("@")]
        params = json.loads(files[0].read_text())["parameters"] if files else None
        call = dict(args=args, params=params)
        (commands / args[2]).write_text(json.dumps(call))
        if args[2] == "create":
            return dump({})
        group = {
            "resourceId": "/subscriptions/test/resourceGroups/tenant-test",
            "changeType": "NoChange",
            "delta": None,
        }
        if case == "fence-drift":
            group.update(
                changeType="Modify",
                before={"tags": {"casPostgresMigration": "serving:pg17"}},
                after={"tags": {}},
                delta=None,
            )
        if case == "unknown-group":
            group.update(changeType="Modify", before={}, after={}, delta=None)
        if case == "contradictory-group":
            group.update(
                before={"tags": {"casPostgresMigration": "serving:pg17"}},
                after={"tags": {}},
                delta=None,
            )
        if case == "unchanged-group":
            tags = {"casPostgresMigration": "serving:pg17"}
            group.update(changeType="Modify", before={"tags": tags}, after={"tags": tags})
        if case == "delete-group":
            group.update(changeType="Delete", delta=None)
        return dump({"changes": [group], "potentialChanges": None})
    elif prefix == ("containerapp", "job", "list"):
        assert "job-pg-migration" in option("--query")
    elif prefix == ("containerapp", "job", "show"):
        name = option("--name")
        if case == "missing-job":
            raise SystemExit(1)
        print(name)
    elif args[:4] == ["containerapp", "job", "execution", "list"]:
        assert option("--query") == "[].{status:properties.status}"
        name = option("--name")
        conditions = {
            ("active-maintenance", "job-maintenance-test"): "Running",
            ("active-bootstrap", "job-pg-bootstrap-test"): "Running",
            ("unknown-job", "job-maintenance-test"): None,
        }
        if case == "job-query-failed":
            raise SystemExit(1)
        return dump([{"status": conditions.get((case, name), "Succeeded")}])
    elif args[:4] == ["containerapp", "job", "execution", "show"]:
        print("Succeeded")
    elif prefix == ("containerapp", "revision", "show"):
        app = option("--name")
        service = "sage" if app == "ca-sage-test" else "bff"
        digest = state["images"][state["original"][service]]
        if case == "serving-drift" and service == "bff":
            digest = state["images"][state["original"]["sage"]]
        dump(
            {
                "name": option("--revision"),
                "created": "2026-01-01T00:00:02Z",
                "containers": [f"{state['registry']}/{service}@{digest}"],
            }
        )
    elif prefix == ("containerapp", "revision", "list"):
        print("ca-sage-test--active")
    elif prefix in {("containerapp", "job", "update"), ("containerapp", "job", "logs")}:
        pass
    elif prefix == ("containerapp", "job", "start"):
        print("test-execution")
    elif args[0] == "login":
        pass
    else:
        raise AssertionError(args)


def container():
    if args[:3] == ["buildx", "imagetools", "inspect"]:
        digest = args[-1].split("@")[1]
        dump(
            {
                "manifests": [
                    {
                        "platform": {"os": "linux", "architecture": "amd64"},
                        "digest": state["images"][digest],
                    }
                ]
            }
        )
    elif args[:2] == ["buildx", "build"]:
        recipe = Path(option("-f")).read_text()
        assert recipe.count("ARG APT_REFRESH") == 1
        assert "dpkg --compare-versions" in recipe
        service = option("-t").split("/")[-1].split(":")[0]
        Path(option("--metadata-file")).write_text(
            json.dumps({"containerimage.digest": state["patched"][service]})
        )
    elif args[0] == "build":
        stage = option("-t").split(":")[1]
        shutil.copyfile("receipts.json", commands / stage)
    elif args[0] == "create":
        print(
            next(
                key for key, digest in state["evidence"].items() if digest == args[-2].split("@")[1]
            )
        )
    elif args[0] == "cp":
        evidence = args[1].split(":")[0]
        if case == "mixed-pair" and evidence == "15-1-serving":
            records = json.loads((commands / evidence).read_text())
            records[1]["root"] = records[0]["root"]
            Path(args[2]).write_text(json.dumps(records))
        else:
            shutil.copyfile(commands / evidence, args[2])
    elif args[0] in {"pull", "push", "rm"}:
        pass
    else:
        raise AssertionError(args)


def git():
    if args[0] == "merge-base":
        assert args[2] in (state["source"], state["main"])
    elif args[0] == "describe":
        print(f"v1.0.0-0-g{state['source'][:7]}")
    elif args[0] == "show" and args[1].endswith(".trivyignore.yaml"):
        sys.stdout.write(Path(".trivyignore.yaml").read_text())
    elif args[0] == "show" and args[1].endswith("release_images.py"):
        print(f'VERSION = "{state["scanner"]}"')
    elif args[0] == "archive":
        with tarfile.open(option("-o"), "w") as archive:
            for name in ("Dockerfile", "Dockerfile.bff"):
                recipe = b"FROM python-base AS runtime\n"
                if name == "Dockerfile":
                    recipe += b"ARG APT_REFRESH\n"
                entry = tarfile.TarInfo(name)
                entry.size = len(recipe)
                archive.addfile(entry, io.BytesIO(recipe))
    else:
        raise AssertionError(args)


def scanner():
    assert args[:6] == ["image", "--image-src", "remote", "--platform", "linux/amd64", "--scanners"]
    digest = args[-1].split("@")[1]
    if (
        case in {"scan-failed", "preparation-scan-failed"}
        and digest == state["images"][state["patched"]["bff"]]
    ):
        raise SystemExit(1)


if __name__ == "__main__":
    with (commands / "calls").open("a") as log:
        print(json.dumps([tool, *args]), file=log)
    if tool == "curl":
        shutil.copyfile(commands / "scanner.tar.gz", option("-o"))
    elif tool == "sha256sum":
        assert args == ["-c", "-"]
    elif tool == "timeout":
        assert args[1] == "az"
        args = args[2:]
        azure()
    else:
        {"az": azure, "docker": container, "gh": github, "git": git, "trivy": scanner}[tool]()

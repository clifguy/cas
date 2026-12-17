"""Select and corroborate a historical tenant image pair before hosted writes."""

from __future__ import annotations

import ast
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

if __package__:
    from . import release_images as release
else:
    import release_images as release

run = release.run
env = release.env
SERVICES = release.SERVICES
INFRA = ".github/workflows/infra.yml"
PREPARE_JOB = "Prepare initial tenant images only (no rollout)"
REBUILD_SOURCE = "aa9a4a82f9e7f92bae2db15f3eae20d21f624531"
ID = r"[1-9][0-9]{0,19}"
SHA = r"[0-9a-f]{40}"
SECURITY_START = "ARG APT_REFRESH"
SECURITY_END = "# End shadow security update"


def dispatch_mode(
    source_run: str,
    attempt: str,
    prepare: bool,
    convert: bool,
    order: str,
    update: bool,
    prepared: str,
    rebuild: bool,
) -> str:
    selected = bool(source_run or attempt)
    if selected and not (re.fullmatch(ID, source_run) and re.fullmatch(ID, attempt)):
        raise ValueError("select one successful deployment run and attempt")
    if prepared and not re.fullmatch(f"{ID}-{ID}", prepared):
        raise ValueError("select one recovery preparation run and attempt")
    if convert:
        if prepare or update or rebuild or not (selected and prepared):
            raise ValueError(
                "conversion requires a prepared recovery pair and no other database change"
            )
        return "landing"
    if (
        order
        or (prepared and (not selected or prepare))
        or (rebuild and not (selected and prepare))
    ):
        raise ValueError("incompatible recovery options")
    if selected and update:
        raise ValueError("recovery cannot change the database extension")
    if prepare:
        return "prepare" if selected else "forward"
    return "rollback" if selected else "forward"


def mode() -> str:
    change = dispatch_mode(
        env["RECOVERY_RUN"],
        env["RECOVERY_ATTEMPT"],
        env["PREPARE_ONLY"] == "true",
        env["LANDING_CONVERSION"] == "true",
        env["LANDING_ORDER"],
        env["VECTOR_UPDATE"] == "true",
        env["RECOVERY_PREPARATION"],
        env["REBUILD_RECOVERY"] == "true",
    )
    if env["GITHUB_REF"] != "refs/heads/main":
        raise ValueError("release dispatch must execute on main")
    return change


def timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def gh_json(path: str) -> dict | list:
    return json.loads(run("gh", "api", f"repos/{env['GITHUB_REPOSITORY']}/{path}"))


def forge_attempt(run_id: str, attempt: str) -> tuple[dict, list[dict]]:
    path = f"actions/runs/{run_id}/attempts/{attempt}"
    detail = gh_json(path)
    repo = env["GITHUB_REPOSITORY"]
    if (
        str(detail["id"]) != run_id
        or str(detail["run_attempt"]) != attempt
        or detail["repository"]["full_name"] != repo
        or detail["head_repository"]["full_name"] != repo
        or detail["path"] != INFRA
        or detail["head_branch"] != "main"
        or detail["event"] != "workflow_dispatch"
        or detail["status"] != "completed"
        or detail["conclusion"] != "success"
        or not re.fullmatch(SHA, detail["head_sha"])
    ):
        raise ValueError("untrusted historical workflow attempt")
    run("git", "merge-base", "--is-ancestor", detail["head_sha"], env["GITHUB_SHA"])
    return detail, gh_json(path + "/jobs?per_page=100")["jobs"]


def successful_job(jobs: list[dict], name: str, required: tuple[str, ...]) -> dict:
    matching = [job for job in jobs if job["name"] == name and job["conclusion"] == "success"]
    if len(matching) != 1:
        raise ValueError("required historical job did not succeed")
    job = matching[0]
    for step in required:
        if (
            len(
                [
                    row
                    for row in job["steps"]
                    if row["name"] == step and row["conclusion"] == "success"
                ]
            )
            != 1
        ):
            raise ValueError("required historical step did not succeed")
    return job


def verify_environment(sha: str, job: dict) -> None:
    environment = env["DEPLOY_ENVIRONMENT"]
    query = urlencode({"sha": sha, "environment": environment, "per_page": 100})
    deployments = gh_json("deployments?" + query)
    for deployment in deployments:
        if deployment["environment"] != environment or deployment["sha"] != sha:
            continue
        statuses = gh_json(f"deployments/{deployment['id']}/statuses?per_page=100")
        if any(
            status["environment"] == environment
            and status["state"] == "success"
            and status["log_url"] == job["html_url"]
            for status in statuses
        ):
            return
    raise ValueError("selected attempt has no successful deployment in this environment")


def private_records(run_id: str, attempt: str, stage: str, step: dict | None = None) -> list[dict]:
    # Read a single immutable evidence manifest. Never run the receipt image.
    registry = env["ACR"]
    store = "cas-release-evidence"
    metadata = json.loads(
        run(
            "az",
            "acr",
            "repository",
            "show",
            "--name",
            registry.removesuffix(".azurecr.io"),
            "--image",
            f"{store}:{run_id}-{attempt}-{stage}",
            "-o",
            "json",
        )
    )
    if step:
        # GitHub dates are whole seconds, while ACR records fractional seconds.
        start = timestamp(step["started_at"])
        end = timestamp(step["completed_at"]) + timedelta(seconds=1)
        if not all(
            start <= timestamp(metadata[key]) < end for key in ("createdTime", "lastUpdateTime")
        ):
            raise ValueError("private evidence was not produced by the selected step")
    image = f"{registry}/{store}@{release.digest(metadata['digest'])}"
    run("docker", "pull", "--platform", release.PLATFORM, image)
    container = run("docker", "create", "--platform", release.PLATFORM, image, "/unused")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "receipts.json"
            run("docker", "cp", f"{container}:/receipts.json", str(path))
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 32_768:
                raise ValueError("invalid receipt file")
            return json.loads(path.read_text())
    finally:
        run("docker", "rm", container)


def historical_pair(
    scans: list[dict],
    serving: list[dict],
    sha: str,
    run_id: str,
    attempt: str,
    version: str,
    scanner: str,
) -> dict[str, str]:
    if len(scans) != len(SERVICES) or len(serving) != len(SERVICES):
        raise ValueError("incomplete historical image pair")
    roots = {}
    for service, scan, served in zip(SERVICES, scans, serving, strict=True):
        keys = {
            "service",
            "registry",
            "tag",
            "sha",
            "run",
            "attempt",
            "platform",
            "root",
            "digest",
            "scanner",
            "policy",
            "result",
        }
        expected = {
            "service": service,
            "registry": env["ACR"],
            "sha": sha,
            "run": run_id,
            "attempt": attempt,
            "platform": release.PLATFORM,
            "result": "pass",
            "scanner": f"trivy {scanner}",
            "tag": f"{version}-{sha[:7]}",
        }
        if (
            set(scan) != keys
            or {key: scan[key] for key in expected} != expected
            or set(served) != keys | {"approval", "serving"}
            or {key: served[key] for key in keys} != scan
        ):
            raise ValueError("historical scan and serving evidence disagree")
        app_base = "ca-sage" if service == "sage" else "ca-cas-bff"
        app = f"{app_base}-{env['ENVIRONMENT_NAME']}"
        approval = served["approval"]
        revision = approval["revision"]
        if (
            approval["app"] != app
            or not re.fullmatch(re.escape(app) + r"--[a-z0-9-]+", revision)
            or served["serving"]
            != {
                "status": "match",
                "revision": revision,
                "trafficWeight": 100,
                "image": release.reference(service, scan["digest"]),
            }
        ):
            raise ValueError("untrusted historical serving receipt")
        roots[service] = release.digest(scan["root"])
    return roots


def corroborate_revisions(serving: list[dict], apply: dict) -> None:
    for record in serving:
        approval = record["approval"]
        name = approval["revision"]
        revision = json.loads(
            run(
                "az",
                "containerapp",
                "revision",
                "show",
                "--resource-group",
                env["RESOURCE_GROUP_NAME"],
                "--name",
                approval["app"],
                "--revision",
                name,
                "--query",
                "{name:name,created:properties.createdTime,containers:properties.template.containers[].image}",
                "-o",
                "json",
            )
        )
        if (
            revision["name"] != name
            or revision["containers"] != [record["serving"]["image"]]
            or not timestamp(apply["started_at"])
            <= timestamp(revision["created"])
            <= timestamp(apply["completed_at"])
        ):
            raise ValueError("Azure revision did not originate in the selected apply")


def manifest_pair(roots: dict[str, str]) -> dict[str, str]:
    return {service: release.inspect_platform(service, roots[service]) for service in SERVICES}


def historical_build_identity(sha: str) -> tuple[str, str]:
    # Resolve the same VCS version stamp as the production build without
    # importing any Python from the historical tree.
    described = run("git", "describe", "--long", "--tags", "--match", "v*", sha)
    match = re.fullmatch(r"v(\d+)\.(\d+)(?:\.\d+)?-(\d+)-g[0-9a-f]+", described)
    if match is None:
        raise ValueError("historical release version is unavailable")
    version = ".".join(match.groups())
    source = ast.parse(run("git", "show", f"{sha}:deploy/release_images.py"))
    scanner = [
        ast.literal_eval(node.value)
        for node in source.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "VERSION" for target in node.targets)
    ]
    if (
        len(scanner) != 1
        or not isinstance(scanner[0], str)
        or not re.fullmatch(r"\d+\.\d+\.\d+", scanner[0])
    ):
        raise ValueError("historical scanner version is unavailable")
    return version, scanner[0]


def historical() -> tuple[dict, dict[str, str], str]:
    run_id, attempt = env["RECOVERY_RUN"], env["RECOVERY_ATTEMPT"]
    detail, jobs = forge_attempt(run_id, attempt)
    job = successful_job(
        jobs,
        "deploy",
        (
            "Scan final production images",
            "Verify both scan receipts before apply",
            "Deploy (Bicep apply)",
            "Post-deploy preflight gate",
            "Compare serving revisions to private scan receipts",
        ),
    )
    successful_job(
        jobs, "build / build", ("Build SAGE image", "Build BFF image", "Capture pushed manifests")
    )
    sha = detail["head_sha"]
    verify_environment(sha, job)
    steps = {row["name"]: row for row in job["steps"]}
    scans = private_records(run_id, attempt, "scan", steps["Scan final production images"])
    serving = private_records(
        run_id, attempt, "serving", steps["Compare serving revisions to private scan receipts"]
    )
    version, scanner = historical_build_identity(sha)
    roots = historical_pair(scans, serving, sha, run_id, attempt, version, scanner)
    policy_bytes = subprocess.run(  # noqa: S603 - fixed tool and validated source SHA
        ["git", "show", f"{sha}:.trivyignore.yaml"],  # noqa: S607 - runner Git
        capture_output=True,
        check=True,
        timeout=60,
    ).stdout
    source_policy = hashlib.sha256(policy_bytes).hexdigest()
    if any(
        row["policy"] != {"flags": release.FLAGS, "ignore_sha256": source_policy} for row in scans
    ):
        raise ValueError("historical scanner policy mismatch")
    if manifest_pair(roots) != {row["service"]: row["digest"] for row in scans}:
        raise ValueError("historical registry platform changed")
    corroborate_revisions(serving, steps["Deploy (Bicep apply)"])
    source = {"run": run_id, "attempt": attempt, "sha": sha, "roots": roots}
    return source, roots, version


def patch() -> str:
    blocks = []
    for path in (Path("Dockerfile"), Path("Dockerfile.bff")):
        body = path.read_text()
        blocks.append(
            body[body.index(SECURITY_START) : body.index(SECURITY_END) + len(SECURITY_END)]
        )
    if blocks[0] != blocks[1]:
        raise ValueError("reviewed security instructions diverged")
    return blocks[0]


def rebuild(sha: str, version: str, instructions: str) -> dict[str, str]:
    # Only this reviewed production tree is eligible for the patch. Export it
    # without a worktree or credentials, and execute its recipes only in BuildKit.
    if sha != REBUILD_SOURCE:
        raise ValueError("no reviewed security patch for this production source")
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        tarball = folder / "source.tar"
        run("git", "archive", "-o", str(tarball), sha)
        context = folder / "context"
        context.mkdir()
        run("tar", "-xf", str(tarball), "-C", str(context))
        roots = {}
        for service in SERVICES:
            path = context / ("Dockerfile" if service == "sage" else "Dockerfile.bff")
            recipe = path.read_text()
            anchor = "FROM python-base AS runtime\n"
            if recipe.count(anchor) != 1:
                raise ValueError("reviewed recovery recipe has changed")
            if service == "sage":
                original_arg = "ARG APT_REFRESH\n"
                if recipe.count(original_arg) != 1:
                    raise ValueError("reviewed recovery build argument has changed")
                recipe = recipe.replace(original_arg, "")
            path.write_text(recipe.replace(anchor, f"{anchor}\n{instructions}\n"))
            metadata = folder / f"{service}.json"
            tag = f"recovery-{env['GITHUB_RUN_ID']}-{env['GITHUB_RUN_ATTEMPT']}"
            args = ["--build-arg", f"SAGE_BUILD_VERSION={version}"]
            day = datetime.now(UTC).date().isoformat()
            if service == "sage":
                args += [
                    "--build-arg",
                    f"SAGE_BUILD_IDENTITY={sha[:7]}",
                ]
            run(
                "docker",
                "buildx",
                "build",
                "--platform",
                release.PLATFORM,
                "--push",
                "--provenance=mode=min",
                "--metadata-file",
                str(metadata),
                "--build-arg",
                f"APT_REFRESH={day}",
                *args,
                "-f",
                str(path),
                "-t",
                f"{env['ACR']}/{service}:{tag}",
                str(context),
                timeout=1800,
            )
            roots[service] = release.digest(
                json.loads(metadata.read_text())["containerimage.digest"]
            )
    return roots


def record_hash(records: list[dict]) -> str:
    return hashlib.sha256(json.dumps(records, sort_keys=True).encode()).hexdigest()


def preparation(source: dict, roots: dict[str, str], instructions: str) -> None:
    images, scans = fresh_scan(roots, "recovery-scan")
    settings = {
        "repository": env["GITHUB_REPOSITORY"],
        "environment": env["DEPLOY_ENVIRONMENT"],
        "registry": env["ACR"],
        "source": source,
        "build_sha": env["GITHUB_SHA"],
        "run": env["GITHUB_RUN_ID"],
        "attempt": env["GITHUB_RUN_ATTEMPT"],
        "roots": roots,
        "images": images,
        "patch_sha256": hashlib.sha256(instructions.encode()).hexdigest() if instructions else "",
        "scans": scans,
    }
    records = [settings]
    release.retain(records, "recovery")
    print(f"Recovery evidence commitment {record_hash(records)}")


def prepared_roots(source: dict) -> dict[str, str]:
    run_id, attempt = env["RECOVERY_PREPARATION"].split("-")
    detail, jobs = forge_attempt(run_id, attempt)
    if not timedelta(0) <= datetime.now(UTC) - timestamp(detail["updated_at"]) <= timedelta(days=7):
        raise ValueError("recovery preparation is stale")
    step_name = "Prepare and scan the selected recovery pair"
    job = successful_job(jobs, PREPARE_JOB, (step_name,))
    verify_environment(detail["head_sha"], job)
    step = next(row for row in job["steps"] if row["name"] == step_name)
    records = private_records(run_id, attempt, "recovery", step)
    log = run(
        "gh",
        "api",
        f"repos/{env['GITHUB_REPOSITORY']}/actions/jobs/{job['id']}/logs",
        "--allow-escape-sequences",
    )
    if (
        len(re.findall(r"Recovery evidence commitment " + record_hash(records) + r"(?:\s|$)", log))
        != 1
    ):
        raise ValueError("recovery evidence commitment missing from the trusted preparation job")
    (record,) = records
    expected = {
        "source": source,
        "repository": env["GITHUB_REPOSITORY"],
        "environment": env["DEPLOY_ENVIRONMENT"],
        "registry": env["ACR"],
        "run": run_id,
        "attempt": attempt,
        "build_sha": detail["head_sha"],
    }
    if any(record[key] != value for key, value in expected.items()):
        raise ValueError("recovery preparation does not identify this tenant and source")
    roots = record["roots"]
    expected_patch = hashlib.sha256(patch().encode()).hexdigest()
    if roots != source["roots"] and (
        source["sha"] != REBUILD_SOURCE or record["patch_sha256"] != expected_patch
    ):
        raise ValueError("recovery rebuild patch mismatch")
    if record["images"] != manifest_pair(roots) or [
        (row["service"], row["root"], row["digest"], row["result"]) for row in record["scans"]
    ] != [(service, roots[service], record["images"][service], "pass") for service in SERVICES]:
        raise ValueError("recovery preparation pair does not match current registry")
    return roots


def fresh_scan(roots: dict[str, str], stage: str) -> tuple[dict[str, str], list[dict]]:
    keys = ("IMAGE_TAG", "SAGE_ROOT", "BFF_ROOT", "RELEASE_HISTORICAL")
    previous = {key: env.get(key) for key in keys}
    try:
        env.update(
            IMAGE_TAG="", SAGE_ROOT=roots["sage"], BFF_ROOT=roots["bff"], RELEASE_HISTORICAL="true"
        )
        images = release.resolve()
        scans = release.scan_records(Path(env["RUNNER_TEMP"]), images, stage)
        return images, scans
    finally:
        for key, value in previous.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value


def green_forward_ci() -> None:
    sha = env["GITHUB_SHA"]
    path = f"actions/workflows/ci.yml/runs?event=push&branch=main&head_sha={sha}&per_page=1"
    (latest,) = gh_json(path)["workflow_runs"]
    if (
        latest["head_sha"] != sha
        or latest["conclusion"] != "success"
        or latest["head_branch"] != "main"
        or latest["event"] != "push"
    ):
        raise ValueError("conversion requires successful CI for the exact forward main revision")
    attempt = f"actions/runs/{latest['id']}/attempts/{latest['run_attempt']}"
    jobs = gh_json(attempt + "/jobs?per_page=100")["jobs"]
    successful_job(
        jobs,
        "container / build",
        (
            "Scan images for OS-package vulnerabilities",
            "Run container smoke tests (SAGE + BFF)",
            "Real embedding contention and interrupted recovery at production allocation",
        ),
    )


def existing_database() -> tuple[str, str]:
    deployment = json.loads(
        run(
            "az",
            "deployment",
            "sub",
            "show",
            "--name",
            env["ENVIRONMENT_NAME"],
            "--query",
            "properties.{server:outputs.postgresServerName.value,database:outputs.postgresDatabaseName.value,major:outputs.postgresServerMajor.value,parameters:parameters}",
            "-o",
            "json",
        )
    )
    parameters = deployment["parameters"]
    server, database = deployment["server"], deployment["database"]
    if (
        parameters["resourceGroupName"]["value"] != env["RESOURCE_GROUP_NAME"]
        or parameters["postgresGeneration"]["value"] != env["POSTGRES_GENERATION"]
        or not re.fullmatch(r"psql-[a-z0-9-]+", server)
        or not re.fullmatch(r"[a-z][a-z0-9_]+", database)
    ):
        raise ValueError("rollback must reuse the currently selected tenant database")
    live = run(
        "az",
        "postgres",
        "flexible-server",
        "show",
        "--resource-group",
        env["RESOURCE_GROUP_NAME"],
        "--name",
        server,
        "--query",
        "version",
        "-o",
        "tsv",
    )
    versions = json.loads(Path("versions.json").read_text())["postgres"]
    major = (
        versions["migration"]["target_major"]
        if env["POSTGRES_GENERATION"]
        else versions["deploy_major"]
    )
    if live != str(major) or live != str(deployment["major"]):
        raise ValueError("rollback cannot change the database major")
    return server, database


def preview_entries(value: object) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise ValueError("rollback preview contains malformed changes")
    return value


def migration_fence(tags: object) -> object:
    if isinstance(tags, dict):
        return next(
            (value for key, value in tags.items() if key.lower() == "caspostgresmigration"),
            None,
        )
    return None


def verify_fence_delta(deltas: list[dict]) -> None:
    for delta in deltas:
        path = delta.get("path")
        if not isinstance(path, str) or not path:
            raise ValueError("rollback preview contains a malformed property change")
        if "caspostgresmigration" in path.lower() or (
            path.lower() == "tags"
            and migration_fence(delta.get("before")) != migration_fence(delta.get("after"))
        ):
            raise ValueError("rollback preview includes a migration fence change")
        verify_fence_delta(preview_entries(delta.get("children")))


def verify_rollback_preview(preview: dict) -> None:
    # The rollback template does not deploy Postgres. Refuse any preview that
    # indicates a change to its resources or to the migration fence.
    if not isinstance(preview, dict) or not isinstance(preview.get("changes"), list):
        raise ValueError("rollback preview is missing the resource changes")
    changes = preview_entries(preview["changes"]) + preview_entries(preview.get("potentialChanges"))
    for row in changes:
        resource = row.get("resourceId")
        change_type = row.get("changeType")
        if not isinstance(resource, str) or not resource or not isinstance(change_type, str):
            raise ValueError("rollback preview contains a malformed resource change")
        if "/providers/microsoft.dbforpostgresql/" in resource.lower() and change_type not in {
            "NoChange",
            "Ignore",
        }:
            raise ValueError("rollback preview includes a database resource change")
        deltas = preview_entries(row.get("delta"))
        verify_fence_delta(deltas)
        group = f"/resourcegroups/{env['RESOURCE_GROUP_NAME'].lower()}"
        if resource.lower().endswith(group):
            before, after = row.get("before"), row.get("after")
            if change_type in {"NoChange", "Ignore"} and before is None and after is None:
                continue
            if (
                change_type not in {"Modify", "NoChange", "Ignore"}
                or not isinstance(before, dict)
                or not isinstance(after, dict)
            ):
                raise ValueError("rollback preview cannot establish the target resource group")
            before_tags, after_tags = before.get("tags", {}), after.get("tags", {})
            if not isinstance(before_tags, dict) or not isinstance(after_tags, dict):
                raise ValueError("rollback preview contains malformed resource group tags")
            generation = env["POSTGRES_GENERATION"]
            expected = f"serving:{generation}" if generation else None
            if (migration_fence(before_tags), migration_fence(after_tags)) != (expected, expected):
                raise ValueError("rollback preview includes an unexpected migration fence")


def require_database_jobs_idle() -> None:
    # The workflow slot ends on cancellation. The Azure executions it started
    # can still hold an offline window, including across a failed runner poll.
    group = env["RESOURCE_GROUP_NAME"]
    environment = env["ENVIRONMENT_NAME"]
    for prefix in ("job-maintenance", "job-pg-bootstrap"):
        name = f"{prefix}-{environment}"
        common = ("--resource-group", group, "--name", name)
        if (
            run("az", "containerapp", "job", "show", *common, "--query", "name", "-o", "tsv")
            != name
        ):
            raise ValueError("cannot establish the tenant database job identity")
        executions = json.loads(
            run(
                "az",
                "containerapp",
                "job",
                "execution",
                "list",
                *common,
                "--query",
                "[].{status:properties.status}",
                "-o",
                "json",
            )
        )
        # A projection of status alone drops nulls, making an unknown job
        # execution look like an empty list.
        if not isinstance(executions, list) or any(
            not isinstance(row, dict) or row.get("status") not in ("Succeeded", "Failed", "Stopped")
            for row in executions
        ):
            raise ValueError("a tenant maintenance or bootstrap execution is active or unknown")


def preserve_database(change: str) -> None:
    require_database_jobs_idle()
    server, database = existing_database()
    tags = json.loads(
        run(
            "az",
            "group",
            "show",
            "--name",
            env["RESOURCE_GROUP_NAME"],
            "--query",
            "tags",
            "-o",
            "json",
        )
    )
    if not isinstance(tags, dict):
        raise ValueError("rollback requires known resource group tags")
    generation = env["POSTGRES_GENERATION"]
    state = tags.get("casPostgresMigration")
    if state != (f"serving:{generation}" if generation else None):
        raise ValueError("recovery requires an already-serving database with no active cutover")
    parameters = {"rollbackResourceGroupTags": {"value": tags}}
    if change == "rollback":
        parameters["rollbackPostgresServerName"] = {"value": server}
        parameters["rollbackPostgresDatabaseName"] = {"value": database}
    else:
        parameters["preserveMigrationFence"] = {"value": True}
    path = Path(env["RUNNER_TEMP"]) / "release-existing-parameters.json"
    path.write_text(
        json.dumps(
            {
                "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#",
                "contentVersion": "1.0.0.0",
                "parameters": parameters,
            }
        )
    )


def main(action: str) -> None:
    change = mode()
    if action == "dispatch":
        with Path(env["GITHUB_OUTPUT"]).open("a") as output:
            print(f"mode={change}", file=output)
        return
    if action == "what-if":
        verify_rollback_preview(
            json.loads((Path(env["RUNNER_TEMP"]) / "release-what-if").read_text())
        )
        return
    if change == "forward":
        return
    release.check_registry()
    release.check_target()
    source, roots, version = historical()
    if change == "prepare":
        instructions = patch() if env["REBUILD_RECOVERY"] == "true" else ""
        if instructions:
            roots = rebuild(source["sha"], version, instructions)
        preparation(source, roots, instructions)
        return
    if env["RECOVERY_PREPARATION"]:
        roots = prepared_roots(source)
    preserve_database(change)
    if change == "landing":
        green_forward_ci()
        fresh_scan(roots, "recovery-eligibility")
        return
    release.retain(
        [{"source": source, "selected_roots": roots, "preparation": env["RECOVERY_PREPARATION"]}],
        "selection",
    )
    with Path(env["GITHUB_ENV"]).open("a") as output:
        print(
            f"RELEASE_HISTORICAL=true\nIMAGE_TAG=\nSAGE_ROOT={roots['sage']}\nBFF_ROOT={roots['bff']}",
            file=output,
        )


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):  # fmt: skip
        sys.exit("Recovery selection or eligibility failed. No rollout was approved by this step.")

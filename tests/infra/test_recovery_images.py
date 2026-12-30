"""Recovery dispatch and receipt boundaries exercised without tenant access."""

import copy

import pytest

from deploy import release_images
from tests.infra._workflow import workflow


@pytest.mark.parametrize(
    ("run", "attempt", "prepare", "update", "prepared", "rebuild", "expected"),
    [
        ("", "", False, False, "", False, "forward"),
        ("15", "2", False, False, "", False, "rollback"),
        ("15", "2", False, False, "38-1", False, "rollback"),
        ("15", "2", True, False, "", True, "prepare"),
        ("15", "", False, False, "", False, None),
        ("15", "0", False, False, "", False, None),
        ("15", "2", False, True, "", False, None),
        ("15", "2", False, False, "", True, None),
        ("", "", False, False, "38-1", False, None),
        ("15", "2", True, False, "38-1", False, None),
    ],
)
def test_dispatch_mode(run, attempt, prepare, update, prepared, rebuild, expected):
    from deploy.recovery_images import dispatch_mode

    args = (run, attempt, prepare, update, prepared, rebuild)
    if expected is None:
        with pytest.raises(ValueError):
            dispatch_mode(*args)
    else:
        assert dispatch_mode(*args) == expected


@pytest.fixture
def historical(monkeypatch):
    env = {
        "ACR": "test.azurecr.io",
        "IMAGE_TAG": "3.12.0-abcdef0",
        "GITHUB_SHA": "abcdef0" + "1" * 33,
        "GITHUB_RUN_ID": "15",
        "GITHUB_RUN_ATTEMPT": "2",
        "SAGE_ROOT": "sha256:" + "a" * 64,
        "BFF_ROOT": "sha256:" + "b" * 64,
        "ENVIRONMENT_NAME": "test",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    scans = [
        release_images.receipt(service, "sha256:" + letter * 64, "pass")
        for service, letter in zip(release_images.SERVICES, "cd", strict=True)
    ]
    serving = copy.deepcopy(scans)
    for service, row in zip(release_images.SERVICES, serving, strict=True):
        app = "ca-sage-test" if service == "sage" else "ca-cas-bff-test"
        row["approval"] = {"app": app, "revision": app + "--abc"}
        row["serving"] = {
            "status": "match",
            "revision": app + "--abc",
            "image": release_images.reference(service, row["digest"]),
            "trafficWeight": 100,
        }
    return env, scans, serving


@pytest.mark.parametrize(
    "change",
    [
        "valid",
        "wrong-tenant",
        "mixed-root",
        "failed-scan",
        "stale-attempt",
        "missing",
        "serving-drift",
        "wrong-source",
        "wrong-tag",
        "wrong-scanner",
    ],
)
def test_historical_receipts_match_the_selected_attempt(historical, change):
    from deploy.recovery_images import historical_pair

    env, scans, serving = historical
    if change == "wrong-tenant":
        scans[0]["registry"] = serving[0]["registry"] = "other.azurecr.io"
    elif change == "mixed-root":
        serving[1]["root"] = scans[0]["root"]
    elif change == "failed-scan":
        scans[0]["result"] = serving[0]["result"] = "failed"
    elif change == "stale-attempt":
        scans[1]["attempt"] = serving[1]["attempt"] = "1"
    elif change == "missing":
        scans.pop()
    elif change == "serving-drift":
        serving[1]["serving"]["image"] = serving[0]["serving"]["image"]
    elif change == "wrong-source":
        scans[0]["sha"] = serving[0]["sha"] = "0" * 40
    elif change == "wrong-tag":
        for row in (*scans, *serving):
            row["tag"] = "3.12.0-0000000"
    elif change == "wrong-scanner":
        for row in (*scans, *serving):
            row["scanner"] = "trivy 1.0.0"
    args = (scans, serving, env["GITHUB_SHA"], "15", "2", release_images.VERSION)
    if change == "valid":
        roots = {"sage": env["SAGE_ROOT"], "bff": env["BFF_ROOT"]}
        assert historical_pair(*args) == (roots, "3.12.0")
    else:
        with pytest.raises(ValueError):
            historical_pair(*args)


@pytest.mark.parametrize(
    "tags",
    [
        ("3.12.0-abcdef0", "3.13.0-abcdef0"),
        ("3.12-abcdef0", "3.12-abcdef0"),
        ("latest", "latest"),
        ("", ""),
        ("3.12.0-abcdef0\n", "3.12.0-abcdef0\n"),
    ],
)
def test_the_release_version_comes_from_one_well_formed_tag(historical, tags):
    """Both images carry it, so a tag they do not share or that names none is refused."""
    from deploy.recovery_images import historical_pair

    env, scans, serving = historical
    for rows in (scans, serving):
        for row, tag in zip(rows, tags, strict=True):
            row["tag"] = tag
    with pytest.raises(ValueError):
        historical_pair(scans, serving, env["GITHUB_SHA"], "15", "2", release_images.VERSION)


def test_rollback_dispatch_cannot_reach_apply_without_image_selection():
    job = workflow("infra")["jobs"]["deploy"]
    steps = [step.get("name") for step in job["steps"]]
    assert steps.index("Select deployment images and verify recovery eligibility") < steps.index(
        "What-if gate (preview; blocks on a Bicep error)"
    )
    select = job["steps"][steps.index("Select deployment images and verify recovery eligibility")]
    assert select["run"].strip().endswith("python3 deploy/recovery_images.py deploy")
    assert "if" not in select
    assert not select.get("continue-on-error")


@pytest.mark.parametrize("match", ["valid", "other-image", "before-apply", "after-apply"])
def test_azure_corroboration_reads_immutable_revision(historical, monkeypatch, match):
    import json

    from deploy import recovery_images as recovery

    _, _, serving = historical
    monkeypatch.setenv("RESOURCE_GROUP_NAME", "tenant")
    expected = {row["approval"]["app"]: row for row in serving}
    requested = []

    def azure(*args):
        assert args[:6] == ("az", "containerapp", "revision", "show", "--resource-group", "tenant")
        app = args[args.index("--name") + 1]
        revision = args[args.index("--revision") + 1]
        row = expected[app]
        assert revision == row["approval"]["revision"]
        requested.append(app)
        altered = row["service"] == "bff"
        created = "2026-01-01T00:00:02Z"
        if altered and match == "before-apply":
            created = "2025-01-01T00:00:02Z"
        if altered and match == "after-apply":
            created = "2026-01-01T00:00:09Z"
        image = row["serving"]["image"]
        if altered and match == "other-image":
            image = serving[0]["serving"]["image"]
        return json.dumps({"name": revision, "created": created, "containers": [image]})

    apply = {"started_at": "2026-01-01T00:00:01Z", "completed_at": "2026-01-01T00:00:08Z"}
    monkeypatch.setattr(recovery, "run", azure)
    if match == "valid":
        recovery.corroborate_revisions(serving, apply)
    else:
        with pytest.raises(ValueError, match="did not originate"):
            recovery.corroborate_revisions(serving, apply)
    assert requested == list(expected)


@pytest.mark.parametrize(
    "changed",
    [
        "none",
        "azure-null",
        "database",
        "fence",
        "potential-database",
        "potential-fence",
        "tag-object",
        "malformed-delta",
        "malformed-potential-changes",
    ],
)
def test_rollback_what_if_preserves_data_and_fence(changed, monkeypatch):
    from deploy.recovery_images import verify_rollback_preview

    monkeypatch.setenv("RESOURCE_GROUP_NAME", "tenant")
    group = {"resourceId": "/subscriptions/abc/resourceGroups/tenant", "changeType": "NoChange"}
    database = {
        "resourceId": "/rg/providers/Microsoft.DBforPostgreSQL/flexibleServers/pg",
        "changeType": "Ignore",
    }
    preview = {"changes": [group, database]}
    if changed == "azure-null":
        group["delta"] = database["delta"] = preview["potentialChanges"] = None
    if changed in {"database", "potential-database"}:
        drift = {**database, "changeType": "Modify"}
        if changed == "database":
            preview["changes"][1] = drift
        else:
            preview["potentialChanges"] = [drift]
    if changed in {"fence", "potential-fence", "tag-object"}:
        # Keep both snapshots eligible so only the property delta can refuse rollout.
        monkeypatch.setenv("POSTGRES_GENERATION", "pg17")
        tags = {"casPostgresMigration": "serving:pg17"}
        target = group
        if changed == "potential-fence":
            target = group.copy()
            preview["potentialChanges"] = [target]
        target.update(changeType="Modify", before={"tags": tags}, after={"tags": tags.copy()})
        delta = {"path": "tags.owner", "propertyChangeType": "Modify"}
        if changed == "tag-object":
            delta.update(path="tags", before=tags.copy(), after=tags.copy())
        target["delta"] = (
            [{"path": "tags", "children": [delta]}] if changed == "potential-fence" else [delta]
        )
        verify_rollback_preview(preview)
        if changed == "tag-object":
            delta["after"] = {}
        else:
            delta["path"] = "tags.casPostgresMigration"
        with pytest.raises(ValueError, match="rollback preview includes a migration fence change"):
            verify_rollback_preview(preview)
        return
    if changed == "malformed-delta":
        group["delta"] = {}
    if changed == "malformed-potential-changes":
        preview["potentialChanges"] = "unknown"
    if changed in {"none", "azure-null"}:
        verify_rollback_preview(preview)
    else:
        with pytest.raises(ValueError, match="rollback preview"):
            verify_rollback_preview(preview)


@pytest.mark.parametrize("failure", ["none", "no-commitment", "mixed-pair", "stale", "wrong-env"])
def test_preparation_verifies_commitment_and_registry(historical, monkeypatch, failure):
    from datetime import UTC, datetime, timedelta

    from deploy import recovery_images as recovery

    env, scans, _ = historical
    source = {
        "sha": env["GITHUB_SHA"],
        "roots": {row["service"]: row["root"] for row in scans},
        "run": "15",
        "attempt": "2",
    }
    images = {row["service"]: row["digest"] for row in scans}
    records = [
        {
            "repository": "example/cas",
            "environment": "test",
            "registry": env["ACR"],
            "source": source,
            "run": "20",
            "attempt": "1",
            "build_sha": "2" * 40,
            "roots": source["roots"],
            "images": images.copy(),
            "scans": scans,
        }
    ]
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/cas")
    monkeypatch.setenv("DEPLOY_ENVIRONMENT", "test")
    monkeypatch.setenv("RECOVERY_PREPARATION", "20-1")
    date = datetime.now(UTC) - timedelta(days=8 if failure == "stale" else 1)
    step = "Prepare and scan the selected recovery pair"
    jobs = [
        {
            "name": recovery.PREPARE_JOB,
            "conclusion": "success",
            "id": 44,
            "steps": [{"name": step, "conclusion": "success"}],
        }
    ]
    monkeypatch.setattr(
        recovery,
        "forge_attempt",
        lambda *_: ({"head_sha": "2" * 40, "updated_at": date.isoformat()}, jobs),
    )
    monkeypatch.setattr(recovery, "verify_environment", lambda *_: None)
    if failure == "mixed-pair":
        records[0]["images"]["bff"] = images["sage"]
    if failure == "wrong-env":
        records[0]["environment"] = "wrong"
    digest = "0" * 64 if failure == "no-commitment" else recovery.record_hash(records)
    monkeypatch.setattr(recovery, "run", lambda *_: f"Recovery evidence commitment {digest}")
    monkeypatch.setattr(recovery, "private_records", lambda *_: records)
    monkeypatch.setattr(recovery, "manifest_pair", lambda _: images)
    if failure == "none":
        assert recovery.prepared_roots(source) == source["roots"]
    else:
        with pytest.raises(ValueError):
            recovery.prepared_roots(source)


def test_empty_forward_tag_cannot_select_historical_digests(historical, monkeypatch):
    _, scans, _ = historical
    lookups = []

    def inspect(service, root):
        lookups.append((service, root))
        return next(row["digest"] for row in scans if row["service"] == service)

    monkeypatch.setattr(release_images, "inspect_platform", inspect)
    monkeypatch.setenv("IMAGE_TAG", "")
    monkeypatch.delenv("RELEASE_HISTORICAL", raising=False)
    with pytest.raises(ValueError, match="no build lookup tag"):
        release_images.resolve()
    assert not lookups
    monkeypatch.setenv("RELEASE_HISTORICAL", "true")
    assert release_images.resolve() == {row["service"]: row["digest"] for row in scans}
    assert lookups == [(row["service"], row["root"]) for row in scans]


def test_workflow_helpers_parse_with_runner_python():
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    for name in ("recovery_images.py", "release_images.py", "source_ci.py"):
        ast.parse((root / "deploy" / name).read_text(), feature_version=(3, 12))


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("forward", []),
        ("original-preparation", ["registry", "target", "historical", "prepare"]),
        ("patched-preparation", ["registry", "target", "historical", "patch", "build", "prepare"]),
        ("rollback", ["registry", "target", "historical", "route", "preserve", "selection"]),
        (
            "prepared-rollback",
            ["registry", "target", "historical", "route", "prepared", "preserve", "selection"],
        ),
        ("stale-preparation", ["registry", "target", "historical", "route", "prepared"]),
        ("bad-attempt", []),
        ("branch", []),
    ],
)
def test_selected_mode_controls_eligibility_and_apply_inputs(monkeypatch, tmp_path, case, expected):
    from deploy import recovery_images as recovery

    target_env = tmp_path / "apply"
    prepare = case.endswith("-preparation") and case != "stale-preparation"
    prepared = case in {"prepared-rollback", "stale-preparation"}
    options = {
        "GITHUB_REF": "refs/heads/recovery" if case == "branch" else "refs/heads/main",
        "GITHUB_ENV": str(target_env),
        "RECOVERY_RUN": "" if case == "forward" else "15",
        "RECOVERY_ATTEMPT": "" if case in {"forward", "bad-attempt"} else "2",
        "RECOVERY_PREPARATION": "20-1" if prepared else "",
        "REBUILD_RECOVERY": "true" if case == "patched-preparation" else "false",
        "PREPARE_ONLY": "true" if prepare else "false",
        "VECTOR_UPDATE": "false",
    }
    for key, value in options.items():
        monkeypatch.setenv(key, value)
    calls = []
    roots = {"sage": "sha256:" + "a" * 64, "bff": "sha256:" + "b" * 64}
    new_roots = {"sage": "sha256:" + "c" * 64, "bff": "sha256:" + "d" * 64}
    source = {"sha": "1" * 40, "roots": roots}

    def stage(name, result=None, failure=None):
        def effect(*args):
            calls.append((name, args))
            if failure:
                raise ValueError(failure)
            return result

        return effect

    monkeypatch.setattr(release_images, "check_registry", stage("registry"))
    monkeypatch.setattr(release_images, "check_target", stage("target"))
    monkeypatch.setattr(release_images, "retain", stage("selection"))
    monkeypatch.setattr(recovery, "historical", stage("historical", (source, roots, "3.12.0")))
    monkeypatch.setattr(recovery, "patch", stage("patch", "security patch"))
    monkeypatch.setattr(recovery, "rebuild", stage("build", new_roots))
    monkeypatch.setattr(recovery, "preparation", stage("prepare"))
    monkeypatch.setattr(recovery, "preserve_rollback_database", stage("preserve"))
    monkeypatch.setattr(recovery, "require_abstraction_route", stage("route"))
    monkeypatch.setattr(
        recovery,
        "prepared_roots",
        stage(
            "prepared",
            new_roots,
            "preparation is stale" if case == "stale-preparation" else None,
        ),
    )
    if case in {"bad-attempt", "branch", "stale-preparation"}:
        with pytest.raises(ValueError):
            recovery.main("deploy")
    else:
        recovery.main("prepare" if prepare else "deploy")
    assert [name for name, _ in calls] == expected
    if case in {"rollback", "prepared-rollback"}:
        assert ("preserve", ()) in calls
        selected_roots = new_roots if prepared else roots
        assert target_env.read_text().splitlines() == [
            "RELEASE_HISTORICAL=true",
            "IMAGE_TAG=",
            f"SAGE_ROOT={selected_roots['sage']}",
            f"BFF_ROOT={selected_roots['bff']}",
        ]
    else:
        assert not target_env.exists()
    if prepare:
        selected_roots = new_roots if case == "patched-preparation" else roots
        expected_patch = "security patch" if case == "patched-preparation" else ""
        assert calls[-1] == ("prepare", (source, selected_roots, expected_patch))


@pytest.mark.parametrize(
    "provider,known,refused",
    [
        ("foundry", ["local-mlx", "anthropic", "stub"], True),
        ("foundry", ["local-mlx", "anthropic", "foundry", "stub"], False),
        ("anthropic", ["local-mlx", "anthropic", "stub"], False),
    ],
)
def test_rollback_refuses_an_image_that_cannot_load_the_selected_route(
    monkeypatch, provider, known, refused
):
    import json

    from deploy import recovery_images as recovery

    schema = {"properties": {"abstraction": {"properties": {"provider": {"enum": known}}}}}
    asked = []

    def run(*args):
        asked.append(args)
        return json.dumps(schema)

    monkeypatch.setattr(recovery, "run", run)
    monkeypatch.setenv("ABSTRACTION_PROVIDER", provider)
    if refused:
        with pytest.raises(ValueError, match="abstraction provider"):
            recovery.require_abstraction_route("1" * 40)
    else:
        recovery.require_abstraction_route("1" * 40)
    sha_path = "1" * 40 + ":docs/fs/sage/sage_core_config.schema.json"
    assert asked == [("git", "show", sha_path)]

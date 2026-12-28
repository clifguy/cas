"""Structural gate for the out-of-band maintenance workflow.

Locks the shape of ``.github/workflows/maintenance.yml`` — the dispatch-only path
that starts the already-deployed in-VNet maintenance job (CAS-ADR-043/034/029).
The irreversible operations in SAGE (whole-vault teardown, document purge) stay off
the reachable API surface and off the routine deploy pipeline: they run only on an
explicit operator dispatch from ``main``, under the tenant Environment's ``main``-only
branch policy and a retyped confirmation for a destructive command, with the
command selector and the per-invocation request threaded to the job
as env-var overrides. This workflow does not apply infrastructure — the job is
deployed by infra.yml — so it must not carry a Bicep apply.

These checks read the tracked workflow YAML only; no Azure tooling.
"""

from __future__ import annotations

import inspect
import re
import subprocess
import sys
from pathlib import Path
from typing import Final

import pytest
import yaml

from deploy import recovery_images
from tests.infra._job_start import overrides, shell_flags, shell_invocations, yaml_strings

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
WORKFLOW: Final[Path] = REPO_ROOT / ".github" / "workflows" / "maintenance.yml"

_REQUIRED_INPUTS: Final[tuple[str, ...]] = (
    "environment",
    "command",
    "vault_id",
    "target",
    "confirm",
    "apply",
    "snapshot",
    "reason",
)

_COMMANDS: Final[tuple[str, ...]] = (
    "delete_vault",
    "purge_document",
    "purge_chain",
    "purge_batch",
    "reabstract",
    "source_baseline",
    "recompute",
    "grant_evaluation_reader",
    "revoke_evaluation_reader",
)

MODULE: Final[Path] = REPO_ROOT / "infra" / "modules" / "maintenance-job.bicep"


def _load() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _on_block(workflow: dict) -> dict:
    """The workflow trigger mapping (PyYAML keys bare ``on:`` as ``True``)."""
    block = workflow.get(True)
    if block is None:
        block = workflow.get("on")
    return block or {}


def _maintenance_job(workflow: dict) -> dict:
    return (workflow.get("jobs") or {})["maintenance"]


def _job_run_text(job: dict) -> str:
    return "\n".join(s.get("run", "") for s in (job.get("steps") or []) if isinstance(s, dict))


def _invocation(run: str, marker: str) -> str:
    """The single shell invocation starting at ``marker``: its first line plus
    every backslash-continued line, so flag assertions scope to one command
    rather than the whole script."""
    lines = run[run.index(marker) :].splitlines()
    taken: list[str] = []
    for line in lines:
        taken.append(line)
        if not line.rstrip().endswith("\\"):
            break
    return "\n".join(taken)


def _case_arm(run: str, label: str) -> str:
    """The body of the ``case`` arm labelled ``label``: from ``label)`` to the
    arm's closing ``;;``, so a per-command assertion cannot be satisfied (or
    violated) by another arm's text."""
    start = run.index(f"{label})")
    return run[start : run.index(";;", start)]


def _all_invocations(run: str, marker: str) -> list[str]:
    """Every shell invocation starting at an occurrence of ``marker`` — each its
    first line plus backslash-continued lines — for commands the script issues
    more than once."""
    found: list[str] = []
    cursor = 0
    while (at := run.find(marker, cursor)) != -1:
        found.append(_invocation(run[at:], marker))
        cursor = at + len(marker)
    return found


def _job_environment(job: dict) -> str | None:
    env = job.get("environment")
    if isinstance(env, str):
        return env
    if isinstance(env, dict):
        return env.get("name")
    return None


# ---------------------------------------------------------------------------
# Structural gates
# ---------------------------------------------------------------------------


def test_workflow_exists() -> None:
    assert WORKFLOW.is_file(), ".github/workflows/maintenance.yml missing"


def test_dispatch_inputs_present() -> None:
    """The workflow is dispatch-only and takes the per-invocation maintenance
    request, including the command selector covering every maintenance mode."""
    on = _on_block(_load())
    assert "workflow_dispatch" in on, "maintenance must be workflow_dispatch (operator-triggered)"
    assert set(on) <= {"workflow_dispatch"}, (
        "maintenance must not run on push/pull_request — it is out-of-band only"
    )
    inputs = (on.get("workflow_dispatch") or {}).get("inputs") or {}
    for name in _REQUIRED_INPUTS:
        assert name in inputs, f"the dispatch must take a {name!r} input"
    assert tuple((inputs["command"] or {}).get("options") or ()) == _COMMANDS, (
        "the command selector must cover exactly the dispatcher's command set"
    )


def test_bound_to_environment_approval_gate() -> None:
    """The maintenance job binds the dispatch-selected tenant Environment, whose
    `main`-only branch policy gates which runs reach the deploy identity."""
    job = _maintenance_job(_load())
    assert _job_environment(job) == "${{ inputs.environment }}", (
        "the maintenance job must bind environment: ${{ inputs.environment }} (deployment gate)"
    )


def test_oidc_login_no_stored_secret() -> None:
    """OIDC federated login (id-token: write + azure/login), never a stored secret."""
    workflow = _load()
    perms = _maintenance_job(workflow).get("permissions") or {}
    assert perms.get("id-token") == "write", "the signing-in job must request an OIDC id-token"
    uses = [s.get("uses", "") for s in (_maintenance_job(workflow).get("steps") or [])]
    assert any(u.startswith("azure/login") for u in uses), "the job must log in via azure/login"


def test_request_applied_via_update_then_plain_start() -> None:
    """The job resolves the deployed maintenance job, applies the command
    selector and request to the job's environment with ``az containerapp job
    update --set-env-vars`` (a merge, so the baked coordinates survive), starts
    the job plain so the execution inherits the full deployed template, and
    polls to a terminal status.

    Anti-coincidental-pass: ``--set-env-vars`` contains ``--env-vars`` as a
    substring, so the no-override check scopes to the extracted start
    invocation via ``_invocation``. A start carrying any container-override
    flag (``--env-vars``, ``--image``, ``--command``) makes the CLI rebuild the
    execution's container spec from the flags alone — dropping the deployed
    image and command — so that shape must fail here, as must an update placed
    after the start (the request would miss the execution).
    """
    run = _job_run_text(_maintenance_job(_load()))
    assert "maintenanceJobName" in run, "the job name must resolve from the deployment output"
    assert "az containerapp job update" in run, "the request must be applied to the job env"
    update = _invocation(run, "az containerapp job update")
    assert '--set-env-vars "${ENV_VARS[@]}"' in update, (
        "the update must merge the request env (not replace it)"
    )
    assert "az containerapp job start" in run, "the job must be started"
    assert run.index("az containerapp job update") < run.index("az containerapp job start"), (
        "the env must be applied before the start"
    )
    start = _invocation(run, "az containerapp job start")
    assert overrides(shell_flags(start)) == [], (
        f"the start must not carry {overrides(shell_flags(start))} — any container-override"
        " flag makes the execution's container spec rebuild from the flags, dropping the template"
    )
    assert "SAGE_MAINTENANCE_COMMAND=$COMMAND" in run, "the update must thread the command selector"
    for var in (
        "SAGE_DELETE_VAULT_ID",
        "SAGE_DELETE_CONFIRM",
        "SAGE_DELETE_APPLY",
        "SAGE_PURGE_VAULT_ID",
        "SAGE_PURGE_CONFIRM",
        "SAGE_PURGE_APPLY",
        "SAGE_REABSTRACT_VAULT_ID",
        "SAGE_REABSTRACT_STATUSES",
        "SAGE_REABSTRACT_LIMIT",
        "SAGE_REABSTRACT_CONFIRM",
        "SAGE_REABSTRACT_APPLY",
        "SAGE_REABSTRACT_REASON",
        "SAGE_RECOMPUTE_VAULT_ID",
        "SAGE_RECOMPUTE_TYPES",
        "SAGE_RECOMPUTE_LIMIT",
        "SAGE_RECOMPUTE_CONFIRM",
        "SAGE_RECOMPUTE_APPLY",
        "SAGE_RECOMPUTE_REASON",
        "SAGE_BASELINE_VAULT_ID",
        "SAGE_BASELINE_ACCEPT_CHANGED",
        "SAGE_BASELINE_CONFIRM",
        "SAGE_BASELINE_APPLY",
        "SAGE_BASELINE_REASON",
    ):
        assert var in run, f"the update must thread {var}"
    assert "az containerapp job execution show" in run, "the job must poll for a terminal status"


def test_retry_limit_initialized_to_zero_before_the_command_case() -> None:
    """Every dispatch resolves an explicit replica-retry limit, defaulted to zero
    before the command dispatch, so an arm that never touches it — every
    destructive arm — runs with no auto-retry (CAS-ADR-029).

    Anti-coincidental-pass: the initialization must precede the ``case`` — a
    default established later (or not at all) would let a destructive dispatch
    reach the update with the variable unset (the script runs under ``set -u``)
    or carrying a leftover value.
    """
    run = _job_run_text(_maintenance_job(_load()))
    assert "RETRY_LIMIT=0" in run, "the run script must default RETRY_LIMIT to 0"
    assert run.index("RETRY_LIMIT=0") < run.index('case "$COMMAND"'), (
        "the zero default must be established before the command dispatch"
    )


def test_only_the_reabstract_arm_raises_the_retry_limit() -> None:
    """Retain the original sweep check across the addition of a second resumable arm."""
    run = _job_run_text(_maintenance_job(_load()))
    assert "RETRY_LIMIT=1" in _case_arm(run, "reabstract")
    for arm in ("delete_vault", "purge_document", "purge_chain", "purge_batch", "source_baseline"):
        assert "RETRY_LIMIT" not in _case_arm(run, arm)


def test_only_resumable_arms_raise_the_retry_limit() -> None:
    """A destructive command or baseline must always start with zero retries."""
    run = _job_run_text(_maintenance_job(_load()))
    assert re.findall(r"RETRY_LIMIT=(\d+)", run) == ["0", "1", "1"]
    for arm in ("reabstract", "recompute"):
        assert "RETRY_LIMIT=1" in _case_arm(run, arm)
    for arm in ("delete_vault", "purge_document", "purge_chain", "purge_batch", "source_baseline"):
        assert "RETRY_LIMIT" not in _case_arm(run, arm), (
            f"the {arm} arm must not touch the retry limit"
        )


@pytest.mark.parametrize(
    "arm,values",
    [
        (
            "recompute",
            {
                "SAGE_RECOMPUTE_VAULT_ID": "$VAULT_ID",
                "SAGE_RECOMPUTE_TYPES": "$TARGET",
                "SAGE_RECOMPUTE_LIMIT": "$TARGET_EXTRA",
                "SAGE_RECOMPUTE_CONFIRM": "$CONFIRM",
                "SAGE_RECOMPUTE_APPLY": "$APPLY",
                "SAGE_RECOMPUTE_REASON": "$REASON",
            },
        ),
        (
            "source_baseline",
            {
                "SAGE_BASELINE_VAULT_ID": "$VAULT_ID",
                "SAGE_BASELINE_ACCEPT_CHANGED": "$TARGET",
                "SAGE_BASELINE_CONFIRM": "$CONFIRM",
                "SAGE_BASELINE_APPLY": "$APPLY",
                "SAGE_BASELINE_REASON": "$REASON",
            },
        ),
        (
            "grant_evaluation_reader|revoke_evaluation_reader",
            {
                "SAGE_EVALUATION_VAULT_ID": "$VAULT_ID",
                "SAGE_EVALUATION_ROLE": "$TARGET",
                "SAGE_EVALUATION_CONFIRM": "$CONFIRM",
                "SAGE_EVALUATION_APPLY": "$APPLY",
            },
        ),
    ],
)
def test_each_request_value_comes_from_its_own_input(arm: str, values: dict[str, str]) -> None:
    """A cap read from the wrong input would run the whole selection."""
    body = _case_arm(_job_run_text(_maintenance_job(_load())), arm)
    assert dict(re.findall(r'"(SAGE_\w+)=([^"]*)"', body)) == values


def test_update_always_pins_the_retry_limit() -> None:
    """Every dispatch sets the limit once, from ``$RETRY_LIMIT``, on the same
    unconditional path that applies the request env.

    The update and the patch must each be unique: a second one elsewhere could
    hardcode a raised limit past the variable discipline.
    """
    run = _job_run_text(_maintenance_job(_load()))
    assert run.count("az containerapp job update") == 1
    assert run.count("az resource patch") == 1, (
        "exactly one patch is allowed -- a second could re-raise the retry limit"
    )
    patch = _invocation(run, "az resource patch")
    assert r"{\"configuration\":{\"replicaRetryLimit\":$RETRY_LIMIT}}" in patch


# A stand-in for the CLI that keeps the job's stored retry limit in a file. Its
# ``job update`` drops ``--replica-retry-limit 0`` exactly as the real one does,
# so a script relying on that flag leaves an earlier dispatch's limit in place.
_AZ_STUB: Final[str] = """\
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
state = Path(os.environ["STUB_STATE"])
fault = os.environ.get("STUB_FAULT", "")


def value(flag):
    return args[args.index(flag) + 1] if flag in args else None


def job():
    if (value("--name"), value("--resource-group")) != ("job-under-test", "rg-under-test"):
        sys.exit("stub: wrong job")


with (state / "calls").open("a") as log:
    log.write(" ".join(args[:3]) + "\\n")
if args[:3] == ["deployment", "sub", "show"]:
    print("job-under-test")
elif args[:3] == ["containerapp", "job", "update"]:
    job()
    if int(value("--replica-retry-limit") or 0):
        (state / "limit").write_text(value("--replica-retry-limit"))
elif args[:2] == ["resource", "patch"]:
    job()
    if value("--resource-type") != "Microsoft.App/jobs" or "--is-full-object" in args:
        sys.exit("stub: wrong resource")
    if fault == "patch-fails":
        sys.exit("stub: patch refused")
    patch = json.loads(value("--properties"))
    if set(patch) != {"configuration"} or set(patch["configuration"]) != {"replicaRetryLimit"}:
        sys.exit("stub: the patch must carry the retry limit alone")
    limit = patch["configuration"]["replicaRetryLimit"]
    if type(limit) is not int:
        sys.exit("stub: the limit must be a number")
    if fault != "patch-ignored":
        (state / "limit").write_text(str(limit))
elif args[:3] == ["containerapp", "job", "show"]:
    job()
    if value("--query") != "properties.configuration.replicaRetryLimit":
        sys.exit("stub: unexpected query")
    if fault == "read-fails":
        sys.exit("stub: read refused")
    print("" if fault == "read-empty" else (state / "limit").read_text())
elif args[:3] == ["containerapp", "job", "start"]:
    job()
    (state / "started").write_text((state / "limit").read_text())
    print("execution-under-test")
else:
    sys.exit("stub: unexpected call " + " ".join(args))
"""


def _dispatch(
    tmp_path: Path, command: str, stored: int, fault: str = ""
) -> tuple[subprocess.CompletedProcess[str], str | None]:
    """Run the workflow's own script, up to and including the job start, for
    ``command`` against a job whose stored retry limit is ``stored``. Returns the
    result and the limit the job started with (``None`` when nothing started)."""
    run = _job_run_text(_maintenance_job(_load()))
    begin = run.index("set -euo pipefail")
    script = run[begin : run.index("REPLICA_TIMEOUT=", begin)]
    assert "az containerapp job start" in script

    stub = tmp_path / "az"
    stub.write_text(f"#!{sys.executable}\n{_AZ_STUB}", encoding="utf-8")
    stub.chmod(0o755)
    (tmp_path / "limit").write_text(str(stored), encoding="utf-8")
    request = ("VAULT_ID", "TARGET", "TARGET_EXTRA", "CONFIRM", "CONFIRM_LENGTH")
    request += ("APPLY", "SNAPSHOT", "REASON")
    result = subprocess.run(
        ["/bin/bash", "-c", script],
        env={
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "STUB_STATE": str(tmp_path),
            "STUB_FAULT": fault,
            "ENVIRONMENT_NAME": "env-under-test",
            "RESOURCE_GROUP_NAME": "rg-under-test",
            "COMMAND": command,
            **{name: "x" for name in request},
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    started = tmp_path / "started"
    return result, started.read_text(encoding="utf-8") if started.exists() else None


@pytest.mark.parametrize("stored", [0, 1])
@pytest.mark.parametrize("command", _COMMANDS)
def test_each_command_starts_with_its_own_retry_limit(
    tmp_path: Path, command: str, stored: int
) -> None:
    """Whatever limit an earlier dispatch left on the standing job, each command
    starts with its own: one retry for the resumable sweeps, none for the rest
    (CAS-ADR-029).

    Anti-coincidental-pass: the script runs against a CLI stand-in that drops a
    0 passed to ``job update --replica-retry-limit``, so the flag's presence in
    the source cannot satisfy this, and the limit is read where the job starts.
    """
    result, started_with = _dispatch(tmp_path, command, stored)
    assert result.returncode == 0, result.stderr
    assert started_with == ("1" if command in ("reabstract", "recompute") else "0")


@pytest.mark.parametrize("command,stored", [("delete_vault", 1), ("reabstract", 0)])
@pytest.mark.parametrize("fault", ["patch-ignored", "patch-fails", "read-fails", "read-empty"])
def test_job_does_not_start_unless_the_retry_limit_took(
    tmp_path: Path, command: str, stored: int, fault: str
) -> None:
    """The job starts only once its limit reads back as the one requested."""
    result, started_with = _dispatch(tmp_path, command, stored, fault)
    calls = (tmp_path / "calls").read_text(encoding="utf-8")
    assert "resource patch" in calls, "the run must get as far as setting the limit"
    assert result.returncode != 0
    assert started_with is None, f"the job started with a retry limit of {started_with}"
    if fault != "patch-fails":
        assert "retry limit" in result.stdout, "the refusal must say what differed"


def test_retry_limit_patch_uses_the_deployed_api_version() -> None:
    """The patch addresses the job under the API version its module declares."""
    declared = re.search(r"'Microsoft\.App/jobs@([\w-]+)'", MODULE.read_text(encoding="utf-8"))
    assert declared
    patch = _invocation(_job_run_text(_maintenance_job(_load())), "az resource patch")
    assert f"--api-version {declared.group(1)}" in patch


def _job_updates_setting_a_replica_limit(text: str) -> list[str]:
    """The ``job update`` invocations in shell ``text`` that pass a ``--replica-``
    flag, whole or abbreviated, or a word list that could hold one.

    The CLI ignores a 0 given to ``--replica-retry-limit`` or
    ``--replica-timeout``. A word list directly after ``--set-env-vars`` is that
    flag's value and is allowed."""
    joined = re.sub(r"[\\`][ \t]*\n[ \t]*", " ", text)
    command = re.compile(r"\baz[ \t]+containerapp[ \t]+job[ \t]+update\b")
    env_value = re.compile(r"(--set-env-vars)[ \t]+\"\$\{\w+\[@\]\}\"")
    return [
        call
        for call in shell_invocations(joined, command)
        if any(
            flag == "*" or flag.startswith("--replica-")
            for flag in shell_flags(env_value.sub(r"\1", call))
        )
    ]


def _sets_a_replica_limit(name: str, source: str) -> bool:
    """Whether the file ``name`` holding ``source`` sets one through ``job
    update``. Workflows are parsed first, so a folded command is read whole."""
    # Python can pass the flag as one word of an argument list.
    if name.endswith(".py") and "--replica-" in source:
        return True
    parsed = name.endswith((".yml", ".yaml"))
    texts = yaml_strings(yaml.safe_load(source)) if parsed else [source]
    return any(_job_updates_setting_a_replica_limit(text) for text in texts)


def test_no_job_update_sets_a_replica_limit() -> None:
    """No workflow or script sets a retry limit or timeout through ``job update``."""
    tracked = subprocess.run(
        ["git", "ls-files", "-z", ".github", "deploy", "scripts"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    sources = {
        name: (REPO_ROOT / name).read_text(encoding="utf-8")
        for name in tracked
        if name.endswith((".yml", ".yaml", ".sh", ".py"))
    }
    assert ".github/workflows/maintenance.yml" in sources
    assert [name for name, source in sources.items() if _sets_a_replica_limit(name, source)] == []


@pytest.mark.parametrize(
    "arguments,refused",
    [
        ('--name j --replica-retry-limit "$N"', True),
        ('\\\n  --name j \\\n  --replica-retry-limit "$N"', True),
        ("--name j --replica-retry-limit=0", True),
        ("--name j --replica-retry 0", True),
        ("--name j --replica-timeout 0", True),
        ('--name j "${ARGS[@]}"', True),
        ('--name j \\\n  --set-env-vars "${ENV_VARS[@]}" \\\n  --output none', False),
        ('--name j --set-env-vars "${ENV_VARS[@]}" "${ARGS[@]}"', True),
    ],
)
def test_replica_limit_detector_reads_each_form(arguments: str, refused: bool) -> None:
    for command in ("az containerapp job update", "az containerapp job \\\n  update"):
        assert bool(_job_updates_setting_a_replica_limit(f"{command} {arguments}\n")) is refused
    assert not _job_updates_setting_a_replica_limit(f"az containerapp job create {arguments}\n")


def test_replica_limit_detector_reads_each_kind_of_file() -> None:
    folded = "run: >\n  az containerapp job update\n  --name j\n  --replica-retry-limit 0\n"
    assert _sets_a_replica_limit("w.yml", folded)
    assert _sets_a_replica_limit("s.sh", "az containerapp job update --replica-timeout 0\n")
    assert _sets_a_replica_limit("s.py", 'az("containerapp", "job", "update", "--replica-timeout")')
    assert not _sets_a_replica_limit("s.py", 'az("containerapp", "job", "update", "--name", "j")')


def test_failure_log_fetch_names_the_container() -> None:
    """The failure-path log fetch passes ``--container maintenance`` — the
    container name the maintenance-job module declares.

    Anti-coincidental-pass: the assertion scopes to the ``az containerapp job
    logs show`` invocation via ``_invocation``, so a comment elsewhere naming
    the container cannot satisfy it. Without the flag the fetch errors instead
    of resolving logs, hiding the diagnostics of a failed destructive run.

    ``recompute`` and ``source_baseline`` list documents by id and end failed in
    ordinary use, so their output is pointed to and never copied into this log.
    """
    run = _job_run_text(_maintenance_job(_load()))
    assert "az containerapp job logs show" in run, "a failed run must fetch recent logs"
    logs = _invocation(run, "az containerapp job logs show")
    assert "--container maintenance" in logs, (
        "the log fetch must name the deployed container explicitly"
    )

    start = run.index('if [ "$MAINTENANCE_SUCCEEDED"')
    failure_tail = run[start:]
    stub = """
az() {
  if [[ "$*" == "containerapp job logs show "* ]]; then
    echo console-read
  fi
}
"""
    for command, reads in (
        ("delete_vault", 1),
        ("reabstract", 1),
        ("recompute", 0),
        ("source_baseline", 0),
    ):
        result = subprocess.run(
            ["/bin/bash", "-ec", stub + failure_tail],
            env={"PATH": "", "COMMAND": command, "MAINTENANCE_SUCCEEDED": "false"},
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert result.returncode == 1, (command, result)
        assert result.stdout.splitlines().count("console-read") == reads, command
        assert ("azure-deployment.md" in result.stdout) is (reads == 0), command


def test_failure_path_dumps_the_execution_detail() -> None:
    """On a failure the workflow dumps the execution record itself.

    A pre-start failure leaves no container to stream logs from, so the log
    fetch alone returns a not-found error and nothing else; the execution
    record always exists once the start succeeded and carries the status and
    timestamps.

    Anti-coincidental-pass: the poll loop issues the same command with
    ``--query properties.status``, so the assertion requires an invocation
    carrying ``--output json`` — the loop alone cannot satisfy it.
    """
    run = _job_run_text(_maintenance_job(_load()))
    shows = _all_invocations(run, "az containerapp job execution show")
    assert any("--output json" in show for show in shows), (
        "the failure path must dump the execution record as JSON"
    )


def test_failure_path_queries_system_logs_by_job_name() -> None:
    """On a failure the workflow queries the Log Analytics system-log table —
    the only table with rows when no container ever started — filtered on the
    job-name column.

    Anti-coincidental-pass traps, each with its own assertion: Container App
    Jobs log with an empty container-app-name column, so filtering on it
    returns zero rows and reads as "no logs exist"; and the workspace id must
    compose from the deployment outputs rather than re-deriving the workspace
    naming convention in the workflow, where drift would surface only live, on
    a failure.
    """
    run = _job_run_text(_maintenance_job(_load()))
    assert "az monitor log-analytics query" in run, (
        "a failed run must query the workspace for the job's system logs"
    )
    query = _invocation(run, "az monitor log-analytics query")
    assert "ContainerAppSystemLogs_CL" in query, (
        "the query must read the system-log table (the only one populated on a pre-start failure)"
    )
    assert "JobName_s ==" in query, "the query must filter on the job-name column"
    assert "ContainerAppName_s" not in query, (
        "Container App Jobs log with an empty ContainerAppName_s — filtering on"
        " it returns zero rows"
    )
    assert "properties.outputs.logAnalyticsCustomerId.value" in run, (
        "the workspace id must resolve from the deployment outputs"
    )
    assert "log-${ENVIRONMENT_NAME}" not in run, (
        "the workflow must not re-derive the workspace naming convention"
    )


def test_does_not_apply_infrastructure() -> None:
    """The maintenance workflow starts an already-deployed job; it must not run a
    Bicep apply (that stays in infra.yml). A stray apply here would couple the
    destructive path to the deploy pipeline.
    """
    run = _job_run_text(_maintenance_job(_load()))
    assert "az deployment sub create" not in run, "maintenance must not apply infrastructure"
    assert "what-if" not in run, "maintenance must not run a deploy what-if"


def test_request_threaded_through_env_not_interpolated() -> None:
    """The dispatch inputs reach the script through env vars, not direct
    ``${{ inputs.* }}`` interpolation — the injection-safe pattern.

    Anti-coincidental-pass: assert the env block maps each request var from its input
    *and* the run script references the shell vars (``$VAULT_ID``, ``$TARGET``), not
    ``${{ inputs.* }}``. A script that interpolated the input directly would let a
    crafted vault id or target inject shell.
    """
    job = _maintenance_job(_load())
    env = job.get("env") or {}
    assert env.get("COMMAND") == "${{ inputs.command }}"
    assert env.get("VAULT_ID") == "${{ inputs.vault_id }}"
    assert env.get("TARGET") == "${{ inputs.target }}"
    assert env.get("CONFIRM") == "${{ inputs.confirm }}"
    assert env.get("REASON") == "${{ inputs.reason }}"
    run = _job_run_text(job)
    assert "SAGE_DELETE_VAULT_ID=$VAULT_ID" in run, (
        "the start must use the env var, not the raw input"
    )
    assert "SAGE_PURGE_DOCUMENT_ID=$TARGET" in run, (
        "the start must use the env var, not the raw input"
    )
    assert "${{ inputs." not in run, "inputs must not be interpolated into the run script"


# ---------------------------------------------------------------------------
# Detector controls
# ---------------------------------------------------------------------------


def test_case_arm_scopes_to_one_arm() -> None:
    """``_case_arm`` must stop at the arm's ``;;`` — otherwise a per-arm
    assertion could be satisfied (or violated) by a neighboring arm's text."""
    sample = 'case "$X" in\n  alpha)\n    FIRST=1 ;;\n  beta)\n    SECOND=2 ;;\nesac'
    arm = _case_arm(sample, "alpha")
    assert "FIRST=1" in arm
    assert "SECOND=2" not in arm


def test_all_invocations_returns_each_occurrence() -> None:
    """``_all_invocations`` must return every occurrence with its own continued
    lines — a single-occurrence extraction would let the poll loop's invocation
    stand in for the failure path's."""
    sample = "az thing show \\\n  --query a\nfiller\naz thing show \\\n  --output json\n"
    got = _all_invocations(sample, "az thing show")
    assert len(got) == 2
    assert "--query a" in got[0]
    assert "--output json" not in got[0]
    assert "--output json" in got[1]


@pytest.mark.parametrize("name", ["infra", "maintenance"])
def test_workflows_offer_no_conversion(name):
    path = WORKFLOW.with_name(f"{name}.yml")
    text = path.read_text()
    workflow = yaml.safe_load(text)
    inputs = _on_block(workflow)["workflow_dispatch"]["inputs"]
    if name == "maintenance":
        assert "convert_vault" not in inputs["command"]["options"]
    else:
        assert not {"convert_legacy_vaults", "convert_first_vaults"} & inputs.keys()
        assert "recovery_preparation" in inputs
        for job in workflow["jobs"].values():
            assert "landing" not in job.get("if", "")
            for step in job.get("steps", []):
                assert step.get("id") != "convert"
                assert "steps.convert." not in step.get("if", "")
    assert not re.search(
        r"\b(?:convert_vault|convert-vault-report|convert_legacy_vaults|"
        r"convert_first_vaults|LANDING_CONVERSION|LANDING_ORDER|landing)\b",
        text,
    )


def test_dispatcher_has_no_landing_branch():
    parameters = inspect.signature(recovery_images.dispatch_mode).parameters
    assert not {"convert", "order"} & parameters.keys()
    source = inspect.getsource(recovery_images)
    assert not re.search(r"""['"]landing['"]""", source)
    assert "preserveMigrationFence" not in source

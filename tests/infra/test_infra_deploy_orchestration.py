"""Structural gate for the per-tenant CI deploy orchestration.

Locks the shape of ``.github/workflows/infra.yml`` as the authoritative,
dispatch-driven cloud deploy path parameterized per tenant via GitHub
Environments (CAS-ADR-042; the CAS Cloud Deployment Discipline). An operator
triggers the deploy and selects the target tenant's Environment, which carries
that tenant's federated deploy identity and its parameter set. The deploy job
orchestrates the full staged bring-up — build/push, a what-if gate, the Bicep
apply, the in-VNet Postgres bootstrap job, app-tier convergence, and the
post-deploy preflight — so multi-pass convergence is handled by CI rather than
by an operator re-running deploys.

These checks read the tracked workflow YAML only; the authoritative Bicep
compile is the workflow's own validate job. Command-present assertions anchor on
the command line that does the work, never on prose, so a paraphrasing comment
cannot satisfy a stage gate.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Final

import yaml

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
WORKFLOW: Final[Path] = REPO_ROOT / ".github" / "workflows" / "infra.yml"
MAIN_BICEP: Final[Path] = REPO_ROOT / "infra" / "main.bicep"

# A subscription / tenant / client id is a GUID. None of these identity
# coordinates may be hardcoded into the deploy workflow — they arrive as
# environment-scoped GitHub variables at deploy time.
_GUID_RE: Final[re.Pattern[str]] = re.compile(
    r"\b[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\b"
)


def _load() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _on_block(workflow: dict) -> dict:
    """The workflow trigger mapping (PyYAML keys bare ``on:`` as ``True``)."""
    block = workflow.get(True)
    if block is None:
        block = workflow.get("on")
    return block or {}


def _job_environment(job: dict) -> str | None:
    """The environment a job binds, whether given as a string or a mapping."""
    env = job.get("environment")
    if isinstance(env, str):
        return env
    if isinstance(env, dict):
        return env.get("name")
    return None


def _job_run_text(job: dict) -> str:
    """All ``run:`` script of a job, joined in step order."""
    steps = job.get("steps") or []
    return "\n".join(s.get("run", "") for s in steps if isinstance(s, dict))


def _uncommented_run_text(job: dict) -> str:
    """``_job_run_text`` with shell ``#`` comment lines removed, so a command named
    only in a comment cannot be mistaken for a real invocation by a token-mint gate.
    """
    return "\n".join(
        line for line in _job_run_text(job).splitlines() if not line.lstrip().startswith("#")
    )


def _deploy_job(workflow: dict) -> dict:
    """The job that applies the deployment — it runs ``az deployment sub create``."""
    for job in (workflow.get("jobs") or {}).values():
        if "az deployment sub create" in _uncommented_run_text(job):
            return job
    raise AssertionError("no deploy job runs `az deployment sub create`")


def test_dispatch_selects_tenant_environment() -> None:
    """The deploy is operator-triggered and selects the tenant's Environment by a
    workflow_dispatch input; the deploy job binds that selected environment rather
    than a hardcoded tenant.
    """
    workflow = _load()
    dispatch = _on_block(workflow).get("workflow_dispatch") or {}
    inputs = dispatch.get("inputs") or {}
    assert "environment" in inputs, (
        "workflow_dispatch must take an `environment` input selecting the tenant"
    )
    env = _job_environment(_deploy_job(workflow))
    assert env is not None, "the deploy job must bind a GitHub Environment (the deployment gate)"
    assert "inputs.environment" in env, (
        f"the deploy environment must be the dispatch-selected tenant, not a literal: {env!r}"
    )


def test_deploy_orchestrates_staged_bringup_in_order() -> None:
    """The deploy job runs the full staged bring-up, and the stages appear in the
    order convergence requires: what-if gate, Bicep apply, the in-VNet bootstrap
    job, app-tier convergence, then the post-deploy preflight.
    """
    runs = _uncommented_run_text(_deploy_job(_load()))
    anchors = [
        "az deployment sub what-if",
        "az deployment sub create",
        "az containerapp job start",
        "python3 deploy/converge-apps.py",
        "deploy/cloud-preflight.sh",
    ]
    positions: list[int] = []
    for anchor in anchors:
        idx = runs.find(anchor)
        assert idx != -1, f"deploy job missing orchestration stage: {anchor!r}"
        positions.append(idx)
    assert positions == sorted(positions), (
        f"deploy stages out of order: {list(zip(anchors, positions))}"
    )


def _bootstrap_job_wait_step_run(workflow: dict) -> str:
    """The ``run:`` script of the deploy step that starts the in-VNet bootstrap job."""
    for job in (workflow.get("jobs") or {}).values():
        for step in job.get("steps") or []:
            run = step.get("run", "") if isinstance(step, dict) else ""
            if "az containerapp job start" in run:
                return run
    raise AssertionError("no step runs `az containerapp job start`")


def test_bootstrap_job_wait_fails_on_non_terminal_timeout() -> None:
    """The bootstrap-job wait must fail the deploy if the job never reaches a
    terminal status within the wait budget — it must not fall through to success.

    The poll loop breaks on ``Succeeded`` and exits non-zero on a terminal failure,
    but a bounded loop that simply *ends* (the job still Running/Pending at the last
    iteration) must not let the deploy proceed to restart the app tier against an
    incomplete bootstrap — the path that leaves the workload's ``CREATE EXTENSION``
    facing an as-yet-uncreated extension (InsufficientPrivilege at vault load). A
    sentinel set only on ``Succeeded`` plus a post-loop guard that exits non-zero
    closes that fall-through. Anchored on the control lines, not prose.
    """
    run = _bootstrap_job_wait_step_run(_load())
    assert "az containerapp job execution show" in run, (
        "the wait must poll the job execution status"
    )
    # A terminal-failure status fails the step from inside the loop.
    assert re.search(r"Failed\|Degraded\|Stopped\)[^\n]*exit 1", run), (
        "a terminal-failure status must fail the step"
    )
    # Success is recorded only on the Succeeded arm...
    assert re.search(r"Succeeded\)\s+BOOTSTRAP_SUCCEEDED=true", run), (
        "the wait must record success only on the Succeeded status"
    )
    # ...and after the loop a non-success sentinel fails the step, so a timed-out
    # (still non-terminal) job cannot pass silently.
    collapsed = re.sub(r"[ \t]+", " ", run)
    guard = re.search(r'if \[ "\$BOOTSTRAP_SUCCEEDED" != true \]', collapsed)
    assert guard is not None, "a post-loop guard must check the success sentinel"
    assert "exit 1" in collapsed[guard.start() :], (
        "the post-loop guard must exit non-zero when the job never reached Succeeded"
    )


def test_whatif_gate_precedes_apply() -> None:
    """A what-if / validate gate runs before the apply and so can block on a Bicep
    error before any change is made.
    """
    runs = _uncommented_run_text(_deploy_job(_load()))
    whatif = runs.find("az deployment sub what-if")
    apply = runs.find("az deployment sub create")
    assert whatif != -1, "deploy job must run a what-if gate"
    assert apply != -1, "deploy job must apply the deployment"
    assert whatif < apply, "the what-if gate must run before the apply"


def test_build_uses_reusable_workflow_and_deploy_needs_it() -> None:
    """Images come from the shared reusable build workflow (single source of the
    build), invoked with push enabled for the tenant's registry; the deploy job
    depends on that build.
    """
    workflow = _load()
    jobs = workflow.get("jobs") or {}
    build_jobs = [
        name
        for name, job in jobs.items()
        if isinstance(job.get("uses"), str) and "build-images.yml" in job["uses"]
    ]
    assert build_jobs, "a job must call the reusable ./.github/workflows/build-images.yml"
    for name in build_jobs:
        with_block = jobs[name].get("with") or {}
        assert str(with_block.get("push")).lower() == "true", (
            "the deploy build job must call the reusable workflow with push: true"
        )
    deploy = _deploy_job(workflow)
    needs = deploy.get("needs")
    needs_list = [needs] if isinstance(needs, str) else list(needs or [])
    assert any(n in build_jobs for n in needs_list), (
        "the deploy job must depend on the reusable build job"
    )


def _required_bicep_param_names() -> list[str]:
    """Every ``main.bicep`` parameter declared with no default value.

    A required parameter with no matching entry in the deploy job's
    ``--parameters`` list fails ``az deployment sub create`` outright — the
    live-deploy-only failure mode this gate exists to catch before a dispatch.
    """
    names: list[str] = []
    for line in MAIN_BICEP.read_text(encoding="utf-8").splitlines():
        match = re.match(r"\s*param\s+(\w+)\b(.*)$", line)
        if match and "=" not in match.group(2):
            names.append(match.group(1))
    return names


def test_deploy_passes_every_required_bicep_parameter() -> None:
    """Every required (no-default) ``main.bicep`` parameter is passed by name in
    both the what-if gate and the apply step's ``--parameters`` list.

    A required parameter added to the template without a matching
    ``name="$VAR"`` entry here compiles clean, passes the workflow's own
    structural gates, and only fails on a live ``az deployment sub create`` —
    exactly the class of change this repo's azure-deploy-review discipline
    flags as non-locally-verifiable.
    """
    required = _required_bicep_param_names()
    assert required, "no required params parsed from main.bicep (parser drift?)"
    runs = _uncommented_run_text(_deploy_job(_load()))
    for name in required:
        assert re.search(rf"\b{re.escape(name)}=", runs), (
            f"deploy job must pass required main.bicep parameter {name!r} "
            "(missing from --parameters would fail az deployment sub create)"
        )


def test_parameters_sourced_from_variables_not_repo() -> None:
    """The apply targets the orchestrator template directly and passes inline
    parameters; it consumes no committed per-tenant ``.bicepparam`` — tenant-isms
    stay out of the repository and arrive as environment variables at deploy time.
    """
    runs = _uncommented_run_text(_deploy_job(_load()))
    assert "infra/main.bicep" in runs, "deploy must target the infra/main.bicep template"
    assert "--parameters" in runs, "deploy must pass inline parameters"
    assert not re.search(r"main\.[A-Za-z0-9_-]+\.bicepparam", runs), (
        "deploy must not consume a committed per-tenant .bicepparam; parameters come "
        "from environment variables at deploy time"
    )


def test_no_hardcoded_identity_in_workflow() -> None:
    """No subscription/tenant/client GUID is baked into the workflow; the deploy
    identity is read from a GitHub Environment secret.
    """
    raw = WORKFLOW.read_text(encoding="utf-8")
    assert not _GUID_RE.search(raw), "no identity GUID may be hardcoded in the deploy workflow"
    assert "secrets.AZURE_CLIENT_ID" in raw, (
        "Azure-touching jobs must read the deploy identity from a GitHub secret"
    )


def test_oidc_posture_preserved() -> None:
    """The deploy job requests the OIDC token and carries no stored client
    secret. The grant sits on the job that signs in, not the workflow, so the
    PR-reachable ``validate`` job never holds it."""
    workflow = _load()
    raw = WORKFLOW.read_text(encoding="utf-8")
    deploy_permissions = (workflow["jobs"]["deploy"].get("permissions")) or {}
    assert deploy_permissions.get("id-token") == "write", "deploy must request id-token: write"
    assert "id-token" not in (workflow.get("permissions") or {}), (
        "id-token must not be granted at workflow level"
    )
    assert "id-token" not in (workflow["jobs"]["validate"].get("permissions") or {})
    lowered = raw.lower()
    for forbidden in ("client-secret", "client_secret", "azure_client_secret", "creds:"):
        assert forbidden not in lowered, (
            f"deploy identity must be OIDC-federated, not a stored secret ({forbidden!r})"
        )


def test_deploy_gate_not_keyed_on_environment_scoped_setting() -> None:
    """The deploy job's job-level ``if`` must not gate on an environment-scoped
    setting. GitHub does not expose environment variables to a job-level ``if``
    (only repository/org vars), nor any secret, so gating the apply on the client id —
    which is environment-scoped in the per-tenant model — evaluates empty and
    skips the deploy forever. The apply is gated by the dispatch event plus the
    environment binding and the ``azure/login`` step instead.
    """
    deploy = _deploy_job(_load())
    condition = str(deploy.get("if") or "")
    assert "vars." not in condition and "secrets." not in condition, (
        "deploy job `if` must not reference an environment-scoped var (invisible at "
        f"job-level if); gate via the dispatch event + environment binding. Got: {condition!r}"
    )


def test_preflight_mints_v2_scoped_token() -> None:
    """The post-deploy preflight mints its bearer via the v2 *scope* endpoint
    (``--scope <audience>/.default``), never the v1 ``--resource`` endpoint.

    ``--resource`` always returns a token whose issuer is ``sts.windows.net``
    (``ver=1.0``); the APIM ``validate-jwt`` policy and the SAGE backend both
    expect a ``…/v2.0`` issuer, so a v1 token is rejected with 401 at the edge
    before the request ever reaches the backend. ``--resource`` also ignores the
    resource app's ``requestedAccessTokenVersion``, so only moving the mint to the
    ``/.default`` scope endpoint actually yields a v2 token.
    """
    runs = _uncommented_run_text(_deploy_job(_load()))
    # Strip shell comments (above), then collapse line-continuations so the flag and
    # its audience read as one logical command line. Comment-stripping is load-bearing:
    # the mint anchor `az account get-access-token` can appear in an adjacent v1/v2
    # explainer comment, and re.search would otherwise match that comment first and go
    # blind to a --resource (v1) regression in the real command below it.
    collapsed = re.sub(r"\s+", " ", runs.replace("\\\n", " "))
    match = re.search(r"az account get-access-token.*?\)", collapsed)
    assert match is not None, "preflight must mint a bearer token for the SAGE audience"
    mint = match.group(0)
    assert '--scope "$SAGE_AUDIENCE/.default"' in mint, (
        "preflight must mint via the v2 scope endpoint (--scope <audience>/.default), "
        f"whose issuer matches APIM and the SAGE backend; got: {mint!r}"
    )
    assert "--resource" not in mint, (
        "preflight must not mint via --resource (the v1 token endpoint; it ignores the "
        "resource app's requestedAccessTokenVersion and always returns iss=sts.windows.net)"
    )


def test_preflight_wires_resource_token_probe() -> None:
    """The preflight step arms the resource-registration check's token-probe
    seam with the committed helper. The check SKIPs when the seam is unset --
    correct for an operator shell without an az session, but silent false
    assurance if CI never sets it: the one advertised-but-unregistered resource
    the check exists to catch would sail through every deploy unprobed.
    """
    runs = _uncommented_run_text(_deploy_job(_load()))
    collapsed = re.sub(r"\s+", " ", runs.replace("\\\n", " "))
    # The assignment must sit among the env prefixes of the preflight command
    # itself -- an assignment on some other step's command line arms nothing.
    assert re.search(
        r'PREFLIGHT_RESOURCE_TOKEN_PROBE_CMD="deploy/resource-token-probe\.sh"'
        r'(?: [A-Z_]+="[^"]*")* deploy/cloud-preflight\.sh',
        collapsed,
    ), (
        "the preflight invocation must set PREFLIGHT_RESOURCE_TOKEN_PROBE_CMD to the "
        "committed probe helper as one of its own env prefixes, or the "
        "advertised-resources registration check SKIPs in CI forever"
    )


def _step_runs(step: dict, command: str) -> bool:
    """Whether a step's uncommented ``run:`` script invokes ``command``."""
    return command in _uncommented_run_text({"steps": [step]})


def _is_azure_login(step: dict) -> bool:
    return str(step.get("uses") or "").startswith("azure/login@")


def _post_deploy_sign_in_problem(steps: list[dict]) -> str | None:
    """Why the post-deploy steps lack a fresh Azure sign-in, or None when they have one.

    A federated sign-in's client assertion is accepted for a few minutes (plus the
    token issuer's clock-skew allowance), and every token minted for a new scope
    re-presents it. The preflight mints new-scope tokens (the SAGE audience, then
    one per advertised resource), so it must follow a sign-in made after the
    long-running stages, not the one the job opened with. The check requires an
    ``azure/login`` step as the only step between app-tier convergence and the
    preflight, signing in as the same identity as the job's first sign-in, and
    unconditional, so a failed sign-in stops the job before the fence release.
    """
    converge = next(
        (i for i, s in enumerate(steps) if _step_runs(s, "python3 deploy/converge-apps.py")), None
    )
    preflight = next(
        (i for i, s in enumerate(steps) if _step_runs(s, "deploy/cloud-preflight.sh")), None
    )
    if converge is None or preflight is None or converge > preflight:
        return "the deploy job must converge the app tier and then run the preflight"
    between = steps[converge + 1 : preflight]
    if len(between) != 1 or not _is_azure_login(between[0]):
        return (
            "the post-deploy preflight gate must be immediately preceded by a fresh "
            "azure/login step, placed after app-tier convergence; found "
            f"{[s.get('name') or s.get('uses') for s in between]!r} between them"
        )
    relogin = between[0]
    first = next((s for s in steps if _is_azure_login(s)), None)
    if first is relogin or first is None:
        return "the job must sign in to Azure before the deployment stages as well"
    if relogin.get("uses") != first.get("uses") or relogin.get("with") != first.get("with"):
        return "the fresh sign-in must use the same pinned action and identity as the first"
    if "if" in relogin or relogin.get("continue-on-error"):
        return "the fresh sign-in must be unconditional and must fail the job when it fails"
    return None


def test_post_deploy_steps_follow_a_fresh_sign_in() -> None:
    """The preflight and the fence release run on a sign-in made after convergence.

    The job's first sign-in is minutes old by then; a slow apply or bootstrap
    pushes it past the assertion's validity, the preflight cannot mint its token,
    and the fence release behind it never runs.
    """
    problem = _post_deploy_sign_in_problem(_deploy_job(_load())["steps"])
    assert problem is None, problem


def test_fresh_sign_in_check_rejects_a_missing_or_misplaced_sign_in() -> None:
    """Control for the gate above: it fails on each way the fresh sign-in can be lost."""
    steps = _deploy_job(_load())["steps"]
    assert _post_deploy_sign_in_problem(steps) is None
    relogin_index = [i for i, s in enumerate(steps) if _is_azure_login(s)][-1]
    relogin = steps[relogin_index]
    converge = next(
        i for i, s in enumerate(steps) if _step_runs(s, "python3 deploy/converge-apps.py")
    )
    without = steps[:relogin_index] + steps[relogin_index + 1 :]
    early = without[:converge] + [relogin] + without[converge:]
    other_identity = [
        {**s, "with": {**s["with"], "client-id": "${{ secrets.OTHER_CLIENT_ID }}"}}
        if s is relogin
        else s
        for s in steps
    ]
    conditional = [{**s, "if": "always()"} if s is relogin else s for s in steps]
    tolerated = [{**s, "continue-on-error": True} if s is relogin else s for s in steps]
    for label, mutated in (
        ("removed", without),
        ("moved before convergence", early),
        ("different identity", other_identity),
        ("conditional", conditional),
        ("failure tolerated", tolerated),
    ):
        assert _post_deploy_sign_in_problem(mutated) is not None, (
            f"the fresh sign-in check passed with the sign-in {label}"
        )


def test_uncommented_run_text_strips_comment_lines() -> None:
    """A command named only in a shell comment is absent from the scanned text, so a
    comment cannot be mistaken for a real invocation. Without this, the re.search mint
    gate above would match a v1/v2 explainer comment first and mask a --resource
    regression in the real command below it.
    """
    job = {
        "steps": [
            {
                "run": (
                    "# mint with az account get-access-token --scope ... (v2), not --resource\n"
                    'AUTH_TOKEN="$(az account get-access-token '
                    '--scope "$SAGE_AUDIENCE/.default" -o tsv)"\n'
                )
            }
        ]
    }
    text = _uncommented_run_text(job)
    assert "# mint with" not in text, "shell comment lines must be stripped"
    assert text.count("az account get-access-token") == 1, (
        "only the real invocation survives; the comment's phantom mention is gone"
    )
    assert "not --resource" not in text, "the comment's --resource mention must not survive"


# ---------------------------------------------------------------------------
# pgvector version report: surfaced after the bootstrap, never gating the deploy
# ---------------------------------------------------------------------------

_REPORT_SCRIPT: Final[str] = "bash deploy/pgvector-version-report.sh"
_REPORT_COORDINATES: Final[dict[str, str]] = {
    "AZURE_CLIENT_ID": "${{ secrets.AZURE_CLIENT_ID }}",
    "AZURE_TENANT_ID": "${{ secrets.AZURE_TENANT_ID }}",
    "AZURE_SUBSCRIPTION_ID": "${{ secrets.AZURE_SUBSCRIPTION_ID }}",
}


_REPORT_INVOCATION = (
    "bash deploy/pgvector-version-report.sh"
    ' "$LOG_CUSTOMER_ID" "$BOOTSTRAP_JOB" "$BOOTSTRAP_EXECUTION"'
)


def _pgvector_report_problem(steps: list[dict]) -> str | None:
    """Why the deploy job does not surface the bootstrap's pgvector report safely."""
    bootstrap = [i for i, s in enumerate(steps) if s.get("id") == "bootstrap"]
    if len(bootstrap) != 1:
        return "expected exactly one bootstrap-job step"
    boot = steps[bootstrap[0]]
    if not _step_runs(boot, "az containerapp job start"):
        return "the step with id: bootstrap must start the bootstrap job"
    if not re.search(r'echo "execution=\$EXECUTION" >> "\$GITHUB_OUTPUT"', boot.get("run", "")):
        return "the bootstrap step must export its execution name"
    reports = [i for i, s in enumerate(steps) if _step_runs(s, _REPORT_SCRIPT)]
    if len(reports) != 1:
        return f"expected exactly one step running {_REPORT_SCRIPT!r}"
    index = reports[0]
    report = steps[index]
    if index != len(steps) - 1:
        return "the report step must be the job's last step, after the fence release"
    if report.get("continue-on-error") is not True:
        return "the report step must set continue-on-error: true"
    timeout = report.get("timeout-minutes")
    if not isinstance(timeout, int) or not 0 < timeout <= 5:
        return "the report step must carry its own timeout of at most 5 minutes"
    condition = str(report.get("if", ""))
    if "steps.bootstrap.outcome == 'success'" not in condition or "!cancelled()" not in condition:
        return "the report step must run whenever the bootstrap succeeded and the run is live"
    env = report.get("env") or {}
    if env.get("BOOTSTRAP_EXECUTION") != "${{ steps.bootstrap.outputs.execution }}":
        return "the report step must take the execution name from the bootstrap step's output"
    lines = [line.strip() for line in report.get("run", "").splitlines()]
    joined = "\n".join(lines)

    def first(pattern: str) -> int | None:
        return next((i for i, line in enumerate(lines) if re.search(pattern, line)), None)

    renewal = first(r"^bash deploy/azure-federated-signin\.sh --if-stale\b")
    extension = first(r"^az extension add --name log-analytics\b")
    invocation = first(r"^" + re.escape(_REPORT_INVOCATION) + r"$")
    first_az = first(r"^(\w+=\"\$\()?az ")
    for name, output in (
        ("LOG_CUSTOMER_ID", "logAnalyticsCustomerId"),
        ("BOOTSTRAP_JOB", "bootstrapJobName"),
    ):
        if not re.search(
            rf'{name}="\$\(az deployment sub show --name "\$ENVIRONMENT_NAME" \\\s*'
            rf"--query properties\.outputs\.{output}\.value -o tsv",
            joined,
        ):
            return f"the report step must assign {name} from the {output} deployment output"
    if invocation is None:
        return f"the report step must run exactly: {_REPORT_INVOCATION}"
    if renewal is None or first_az is None or renewal > first_az:
        return "the report step must renew the deploy sign-in before its first az call"
    if extension is None or extension > invocation:
        return "the report step must provision the log-analytics CLI extension before the query"
    if any(env.get(k) != v for k, v in _REPORT_COORDINATES.items()):
        return "the report step must expose the deploy identity coordinates for sign-in renewal"
    return None


def test_deploy_surfaces_the_pgvector_report_without_gating() -> None:
    """After a successful bootstrap the deploy run shows the job's pgvector report,
    from a final step that cannot fail the deploy and still runs when the
    preflight fails.
    """
    problem = _pgvector_report_problem(_deploy_job(_load())["steps"])
    assert problem is None, problem


def test_pgvector_report_check_rejects_each_break() -> None:
    steps = _deploy_job(_load())["steps"]
    assert _pgvector_report_problem(steps) is None
    idx = next(i for i, s in enumerate(steps) if _step_runs(s, _REPORT_SCRIPT))
    boot = next(i for i, s in enumerate(steps) if _step_runs(s, "az containerapp job start"))

    def replace(i: int, **changes: object) -> list[dict]:
        out = list(steps)
        out[i] = {k: v for k, v in {**steps[i], **changes}.items() if v is not None}
        return out

    def run_edit(old: str, new: str) -> list[dict]:
        assert old in steps[idx]["run"], old
        return replace(idx, run=steps[idx]["run"].replace(old, new))

    def run_drop(pattern: str) -> list[dict]:
        kept = [line for line in steps[idx]["run"].splitlines(True) if not re.search(pattern, line)]
        assert len(kept) < len(steps[idx]["run"].splitlines(True)), pattern
        return replace(idx, run="".join(kept))

    def env_edit(old_key: str, new_key: str, value: str | None) -> list[dict]:
        env = dict(steps[idx]["env"])
        original = env.pop(old_key)
        env[new_key] = original if value is None else value
        return replace(idx, env=env)

    moved = steps[:idx] + steps[idx + 1 :]
    moved = moved[: boot + 1] + [steps[idx]] + moved[boot + 1 :]
    for label, mutated in (
        ("tolerance removed", replace(idx, **{"continue-on-error": None})),
        ("own timeout removed", replace(idx, **{"timeout-minutes": None})),
        ("timeout too long", replace(idx, **{"timeout-minutes": 30})),
        ("gates on success()", replace(idx, **{"if": "success()"})),
        ("bootstrap id removed", replace(boot, id=None)),
        (
            "execution not exported",
            replace(boot, run=steps[boot]["run"].replace('"$GITHUB_OUTPUT"', '"/dev/null"')),
        ),
        ("not last", moved),
        ("coordinates missing", replace(idx, env=None)),
        ("execution argument dropped", run_edit(' "$BOOTSTRAP_EXECUTION"\n', "\n")),
        (
            "job and execution swapped",
            run_edit(
                '"$BOOTSTRAP_JOB" "$BOOTSTRAP_EXECUTION"',
                '"$BOOTSTRAP_EXECUTION" "$BOOTSTRAP_JOB"',
            ),
        ),
        ("execution env renamed", env_edit("BOOTSTRAP_EXECUTION", "EXECUTION", None)),
        (
            "execution env bound to the wrong output",
            env_edit(
                "BOOTSTRAP_EXECUTION",
                "BOOTSTRAP_EXECUTION",
                "${{ steps.bootstrap.outputs.execution_name }}",
            ),
        ),
        (
            "renewal removed",
            run_edit("bash deploy/azure-federated-signin.sh --if-stale || true\n", ""),
        ),
        ("extension not provisioned", run_drop(r"az extension add --name log-analytics")),
        (
            "workspace from the wrong output",
            run_edit("logAnalyticsCustomerId", "logAnalyticsWorkspaceId"),
        ),
        ("job from the wrong output", run_edit("bootstrapJobName", "migrationJobName")),
        ("removed", steps[:idx] + steps[idx + 1 :]),
    ):
        assert _pgvector_report_problem(mutated) is not None, label


# ---------------------------------------------------------------------------
# Opt-in pgvector extension update: a dispatch input, off by default
# ---------------------------------------------------------------------------

_UPDATE_INPUT: Final[str] = "update_pgvector_extension"
_UPDATE_ENV: Final[str] = "UPDATE_PGVECTOR_EXTENSION"
# The wrapper that keeps both commands' output out of the log.
_WRAPPER: Final[str] = r'python3 deploy/workflow_privacy\.py run --output "[^"]+" --\s+'
_UPDATE_ARG: Final[str] = 'updatePgvectorExtension="$UPDATE_PGVECTOR_EXTENSION"'


def _update_input_problem(workflow: dict) -> str | None:
    """Why the extension-update switch does not reach both deployment commands."""
    inputs = (_on_block(workflow).get("workflow_dispatch") or {}).get("inputs") or {}
    spec = inputs.get(_UPDATE_INPUT)
    if not isinstance(spec, dict):
        return f"workflow_dispatch must declare the {_UPDATE_INPUT!r} input"
    if spec.get("type") != "boolean" or spec.get("default") is not False:
        return f"{_UPDATE_INPUT!r} must be a boolean defaulting to false"
    if spec.get("required"):
        return f"{_UPDATE_INPUT!r} must be optional"
    deploy = _deploy_job(workflow)
    if (deploy.get("env") or {}).get(_UPDATE_ENV) != f"${{{{ inputs.{_UPDATE_INPUT} }}}}":
        return f"the deploy job must map {_UPDATE_INPUT!r} into {_UPDATE_ENV}"
    for command in ("az deployment sub what-if", "az deployment sub create"):
        steps = [
            s.get("run", "")
            for s in deploy.get("steps") or []
            if isinstance(s, dict) and command in s.get("run", "")
        ]
        if len(steps) != 1:
            return f"exactly one step must run {command}"
        # Read the command as the shell does: comment lines dropped, continuations
        # joined, so the argument must be a token of the same logical command and
        # not a comment, a stray line, or a substring of another value.
        uncommented = "\n".join(
            line for line in steps[0].splitlines() if not line.lstrip().startswith("#")
        )
        logical = [
            line.split()
            for line in uncommented.replace("\\\n", " ").splitlines()
            if re.match(_WRAPPER + re.escape(command), line.strip())
        ]
        if len(logical) != 1 or _UPDATE_ARG not in logical[0]:
            return f"{command} must pass {_UPDATE_ARG}"
    if f"inputs.{_UPDATE_INPUT}" in _job_run_text(deploy):
        return "the input must reach the scripts through env, never inline"
    return None


def test_update_input_reaches_what_if_and_apply_off_by_default() -> None:
    """The deploy-time switch is an optional boolean dispatch input defaulting to
    false, mapped through the job environment and passed to both the what-if gate
    and the apply, so a preview shows the same template the apply deploys.
    """
    problem = _update_input_problem(_load())
    assert problem is None, problem


def test_update_input_detector_controls() -> None:
    import copy

    workflow = _load()
    assert _update_input_problem(workflow) is None

    def mutated(change) -> dict:
        clone = copy.deepcopy(workflow)
        change(clone)
        return clone

    def inputs(w: dict) -> dict:
        return _on_block(w)["workflow_dispatch"]["inputs"]

    def drop_arg(command: str):
        def change(w: dict) -> None:
            for step in _deploy_job(w)["steps"]:
                if isinstance(step, dict) and command in step.get("run", ""):
                    step["run"] = step["run"].replace(_UPDATE_ARG, "")

        return change

    def rewrite(command: str, old: str, new: str):
        def change(w: dict) -> None:
            for step in _deploy_job(w)["steps"]:
                if isinstance(step, dict) and command in step.get("run", ""):
                    assert old in step["run"], (command, old)
                    step["run"] = step["run"].replace(old, new)

        return change

    def inline(w: dict) -> None:
        for step in _deploy_job(w)["steps"]:
            if isinstance(step, dict) and "az deployment sub create" in step.get("run", ""):
                step["run"] += f"\necho ${{{{ inputs.{_UPDATE_INPUT} }}}}"

    cases = {
        "input absent": lambda w: inputs(w).pop(_UPDATE_INPUT),
        "default on": lambda w: inputs(w)[_UPDATE_INPUT].update(default=True),
        "string type": lambda w: inputs(w)[_UPDATE_INPUT].update(type="string"),
        "required": lambda w: inputs(w)[_UPDATE_INPUT].update(required=True),
        "env unmapped": lambda w: _deploy_job(w)["env"].pop(_UPDATE_ENV),
        "what-if omits": drop_arg("az deployment sub what-if"),
        "create omits": drop_arg("az deployment sub create"),
        "inline expansion": inline,
        "what-if continuation dropped": rewrite(
            "az deployment sub what-if",
            'sharepointDriveId="$SHAREPOINT_DRIVE_ID" \\\n',
            'sharepointDriveId="$SHAREPOINT_DRIVE_ID"\n',
        ),
        "create continuation dropped": rewrite(
            "az deployment sub create",
            'sharepointDriveId="$SHAREPOINT_DRIVE_ID" \\\n',
            'sharepointDriveId="$SHAREPOINT_DRIVE_ID"\n',
        ),
        "create argument commented": rewrite(
            "az deployment sub create", _UPDATE_ARG, f"# {_UPDATE_ARG}"
        ),
        "create argument renamed": rewrite(
            "az deployment sub create", _UPDATE_ARG, f"x{_UPDATE_ARG}"
        ),
    }
    for label, change in cases.items():
        assert _update_input_problem(mutated(change)) is not None, label

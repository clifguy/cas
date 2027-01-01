"""Workflow logs are public: no job that signs in to Azure may print tenant details.

Every workflow is read, so a new one that signs in is covered without being
listed here. Each rule is a pure function over a parsed workflow, and the
controls below feed it the defect it exists to catch.
"""

from __future__ import annotations

import copy
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Callable, Final

import pytest
import yaml

from deploy import workflow_privacy as privacy

ROOT: Final[Path] = Path(__file__).resolve().parents[2]
WORKFLOWS: Final[Path] = ROOT / ".github" / "workflows"
PROTECT: Final[str] = "python3 deploy/workflow_privacy.py protect"
RUN: Final[str] = "python3 deploy/workflow_privacy.py run --output "
RETAIN: Final[str] = "python3 deploy/release_images.py retain "
# Answers that name nothing: a status, a limit, a version number.
SAFE_QUERY: Final[re.Pattern[str]] = re.compile(
    r"--query \S*(properties\.status|replicaRetryLimit|postgresServerMajor\.value)\b"
)
SIGN_IN: Final[re.Pattern[str]] = re.compile(r"\baz login\b|azure-federated-signin\.sh")
# What a job that signs in may publish. Each was read and found to carry no
# tenant detail: the performance archives are encrypted for the owner, the trial
# measures a local image, and the summary is fixed text.
ARTIFACTS: Final[set[tuple[str, str]]] = {
    (
        "ingest-performance",
        "azure-ingest-performance-${{ github.run_id }}-${{ github.run_attempt }}",
    ),
    ("ingest-performance", "azure-ingest-cleanup-${{ github.run_id }}-${{ github.run_attempt }}"),
    ("build-images", "embedding-contention-trial"),
}
SUMMARIES: Final[set[tuple[str, str]]] = {
    ("sharepoint-validate", "Record deferred least-privilege probe"),
}
PRIVATE_FILES: Final[tuple[str, ...]] = ("release-what-if", "release-approval")


def _load_all() -> dict[str, dict]:
    return {p.stem: yaml.safe_load(p.read_text()) for p in sorted(WORKFLOWS.glob("*.y*ml"))}


def _commands(step: dict) -> list[str]:
    """Logical shell commands: comments dropped and continued lines joined."""
    text = "\n".join(
        line for line in step.get("run", "").splitlines() if not line.lstrip().startswith("#")
    )
    return [line.strip() for line in re.sub(r"\s*\\\n\s*", " ", text).splitlines() if line.strip()]


def _uses(step: dict) -> str:
    """The action a step runs; GitHub resolves its name without regard to case."""
    return step.get("uses", "").lower()


def _signs_in(step: dict) -> bool:
    return _uses(step).startswith("azure/") or any(SIGN_IN.search(c) for c in _commands(step))


def _azure_jobs(workflow: dict) -> dict[str, dict]:
    """Jobs that sign in, and any that could by a route not recognized here: every
    sign-in exchanges the run's identity token, which takes this permission."""

    def may_sign_in(job: dict) -> bool:
        granted = job.get("permissions", workflow.get("permissions"))
        token = granted.get("id-token") if isinstance(granted, dict) else granted
        return token in ("write", "write-all")

    return {
        name: job
        for name, job in workflow["jobs"].items()
        if job.get("steps") and (may_sign_in(job) or any(_signs_in(s) for s in job["steps"]))
    }


def _protect_problems(job: dict) -> list[str]:
    steps = job["steps"]
    sign_in = next((i for i, s in enumerate(steps) if _signs_in(s)), len(steps) - 1)
    found = [i for i, s in enumerate(steps) if PROTECT in _commands(s)]
    if not found:
        return ["the job signs in to Azure without protecting its settings"]
    step = steps[found[0]]
    problems = []
    if found[0] > sign_in:
        problems.append("settings are protected only after the sign-in")
    if step.get("if", steps[sign_in].get("if")) != steps[sign_in].get("if"):
        problems.append("the protection can be skipped while the sign-in runs")
    if step.get("continue-on-error"):
        problems.append("a failed protection does not stop the job")
    visible = {**job.get("env", {}), **step.get("env", {})}
    for name in sorted(set(re.findall(r"secrets\.(\w+)", str(job))) & set(privacy.IDENTIFYING)):
        if visible.get(name) != f"${{{{ secrets.{name} }}}}":
            problems.append(f"the protection cannot see {name}")
    if visible.get("SETTINGS_LEFT_BLANK") != "${{ vars.SETTINGS_LEFT_BLANK }}":
        problems.append("the protection cannot see which settings may be blank")
    return problems


def _setting_problems(workflow: dict) -> list[str]:
    # Any spelling: dotted, indexed, or the whole context.
    text = json.dumps(workflow, default=str)
    used = {name.upper() for name in re.findall(r"\bvars\.(\w+)", text, re.I)}
    problems = [f"{name} is read from a variable" for name in used & set(privacy.IDENTIFYING)]
    problems += [
        f"{name} is not classified" for name in used - privacy.VARIABLES - set(privacy.IDENTIFYING)
    ]
    # Only inside an expression: a jq filter may index a field of the same name.
    indexed = r"\$\{\{(?:(?!\}\}).)*\b(vars|secrets|inputs)\s*\["
    if re.search(rf"{indexed}|toJSON\(\s*(vars|secrets|github\.event|inputs)\b", text, re.I):
        problems.append("a whole context or an indexed variable can reach the log")
    return problems


def _request_problems(workflow: dict) -> list[str]:
    trigger = workflow.get(True) or workflow.get("on") or {}
    dispatch = (trigger.get("workflow_dispatch") or {}) if isinstance(trigger, dict) else {}
    if "vault_id" not in (dispatch.get("inputs") or {}):
        return []
    # Everything but the trigger that declares the inputs: a run name is public too.
    text = json.dumps([v for k, v in workflow.items() if k not in (True, "on")], default=str)
    return [
        f"the request field {name} is printed in a step header"
        for name in privacy.REQUEST_FIELDS
        if re.search(rf"\binputs\.{name}\b", text, re.I)
    ]


def _captured(commands: list[str]) -> set[str]:
    """Shell variables that hold what Azure answered, directly or by assignment.

    A job's status or setting that names nothing may be printed.
    """
    held: set[str] = set()
    for command in commands:
        for name, value in re.findall(r"\b(\w+)=(\"\$\(az .*|\S+)", command):
            if re.match(r"\"\$\(az ", value):
                if not SAFE_QUERY.search(value):
                    held.add(name)
            elif any(_refers(value, other) for other in held):
                held.add(name)
    return held


def _refers(text: str, name: str) -> bool:
    return bool(re.search(rf"\$\{{?{name}\b", text))


def _output_problems(job: dict) -> list[str]:
    problems = []
    for step in job["steps"]:
        held = _captured(_commands(step))
        for command in _commands(step):
            if re.search(r"\baz deployment \w+ (what-if|create)\b", command):
                if not re.match(re.escape(RUN) + r'"[^"]+" -- az deployment ', command):
                    problems.append(f"bypasses the wrapper: {command[:60]}")
            if re.search(r"\baz deployment \w+ show\b", command):
                if not re.search(r'="\$\(az deployment ', command):
                    problems.append(f"prints deployment outputs: {command[:60]}")
            # The wrapper and the registry record are the only readers, each with
            # nothing chained, piped or redirected after it.
            if any(name in command for name in PRIVATE_FILES) and not (
                command.startswith((RUN, RETAIN)) and not re.search(r"[;|&<>`]|\$\(", command)
            ):
                problems.append(f"handles private output: {command[:60]}")
            if (
                re.search(r"\b(echo|printf|cat|tee|jq)\b", command)
                and any(_refers(command, name) for name in held)
                and not re.search(r' > "\$RUNNER_TEMP/[\w-]+"$', command)
            ):
                problems.append(f"prints a captured Azure value: {command[:60]}")
            if re.search(r"\baz containerapp (job )?logs\b|\baz monitor log-analytics\b", command):
                problems.append(f"copies cloud logs: {command[:60]}")
            if re.search(r"\baz containerapp .*--output (json|yaml|table)", command):
                problems.append(f"prints a cloud resource: {command[:60]}")
            if re.match(r"(set -\w*x\w*|env|printenv)\b", command):
                problems.append(f"prints the environment: {command[:60]}")
    return problems


def _publication_problems(name: str, job: dict) -> list[str]:
    problems = []
    for step in job["steps"]:
        if _uses(step).startswith("actions/upload-artifact@"):
            artifact = step["with"].get("name", "")
            if (name, artifact) not in ARTIFACTS:
                problems.append(f"uploads an unlisted artifact: {artifact}")
        if "GITHUB_STEP_SUMMARY" in step.get("run", "") and (
            (name, step.get("name", "")) not in SUMMARIES
        ):
            problems.append("writes an unlisted job summary")
    return problems


def _problems(name: str, workflow: dict) -> list[str]:
    jobs = _azure_jobs(workflow)
    if not jobs:
        return []
    found = _setting_problems(workflow) + _request_problems(workflow)
    for job in jobs.values():
        found += _protect_problems(job) + _output_problems(job) + _publication_problems(name, job)
    return found


def test_the_check_covers_every_workflow_that_signs_in() -> None:
    covered = {name for name, workflow in _load_all().items() if _azure_jobs(workflow)}
    assert covered == {
        "abstraction-model-drift",
        "build-images",
        "infra",
        "ingest-performance",
        "maintenance",
        "postgres-migration",
        "sharepoint-validate",
    }


@pytest.mark.parametrize("name", sorted(_load_all()))
def test_no_workflow_publishes_tenant_details(name: str) -> None:
    assert _problems(name, _load_all()[name]) == []


def _clean() -> dict:
    secret = {"AZURE_CLIENT_ID": "${{ secrets.AZURE_CLIENT_ID }}"}
    return {
        True: {"workflow_dispatch": {"inputs": {"vault_id": {}, "command": {}}}},
        "jobs": {
            "j": {
                "env": {"LOCATION": "${{ vars.LOCATION }}", "COMMAND": "${{ inputs.command }}"},
                "steps": [
                    {
                        "env": {
                            **secret,
                            "SETTINGS_LEFT_BLANK": "${{ vars.SETTINGS_LEFT_BLANK }}",
                        },
                        "run": PROTECT,
                    },
                    {
                        "uses": "azure/login@x",
                        "with": {"client-id": "${{ secrets.AZURE_CLIENT_ID }}"},
                    },
                    {
                        "run": f'{RUN}"$T/release-what-if" -- \\\n  az deployment sub what-if\n'
                        'NAME="$(az deployment sub show --query x)"\n'
                        'python3 deploy/release_images.py retain preview "$T/release-what-if"\n'
                    },
                ],
            }
        },
    }


def _steps(workflow: dict) -> list[dict]:
    return workflow["jobs"]["j"]["steps"]


def _append(run: str) -> Callable[[dict], None]:
    return lambda w: _steps(w).append({"run": run})


VIOLATIONS: Final[dict[str, tuple[Callable[[dict], object], str]]] = {
    "no protection": (lambda w: _steps(w).pop(0), "without protecting"),
    "protection in a comment": (
        lambda w: _steps(w)[0].update(run=f"# {PROTECT}"),
        "without protecting",
    ),
    "protection after sign-in": (lambda w: _steps(w).append(_steps(w).pop(0)), "after the sign-in"),
    "protection skippable": (lambda w: _steps(w)[0].update({"if": "false"}), "skipped"),
    "protection advisory": (
        lambda w: _steps(w)[0].update({"continue-on-error": True}),
        "does not stop",
    ),
    "secret unseen": (
        lambda w: w["jobs"]["j"]["env"].update(X="${{ secrets.BASE_DOMAIN }}"),
        "cannot see BASE_DOMAIN",
    ),
    "blank list unseen": (
        lambda w: _steps(w)[0]["env"].pop("SETTINGS_LEFT_BLANK"),
        "may be blank",
    ),
    "setting in a variable": (
        lambda w: w["jobs"]["j"]["env"].update(R="${{ vars.RESOURCE_GROUP_NAME }}"),
        "read from a variable",
    ),
    "new unclassified variable": (
        lambda w: w["jobs"]["j"]["env"].update(R="${{ vars.SOMETHING_NEW }}"),
        "not classified",
    ),
    "whole context": (
        lambda w: w["jobs"]["j"]["env"].update(R="${{ toJSON(vars) }}"),
        "whole context",
    ),
    "request in env": (
        lambda w: w["jobs"]["j"]["env"].update(V="${{ inputs.vault_id }}"),
        "vault_id",
    ),
    "request through the event": (
        lambda w: w["jobs"]["j"]["env"].update(V="${{ github.event.inputs.target }}"),
        "target",
    ),
    "preview printed": (_append('cat "$T/release-what-if"'), "private output"),
    "outputs file printed": (_append('jq . "$T/release-approval.json"'), "private output"),
    "preview unwrapped": (_append("az deployment sub what-if \\\n  --x y"), "bypasses"),
    "apply unwrapped": (_append("az deployment sub create --x y > f"), "bypasses"),
    "outputs printed": (_append("az deployment sub show --name x"), "deployment outputs"),
    "container logs": (_append("az containerapp job logs show --name x"), "cloud logs"),
    "log query": (_append("az monitor log-analytics query --workspace x"), "cloud logs"),
    "execution record": (
        _append("az containerapp job execution show \\\n  --name x --output json || true"),
        "cloud resource",
    ),
    "tracing": (_append("set -euxo pipefail"), "environment"),
    "preview printed after the wrapped command": (
        lambda w: _steps(w)[2].update(
            run=f'{RUN}"$T/release-what-if" -- \\\n  az deployment sub what-if '
            '&& cat "$T/release-what-if"'
        ),
        "private output",
    ),
    "private record printed as it is kept": (
        _append('python3 deploy/release_images.py retain preview "$T/release-what-if" | tee x'),
        "private output",
    ),
    "captured outputs printed": (
        _append('OUT="$(az deployment sub show --query properties.outputs)"\necho "$OUT"'),
        "captured",
    ),
    "captured outputs printed through another name": (
        _append('A="$(az group show --query id)"\nB="${A}"\nif x; then printf %s "$B"; fi'),
        "captured",
    ),
    "captured name exported to later steps": (
        _append('A="$(az group show --query id)"\necho "A=$A" >> "$GITHUB_ENV"'),
        "captured",
    ),
    "captured name passed to a later step's header": (
        _append('A="$(az group show --query id)"\necho "a=$A" >> "$GITHUB_OUTPUT"'),
        "captured",
    ),
    "sign-in action in another case": (
        lambda w: (_steps(w).pop(0), _steps(w)[0].update(uses="Azure/Login@x")),
        "without protecting",
    ),
    "sign-in by an unknown route": (
        lambda w: (
            _steps(w).clear(),
            _steps(w).append({"uses": "someone/cloud-login@x"}),
            w["jobs"]["j"].update(permissions={"id-token": "write"}),
        ),
        "without protecting",
    ),
    "sign-in permission for the whole workflow": (
        lambda w: (
            _steps(w).clear(),
            _steps(w).append({"uses": "someone/cloud-login@x"}),
            w.update(permissions="write-all"),
        ),
        "without protecting",
    ),
    "request in the run name": (
        lambda w: w.update({"run-name": "Maintain ${{ inputs.vault_id }}"}),
        "vault_id",
    ),
    "request by index": (
        lambda w: w["jobs"]["j"]["env"].update(V="${{ inputs['vault_id'] }}"),
        "indexed",
    ),
    "setting in a variable, another case": (
        lambda w: w["jobs"]["j"]["env"].update(R="${{ VARS.resource_group_name }}"),
        "read from a variable",
    ),
    "artifact action in another case": (
        lambda w: _steps(w).append({"uses": "Actions/Upload-Artifact@x", "with": {"name": "a"}}),
        "unlisted artifact",
    ),
    "artifact": (
        lambda w: _steps(w).append({"uses": "actions/upload-artifact@x", "with": {"name": "a"}}),
        "unlisted artifact",
    ),
    "job summary": (_append('echo x >> "$GITHUB_STEP_SUMMARY"'), "job summary"),
}


def test_a_clean_workflow_passes() -> None:
    assert _problems("planted", _clean()) == []


@pytest.mark.parametrize("label", VIOLATIONS)
def test_each_planted_violation_is_reported(label: str) -> None:
    mutate, expected = VIOLATIONS[label]
    workflow = copy.deepcopy(_clean())
    mutate(workflow)
    found = _problems("planted", workflow)
    assert any(expected in problem for problem in found), (label, found)


# ------------------------------------------------------------- settings before any change


def test_settings_are_checked_before_anything_is_built_or_changed() -> None:
    jobs = _load_all()["infra"]["jobs"]
    settings = jobs["settings"]
    assert settings["needs"] == "dispatch"
    # The tenant's own settings, without adding a deployment record.
    assert settings["environment"] == {"name": "${{ inputs.environment }}", "deployment": False}
    assert not any(_signs_in(step) for step in settings["steps"])
    (step,) = [s for s in settings["steps"] if PROTECT in _commands(s)]
    assert "if" not in step and "continue-on-error" not in step

    # Everything a later job reads, and every setting the module knows.
    checked = set(step["env"])
    later = str([jobs["build"], jobs["prepare"], jobs["deploy"]])
    assert set(re.findall(r"secrets\.(\w+)", later)) <= checked
    assert set(privacy.IDENTIFYING) | set(privacy.REQUIRED_VARIABLES) <= checked
    for name, value in step["env"].items():
        source = "secrets" if name in privacy.IDENTIFYING else "vars"
        assert value == f"${{{{ {source}.{name} }}}}"

    assert "settings" in jobs["build"]["needs"]
    assert not re.search(r"always\(\)|cancelled\(\)|failure\(\)", jobs["build"]["if"])
    for name in ("prepare", "deploy"):
        assert "settings" in jobs[name]["needs"]
        assert "needs.settings.result == 'success'" in jobs[name]["if"]


def test_the_image_build_receives_only_the_settings_it_needs() -> None:
    passed = _load_all()["infra"]["jobs"]["build"]["secrets"]
    declared = _load_all()["build-images"][True]["workflow_call"]["secrets"]
    names = {
        "AZURE_CLIENT_ID",
        "AZURE_TENANT_ID",
        "AZURE_SUBSCRIPTION_ID",
        "ACR_LOGIN_SERVER",
    }
    assert passed == {name: f"${{{{ secrets.{name} }}}}" for name in names}
    assert declared.keys() == names
    # CI builds without pushing and passes none.
    assert all(spec["required"] is False for spec in declared.values())


# ------------------------------------------------------------------ maintenance request


def _maintenance_script() -> str:
    steps = _load_all()["maintenance"]["jobs"]["maintenance"]["steps"]
    return next(s["run"] for s in steps if "az containerapp job start" in s.get("run", ""))


@pytest.mark.parametrize("command", ["delete_vault", "reabstract", "recompute"])
def test_a_failed_maintenance_run_prints_no_request_or_resource(
    tmp_path: Path, command: str
) -> None:
    request = {
        "command": command,
        "vault_id": "zebra_vault",
        "target": "zebra_target",
        "target_extra": "zebra_extra",
        "confirm": "zebra_confirm",
        "confirm_length": "zebra_length",
        "reason": "zebra reason; $(echo zebra_injected)",
    }
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": request}))
    received = tmp_path / "received"
    stub = f"""
sleep() {{ :; }}
bash() {{ :; }}
az() {{
  case "$*" in
    "deployment sub show "*) echo zebra-job ;;
    "containerapp job update "*) printf '%s\\n' "$@" > '{received}' ;;
    "resource patch "*)
      echo "$*" | grep -oE 'Limit":[0-9]+' | grep -oE '[0-9]+' > '{tmp_path}/limit' ;;
    "containerapp job show "*) cat '{tmp_path}/limit' ;;
    "containerapp job start "*) echo zebra-execution ;;
    "containerapp job execution show "*"--query properties.status"*) echo Failed ;;
    *) echo "zebra leaked by $*"; echo "zebra error" >&2 ;;
  esac
}}
"""
    result = subprocess.run(
        ["/bin/bash", "-c", stub + _maintenance_script()],
        env={
            "PATH": os.environ["PATH"],
            "GITHUB_EVENT_PATH": str(event),
            "COMMAND": command,
            "APPLY": "false",
            "SNAPSHOT": "true",
            "ENVIRONMENT_NAME": "zebra-env",
            "RESOURCE_GROUP_NAME": "zebra-rg",
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 1, result.stderr
    shown = result.stdout + result.stderr
    assert "Failed" in shown and "azure-deployment.md" in shown
    assert "zebra" not in shown
    # The request still reaches the job, unexpanded.
    assert any(line.endswith("=zebra_vault") for line in received.read_text().splitlines())
    assert any(line.endswith("=" + request["reason"]) for line in received.read_text().splitlines())

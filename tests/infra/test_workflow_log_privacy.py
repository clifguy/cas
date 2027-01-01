"""Workflow logs are public: no job that signs in to Azure may print tenant details.

Every workflow is read, so a new one that signs in is covered without being
listed here. Each rule is a pure function over a parsed workflow, and the
controls below feed it the defect it exists to catch.

The scope is fixed, because no reading of workflow text can recognize every way to
print something. In a job that signs in, these are reported: missing or late
protection; an identifying setting read from a variable; a preview or deployment
outside the wrapper; an Azure command outside the accepted forms; and an unlisted
action, artifact or job summary. Scripts that workflows call, deliberate evasion and
unusual shell constructions are left to the log scan that the deployment guide
describes.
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
IDENTITY: Final[str] = "python3 deploy/workflow_privacy.py hide-identity"
PRIVATE_READERS: Final[tuple[str, ...]] = (
    RUN,
    "python3 deploy/release_images.py retain ",
    ".venv/bin/python -m deploy.performance_",
)
AZ: Final[str] = r"(?<![\w./-])az(?= |$)"
# NAME="$(az ...)", starting the command, so that nothing prints the answer.
CAPTURE: Final[re.Pattern[str]] = re.compile(
    r"(?:export )?(?P<name>\w+)=(?P<quote>\"?)"
    r"\$\((?P<call>az (?:\"(?:[^\"`$]|\$(?!\())*\"|[^()|;&<>`\"])*(?:\|\| true)?)\)(?P=quote)"
)
# Answers that name nothing: a status, a limit, a version number.
SAFE_QUERY: Final[re.Pattern[str]] = re.compile(
    r" --query (properties\.status|properties\.configuration\.replicaRetryLimit"
    r"|properties\.outputs\.postgresServerMajor\.value) "
)
# The accepted ways to keep a value in a runner file, read it back, and list files.
KEEP: Final[re.Pattern[str]] = re.compile(r"printf '%s' \"\$\w+\" > \"\$RUNNER_TEMP/([\w-]+)\"$")
READ: Final[re.Pattern[str]] = re.compile(
    r"(\w+)=\"\$\(cat \"\$RUNNER_TEMP/[\w-]+\"(?: \|\| true)?\)\""
)
TEST: Final[str] = r"\[ [^\]`]+ \]"
ARRAY: Final[re.Pattern[str]] = re.compile(r"(\w+)\+?=\(([^()]*)\)")
SIGN_IN: Final[re.Pattern[str]] = re.compile(r"\baz login\b|azure-federated-signin\.sh")
# What a job that signs in may publish. Each was read and found to carry no
# tenant detail: the performance archives are encrypted for the owner, the trial
# measures a local image, and the summary is fixed text.
ARTIFACTS: Final[set[tuple[str, str, str]]] = {
    (
        "ingest-performance",
        "azure-ingest-performance-${{ github.run_id }}-${{ github.run_attempt }}",
        "${{ runner.temp }}/perf-sealed-initial/",
    ),
    (
        "ingest-performance",
        "azure-ingest-cleanup-${{ github.run_id }}-${{ github.run_attempt }}",
        "${{ runner.temp }}/perf-sealed-final/",
    ),
    ("build-images", "embedding-contention-trial", "${{ runner.temp }}/embedding-trial"),
}
# The actions a job that signs in may use. None of them runs an Azure command or
# prints what it is given. An action's own output cannot be wrapped, so Azure work
# belongs in a command.
ACTIONS: Final[set[str]] = {
    "actions/checkout",
    "actions/upload-artifact",
    "astral-sh/setup-uv",
    "azure/login",
    "crazy-max/ghaction-github-runtime",
    "docker/setup-buildx-action",
}
SUMMARIES: Final[set[tuple[str, str]]] = {
    ("sharepoint-validate", "Record deferred least-privilege probe"),
}
# Files that scripts write. The wrapper's own are found from its commands.
PRIVATE_FILES: Final[tuple[str, ...]] = (
    "release-what-if",
    "release-approval",
    "release-existing-parameters",
    "rehearsal-execution",
    "rehearsal-report",
    "$PERF_OUTPUT",
    "$RUNNER_TEMP/perf-",
)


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
    if "if" in step and any(s.get("if") != step["if"] for s in steps if _signs_in(s)):
        problems.append("the protection can be skipped while a later sign-in runs")
    if step.get("continue-on-error"):
        problems.append("a failed protection does not stop the job")
    visible = {**job.get("env", {}), **step.get("env", {})}
    for name in sorted(set(re.findall(r"secrets\.(\w+)", str(job))) & set(privacy.IDENTIFYING)):
        if visible.get(name) != f"${{{{ secrets.{name} }}}}":
            problems.append(f"the protection cannot see {name}")
    if visible.get("SETTINGS_LEFT_BLANK") != "${{ vars.SETTINGS_LEFT_BLANK }}":
        problems.append("the protection cannot see which settings may be blank")
    after = steps[sign_in + 1] if sign_in + 1 < len(steps) else {}
    if _commands(after) != [IDENTITY] or after.get("continue-on-error"):
        problems.append("the signed-in identity is not hidden straight after the sign-in")
    elif after.get("if") != steps[sign_in].get("if"):
        problems.append("hiding the identity can be skipped while the sign-in runs")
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


def _plain(command: str) -> bool:
    """Whether a command is one command: nothing chained, piped or redirected."""
    return not re.search(r"[;|&<>`]|\$\(", command)


def _azure_form(command: str) -> str | None:
    """The accepted form of a command that calls Azure, or None.

    The Azure CLI prints its answer unless told otherwise, so each call is kept
    in a variable, sent nowhere, or one that answers nothing about the tenant.
    """
    if command.startswith(RUN):
        rest = command.removeprefix(RUN)
        return "wrapped" if _plain(rest) and re.match(r'"[^"]+" -- az ', rest) else None
    if re.search(r" --(debug|verbose|expose-token)\b", command):
        return None  # The first two print the answer as an error, the last a credential.
    capture = CAPTURE.match(command)
    if capture:
        rest = command[capture.end() :]
        # Alone, with a fixed fallback, or as the environment of one command.
        fallback = re.fullmatch(r" \|\| \w+=\w+", rest)
        return "captured" if fallback or (_plain(rest) and not re.search(AZ, rest)) else None
    quiet = re.sub(r"( >/dev/null| \|\| true)$", "", command)
    if re.match(r"az (bicep build|extension add|acr login) ", quiet) and _plain(quiet):
        return "quiet"
    silent = command.removesuffix(" --output none")
    if (
        silent != command
        and not re.match(r"az (\w+ )?(deployment|stack) ", silent)
        and _plain(silent)
    ):
        return "silent"
    return None


def _holds_answer(command: str) -> str | None:
    """The variable a command fills with an Azure answer that names something."""
    capture = CAPTURE.match(command)
    if capture and not SAFE_QUERY.search(capture["call"]):
        return capture["name"]
    return None


def _private_names(workflow: dict, job: dict) -> set[str]:
    """Every way the job's steps name a file that holds tenant details."""
    names = set(PRIVATE_FILES)
    commands = [c for step in job["steps"] for c in _commands(step)]
    for command in commands:
        kept = re.match(re.escape(RUN) + r'"(?:[^"]*/)?([^"/]+)"', command) or KEEP.match(command)
        if kept:
            names.add(kept[1])
    # An array of such files is another name for them.
    for command in commands:
        array = ARRAY.fullmatch(command)
        if array and any(name in array[2] for name in names):
            names.add(f"{{{array[1]}[")
    # So is an environment variable that holds the path of one.
    for source in (workflow, job, *job["steps"]):
        for key, value in (source.get("env") or {}).items():
            if any(name in str(value) for name in names):
                names |= {f"${key}", f"${{{key}"}
    return names


def _sweeps_up(command: str, names: set[str]) -> bool:
    """Whether a command takes in private files without naming them, by a pattern
    or by the folder that holds them."""
    if re.search(r'\$\{?RUNNER_TEMP\}?"?/?"?( |$)', command):
        return True
    unquoted = re.sub(r"'[^']*'|\"[^\"]*\"|\$\(\(.*?\)\)|\$\?", "", command)
    for word in unquoted.split():
        folder, _, last = word.rpartition("/")
        if folder and not folder.startswith("/") and (ROOT / folder).is_dir():
            continue  # A folder of this repository holds only public files.
        start = re.match(r"([^*?]*)[*?]", last)
        if start and not word.endswith(")") and any(n.startswith(start[1]) for n in names):
            return True
    return False


def _private_form(command: str) -> bool:
    """Whether a command that names a private file keeps it private."""
    return bool(
        (command.startswith(PRIVATE_READERS) and _plain(command.removeprefix(RUN)))
        or ARRAY.fullmatch(command)
        or KEEP.fullmatch(command)
        or READ.fullmatch(command)
        or re.fullmatch(r"(el)?if \[ -f [^\]]+ \]; then", command)
    )


def _refers(text: str, name: str) -> bool:
    return bool(re.search(rf"\$\{{?{name}\b", text))


def _held_form(command: str, held: set[str]) -> bool:
    """Whether a command that uses a captured answer keeps it out of the log."""
    capture = CAPTURE.match(command)
    after = command[capture.end() :] if capture else ""
    return not any(_refers(after, name) for name in held) and bool(
        _azure_form(command)
        or KEEP.fullmatch(command)
        or re.fullmatch(r"(export )?\w+=[^\s;|&`()]+", command)
        or re.fullmatch(rf"(if |elif |while )?{TEST}( (&&|\|\|) {TEST})*; (then|do)", command)
        or re.fullmatch(r'test -[nz] "\$\w+"', command)
        or (command.startswith("bash deploy/pgvector-version-report.sh ") and _plain(command))
    )


def _output_problems(workflow: dict, job: dict) -> list[str]:
    """Anything that could print an Azure answer.

    Each rule accepts the forms known to be safe and reports every other one, so
    a new way to print something does not need a new rule.
    """
    problems = []
    private = _private_names(workflow, job)
    for step in job["steps"]:
        action = _uses(step).split("@")[0]
        if action and action not in ACTIONS:
            problems.append(f"uses an unlisted action: {action}")
        if step.get("shell", "bash") != "bash":
            problems.append(f"runs in an unlisted shell: {step['shell']}")
        commands = _commands(step)
        held = {name for c in commands if (name := _holds_answer(c) or _reads(c))}
        for command in commands:  # assignments run in order
            copy_of = re.match(r"(?:export )?(\w+)=", command)
            if (
                copy_of
                and not CAPTURE.match(command)
                and any(_refers(command[copy_of.end() :], name) for name in held)
            ):
                held.add(copy_of[1])
        for command in commands:
            shown = command[:60]
            form = _azure_form(command)
            if re.search(AZ, command) and not form:
                problems.append(f"calls Azure in a form that can print the answer: {shown}")
            if re.search(r"\baz deployment \w+ (what-if|create)\b", command) and form != "wrapped":
                problems.append(f"bypasses the wrapper: {shown}")
            if any(name in command for name in private) and not _private_form(command):
                problems.append(f"handles private output: {shown}")
            if _sweeps_up(command, private):
                problems.append(f"takes in private files without naming them: {shown}")
            if any(_refers(command, name) for name in held) and not _held_form(command, held):
                problems.append(f"uses a captured Azure value where it could be printed: {shown}")
            if re.search(r"\baz containerapp (job )?logs\b|\baz monitor log-analytics\b", command):
                problems.append(f"copies cloud logs: {shown}")
            if re.match(r"(set -\w*x\w*|env|printenv)\b", command):
                problems.append(f"prints the environment: {shown}")
    return problems


def _reads(command: str) -> str | None:
    """The variable a command fills from a private file."""
    read = READ.fullmatch(command)
    return read[1] if read else None


def _publication_problems(name: str, job: dict) -> list[str]:
    problems = []
    for step in job["steps"]:
        if _uses(step).startswith("actions/upload-artifact@"):
            artifact = step["with"].get("name", "")
            if (name, artifact, step["with"].get("path", "")) not in ARTIFACTS:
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
        found += (
            _protect_problems(job)
            + _output_problems(workflow, job)
            + _publication_problems(name, job)
        )
    # A workflow kept elsewhere is not read here. A local one is, under its own name.
    found += [
        f"calls a workflow this check cannot read: {job['uses']}"
        for job in workflow["jobs"].values()
        if not job.get("uses", "./").startswith("./")
    ]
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


@pytest.mark.parametrize(
    "command",
    ["exit $?", "if [ $? -ne 0 ]; then", "chmod +x deploy/*.sh", "ls infra/modules/*.bicep"],
)
def test_ordinary_commands_are_accepted(command: str) -> None:
    workflow = _clean()
    _append(command)(workflow)
    assert _problems("planted", workflow) == []


def test_a_listed_artifact_cannot_gain_another_path() -> None:
    workflow = _load_all()["build-images"]
    for step in workflow["jobs"]["build"]["steps"]:
        if step.get("with", {}).get("name") == "embedding-contention-trial":
            step["with"]["path"] = "${{ runner.temp }}"
    assert _problems("build-images", workflow) == [
        "uploads an unlisted artifact: embedding-contention-trial"
    ]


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
                    {"run": IDENTITY},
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
    "outputs printed": (_append("az deployment sub show --name x"), "can print the answer"),
    "container logs": (_append("az containerapp job logs show --name x"), "cloud logs"),
    "log query": (_append("az monitor log-analytics query --workspace x"), "cloud logs"),
    "execution record": (
        _append("az containerapp job execution show \\\n  --name x --output json || true"),
        "can print the answer",
    ),
    "tracing": (_append("set -euxo pipefail"), "environment"),
    "preview printed after the wrapped command": (
        lambda w: _steps(w)[3].update(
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
    "captured without quotes, then printed": (
        _append('X=$(az group show --query id)\necho "$X"'),
        "captured",
    ),
    "captured with a nested command in its query": (
        _append('X="$(az group show --query "$(tee /dev/stderr <<< "$Y")")"'),
        "can print the answer",
    ),
    "captured value printed after a condition": (
        _append('X="$(az group show)"\nif [ -n "$X" ] && echo "$X"; then true; fi'),
        "captured",
    ),
    "captured and printed on one line": (
        _append('X="$(az group show --query id)"; echo "$X"'),
        "can print the answer",
    ),
    "captured value printed beside another capture": (
        _append('X="$(az group show)"\nY="$(az group show)" echo "$X"'),
        "captured",
    ),
    "captured value piped to a filter": (
        _append('X="$(az group show --query id)"\nsed s/a/b/ <<< "$X"'),
        "captured",
    ),
    "kept value read back and printed": (
        lambda w: _steps(w).extend(
            [
                {"run": 'A="$(az group show)"\nprintf \'%s\' "$A" > "$RUNNER_TEMP/kept"'},
                {"run": 'B="$(cat "$RUNNER_TEMP/kept")"\necho "$B"'},
            ]
        ),
        "captured",
    ),
    "kept value printed from its file": (
        lambda w: _steps(w).extend(
            [
                {"run": 'A="$(az group show)"\nprintf \'%s\' "$A" > "$RUNNER_TEMP/kept"'},
                {"run": 'head "$RUNNER_TEMP/kept"'},
            ]
        ),
        "private output",
    ),
    "answer printed in place": (
        _append('echo "id=$(az group show --query id -o tsv)" >> "$GITHUB_OUTPUT"'),
        "can print the answer",
    ),
    "answer printed as an argument": (
        _append('echo outputs="$(az deployment sub show -o json)" >> "$GITHUB_OUTPUT"'),
        "can print the answer",
    ),
    "answer printed by default": (_append("az containerapp show --name x"), "can print the answer"),
    "answer printed in a condition": (
        _append("if az group show --name x; then true; fi"),
        "can print the answer",
    ),
    "answer printed after a silent call": (
        _append("az tag update --tags a --output none && az group show"),
        "can print the answer",
    ),
    "answer printed before a silent call": (
        _append("az group show && az tag update --tags a --output none"),
        "can print the answer",
    ),
    "safe query widened": (
        _append('S="$(az x show --query "{a:id,b:properties.status}" -o tsv)"\necho "$S"'),
        "captured",
    ),
    "wrapped output under another name": (
        _append(f'{RUN}"$T/other" -- az deployment sub what-if --x\nsed -n 1,9p "$T/other"'),
        "private output",
    ),
    "rehearsal evidence printed": (_append("cat rehearsal-report.json"), "private output"),
    "private files printed from an array": (
        _append('files=(rehearsal-report.json)\ncat "${files[@]}"'),
        "private output",
    ),
    "trial evidence printed": (_append('cat "$PERF_OUTPUT/report.json"'), "private output"),
    "preview made by an action": (
        lambda w: _steps(w).append(
            {"uses": "azure/bicep-deploy@x", "with": {"operation": "whatIf"}}
        ),
        "unlisted action",
    ),
    "answer printed by an action": (
        lambda w: _steps(w).append(
            {"uses": "Azure/CLI@x", "with": {"inlineScript": "az group show"}}
        ),
        "unlisted action",
    ),
    "answer printed by a workflow kept elsewhere": (
        lambda w: w["jobs"].update(k={"uses": "example/other/.github/workflows/w.yml@x"}),
        "cannot read",
    ),
    "answer printed by debug output": (
        _append("az tag update --tags a --debug --output none"),
        "can print the answer",
    ),
    "captured answer printed by debug output": (
        _append('X="$(az group show --query id --verbose -o tsv)"'),
        "can print the answer",
    ),
    "commands printed by the shell": (
        lambda w: _steps(w).append({"run": "true", "shell": "bash -x {0}"}),
        "unlisted shell",
    ),
    "private file named by a step setting": (
        lambda w: _steps(w).append(
            {"env": {"F": "${{ runner.temp }}/release-what-if"}, "run": 'cat "$F"'}
        ),
        "private output",
    ),
    "private file named by a job setting": (
        lambda w: (
            w["jobs"]["j"]["env"].update(F="rehearsal-report.json"),
            _append('cat "${F}"')(w),
        ),
        "private output",
    ),
    "private files printed by a pattern": (
        _append('cat "$RUNNER_TEMP"/release-*'),
        "without naming them",
    ),
    "private files printed by a bare pattern": (_append("cat *.json"), "without naming them"),
    "private files printed from their folder": (
        _append('grep -r . "$RUNNER_TEMP"'),
        "without naming them",
    ),
    "deployment made by a stack": (
        _append("az stack sub create --name x --output none"),
        "can print the answer",
    ),
    "deployment made by the group command": (
        _append("az group deployment create --name x --output none"),
        "can print the answer",
    ),
    "registry credential printed": (
        _append("az acr login --name x --expose-token"),
        "can print the answer",
    ),
    "second sign-in that runs without the protection": (
        lambda w: (
            [_steps(w)[i].update({"if": "inputs.push"}) for i in (0, 1, 2)],
            _steps(w).append({"uses": "azure/login@x"}),
        ),
        "can be skipped",
    ),
    "identity left visible": (lambda w: _steps(w).pop(2), "identity is not hidden"),
    "identity hidden only sometimes": (
        lambda w: _steps(w)[2].update({"if": "failure()"}),
        "can be skipped",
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

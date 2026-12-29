"""The image cooldown check re-runs on label changes and trusts only event data.

The check lives in its own workflow so that a label event re-runs it alone:
the scans in ``security.yml`` neither re-run nor get cancelled when a label is
added. The owner's exception is the ``cooldown-exception`` label, read from the
event payload, never from the checked-out tree the pull request controls, and
never applied by automation.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Final

import pytest
import yaml

ROOT: Final = Path(__file__).resolve().parents[2]
WORKFLOWS: Final = ROOT / ".github" / "workflows"
WORKFLOW: Final = WORKFLOWS / "image-cooldown.yml"
_CHECK_INPUTS: Final = (
    "Dockerfile",
    "Dockerfile.bff",
    "worker.DOCKERFILE",
    "Containerfile",
    ".github/dependabot.yml",
    ".github/workflows/image-cooldown.yml",
    "scripts/check_image_cooldown.py",
    "scripts/dockerfile_image_refs.py",
)
LABEL: Final = "cooldown-exception"
_EXPR: Final = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)
_LABEL_EXPRESSION: Final = (
    "${{ contains(github.event.pull_request.labels.*.name, 'cooldown-exception') }}"
)


def _load(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _triggers(workflow: dict[str, Any]) -> dict[str, Any]:
    # PyYAML reads the bare key ``on`` as boolean True.
    block = workflow.get(True)
    return block if block is not None else workflow["on"]


def _job(workflow: dict[str, Any]) -> dict[str, Any]:
    return workflow["jobs"]["image-cooldown"]


def _check_step(job: dict[str, Any]) -> dict[str, Any]:
    [step] = [s for s in job["steps"] if "check_image_cooldown" in str(s.get("run", ""))]
    return step


def label_events_rerun(workflow: dict[str, Any]) -> bool:
    types = (_triggers(workflow).get("pull_request") or {}).get("types") or []
    return {"labeled", "unlabeled", "opened", "synchronize", "reopened"} <= set(types)


def label_read_from_event(step: dict[str, Any]) -> bool:
    """The label decision is an env value computed from the event's label list."""
    env_exprs = [m for v in (step.get("env") or {}).values() for m in _EXPR.findall(str(v))]
    reads_event = any(
        "github.event.pull_request.labels" in e and f"'{LABEL}'" in e for e in env_exprs
    )
    run = str(step.get("run", ""))
    return reads_event and "--exception-granted" in run and not _EXPR.search(run)


def test_label_changes_rerun_the_check() -> None:
    assert label_events_rerun(_load(WORKFLOW))


def test_the_label_is_read_from_trusted_event_data_only() -> None:
    assert label_read_from_event(_check_step(_job(_load(WORKFLOW))))


def test_the_newest_event_cancels_an_older_run() -> None:
    concurrency = _load(WORKFLOW)["concurrency"]
    assert "github.ref" in concurrency["group"]
    assert "pull_request" in str(concurrency["cancel-in-progress"])


def test_security_workflow_no_longer_carries_the_job() -> None:
    security = _load(WORKFLOWS / "security.yml")
    assert "image-cooldown" not in security["jobs"]
    assert "cooldown_base" not in (_triggers(security).get("workflow_dispatch") or {}).get(
        "inputs", {}
    )


def test_no_automation_applies_the_exception_label() -> None:
    dependabot = _load(ROOT / ".github" / "dependabot.yml")
    for block in dependabot["updates"]:
        assert LABEL not in (block.get("labels") or []), block["package-ecosystem"]
    for path in WORKFLOWS.glob("*.y*ml"):
        assert LABEL not in path.read_text(encoding="utf-8") or path == WORKFLOW, path.name


# Controls: the detectors must fire on synthetic bad input.


def test_control_missing_label_types_is_detected() -> None:
    wf = {True: {"pull_request": {"types": ["opened", "synchronize", "reopened"]}}}
    assert not label_events_rerun(wf)


def test_control_label_from_checkout_or_inline_expression_is_detected() -> None:
    from_file = {"env": {}, "run": "grep -q cooldown-exception labels.txt && --exception-granted"}
    inline = {
        "env": {},
        "run": "if ${{ contains(github.event.pull_request.labels.*.name, "
        "'cooldown-exception') }}; then --exception-granted; fi",
    }
    good = {
        "env": {
            "X": "${{ contains(github.event.pull_request.labels.*.name, 'cooldown-exception') }}"
        },
        "run": 'if [ "$X" = true ]; then args+=(--exception-granted); fi',
    }
    assert not label_read_from_event(from_file)
    assert not label_read_from_event(inline)
    assert label_read_from_event(good)


# The step's own shell, run with a stub interpreter that records its arguments,
# so the binding from the label value to the flag is exercised rather than read.


def test_the_label_expression_is_exactly_the_event_label_test() -> None:
    step = _check_step(_job(_load(WORKFLOW)))
    assert step["env"]["EXCEPTION_LABEL"] == _LABEL_EXPRESSION


def _starts_the_check(path: str, patterns: list[str]) -> bool:
    """Whether a changed path matches; in a workflow filter ``*`` stops at ``/``."""
    return any(
        fnmatchcase(path, pattern) and path.count("/") == pattern.count("/") for pattern in patterns
    )


def test_nothing_skips_or_softens_the_check_on_any_event() -> None:
    workflow = _load(WORKFLOW)
    pull_request = _triggers(workflow)["pull_request"]
    assert set(pull_request) == {"types", "paths"}, "no branch filter on pull_request"
    # Every input the verdict is computed from must start the check.
    for path in _CHECK_INPUTS:
        assert _starts_the_check(path, pull_request["paths"]), path
    for path in ("app/src/main.tsx", "deploy/Dockerfile"):
        assert not _starts_the_check(path, pull_request["paths"]), path
    for name in ("versions", "image-cooldown"):
        job = workflow["jobs"][name]
        assert "if" not in job, name
        assert "continue-on-error" not in job, name
        for step in job["steps"]:
            assert "if" not in step, (name, step)
            assert "continue-on-error" not in step, (name, step)


def test_the_event_bindings_are_exactly_the_event_fields() -> None:
    env = _check_step(_job(_load(WORKFLOW)))["env"]
    assert env["EVENT_NAME"] == "${{ github.event_name }}"
    assert env["PR_BASE"] == "${{ github.event.pull_request.base.sha }}"
    assert env["INPUT_BASE"] == "${{ inputs.cooldown_base }}"


def _run_step(
    tmp_path: Path, event: str, label: str, *, status: int = 0
) -> tuple[list[str], subprocess.CompletedProcess[str], dict[str, str]]:
    stub = tmp_path / "cooldown" / "bin" / "python"
    stub.parent.mkdir(parents=True)
    record = tmp_path / "argv"
    stub.write_text(f'#!/bin/sh\nfor a in "$@"; do echo "$a"; done > "{record}"\nexit {status}\n')
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo)]
    subprocess.run([*git, "init", "-q"], check=True)
    shas = []
    for message in ("pull request base", "manual base"):
        subprocess.run(
            [*git, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit"]
            + ["-q", "--allow-empty", "-m", message],
            check=True,
        )
        shas.append(
            subprocess.run(
                [*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
            ).stdout.strip()
        )
    env = {
        "PATH": os.environ["PATH"],
        "RUNNER_TEMP": str(tmp_path),
        "EVENT_NAME": event,
        "PR_BASE": shas[0],
        "INPUT_BASE": shas[1],
        "INPUT_HEAD": "",
        "INPUT_AS_OF": "",
        "EXCEPTION_LABEL": label,
    }
    run = _check_step(_job(_load(WORKFLOW)))["run"]
    done = subprocess.run(
        ["bash", "-c", run], cwd=repo, env=env, check=False, capture_output=True, text=True
    )
    return record.read_text().splitlines(), done, env


@pytest.mark.parametrize(
    ("event", "label", "granted"),
    [
        ("pull_request", "true", True),
        ("pull_request", "false", False),
        ("pull_request", "", False),
        ("workflow_dispatch", "true", False),
    ],
)
def test_the_step_passes_the_flag_only_for_a_labelled_pull_request(
    tmp_path: Path, event: str, label: str, granted: bool
) -> None:
    argv, done, env = _run_step(tmp_path, event, label)

    assert done.returncode == 0, done.stderr
    base = env["PR_BASE"] if event == "pull_request" else env["INPUT_BASE"]
    assert argv[:4] == ["-m", "scripts.check_image_cooldown", "--base", base]
    assert ("--exception-granted" in argv) is granted
    assert (f"the {LABEL} label is on this pull request" in done.stdout) is granted


@pytest.mark.parametrize("event", ["pull_request", "workflow_dispatch"])
def test_a_failing_check_fails_the_step(tmp_path: Path, event: str) -> None:
    _argv, done, _env = _run_step(tmp_path, event, "true", status=1)

    assert done.returncode == 1

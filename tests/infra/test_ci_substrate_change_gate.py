"""The change-record gate runs in CI, against the change's own base.

``scripts/substrate_changes.py check`` is only a gate if a required job runs it
on every change, and only a correct one if it compares the change against the
revision the change was actually merged with. Nothing about a green run shows
either: a step that was removed, conditioned away, or handed the wrong base
passes exactly as a working one does. This file reads the workflow and holds
both properties.

The gate lives in the ``test-shard`` jobs, whose results the required ``test``
check depends on, so adding it needed no change to the required checks. The arm
coverage below is derived from the workflow's own trigger list, because a
curated list passes on the day it is written.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Final

import yaml

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
CI_WORKFLOW: Final[Path] = REPO_ROOT / ".github" / "workflows" / "ci.yml"
TEST_JOB: Final[str] = "test-shard"
BASE_STEP_ID: Final[str] = "substrate-base"
CHECK_COMMAND: Final[str] = "scripts.substrate_changes check"
FIRST_PARENT: Final[str] = "sha=\"$(git rev-parse 'HEAD^1')\""

# A ``case`` arm label. Anchored to the start of a line, with the closing
# paren required immediately after the label, so a subshell or a glob inside an
# arm body cannot be mistaken for an arm of its own. The body may follow on the
# same line, because a one-line arm is the ordinary form here.
_CASE_ARM_RE: Final[re.Pattern[str]] = re.compile(
    r"^[ \t]*([A-Za-z_*][A-Za-z0-9_|*]*)\)(?=[ \t]|$)", re.MULTILINE
)


def workflow_triggers(workflow: dict[str, Any]) -> set[str]:
    """The event names a workflow answers.

    YAML 1.1 reads a bare ``on:`` key as the boolean ``True``, so the mapping
    arrives under that key rather than under the string. Both spellings are
    accepted; a quoted ``"on":`` is legal and some workflows use it.
    """
    triggers = workflow.get(True, workflow.get("on"))
    assert isinstance(triggers, dict) and triggers, (
        f"could not read the workflow's triggers (got {triggers!r}); the arm gate "
        "would compare against nothing"
    )
    return set(triggers)


def case_arms(script: str) -> set[str]:
    """The event labels a shell ``case`` block branches on.

    ``a|b)`` counts as both. The catch-all ``*)`` is dropped: it is the arm
    that yields no base, so counting it would let it stand in for a real event.
    """
    arms: set[str] = set()
    for label in _CASE_ARM_RE.findall(script):
        arms.update(part for part in label.split("|") if part != "*")
    return arms


def step_script(job: dict[str, Any], step_id: str) -> str:
    """The ``run:`` body of the step carrying ``step_id``."""
    for step in job.get("steps") or []:
        if (step or {}).get("id") == step_id:
            return str(step.get("run") or "")
    return ""


def case_arm_body(script: str, label: str) -> str:
    """The body of the ``case`` arm labelled exactly ``label``, up to its ``;;``."""
    lines = script.splitlines()
    for index, line in enumerate(lines):
        if line.strip() == f"{label})":
            body: list[str] = []
            for arm_line in lines[index + 1 :]:
                if arm_line.strip() == ";;":
                    break
                body.append(arm_line)
            return "\n".join(body)
    return ""


def _test_job() -> dict[str, Any]:
    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    return workflow["jobs"][TEST_JOB]


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [step or {} for step in job.get("steps") or []]


def _index(job: dict[str, Any], fragment: str) -> list[int]:
    return [i for i, step in enumerate(_steps(job)) if fragment in str(step.get("run") or "")]


def test_the_required_test_job_runs_the_gate_before_the_suite() -> None:
    job = _test_job()
    checks, suites = _index(job, CHECK_COMMAND), _index(job, "pytest")

    assert len(checks) == 1, (
        f"expected one change-record gate step in {TEST_JOB}, found {len(checks)}"
    )
    assert len(suites) == 1
    assert checks[0] < suites[0], "the gate runs after the suite; a missing record reports late"


def test_the_gate_is_given_the_resolved_base() -> None:
    job = _test_job()
    step = _steps(job)[_index(job, CHECK_COMMAND)[0]]

    assert step.get("if") == f"steps.{BASE_STEP_ID}.outputs.sha != ''"
    assert (step.get("env") or {}).get("BASE_SHA") == f"${{{{ steps.{BASE_STEP_ID}.outputs.sha }}}}"
    assert '--base "$BASE_SHA"' in step["run"]


def test_the_base_resolution_covers_every_trigger() -> None:
    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    script = step_script(workflow["jobs"][TEST_JOB], BASE_STEP_ID)

    assert script, f"no step with id {BASE_STEP_ID!r} in {TEST_JOB}"
    assert workflow_triggers(workflow) <= case_arms(script)
    assert FIRST_PARENT in case_arm_body(script, "pull_request|merge_group"), (
        "merged-tree events must compare against the merge's first parent"
    )


def test_arm_body_extraction_reads_the_arm_not_the_script() -> None:
    """Control: a first-parent mention outside the arm does not satisfy the check."""
    script = (
        "# the base is HEAD^1 on merged trees: sha=\"$(git rev-parse 'HEAD^1')\"\n"
        'case "$EVENT_NAME" in\n'
        "  pull_request|merge_group)\n"
        "    sha=\"$(git rev-parse 'HEAD^2')\"\n"
        "    ;;\n"
        "  push)\n"
        '    sha="$PUSH_BEFORE_SHA"\n'
        "    ;;\n"
        "esac\n"
    )

    assert FIRST_PARENT in script
    assert FIRST_PARENT not in case_arm_body(script, "pull_request|merge_group")
    assert "HEAD^2" in case_arm_body(script, "pull_request|merge_group")
    assert case_arm_body(script, "schedule") == ""


def test_the_checkout_carries_history() -> None:
    """A shallow checkout has no base commit to compare against, and no tags."""
    job = _test_job()
    checkout = next(s for s in _steps(job) if str(s.get("uses", "")).startswith("actions/checkout"))

    assert (checkout.get("with") or {}).get("fetch-depth") == 0

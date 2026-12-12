"""The image cooldown check re-runs on label changes and trusts only event data.

The check lives in its own workflow so that a label event re-runs it alone:
the scans in ``security.yml`` neither re-run nor get cancelled when a label is
added. The owner's exception is the ``cooldown-exception`` label, read from the
event payload, never from the checked-out tree the pull request controls, and
never applied by automation.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Final

import yaml

ROOT: Final = Path(__file__).resolve().parents[2]
WORKFLOWS: Final = ROOT / ".github" / "workflows"
WORKFLOW: Final = WORKFLOWS / "image-cooldown.yml"
LABEL: Final = "cooldown-exception"
_EXPR: Final = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)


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

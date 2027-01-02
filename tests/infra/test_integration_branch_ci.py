"""CI covers the integration branch as fully as the default branch.

A large version is assembled on ``v4`` before it reaches ``main``. These tests
evaluate the workflows' own triggers, path filters and job conditions for a given
event, branch and changed path, so they hold what GitHub would run rather than how
a condition is spelled.
"""

from __future__ import annotations

import json
import re
from typing import Any, Final

import pytest

from scripts import substrate_changes
from tests.infra.test_ci_container_gating import (
    CI_WORKFLOW,
    REPO_ROOT,
    WORKFLOWS_DIR,
    _covered,
    _filters,
    _load,
)

BROWSER_JOBS: Final[frozenset[str]] = frozenset({"vitest", "playwright-e2e"})
WORKFLOWS: Final[tuple[str, ...]] = ("ci", "security", "dependency-audit")
LOCKFILES: Final[tuple[str, ...]] = ("uv.lock", "app/package-lock.json")

APP_PATHS: Final[tuple[str, ...]] = ("app/index.html", "app/src/components/graph/View.tsx")
SERVER_PATHS: Final[tuple[str, ...]] = (
    "sage/app.py",
    "sage/storage/postgres/schema.py",
    "docs/fs/manifest.json",
    "docs/fs/sage/sage_core_api.openapi.yaml",
)
# Files outside ``app/`` that the browser jobs read, selected on every branch.
BROWSER_INPUTS: Final[tuple[str, ...]] = (
    ".github/workflows/ci.yml",
    "tests/fixtures/ci_cas_vault_config.yaml",
    "docs/fs/sage/examples/edge_vocabulary.example.json",
    "scripts/generate_app_types.py",
    "tests/app/test_app_types_build.py",
)

_TOKEN: Final[re.Pattern[str]] = re.compile(r"'[^']*'|[A-Za-z_][\w-]*(?:\.[\w-]+)*(?:\(\))?")


def _value(source: object, context: dict[str, object]) -> Any:
    """Evaluate a workflow condition; a name the context lacks is an error, never false."""
    text = str(source).strip().removeprefix("${{").removesuffix("}}")
    text = _TOKEN.sub(lambda m: m[0] if m[0][0] == "'" else repr(context[m[0]]), text)
    text = re.sub(r"!(?!=)", " not ", text.replace("&&", " and ").replace("||", " or "))
    expression = " ".join(text.split())
    return eval(expression, {"__builtins__": {}})  # noqa: S307 -- repo-tracked workflow


def _triggers(workflow: dict[Any, Any]) -> dict[str, Any]:
    # PyYAML reads the bare key ``on`` as boolean True.
    return workflow.get(True) or workflow["on"]


def _event(event: str, branch: str) -> dict[str, object]:
    """The ``github`` context of an event on ``branch``: the pushed branch, or the base."""
    pull_request = event == "pull_request"
    return {
        "github.event_name": event,
        "github.ref": "refs/pull/1/merge" if pull_request else f"refs/heads/{branch}",
        "github.base_ref": branch if pull_request else "",
    }


def _starts(config: dict[str, Any] | None, branch: str, path: str) -> bool:
    """Whether a trigger admits the branch and the changed path."""
    config = config or {}
    assert set(config) <= {"branches", "paths"}, f"unread trigger filter in {sorted(config)}"
    return branch in config.get("branches", [branch]) and (
        "paths" not in config or _covered(path, config["paths"])
    )


def _flag(value: object) -> object:
    return str(value).lower() if isinstance(value, bool) else value


def _jobs(name: str, event: str, branch: str, path: str) -> set[str]:
    """The jobs a workflow runs when one path changes."""
    workflow = _load(WORKFLOWS_DIR / f"{name}.yml")
    triggers = _triggers(workflow)
    if event not in triggers or not _starts(triggers[event], branch, path):
        return set()
    context = {**_event(event, branch), "always()": True}
    jobs = workflow["jobs"]
    if "paths-filter" in jobs:
        for group, globs in _filters().items():
            context[f"steps.f.outputs.{group}"] = _flag(_covered(path, globs))
        for output, expression in jobs["paths-filter"]["outputs"].items():
            context[f"needs.paths-filter.outputs.{output}"] = _flag(_value(expression, context))
    return {key for key, job in jobs.items() if _value(job.get("if", "always()"), context)}


@pytest.mark.parametrize("name", WORKFLOWS)
def test_push_to_either_branch_starts_the_workflow(name: str) -> None:
    push = _triggers(_load(WORKFLOWS_DIR / f"{name}.yml"))["push"]
    assert push["branches"] == ["main", "v4"]


def test_the_dependency_audit_runs_for_either_lockfile() -> None:
    triggers = _triggers(_load(WORKFLOWS_DIR / "dependency-audit.yml"))
    assert set(LOCKFILES) <= set(triggers["push"]["paths"])
    assert triggers["push"]["paths"] == triggers["pull_request"]["paths"]


@pytest.mark.parametrize("path", ["README.md", "uv.lock", "app/src/main.tsx", "sage/app.py"])
@pytest.mark.parametrize("name", WORKFLOWS)
def test_a_v4_push_runs_the_same_jobs(name: str, path: str) -> None:
    """A push to either branch runs the same jobs, but for the browser jobs ``v4`` adds."""
    on_main = _jobs(name, "push", "main", path)
    if name != "dependency-audit" or path in LOCKFILES:
        assert on_main, "control: the workflow runs on main for this path"
    added = BROWSER_JOBS if (name, path) == ("ci", "sage/app.py") else frozenset()

    assert not added & on_main
    assert _jobs(name, "push", "v4", path) == on_main | added


@pytest.mark.parametrize("path", [*APP_PATHS, *SERVER_PATHS, *BROWSER_INPUTS, "README.md"])
@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_a_v4_change_runs_the_browser_tests(event: str, path: str) -> None:
    jobs = _jobs("ci", event, "v4", path)
    assert "test" in jobs, "control: CI runs for this event"
    assert jobs & BROWSER_JOBS == (frozenset() if path == "README.md" else BROWSER_JOBS)


@pytest.mark.parametrize("path", [*APP_PATHS, *SERVER_PATHS, *BROWSER_INPUTS, "README.md"])
@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_main_selection_is_unchanged(event: str, path: str) -> None:
    """On ``main`` only the client and the files its tests read select the browser jobs."""
    jobs = _jobs("ci", event, "main", path)
    assert "test" in jobs, "control: CI runs for this event"
    selected = path in (*APP_PATHS, *BROWSER_INPUTS)
    assert jobs & BROWSER_JOBS == (BROWSER_JOBS if selected else frozenset())


def test_the_browser_job_runs_the_rename_test() -> None:
    """The suite's shards skip this test, so without the step it would run nowhere.

    The job installs the client's packages first, and the setting turns a missing
    installation into a failure rather than a skip.
    """
    job = _load(CI_WORKFLOW)["jobs"]["playwright-e2e"]
    steps = job["steps"]
    runs = [step.get("run", "") for step in steps]
    command = ".venv/bin/pytest -n 0 tests/app/test_app_types_build.py"
    assert command in runs
    step = steps[runs.index(command)]
    assert step["env"] == {"SAGE_TEST_APP_BUILD": "1"}
    assert not {"if", "continue-on-error"} & step.keys()
    assert "continue-on-error" not in job
    assert "npm ci" in runs[: runs.index(command)]


@pytest.mark.parametrize(
    ("event", "branch", "expected"),
    [
        ("push", "v4", "refs/heads/v4"),
        ("push", "main", "refs/heads/main"),
        ("pull_request", "v4", ""),
        ("merge_group", "main", ""),
    ],
)
def test_a_push_is_compared_with_the_previous_push(event: str, branch: str, expected: str) -> None:
    """The filter compares with the previous push only when its base is the pushed branch.

    Left without one it compares with the default branch, so a push to ``v4`` that
    returns a file to what ``main`` holds would show no change.
    """
    steps = _load(CI_WORKFLOW)["jobs"]["paths-filter"]["steps"]
    step = next(s for s in steps if "dorny/paths-filter" in s.get("uses", ""))
    assert _value(step["with"].get("base", "''"), _event(event, branch)) == expected


def test_the_protected_branches_agree() -> None:
    profile = json.loads((REPO_ROOT / ".development-skills" / "project.json").read_text())
    protected = profile["commit"]["protected_branches"]
    assert protected == ["main", "v4"]
    assert protected == [substrate_changes.DEFAULT_BRANCH, substrate_changes.INTEGRATION_BRANCH]

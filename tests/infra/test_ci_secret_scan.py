"""The required secret scan examines exactly the commits an event introduces.

The scanner exits zero on an empty commit range and on an invalid one, so the
check would pass having read nothing. The step's own script runs here against a
real repository, with the scanner replaced by one that records its arguments.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Final

import pytest

from tests.infra._workflow import workflow

SCANNER: Final[str] = "/tmp/gitleaks/gitleaks"
# The payload fields holding each event's range.
RANGES: Final[dict[str, tuple[str, str]]] = {
    "pull_request": ("PR_BASE_SHA", "PR_HEAD_SHA"),
    "merge_group": ("MERGE_GROUP_BASE_SHA", "MERGE_GROUP_HEAD_SHA"),
    "push": ("PUSH_BEFORE_SHA", "PUSH_AFTER_SHA"),
}


def _git(repo: Path, *args: str) -> str:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.test")
    return subprocess.run(
        ["git", "-C", str(repo), *identity, *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def commits(tmp_path: Path) -> list[str]:
    """Four commits, oldest first; the last is a merge of a side branch."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    for name in ("one", "two", "three"):
        _git(repo, "commit", "-q", "--allow-empty", "-m", name)
    _git(repo, "checkout", "-q", "-b", "side", "HEAD~1")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "side")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "side")
    return _git(repo, "rev-list", "--first-parent", "--reverse", "HEAD").split()


def _scan(tmp_path: Path, event: str, base: str, head: str) -> tuple[int, str]:
    """Run the step for an event; return its exit status and the range scanned."""
    (step,) = [s for s in workflow("ci")["jobs"]["gitleaks"]["steps"] if "case" in s.get("run", "")]
    record = tmp_path / "scanned"
    scanner = tmp_path / "gitleaks"
    scanner.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{record}"\n')
    scanner.chmod(0o755)
    assert SCANNER in step["run"]
    env = {key: "" for key in step["env"]} | {"PATH": os.environ["PATH"], "EVENT_NAME": event}
    assert set(RANGES[event]) <= set(step["env"])
    env |= dict(zip(RANGES[event], (base, head), strict=True))
    done = subprocess.run(
        ["bash", "-c", step["run"].replace(SCANNER, str(scanner))],
        cwd=tmp_path / "repo",
        env=env,
        capture_output=True,
    )
    options = record.read_text().splitlines() if record.exists() else []
    scanned = [o.removeprefix("--log-opts=") for o in options if o.startswith("--log-opts=")]
    return done.returncode, scanned[0] if scanned else ""


def test_every_event_ci_answers_has_a_range() -> None:
    assert set(workflow("ci")[True]) == set(RANGES)


@pytest.mark.parametrize("event", RANGES)
def test_the_scan_covers_the_new_commits(tmp_path: Path, commits: list[str], event: str) -> None:
    """The head is a merge, which a scan that skips merges would not examine."""
    status, scanned = _scan(tmp_path, event, commits[-2], commits[-1])
    assert status == 0
    selected = _git(tmp_path / "repo", "rev-list", *scanned.split()).split()
    # A pull request's range also takes in its base commit.
    assert selected == ([*commits[:1:-1]] if event == "pull_request" else commits[-1:])


@pytest.mark.parametrize("event", RANGES)
def test_a_range_that_selects_nothing_fails(tmp_path: Path, commits: list[str], event: str) -> None:
    for base, head in ((commits[-1], commits[0]), ("f" * 40, commits[-1])):
        status, scanned = _scan(tmp_path, event, base, head)
        assert status != 0 and not scanned, (base, head)


def test_the_payload_fields_are_the_event_s_own() -> None:
    (step,) = [s for s in workflow("ci")["jobs"]["gitleaks"]["steps"] if "case" in s.get("run", "")]
    fields = {key: str(value).strip("${} ") for key, value in step["env"].items()}
    assert fields == {
        "EVENT_NAME": "github.event_name",
        "PR_BASE_SHA": "github.event.pull_request.base.sha",
        "PR_HEAD_SHA": "github.event.pull_request.head.sha",
        "PUSH_BEFORE_SHA": "github.event.before",
        "PUSH_AFTER_SHA": "github.sha",
        "MERGE_GROUP_BASE_SHA": "github.event.merge_group.base_sha",
        "MERGE_GROUP_HEAD_SHA": "github.event.merge_group.head_sha",
    }

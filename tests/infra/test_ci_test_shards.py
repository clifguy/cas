"""The suite runs in shards that together run every test file once.

One runner no longer finishes the suite well inside a job's time limit, so CI
splits it by file. A split can lose tests without anything turning red: a file no
shard claims never runs, and a required check that is skipped counts as passed.
This file holds the assignment, the matrix that covers it, and the ``test`` job
that turns the shards' results into the required check.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tomllib
from argparse import ArgumentTypeError
from pathlib import Path
from typing import Any, Final

import pytest
import yaml

from tests.conftest import pytest_ignore_collect
from tests.helpers.shards import parse_shard, shard_of

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
CI_WORKFLOW: Final[Path] = REPO_ROOT / ".github" / "workflows" / "ci.yml"
SHARD_JOB: Final[str] = "test-shard"
REQUIRED_JOB: Final[str] = "test"


def _job(name: str) -> dict[str, Any]:
    return yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))["jobs"][name]


def _step(job: dict[str, Any], fragment: str) -> dict[str, Any]:
    found = [s for s in job["steps"] if fragment in f"{s.get('uses', '')}\n{s.get('run', '')}"]
    assert len(found) == 1, f"expected one step holding {fragment!r}, found {len(found)}"
    return found[0]


def test_the_servers_that_tests_start_match_the_service_container() -> None:
    """Some tests start their own server from programs on the runner."""
    job = _job(SHARD_JOB)
    step = _step(job, "docker exec")
    names = [s.get("name") for s in job["steps"]]
    run = next(s for s in job["steps"] if "pytest" in s.get("run", ""))

    assert names.index(step["name"]) < names.index(run["name"])
    assert step["env"] == {
        "CONTAINER": "${{ job.services.postgres.id }}",
        "MAJOR": "${{ needs.versions.outputs.postgres_dev_major }}",
    }
    lines = step["run"].splitlines()
    assert lines[0] == "set -euo pipefail"
    assert "||" not in step["run"] and "set +" not in step["run"]
    assert 'library="usr/lib/postgresql/$MAJOR/lib/vector.so"' in lines
    assert 'extension="usr/share/postgresql/$MAJOR/extension/vector*"' in lines
    assert "tar -cf - $library $extension" in step["run"]
    assert step["run"].count('"$library" "$extension"') == 1
    assert "postgresql-$MAJOR" in step["run"]
    assert '/usr/lib/postgresql/$MAJOR/bin" >> "$GITHUB_PATH"' in step["run"]


# --- The assignment ---------------------------------------------------------


class _Sharded:
    """The one part of a pytest config the collection hook reads."""

    def __init__(self, shard: tuple[int, int] | None) -> None:
        self._shard = shard

    def getoption(self, name: str) -> tuple[int, int] | None:
        assert name == "--shard"
        return self._shard


def test_every_file_in_the_tree_is_left_to_exactly_one_shard() -> None:
    files = sorted(REPO_ROOT.glob("tests/**/test_*.py"))
    assert Path(__file__).resolve() in files

    shards = _job(SHARD_JOB)["strategy"]["matrix"]["shard"]
    count = len(shards)
    for path in files:
        kept = [k for k in shards if not pytest_ignore_collect(path, _Sharded((k, count)))]
        assert kept == [shard_of(path.relative_to(REPO_ROOT).as_posix(), count)], path
        assert pytest_ignore_collect(path, _Sharded(None)) is None, path


def test_a_file_keeps_its_shard_in_every_process() -> None:
    """Each job works out its own share, so the answer may not depend on the process.

    Written out rather than compared between two processes: an assignment that
    used the interpreter's hash seed would still agree by chance now and then.
    """
    assert shard_of("tests/test_a.py", 1000) == 582
    assert shard_of("tests/sage/test_b.py", 1000) == 585


def _collected(*arguments: str) -> set[str]:
    """The test files pytest itself collects from one small directory."""
    env = {k: v for k, v in os.environ.items() if k != "SAGE_TEST_PG_DSN"}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-n", "0", "--no-cov"]
        + ["-p", "no:cacheprovider", *arguments, "tests/operations"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return set(re.findall(r"^(tests/\S+?\.py)::", result.stdout, re.MULTILINE))


def test_the_option_reaches_collection() -> None:
    whole = _collected()
    first, second = _collected("--shard", "1/2"), _collected("--shard", "2/2")

    assert first and second, "the control needs a file in each shard"
    assert first | second == whole
    assert not first & second


def test_the_files_are_divided_about_evenly() -> None:
    files = [p.relative_to(REPO_ROOT).as_posix() for p in REPO_ROOT.glob("tests/**/test_*.py")]
    count = len(_job(SHARD_JOB)["strategy"]["matrix"]["shard"])
    shards = [shard_of(name, count) for name in files]

    assert set(shards) == set(range(1, count + 1))
    # No shard may drift back towards holding the whole suite.
    assert max(map(shards.count, set(shards))) < 1.5 * len(files) / count
    assert {shard_of(name, 1) for name in files} == {1}


@pytest.mark.parametrize("value", ["1/1", "1/2", "2/2", "3/12"])
def test_a_shard_is_read_as_index_and_count(value: str) -> None:
    index, count = value.split("/")
    assert parse_shard(value) == (int(index), int(count))


@pytest.mark.parametrize(
    "value",
    ["", "1", "1/", "/2", "0/2", "3/2", "1/0", "-1/2", "1/2/3", "a/b", " 1/2", "1/2\n", "²/2"],
)
def test_a_malformed_shard_is_refused(value: str) -> None:
    with pytest.raises(ArgumentTypeError, match="K/N"):
        parse_shard(value)


# --- The workflow -----------------------------------------------------------


def test_the_matrix_runs_every_shard() -> None:
    job = _job(SHARD_JOB)
    shards = job["strategy"]["matrix"]["shard"]

    assert len(shards) > 1
    assert shards == list(range(1, len(shards) + 1))
    assert set(job["strategy"]["matrix"]) == {"shard"}, "another axis would change job-total"
    assert "--shard ${{ matrix.shard }}/${{ strategy.job-total }} " in _step(job, "pytest")["run"]
    # One shard's failure must not hide what the others would have reported.
    assert job["strategy"]["fail-fast"] is False


def test_the_required_job_runs_whatever_the_shards_did() -> None:
    """Skipped counts as satisfied, so the job may not be skipped with its shards."""
    job = _job(REQUIRED_JOB)

    assert SHARD_JOB in job["needs"]
    assert job["if"] == "always()"
    assert "continue-on-error" not in job
    assert "continue-on-error" not in _job(SHARD_JOB)


@pytest.mark.parametrize(
    "result,passes",
    [("success", True), *((r, False) for r in ("failure", "cancelled", "skipped", ""))],
)
def test_the_required_job_fails_unless_every_shard_succeeded(result: str, passes: bool) -> None:
    step = _job(REQUIRED_JOB)["steps"][0]
    assert step["env"] == {"SHARD_RESULT": "${{ needs.test-shard.result }}"}
    assert not {"if", "continue-on-error"} & set(step)

    run = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        env={**os.environ, "SHARD_RESULT": result},
        capture_output=True,
        text=True,
    )

    assert (run.returncode == 0) is passes, run.stdout + run.stderr


def test_the_coverage_floor_is_applied_to_the_shards_together() -> None:
    shard, required = _job(SHARD_JOB), _job(REQUIRED_JOB)

    suite = _step(shard, "pytest")
    assert "--cov-fail-under=0" in suite["run"], "one shard alone cannot reach the floor"
    assert suite["env"]["COVERAGE_FILE"] == ".coverage.shard-${{ matrix.shard }}"
    upload = _step(shard, "actions/upload-artifact")["with"]
    assert upload["name"] == "coverage-data-${{ matrix.shard }}"
    assert upload["path"] == suite["env"]["COVERAGE_FILE"]
    assert upload["include-hidden-files"] is True
    assert upload["if-no-files-found"] == "error"

    download = _step(required, "actions/download-artifact")["with"]
    assert download == {"pattern": "coverage-data-*", "merge-multiple": True}
    combine = _step(required, "coverage combine")
    assert [line.strip() for line in combine["run"].splitlines()] == [
        ".venv/bin/coverage combine",
        # Written whatever the total, so a run below the floor still uploads it.
        ".venv/bin/coverage xml --fail-under=0",
        ".venv/bin/coverage report",
    ]
    assert not {"if", "continue-on-error"} & set(combine)


def test_the_coverage_floor_has_a_value() -> None:
    """``coverage report`` passes at any total when no floor is configured."""
    config = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert config["tool"]["coverage"]["report"]["fail_under"] >= 89

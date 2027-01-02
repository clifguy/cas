"""The cleanup script reports only what it saw after Azure accepted the deletion.

Its identity can reach only the trial group, and that access ends with the group.
Azure may then refuse the next read instead of reporting the group missing.
"""

import json
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from deploy import performance_trial as trial

PAST = "2027-01-01T18:33:00+00:00"


@pytest.fixture
def expire(tmp_path):
    shell = shutil.which("pwsh")
    if shell is None:
        # A silent skip in continuous integration would leave the script unchecked.
        assert not os.environ.get("CI"), "PowerShell is required to check the cleanup script"
        pytest.skip("PowerShell is not installed")

    def run(*after, group=200, delete=202, expires_at=PAST):
        calls = tmp_path / "calls.txt"
        result = subprocess.run(
            [
                shell,
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(trial.ROOT / "tests/deploy/performance_cleanup_harness.ps1"),
                "-Script",
                str(trial.ROOT / "deploy/performance_cleanup.ps1"),
                "-ExpiresAt",
                expires_at,
                "-GroupStatus",
                str(group),
                "-DeleteStatus",
                str(delete),
                "-StatusesAfterDelete",
                "-".join(str(status) for status in after or (500,)),
                "-Calls",
                str(calls),
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        outcomes = [
            json.loads(line)["outcome"]
            for line in result.stdout.splitlines()
            if line.startswith("{")
        ]
        requests = calls.read_text().splitlines() if calls.exists() else []
        deletions = sum(line.startswith("DELETE ") for line in requests)
        return result.returncode, outcomes, deletions

    return run


@pytest.mark.parametrize(
    ("after", "outcome"),
    [
        ((404,), "deleted"),
        ((200, 200, 404), "deleted"),
        ((403,), "deletion_accepted_access_ended"),
        ((200, 200, 403), "deletion_accepted_access_ended"),
    ],
)
def test_finished_deletion_reports_what_azure_answered(expire, after, outcome):
    assert expire(*after) == (0, [outcome], 1)
    assert outcome in trial.EXPIRY_OUTCOMES


@pytest.mark.parametrize("status", [401, 429, 500])
def test_any_other_answer_after_deletion_fails_the_job(expire, status):
    assert expire(200, status) == (1, [], 1)


def test_refused_deletion_is_never_reported_as_accepted(expire):
    assert expire(403, delete=403) == (1, [], 1)


def test_access_missing_before_deletion_fails_without_deleting(expire):
    assert expire(group=403) == (1, [], 0)


def test_deletion_is_refused_before_the_expiry(expire):
    later = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    assert expire(404, expires_at=later) == (1, [], 0)

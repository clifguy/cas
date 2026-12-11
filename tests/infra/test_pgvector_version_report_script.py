"""Behaviour of ``deploy/pgvector-version-report.sh``.

The deploy workflow runs the script after the in-VNet bootstrap job to surface
that job's pgvector version report line from Log Analytics. It is report-only:
whatever it finds, or fails to find, it exits 0, and only an installed or library
version behind the declared release raises a warning annotation. These checks run
it against a fake ``az`` on ``PATH``; outside GitHub Actions the sign-in renewal
helper it calls is a no-op.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Final

import pytest

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
SCRIPT: Final[Path] = REPO_ROOT / "deploy" / "pgvector-version-report.sh"

_JOB: Final[str] = "job-pg-bootstrap-prod"
_EXECUTION: Final[str] = "job-pg-bootstrap-prod-98nb7ci"
_WORKSPACE: Final[str] = "workspace-id"


def _run(
    tmp_path: Path, answer: str, code: int = 0, args: tuple[str, ...] | None = None
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    az = tmp_path / "az"
    az.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALLS"\nprintf "%s" "$ANSWER"\nexit "$CODE"\n'
    )
    az.chmod(0o755)
    calls = tmp_path / "calls"
    calls.write_text("")
    env = {k: v for k, v in os.environ.items() if not k.startswith("ACTIONS_ID_TOKEN_REQUEST")}
    env.update(
        {
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "CALLS": str(calls),
            "ANSWER": answer,
            "CODE": str(code),
            "PGVECTOR_REPORT_ATTEMPTS": "2",
            "PGVECTOR_REPORT_INTERVAL": "0",
        }
    )
    proc = subprocess.run(
        ["bash", str(SCRIPT), *(args or (_WORKSPACE, _JOB, _EXECUTION))],
        env=env,
        text=True,
        capture_output=True,
    )
    return proc, [c for c in calls.read_text().splitlines() if c]


def _line(status: str) -> str:
    return (
        "pgvector version report: database='sage' installed=0.8.0 library=0.8.0 "
        f"declared=0.8.7 status={status}"
    )


def test_current_report_is_printed_without_a_warning(tmp_path: Path) -> None:
    proc, calls = _run(tmp_path, _line("current"))
    assert proc.returncode == 0
    assert _line("current") in proc.stdout
    assert "::warning" not in proc.stdout
    assert len(calls) == 1, "a found line ends the polling"


@pytest.mark.parametrize("status", ["installed-behind", "library-behind"])
def test_behind_report_raises_a_warning(tmp_path: Path, status: str) -> None:
    proc, _ = _run(tmp_path, _line(status))
    assert proc.returncode == 0
    assert _line(status) in proc.stdout
    warnings = [line for line in proc.stdout.splitlines() if line.startswith("::warning")]
    assert len(warnings) == 1 and status in warnings[0]


@pytest.mark.parametrize("status", ["unreadable", "declared-unknown", "unknown"])
def test_inconclusive_report_is_a_notice_not_a_warning(tmp_path: Path, status: str) -> None:
    proc, _ = _run(tmp_path, _line(status))
    assert proc.returncode == 0
    assert "::warning" not in proc.stdout
    assert any(line.startswith("::notice") for line in proc.stdout.splitlines())


def test_missing_line_is_a_notice_after_bounded_polling(tmp_path: Path) -> None:
    proc, calls = _run(tmp_path, "")
    assert proc.returncode == 0
    assert len(calls) == 2, "polls exactly the configured number of attempts"
    assert "::warning" not in proc.stdout
    notice = [line for line in proc.stdout.splitlines() if line.startswith("::notice")]
    assert notice and "log-analytics query" in notice[0]


def test_az_failure_never_fails_the_step(tmp_path: Path) -> None:
    proc, calls = _run(tmp_path, "", code=1)
    assert proc.returncode == 0
    assert len(calls) == 2
    assert any(line.startswith("::notice") for line in proc.stdout.splitlines())


def test_query_is_scoped_to_the_job_execution(tmp_path: Path) -> None:
    _, calls = _run(tmp_path, _line("current"))
    call = calls[0]
    assert call.startswith("monitor log-analytics query")
    assert f"--workspace {_WORKSPACE}" in call
    assert f"ContainerJobName_s == '{_JOB}'" in call
    assert f"ContainerGroupName_s startswith '{_EXECUTION}-'" in call
    assert "pgvector version report:" in call


@pytest.mark.parametrize(
    "args",
    [
        (_WORKSPACE, _JOB),
        (_WORKSPACE, _JOB, "exec' | union X //"),
        ("", _JOB, _EXECUTION),
    ],
)
def test_missing_or_unsafe_arguments_skip_the_query(tmp_path: Path, args: tuple[str, ...]) -> None:
    proc, calls = _run(tmp_path, _line("current"), args=args)
    assert proc.returncode == 0
    assert calls == []
    assert any(line.startswith("::notice") for line in proc.stdout.splitlines())


def test_script_is_bash_32_safe() -> None:
    """Runner and workstation shells differ; the deploy scripts avoid bash-4-only forms."""
    text = SCRIPT.read_text()
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0
    for pattern in (
        r"declare\s+-A",
        r"\$\{\w+,,\}",
        r"\$\{\w+\^\^\}",
        r"\bmapfile\b",
        r"\breadarray\b",
    ):
        assert not re.search(pattern, text), pattern

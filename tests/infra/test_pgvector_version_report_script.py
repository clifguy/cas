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
    tmp_path: Path,
    answer: str,
    code: int = 0,
    args: tuple[str, ...] | None = None,
    error: str = "",
    interval: str = "0",
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run a copy of the script beside a recording sign-in helper, with a fake
    ``az`` and ``sleep`` first on ``PATH``; return the result and the ordered calls.
    """
    deploy = tmp_path / "deploy"
    deploy.mkdir()
    script = deploy / SCRIPT.name
    script.write_text(SCRIPT.read_text())
    (deploy / "azure-federated-signin.sh").write_text('printf "signin %s\\n" "$*" >> "$CALLS"\n')
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    az = bin_dir / "az"
    az.write_text(
        '#!/bin/sh\nprintf "az %s\\n" "$*" >> "$CALLS"\nprintf "%s" "$ANSWER"\n'
        'printf "%s" "$ERROR" >&2\nexit "$CODE"\n'
    )
    sleep = bin_dir / "sleep"
    sleep.write_text('#!/bin/sh\nprintf "sleep %s\\n" "$*" >> "$CALLS"\n')
    for tool in (az, sleep):
        tool.chmod(0o755)
    calls = tmp_path / "calls"
    calls.write_text("")
    env = {k: v for k, v in os.environ.items() if not k.startswith("ACTIONS_ID_TOKEN_REQUEST")}
    env.update(
        {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "CALLS": str(calls),
            "ANSWER": answer,
            "ERROR": error,
            "CODE": str(code),
            "PGVECTOR_REPORT_ATTEMPTS": "2",
            "PGVECTOR_REPORT_INTERVAL": interval,
        }
    )
    proc = subprocess.run(
        ["bash", str(script), *(args or (_WORKSPACE, _JOB, _EXECUTION))],
        env=env,
        text=True,
        capture_output=True,
    )
    return proc, [c for c in calls.read_text().splitlines() if c]


def _queries(calls: list[str]) -> list[str]:
    return [c for c in calls if c.startswith("az monitor log-analytics query")]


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
    assert len(_queries(calls)) == 1, "a found line ends the polling"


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
    assert len(_queries(calls)) == 2, "polls exactly the configured number of attempts"
    assert "::warning" not in proc.stdout
    notice = [line for line in proc.stdout.splitlines() if line.startswith("::notice")]
    assert notice and "postgres-entra-bootstrap.md" in notice[0]


def test_az_failure_is_reported_as_a_failed_query_not_lag(tmp_path: Path) -> None:
    """A query that fails (authorization, extension, sign-in) never fails the step,
    and its notice names the CLI's error instead of blaming ingestion lag.
    """
    error = "ERROR: (AuthorizationFailed) no access to workspaces/query/read\nmore detail"
    proc, calls = _run(tmp_path, "", code=1, error=error)
    assert proc.returncode == 0
    assert len(_queries(calls)) == 2
    notices = [line for line in proc.stdout.splitlines() if line.startswith("::notice")]
    assert len(notices) == 1
    assert "query failed" in notices[0]
    assert "AuthorizationFailed" in notices[0]
    assert "workspaces/query" not in notices[0], "the message names the workspace"
    assert "ingestion may lag" not in notices[0]


def test_empty_answer_without_error_is_reported_as_lag(tmp_path: Path) -> None:
    proc, _ = _run(tmp_path, "")
    notices = [line for line in proc.stdout.splitlines() if line.startswith("::notice")]
    assert len(notices) == 1 and "ingestion may lag" in notices[0]
    assert "query failed" not in notices[0]


def test_each_attempt_renews_the_sign_in_and_waits_between_queries(tmp_path: Path) -> None:
    _, calls = _run(tmp_path, "", interval="7")
    kinds = [c.split()[0] if not c.startswith("az monitor") else "query" for c in calls]
    assert kinds == ["signin", "query", "sleep", "signin", "query"]
    assert "signin --if-stale" in calls
    assert "sleep 7" in calls


@pytest.mark.parametrize("code", [0, 1])
def test_no_notice_names_the_workspace_job_or_execution(tmp_path: Path, code: int) -> None:
    proc, calls = _run(tmp_path, "", code=code, error=f"ERROR: (X) {_WORKSPACE} {_JOB}")
    assert _queries(calls), "the query must have run"
    for name in (_WORKSPACE, _JOB, _EXECUTION):
        assert name not in proc.stdout + proc.stderr


def test_query_is_scoped_to_the_job_execution(tmp_path: Path) -> None:
    _, calls = _run(tmp_path, _line("current"))
    call = _queries(calls)[0]
    assert f"--workspace {_WORKSPACE}" in call
    assert f"ContainerJobName_s == '{_JOB}'" in call
    assert f"ContainerGroupName_s startswith '{_EXECUTION}-'" in call
    assert "Log_s startswith 'pgvector version report:'" in call
    assert "TimeGenerated > ago(1d)" in call
    assert "order by TimeGenerated desc" in call
    assert "take 1" in call


@pytest.mark.parametrize(
    "args",
    [
        (_WORKSPACE, _JOB),
        (_WORKSPACE, _JOB, "exec' | union X //"),
        (_WORKSPACE, "job' or 1==1 //", _EXECUTION),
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


def _default(name: str) -> int:
    pattern = rf'^{name}="\$\{{PGVECTOR_REPORT_{name}:-(\d+)\}}"$'
    match = re.search(pattern, SCRIPT.read_text(), re.M)
    assert match, f"the script must declare a numeric default for {name}"
    return int(match.group(1))


# Seconds allowed for each attempt's sign-in renewal and query, and for the
# step's own lookups and extension provisioning before the first attempt.
_PER_ATTEMPT_SECONDS: Final[int] = 20
_STEP_OVERHEAD_SECONDS: Final[int] = 60


def test_default_polling_fits_inside_the_report_step_timeout() -> None:
    """A full miss still prints its re-run notice before the step's timeout kills it."""
    import yaml

    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "infra.yml").read_text())
    steps = [
        s
        for job in workflow["jobs"].values()
        for s in job.get("steps") or []
        if "deploy/pgvector-version-report.sh" in str(s.get("run", ""))
    ]
    assert len(steps) == 1
    attempts, interval = _default("ATTEMPTS"), _default("INTERVAL")
    worst = (attempts - 1) * interval + attempts * _PER_ATTEMPT_SECONDS + _STEP_OVERHEAD_SECONDS
    assert worst <= steps[0]["timeout-minutes"] * 60, (
        f"{attempts} attempts every {interval}s need about {worst}s"
    )


_HINT: Final[str] = " (update manually: ALTER EXTENSION vector UPDATE)"


@pytest.mark.parametrize("status", ["installed-behind", "library-behind", "declared-unknown"])
def test_an_update_hint_points_at_the_opt_in_deploy(tmp_path: Path, status: str) -> None:
    """When the line says an update would move the database, a notice names the
    deploy input that performs it.
    """
    proc, _ = _run(tmp_path, _line(status) + _HINT)
    assert proc.returncode == 0
    pointers = [
        line
        for line in proc.stdout.splitlines()
        if line.startswith("::notice") and "update_pgvector_extension=true" in line
    ]
    assert len(pointers) == 1


@pytest.mark.parametrize("status", ["current", "installed-behind", "library-behind"])
def test_no_opt_in_pointer_without_an_update_hint(tmp_path: Path, status: str) -> None:
    proc, _ = _run(tmp_path, _line(status))
    assert "update_pgvector_extension" not in proc.stdout

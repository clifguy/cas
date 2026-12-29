"""Lint gate for the deploy probe scripts' early-exiting matches.

The scripts run under ``pipefail``. ``grep -q`` exits at its first match, so a
writer piping into it can be killed with output still to send, and the pipeline
then reports the match as a miss. shellcheck names that shape SC2337. Releases
before 0.12.0 do not know the code and report nothing, so the gate first shows
the installed one can see the defect and skips when it cannot.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Final

import pytest

_DEPLOY: Final[Path] = Path(__file__).resolve().parents[2] / "deploy"
_SHELLCHECK: Final[str | None] = shutil.which("shellcheck")
_DEFECT: Final[str] = (
    "#!/usr/bin/env bash\nset -euo pipefail\nprintf '%s' \"$1\" | grep -q x && echo hit\n"
)


def _lint(*args: str, source: str | None = None) -> subprocess.CompletedProcess[str]:
    assert _SHELLCHECK is not None
    return subprocess.run(
        [_SHELLCHECK, "--norc", "-i", "SC2337", "-f", "gcc", *args],
        input=source,
        capture_output=True,
        text=True,
    )


@pytest.mark.skipif(_SHELLCHECK is None, reason="shellcheck absent")
@pytest.mark.parametrize("name", ["cloud-preflight.sh", "smoke.sh", "bff-smoke.sh"])
def test_no_early_exiting_match_reads_a_pipe(name: str) -> None:
    if "SC2337" not in _lint("-", source=_DEFECT).stdout:
        pytest.skip("installed shellcheck does not implement SC2337 (needs 0.12.0)")
    proc = _lint(str(_DEPLOY / name))
    assert proc.returncode == 0, f"{name}:\n{proc.stdout}{proc.stderr}"

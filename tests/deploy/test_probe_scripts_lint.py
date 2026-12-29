"""Lint gate for the deploy probe scripts' early-exiting matches.

The scripts run under ``pipefail``. ``grep -q`` exits at its first match, so a
writer piping into it can be killed with output still to send, and the pipeline
then reports the match as a miss. shellcheck names that shape SC2337. Releases
before 0.12.0 do not know the code and report nothing, so the gate first shows
the installed one can see the defect and skips when it cannot. A plain text
check, which needs no shellcheck, holds the same shape everywhere.
"""

from __future__ import annotations

import re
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
#: A single pipe, optionally continued onto the next line, into a grep that may
#: stop before the end of its input. ``||`` is not a pipe.
_PIPED_EARLY_EXIT: Final[re.Pattern[str]] = re.compile(
    r"(?<!\|)\|(?!\|)(?:\s|\\\n)*[ef]?grep\s+(?:-\S+\s+)*(?:-[A-Za-z]*[qmL]|--quiet|--silent)"
)
_SCRIPTS: Final[list[str]] = ["cloud-preflight.sh", "smoke.sh", "bff-smoke.sh"]


def _lint(*args: str, source: str | None = None) -> subprocess.CompletedProcess[str]:
    assert _SHELLCHECK is not None
    return subprocess.run(
        [_SHELLCHECK, "--norc", "-i", "SC2337", "-f", "gcc", *args],
        input=source,
        capture_output=True,
        text=True,
    )


@pytest.mark.skipif(_SHELLCHECK is None, reason="shellcheck absent")
@pytest.mark.parametrize("name", _SCRIPTS)
def test_no_early_exiting_match_reads_a_pipe(name: str) -> None:
    if "SC2337" not in _lint("-", source=_DEFECT).stdout:
        pytest.skip("installed shellcheck does not implement SC2337 (needs 0.12.0)")
    proc = _lint(str(_DEPLOY / name))
    assert proc.returncode == 0, f"{name}:\n{proc.stdout}{proc.stderr}"


@pytest.mark.parametrize("name", _SCRIPTS)
def test_no_pipe_feeds_an_early_exiting_grep(name: str) -> None:
    text = (_DEPLOY / name).read_text(encoding="utf-8")
    found = [text.count("\n", 0, m.start()) + 1 for m in _PIPED_EARLY_EXIT.finditer(text)]
    assert not found, f"{name}: a pipe feeds an early-exiting grep on lines {found}"


@pytest.mark.parametrize(
    ("source", "caught"),
    [
        (_DEFECT, True),
        ('echo "$x" \\\n    | grep -E -qi y', True),
        ('echo "$x" |\n  grep -Fq y', True),
        ('grep -q y <<<"$x"', False),
        ('false || grep -q y <<<"$x"', False),
        ('echo "$x" | grep -oE y', False),
    ],
    ids=["one-line", "continued", "pipe-at-line-end", "here-string", "or-list", "reads-all"],
)
def test_the_text_check_tells_a_pipe_from_a_here_string(source: str, caught: bool) -> None:
    assert bool(_PIPED_EARLY_EXIT.search(source)) is caught

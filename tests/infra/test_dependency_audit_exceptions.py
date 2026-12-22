"""Advisories the dependency audit ignores stay narrow and temporary.

``security.yml`` runs pip-audit over the root lock with no exception file, so an
accepted advisory is an ``--ignore-vuln`` flag on that command. A flag carries no
expiry: left behind after the fix is locked, it would go on hiding the advisory if
a later resolve moved back to an affected version. Each flag is therefore recorded
here with the last affected version, and the tests fail once the lock moves past it
or once the reason for accepting it stops being true.
"""

from __future__ import annotations

import re
import shlex
import tomllib
from pathlib import Path
from typing import Final

import yaml
from packaging.version import Version

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
WORKFLOW: Final[Path] = REPO_ROOT / ".github" / "workflows" / "security.yml"
UV_LOCK: Final[Path] = REPO_ROOT / "uv.lock"

# Advisory id -> (package, last affected version).
ACCEPTED: Final[dict[str, tuple[str, str]]] = {
    "CVE-2026-137940": ("pillow", "13.0.0"),
}

# Python that ships in an image or runs in a job, as opposed to test code.
_SHIPPED_SOURCE: Final[tuple[str, ...]] = ("sage", "app/backend", "scripts", "deploy")


def _ignored_advisories() -> list[str]:
    """Every advisory id passed to pip-audit's ``--ignore-vuln`` in the workflow."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    commands = [
        step["run"]
        for step in workflow["jobs"]["dependency-audit"]["steps"]
        if "/bin/pip-audit" in str(step.get("run") or "") and "--strict" in step["run"]
    ]
    assert len(commands) == 1, "expected exactly one pip-audit invocation in dependency-audit"
    words = shlex.split(commands[0])
    ignored = []
    for index, word in enumerate(words):
        if word == "--ignore-vuln":
            ignored.append(words[index + 1])
        elif word.startswith("--ignore-vuln="):
            ignored.append(word.partition("=")[2])
    return ignored


def _locked_versions(package: str) -> list[str]:
    lock = tomllib.loads(UV_LOCK.read_text(encoding="utf-8"))
    return [entry["version"] for entry in lock["package"] if entry["name"] == package]


def test_ignored_advisories_are_exactly_the_accepted_ones() -> None:
    ignored = _ignored_advisories()
    assert sorted(ignored) == sorted(ACCEPTED), (
        "every --ignore-vuln flag in security.yml needs one ACCEPTED entry, and the reverse"
    )


def test_accepted_advisories_still_affect_the_lock() -> None:
    for advisory, (package, last_affected) in ACCEPTED.items():
        versions = _locked_versions(package)
        assert versions, f"{package} left uv.lock; remove the {advisory} exception"
        moved = [v for v in versions if Version(v) > Version(last_affected)]
        assert not moved, (
            f"uv.lock resolves {package} {moved}, past {last_affected}, the last version "
            f"{advisory} is known to affect. Remove its --ignore-vuln flag from security.yml "
            "and its ACCEPTED entry; if the new version is still affected, record it instead."
        )


def test_imagemath_stays_unused_while_its_advisory_is_accepted() -> None:
    """The Pillow flaw is reachable only through ``PIL.ImageMath``."""
    if "CVE-2026-137940" not in ACCEPTED:
        return
    sources = [path for root in _SHIPPED_SOURCE for path in (REPO_ROOT / root).rglob("*.py")]
    assert REPO_ROOT / "sage/source_adapters/image_adapter.py" in sources
    users = [
        str(path.relative_to(REPO_ROOT))
        for path in sources
        if re.search(r"\bImageMath\b", path.read_text(encoding="utf-8"))
    ]
    assert not users, f"{users} use ImageMath, which CVE-2026-137940 makes unsafe on this Pillow"

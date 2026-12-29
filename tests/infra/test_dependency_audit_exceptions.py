"""Advisories the dependency audit ignores stay recorded, narrow and temporary.

``dependency-audit.yml`` runs pip-audit over the root lock with no exception file, so an
accepted advisory is an ``--ignore-vuln`` flag on that command. pip-audit honors
the flag forever, including after a fixed release exists. Each flag is therefore
recorded here with its last affected version and a review date. The tests fail when
a flag has no record, when the lock moves past the last affected version, when the
review is overdue, or when code in this repository starts using the affected module.
They do not check whether a fixed release exists or what dependencies call; the
review does that.
"""

from __future__ import annotations

import re
import shlex
import tomllib
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Final, NamedTuple

from packaging.version import Version

from tests.infra._workflow import workflow

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
UV_LOCK: Final[Path] = REPO_ROOT / "uv.lock"
MAX_REVIEW_DAYS: Final[int] = 90


class Acceptance(NamedTuple):
    """One ignored advisory: what it affects, and the module that makes it reachable."""

    package: str
    last_affected: str
    module: str
    reviewed_on: date
    review_due: date


ACCEPTED: Final[dict[str, Acceptance]] = {
    "CVE-2026-137940": Acceptance(
        package="pillow",
        last_affected="13.0.0",
        module="ImageMath",
        reviewed_on=date(2026, 12, 22),
        review_due=date(2027, 1, 31),
    ),
}

RETIRE: Final[str] = (
    "To retire it, remove its --ignore-vuln flag and its reason in the job comment "
    "from dependency-audit.yml, and its ACCEPTED entry here."
)

# Python that ships in an image or runs in a job, as opposed to test code.
_SHIPPED_SOURCE: Final[tuple[str, ...]] = ("sage", "app/backend", "scripts", "deploy")


def _ignored_advisories() -> list[str]:
    """Every advisory id given to ``--ignore-vuln`` by any step of the workflow."""
    ignored = []
    for job in workflow("dependency-audit")["jobs"].values():
        for step in job["steps"]:
            run = str(step.get("run") or "")
            if "--ignore-vuln" not in run:
                continue
            words = shlex.split(run)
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
    assert sorted(_ignored_advisories()) == sorted(ACCEPTED), (
        "every --ignore-vuln flag in dependency-audit.yml needs one ACCEPTED entry, and the reverse"
    )


def test_accepted_advisories_still_affect_the_lock() -> None:
    for advisory, accepted in ACCEPTED.items():
        versions = _locked_versions(accepted.package)
        assert versions, f"{accepted.package} left uv.lock, so {advisory} is moot. {RETIRE}"
        moved = [v for v in versions if Version(v) > Version(accepted.last_affected)]
        assert not moved, (
            f"uv.lock resolves {accepted.package} {moved}, past {accepted.last_affected}, the "
            f"last version {advisory} is known to affect. {RETIRE} If the new version is still "
            "affected, record it as last_affected instead."
        )


def test_accepted_advisories_are_within_their_review_window() -> None:
    today = datetime.now(UTC).date()
    for advisory, accepted in ACCEPTED.items():
        assert accepted.reviewed_on <= today, f"{advisory}: reviewed_on is in the future"
        window = (accepted.review_due - accepted.reviewed_on).days
        assert 0 <= window <= MAX_REVIEW_DAYS, (
            f"{advisory}: review_due must be within {MAX_REVIEW_DAYS} days of reviewed_on"
        )
        assert today <= accepted.review_due, (
            f"{advisory}: review overdue since {accepted.review_due}. Upgrade {accepted.package} "
            f"if a fixed release exists. {RETIRE} Otherwise recheck the exposure and renew."
        )


def test_affected_modules_stay_unused_while_their_advisory_is_accepted() -> None:
    sources = []
    for root in _SHIPPED_SOURCE:
        found = list((REPO_ROOT / root).rglob("*.py"))
        assert found, f"{root} holds no Python source; update _SHIPPED_SOURCE"
        sources += found
    for advisory, accepted in ACCEPTED.items():
        users = [
            str(path.relative_to(REPO_ROOT))
            for path in sources
            if re.search(rf"\b{accepted.module}\b", path.read_text(encoding="utf-8"))
        ]
        assert not users, f"{users} use {accepted.module}, which makes {advisory} reachable"

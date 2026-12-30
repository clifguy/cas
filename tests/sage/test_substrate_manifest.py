"""The substrate manifest carries no version, and its revision history is closed.

A release is a tag (CAS-ADR-008), so nothing in the manifest moves when one is
made. The revision history lists the releases made while a release folded its
change records into this file, above the entries of the counter scheme before
that. Released deprecations are still read from it, so it is kept verbatim.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Final

import jsonschema
import pytest

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
MANIFEST_PATH: Final[Path] = REPO_ROOT / "docs" / "fs" / "manifest.json"
RECORD_SCHEMA_PATH: Final[Path] = (
    REPO_ROOT / "docs" / "fs" / "changes" / "change_record.schema.json"
)

# sha256 of the closed revision history, serialized with sorted keys and no
# whitespace. Nothing is added to it, so this value never changes.
HISTORY_SHA256: Final[str] = "ad8652a8cec8d79d994df644339764a3a06a9bc917e4473a74d266b77bd12421"

_RELEASE_VERSION: Final[re.Pattern[str]] = re.compile(r"^\d+\.\d+$")


@pytest.fixture(scope="module")
def manifest() -> dict[str, Any]:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def test_nothing_in_the_manifest_carries_a_release_version(manifest: dict[str, Any]) -> None:
    assert "substrate_version" not in manifest
    assert "manifest_date" not in manifest
    assert [entry["path"] for entry in manifest["schemas"] if "version" in entry] == []


def test_release_entries_precede_legacy_entries_and_hold_valid_records(
    manifest: dict[str, Any],
) -> None:
    history = manifest["revision_history"]
    kinds = ["release" if "release" in entry else "legacy" for entry in history]
    validator = jsonschema.Draft202012Validator(json.loads(RECORD_SCHEMA_PATH.read_text()))

    assert kinds == sorted(kinds, key=lambda kind: kind != "release"), (
        "a release entry sits below an entry written under the counter scheme"
    )
    for entry in history:
        if "release" not in entry:
            continue
        assert set(entry) == {"release", "date", "changes"}, entry.keys()
        assert _RELEASE_VERSION.match(entry["release"]), entry["release"]
        assert entry["changes"], f"release {entry['release']} folds no changes"
        for change in entry["changes"]:
            errors = [e.message for e in validator.iter_errors(change)]
            assert not errors, f"release {entry['release']}: {errors}"


def test_the_revision_history_is_verbatim(manifest: dict[str, Any]) -> None:
    serialized = json.dumps(
        manifest["revision_history"], sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )

    assert hashlib.sha256(serialized.encode("utf-8")).hexdigest() == HISTORY_SHA256, (
        "the revision history is closed: no entry is added, edited, reordered, or removed"
    )


def test_manifest_is_canonically_formatted() -> None:
    text = MANIFEST_PATH.read_text(encoding="utf-8")

    assert json.dumps(json.loads(text), indent=2, ensure_ascii=False) + "\n" == text

"""The replay check: this checkout answers every recorded call as version 3 did."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.replay.replay import (
    CALL_LIST,
    folder_faults,
    read_all,
    recording_faults,
    replay,
    sequences,
)
from tests.replay.server import this_checkout

PROOF: dict[str, tuple[str, dict[str, Any]]] = {
    "documents/01_read_chain_rest": ("rest", {"succeeded": True}),
    "documents/02_read_chain_mcp": ("mcp", {"succeeded": True}),
    "documents/03_store_version_rest": ("rest", {"succeeded": True}),
    "documents/04_store_request_mcp": ("mcp", {"succeeded": True}),
    "documents/05_refuse_duplicate_rest": ("rest", {"refused": "duplicate_content"}),
    "documents/06_refuse_duplicate_mcp": ("mcp", {"refused": "duplicate_content"}),
}


@pytest.mark.parametrize("sequence", sequences())
def test_this_checkout_answers_as_recorded(sequence: str) -> None:
    findings = replay(sequence, this_checkout())
    assert not findings, "\n" + "\n".join(map(str, findings))


def test_every_recording_is_complete_and_has_its_expected_outcome() -> None:
    """From version 3, complete, and ending as it says it must."""
    assert {call: f for call, r in read_all().items() if (f := recording_faults(r))} == {}


@pytest.mark.parametrize(
    ("call", "change", "fault"),
    [
        ("documents/05_refuse_duplicate_rest", {"expect": {"succeeded": True}}, "expects"),
        ("documents/06_refuse_duplicate_mcp", {"expect": {"succeeded": True}}, "expects"),
        ("documents/06_refuse_duplicate_mcp", {"expect": {"refused": "other"}}, "expects"),
        ("documents/01_read_chain_rest", {"expect": {"refused": "other"}}, "expects"),
        ("documents/01_read_chain_rest", {"expect": {}}, "does not say what must happen"),
        ("documents/01_read_chain_rest", {"recorded_from": "0" * 40}, "was recorded from"),
        ("documents/01_read_chain_rest", {"note": "x"}, "has the keys"),
        ("documents/02_read_chain_mcp", {"operation": "search"}, "is for search but calls chain"),
    ],
)
def test_wrong_recording_is_noticed(call: str, change: dict[str, Any], fault: str) -> None:
    recording = read_all()[call]
    assert recording_faults(recording) == []
    assert any(fault in found for found in recording_faults(recording | change))


def test_incomplete_recording_is_noticed() -> None:
    recording = read_all()["documents/01_read_chain_rest"]
    for key in recording:
        assert recording_faults({k: v for k, v in recording.items() if k != key})


def test_proof_calls_are_recorded() -> None:
    """One read, one write and one refusal, on REST and on MCP."""
    recorded = read_all()
    for call, (surface, expect) in PROOF.items():
        assert ("mcp" if "tool" in recorded[call]["request"] else "rest") == surface
        assert recorded[call]["expect"] == expect


def test_listed_calls_are_the_recorded_ones() -> None:
    """A recording that is taken away is noticed, also the last of its sequence."""
    assert CALL_LIST.read_text().splitlines() == list(read_all())


def _tree(root: Path, *files: str) -> Path:
    for name in files:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")
    return root


def test_no_stray_or_missing_recording(tmp_path: Path) -> None:
    from tests.replay.replay import RECORDINGS

    assert folder_faults(RECORDINGS) == []
    good = ("s/01_a.json", "s/02_b.json")
    assert folder_faults(_tree(tmp_path / "good", *good)) == []
    for name, files, fault in (
        ("stray", (*good, "s/3_c.json"), "stray file: s/3_c.json"),
        ("nested", (*good, "s/more/03_c.json"), "stray file: s/more"),
        ("top", (*good, "notes.txt"), "stray file: notes.txt"),
        ("gap", (*good, "s/04_d.json"), "the numbers in s do not run from 01 without a gap"),
        ("twice", (*good, "s/02_c.json"), "the numbers in s do not run from 01 without a gap"),
        ("same", (*good, "s/03_a.json"), "two calls in s have the same name"),
    ):
        assert folder_faults(_tree(tmp_path / name, *files)) == [fault]
    empty = tmp_path / "empty"
    assert folder_faults(empty) == ["no recordings"]
    with pytest.raises(FileNotFoundError):
        sequences(empty)
    (empty / "s").mkdir(parents=True)
    assert folder_faults(empty) == ["empty sequence: s"]

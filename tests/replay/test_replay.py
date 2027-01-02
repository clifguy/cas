"""The replay check: this checkout answers every recorded call as version 3 did."""

from __future__ import annotations

import contextlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests.replay import record as record_module
from tests.replay import replay as replay_module
from tests.replay.comparison import Finding
from tests.replay.planted import invented_play
from tests.replay.replay import (
    CALL_LIST,
    Played,
    call_name,
    folder_faults,
    read_all,
    read_sequence,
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


def test_fault_in_the_stored_values_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    """Also one from before the first call, and one that no answer shows."""
    recordings = read_sequence("documents")
    early, late = Finding("stored x", "planted early"), Finding("stored y", "planted late")

    def play(server: Any, recordings: Any, before: list[Finding]) -> list[Played]:
        before.append(early)
        played = invented_play(recordings)
        return [replace(played[0], stored=[late]), *played[1:]]

    def nothing(*args: Any, **kwargs: Any) -> Any:
        return contextlib.nullcontext()

    for module in (replay_module, record_module):
        monkeypatch.setattr(module, "play", play)
        monkeypatch.setattr(module, "running_server", nothing)
    assert set(replay("documents", this_checkout())) == {
        replace(early, call="documents/before the first call"),
        replace(late, call=next(iter(recordings))),
    }
    with pytest.raises(record_module.NotRecorded) as caught:
        record_module.record("documents", this_checkout())
    assert "planted early" in str(caught.value) and "planted late" in str(caught.value)


def test_writing_sequence_must_read_back(tmp_path: Path) -> None:
    """Taking away any one of the calls that read back stops the recorder."""
    whole = read_sequence("documents")
    readers = [c for c in whole if "read_back" in c]
    assert len(readers) == 6
    for left_out in (readers[:3], readers[3:]):
        root = tmp_path / left_out[0].rpartition("/")[2]
        kept = [r for c, r in whole.items() if c not in left_out]
        (root / "s").mkdir(parents=True)
        for i, recording in enumerate(kept, 1):
            (root / "s" / f"{i:02d}_{_name(whole, recording)}.json").write_text(
                json.dumps(recording)
            )
        found = replay("s", this_checkout(), root)
        assert found and all("was not read back after" in f.message for f in found)
        by_itself = [f for f in found if "by itself" in f.path]
        assert len(by_itself) == (3 if left_out == readers[3:] else 0)
        assert (len(found) > len(by_itself)) is (left_out == readers[:3])


def _name(recordings: dict[str, Any], wanted: Any) -> str:
    return next(call_name(c) for c, r in recordings.items() if r is wanted)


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
        ("documents/01_read_chain_rest", {"headers": {}}, "has the keys"),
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

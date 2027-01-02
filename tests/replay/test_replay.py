"""The replay check: this checkout answers every recorded call as version 3 did."""

from __future__ import annotations

import ast
import contextlib
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests.replay import record as record_module
from tests.replay import replay as replay_module
from tests.replay.comparison import Finding, surface_of
from tests.replay.planted import INVENTED, invented_play
from tests.replay.record import write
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

#: What the first recordings must show: on each surface one read, one write, one refusal.
PROOF: list[tuple[str, dict[str, Any]]] = [
    ("chain", {"succeeded": True}),
    ("ingest_document", {"succeeded": True}),
    ("ingest_document", {"refused": "duplicate_content"}),
]


@pytest.mark.parametrize("sequence", sequences())
def test_this_checkout_answers_as_recorded(sequence: str) -> None:
    findings = replay(sequence, this_checkout())
    assert not findings, "\n" + "\n".join(map(str, findings))


def test_fault_in_the_stored_values_is_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Also one from before the first call, and one that no answer shows."""
    write(INVENTED, tmp_path)
    early, late = Finding("stored x", "planted early"), Finding("stored y", "planted late")

    def play(server: Any, recordings: Any, before: list[Finding], settings: Any) -> list[Played]:
        before.append(early)
        played = invented_play(recordings)
        return [replace(played[0], stored=[late]), *played[1:]]

    def nothing(*args: Any, **kwargs: Any) -> Any:
        return contextlib.nullcontext()

    for module in (replay_module, record_module):
        monkeypatch.setattr(module, "play", play)
        monkeypatch.setattr(module, "running_server", nothing)
    assert set(replay("invented", this_checkout(), tmp_path)) == {
        replace(early, call="invented/before the first call"),
        replace(late, call=next(iter(INVENTED))),
    }
    with pytest.raises(record_module.NotRecorded) as caught:
        record_module.record("invented", this_checkout(), tmp_path)
    assert "planted early" in str(caught.value) and "planted late" in str(caught.value)


LISTS = ("list_documents", "list_links", "list_staged")
ALONE = ("read_replaced", "read_stored")


@pytest.mark.parametrize("left_out", [LISTS, ALONE])
def test_writing_sequence_must_read_back(
    left_out: tuple[str, ...], own: Path, tmp_path: Path
) -> None:
    """Taking away the calls that list, or those that read one document, is noticed."""
    whole = read_sequence("own", own)
    kept = [(call_name(c), r) for c, r in whole.items() if call_name(c) not in left_out]
    assert len(whole) - len(kept) == len(left_out)
    write({f"own/{i:02d}_{name}": r for i, (name, r) in enumerate(kept, 1)}, tmp_path)
    found = replay("own", this_checkout(), tmp_path)
    assert found and all("was not read back after" in f.message for f in found)
    by_itself = [f for f in found if "by itself" in f.path]
    assert len(by_itself) == (len(ALONE) if left_out == ALONE else 0)
    assert (len(found) > len(by_itself)) is (left_out == LISTS)


def test_every_recording_is_complete_and_has_its_expected_outcome() -> None:
    """From version 3, complete, and ending as it says it must."""
    assert {call: f for call, r in read_all().items() if (f := recording_faults(r))} == {}


@pytest.mark.parametrize(
    ("call", "change", "fault"),
    [
        ("04_refuse_rest", {"expect": {"succeeded": True}}, "expects"),
        ("05_refuse_mcp", {"expect": {"succeeded": True}}, "expects"),
        ("05_refuse_mcp", {"expect": {"refused": "other"}}, "expects"),
        ("01_read_chain_rest", {"expect": {"refused": "other"}}, "expects"),
        ("01_read_chain_rest", {"expect": {}}, "does not say what must happen"),
        ("01_read_chain_rest", {"recorded_from": "0" * 40}, "was recorded from"),
        ("01_read_chain_rest", {"note": "x"}, "has the keys"),
        ("01_read_chain_rest", {"headers": {}}, "has the keys"),
        ("02_read_chain_mcp", {"operation": "search"}, "is for search but calls chain"),
    ],
)
def test_wrong_recording_is_noticed(call: str, change: dict[str, Any], fault: str) -> None:
    recording = INVENTED[f"invented/{call}"]
    assert recording_faults(recording) == []
    assert any(fault in found for found in recording_faults(recording | change))


def test_incomplete_recording_is_noticed() -> None:
    recording = INVENTED["invented/01_read_chain_rest"]
    for key in recording:
        assert recording_faults({k: v for k, v in recording.items() if k != key})


@pytest.mark.parametrize("surface", ["rest", "mcp"])
def test_proof_calls_are_recorded(surface: str) -> None:
    """One read, one write and one refusal, on REST and on MCP."""
    recorded = [
        (r["operation"], r["expect"])
        for r in read_all().values()
        if surface_of(r["request"]) == surface
    ]
    for proof in PROOF:
        assert proof in recorded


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


def _borrowed(source: str) -> list[int]:
    """Lines that take a fixed sequence or call from the committed recordings."""
    roots = {"read_sequence": 2, "replay": 3, "record": 3}
    found: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            fixed = bool(node.args) and isinstance(node.args[0], ast.Constant)
            rooted = any(k.arg == "root" for k in node.keywords)
            if name in roots and fixed and len(node.args) < roots[name] and not rooted:
                found.append(node.lineno)
        elif isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
            call = node.value
            if isinstance(call, ast.Call) and getattr(call.func, "id", "") == "read_all":
                found.append(node.lineno)
    return found


def test_tests_of_the_check_use_recordings_of_their_own() -> None:
    """Otherwise adding a recording, which every later version does, breaks them."""
    for source in (
        'read_sequence("documents")',
        'replay("documents", this_checkout(), planted_fault=X)',
        'module.record("documents", old)',
        'read_all()["documents/01_read_chain_rest"]',
    ):
        assert _borrowed(source) == [1]
    for source in ("read_sequence(name)", 'replay("own", this_checkout(), own)', "read_all()"):
        assert _borrowed(source) == []
    folder = Path(__file__).parent
    found = {p.name: _borrowed(p.read_text()) for p in sorted(folder.glob("*.py"))}
    assert {name: lines for name, lines in found.items() if lines} == {}

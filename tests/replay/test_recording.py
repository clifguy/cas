"""Recording from version 3: repeatable, and never of the wrong thing."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests.replay import record as record_module
from tests.replay.record import NotRecorded, file_text, record, write
from tests.replay.replay import RECORDINGS, sequences
from tests.replay.server import (
    CHECKOUT,
    VERSION_3,
    Checkout,
    ServerFault,
    running_server,
    version_3,
)

ROOT = "/sage_vaults/harbour_library"


@pytest.fixture(scope="module")
def old() -> Iterator[Checkout]:
    """Version 3's own code."""
    with version_3() as checkout:
        yield checkout


def _files(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*.json"))}


@pytest.mark.parametrize("sequence", sequences())
def test_recording_twice_gives_identical_files(
    sequence: str, old: Checkout, tmp_path: Path
) -> None:
    for name in ("first", "second"):
        write(record(sequence, old, afresh=True), tmp_path / name)
    first, second = _files(tmp_path / "first"), _files(tmp_path / "second")
    committed = {k: v for k, v in _files(RECORDINGS).items() if k.startswith(f"{sequence}/")}
    assert first and first == second == committed


def test_recordings_name_the_commit_they_come_from() -> None:
    assert VERSION_3.startswith("db87ae2f") and len(VERSION_3) == 40


def _sequence(root: Path, *recordings: dict[str, Any]) -> Path:
    (root / "s").mkdir(parents=True)
    for i, recording in enumerate(recordings, 1):
        (root / "s" / f"{i:02d}_call{i}.json").write_text(json.dumps(recording))
    return root


def _call(expect: dict[str, Any], request: dict[str, Any], operation: str) -> dict[str, Any]:
    return {"operation": operation, "expect": expect, "request": request}


STORED = {"source": "<place files>/opening-hours-v1.md"}
REST_REFUSED = {"method": "POST", "path": f"{ROOT}/documents", "json": STORED}
MCP_REFUSED = {
    "mount": "/mcp",
    "tool": "ingest_document",
    "arguments": {"vault_id": "harbour_library", **STORED},
}
ITEMS = [
    {"document_id": "<document menu1>_cafe_menu", "action": "complete"},
    {"document_id": "00000000_nothing", "action": "archive"},
]
ONE_ITEM_FAILS = {"method": "POST", "path": f"{ROOT}/lifecycles", "json": {"items": ITEMS}}
OK = {"succeeded": True}


@pytest.mark.parametrize(
    ("recording", "happened"),
    [
        (_call(OK, REST_REFUSED, "ingest_document"), "'refused': 'duplicate_content'"),
        (_call(OK, MCP_REFUSED, "ingest_document"), "'refused': 'duplicate_content'"),
        (
            _call({"refused": "document_not_found"}, MCP_REFUSED, "ingest_document"),
            "'refused': 'duplicate_content'",
        ),
        (_call(OK, ONE_ITEM_FAILS, "update_lifecycles"), "document_not_found"),
    ],
    ids=["REST refusal as success", "MCP refusal as success", "other code", "failed item"],
)
def test_unexpected_outcome_is_not_written(
    recording: dict[str, Any], happened: str, old: Checkout, tmp_path: Path
) -> None:
    root = _sequence(tmp_path, recording)
    with pytest.raises(NotRecorded, match="did not end as expected") as caught:
        record("s", old, root)
    assert happened in str(caught.value)


def test_recorded_answer_is_not_overwritten(old: Checkout, tmp_path: Path) -> None:
    """A recorded answer is compared and kept; a changed one stops the recording."""
    root = tmp_path / "recordings"
    shutil.copytree(RECORDINGS / "documents", root / "documents")
    call = "documents/01_read_chain_rest"
    path = root / f"{call}.json"
    kept = path.read_text()
    last = root / "documents" / "06_refuse_duplicate_mcp.json"
    request = {k: v for k, v in json.loads(last.read_text()).items()}
    for key in ("recorded_from", "status", "body"):
        del request[key]
    complete = last.read_text()
    last.write_text(json.dumps(request))
    made = record("documents", old, root)
    assert file_text(made[call]) == kept
    assert file_text(made["documents/06_refuse_duplicate_mcp"]) == complete

    path.write_text(kept.replace('"is_linear": true', '"is_linear": false'))
    with pytest.raises(NotRecorded, match="/is_linear: value changed"):
        record("documents", old, root)


def test_lost_recording_stops_the_recorder(old: Checkout, tmp_path: Path) -> None:
    """Otherwise recording again would quietly take the call off the list."""
    root = tmp_path / "recordings"
    shutil.copytree(RECORDINGS, root)
    last = max((root / "documents").iterdir())
    last.unlink()
    with pytest.raises(NotRecorded, match=f"documents/{last.stem}: is listed but has no file"):
        record("documents", old, root)


def test_nothing_is_written_after_a_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise NotRecorded("planted")

    monkeypatch.setattr(record_module, "record", refuse)
    monkeypatch.setattr("sys.argv", ["record", "documents", "--out", str(tmp_path / "out")])
    with pytest.raises(NotRecorded):
        record_module.main()
    assert not (tmp_path / "out").exists()


def test_server_runs_the_given_checkout(old: Checkout) -> None:
    with running_server(old) as server:
        assert server.checkout.root == old.root
        assert not old.root.is_relative_to(CHECKOUT)
    # This checkout's code, started as if it were version 3, is refused.
    with pytest.raises(ServerFault, match=r"the server runs .*, not "):
        with running_server(replace(old, stamp={**old.stamp, "PYTHONPATH": str(CHECKOUT)})):
            raise AssertionError("the server must not start")

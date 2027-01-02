"""Recording from version 3: repeatable, and never of the wrong thing."""

from __future__ import annotations

import contextlib
import json
import shutil
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests.replay import record as record_module
from tests.replay import replay as replay_module
from tests.replay.comparison import Answer
from tests.replay.planted import INVENTED, OWN_CALLS, invented_names
from tests.replay.record import NotRecorded, record, write
from tests.replay.replay import RECORDINGS, Played, read_sequence, sequences
from tests.replay.server import (
    CHECKOUT,
    VERSION_3,
    Build,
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


@pytest.fixture(scope="module")
def own_old(old: Checkout, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The sequence ``own``, recorded from version 3. Only read it."""
    root = tmp_path_factory.mktemp("own-old")
    write(OWN_CALLS, root)
    write(record("own", old, root), root)
    return root


def test_recorded_answer_is_not_overwritten(old: Checkout, own_old: Path, tmp_path: Path) -> None:
    """A recorded answer is compared and kept; a changed one stops the recording."""
    shutil.copytree(own_old / "own", tmp_path / "own")
    whole = read_sequence("own", tmp_path)
    call = "own/01_read_chain_rest"
    # One answer is missing, in the middle; recording fills it in as it was.
    missing = "own/05_refuse_mcp"
    write({missing: OWN_CALLS[missing]}, tmp_path)
    assert "status" not in read_sequence("own", tmp_path)[missing]
    assert record("own", old, tmp_path) == whole

    changed = {**whole[call], "body": {**whole[call]["body"], "is_linear": False}}
    write({call: changed}, tmp_path)
    with pytest.raises(NotRecorded, match="/is_linear: value changed"):
        record("own", old, tmp_path)


def test_lost_recording_stops_the_recorder(
    old: Checkout, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Otherwise recording again would quietly take the call off the list."""
    listed = tmp_path / "recorded_calls.txt"
    listed.write_text("".join(f"{call}\n" for call in INVENTED))
    monkeypatch.setattr(replay_module, "CALL_LIST", listed)
    *kept, lost = INVENTED
    write({call: INVENTED[call] for call in kept}, tmp_path / "recordings")
    with pytest.raises(NotRecorded, match=f"{lost}: is listed but has no file"):
        record("invented", old, tmp_path / "recordings")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda full: {"rows": [1, 2], "size": len(full)}, "/size: value changed"),
        (lambda full: {"rows": [2, 1] if "dirty" in full else [1, 2]}, "/rows: list order changed"),
        (lambda full: {"rows": [1, 2], "build": full}, None),
    ],
    ids=["a size that counts the build number", "no fixed order", "only the build number"],
)
def test_answer_that_does_not_come_again_is_not_written(
    change: Callable[[str], Any], message: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When played again, every answer holds a longer build number."""
    short = Checkout(
        Path("/x"), Build("3.20.0+abcdef0", "3.20.0"), {"SAGE_BUILD_IDENTITY": "abcdef0"}
    )
    started: list[Checkout] = []

    @contextlib.contextmanager
    def server(checkout: Checkout, *args: Any, **kwargs: Any) -> Iterator[Checkout]:
        assert checkout.build.full == f"3.20.0+{checkout.stamp['SAGE_BUILD_IDENTITY']}"
        started.append(checkout)
        yield checkout

    def play(running: Checkout, recordings: Any, *args: Any) -> Iterator[Played]:
        for call in recordings:
            names = invented_names()
            names.bind("build", "full", running.build.full)
            yield Played(call, Answer(200, change(running.build.full)), names)

    for module in (record_module, replay_module):
        monkeypatch.setattr(module, "running_server", server)
        monkeypatch.setattr(module, "play", play)
    call = _call(OK, {"method": "GET", "path": "/x"}, "anything")
    names = invented_names()
    names.bind("build", "full", short.build.full)
    made = {"s/01_x": {**call, "status": 200, "body": names.render(change(short.build.full))}}
    if message is None:
        record_module.confirm("s", made, short)
    else:
        with pytest.raises(NotRecorded, match=message):
            record_module.confirm("s", made, short)
    longer = len(short.build.full) + len("-dirty")
    assert [len(c.build.full) for c in started] == [longer] * record_module.PLAYINGS


def test_command_confirms_before_it_writes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise NotRecorded("planted")

    monkeypatch.setattr(record_module, "record", lambda *a, **k: dict(INVENTED))
    monkeypatch.setattr(record_module, "confirm", refuse)
    monkeypatch.setattr(record_module, "version_3", contextlib.nullcontext)
    monkeypatch.setattr("sys.argv", ["record", "invented", "--out", str(tmp_path / "out")])
    with pytest.raises(NotRecorded):
        record_module.main()
    assert not (tmp_path / "out").exists()


def test_nothing_is_written_after_a_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise NotRecorded("planted")

    monkeypatch.setattr(record_module, "record", refuse)
    monkeypatch.setattr("sys.argv", ["record", "invented", "--out", str(tmp_path / "out")])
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

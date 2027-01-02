"""The list of accepted differences: strict, cited and used."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from tests.replay.comparison import (
    Answer,
    Finding,
    apply_differences,
    compare,
    difference_faults,
    read_differences,
)
from tests.replay.planted import invented_names, invented_play
from tests.replay.replay import DIFFERENCES, check, read_all, read_sequence

CALL = "documents/01_read_chain_rest"
RECORDED = {CALL: {"body": {"expires_at": "<time new upload 1>Z"}}}


def entry(**changes: Any) -> dict[str, Any]:
    """A valid entry, with changes; a change to ``None`` in ``required_by`` keys is kept."""
    cited = {"source": "SAGE v4 Contract", "section": "4", "text": "The field is removed."}
    cited |= changes.pop("cited", {})
    return {
        "call": CALL,
        "at": "/is_linear",
        "becomes": {"absent": True},
        "required_by": cited,
    } | changes


def faults(*entries: Any) -> list[str]:
    return difference_faults({"differences": list(entries)}, RECORDED)


MISSING = Finding("/is_linear", "field missing", True, call=CALL)
CHANGED = Finding("/is_linear", "value changed", True, False, call=CALL, value=False)


def test_listed_difference_is_accepted() -> None:
    assert faults(entry()) == []
    assert faults(entry(cited={"source": "CAS-ADR-042"})) == []
    assert apply_differences([entry()], [MISSING], invented_names()) == []
    assert apply_differences([entry(becomes={"value": False})], [CHANGED], invented_names()) == []


@pytest.mark.parametrize("value", [True, 0, None, "false"])
def test_wrong_new_value_is_not_excused(value: Any) -> None:
    left = apply_differences([entry(becomes={"value": value})], [CHANGED], invented_names())
    assert [f.message for f in left] == ["value changed", "listed difference was not found"]


def test_entry_excuses_its_own_path_and_call_only() -> None:
    for other in (
        Finding("/is_linear/0", "field missing", True, call=CALL),
        Finding("/is_linear", "field missing", True, call="documents/02_read_chain_mcp"),
        CHANGED,
    ):
        assert other in apply_differences([entry()], [other], invented_names())


def test_unused_entry_fails() -> None:
    [left] = apply_differences([entry()], [], invented_names())
    assert (left.call, left.path) == (CALL, "/is_linear")
    assert left.message == "listed difference was not found"


@pytest.mark.parametrize(
    ("bad", "fault"),
    [
        pytest.param(entry(call="documents/*"), "wildcard", id="wildcard call"),
        pytest.param(entry(at="/results/*/id"), "wildcard", id="wildcard path"),
        pytest.param(entry(at="is_linear"), "at is neither", id="not a path"),
        pytest.param(
            {k: v for k, v in entry().items() if k != "becomes"},
            "exactly the keys",
            id="no becomes",
        ),
        pytest.param(entry(becomes={}), "becomes is neither", id="empty becomes"),
        pytest.param(entry(becomes={"absent": False}), "becomes is neither", id="absent false"),
        pytest.param(entry(becomes={"absent": 1}), "becomes is neither", id="absent not true"),
        pytest.param(
            entry(becomes={"absent": True, "value": 1}), "becomes is neither", id="two becomes"
        ),
        pytest.param(entry(becomes={"value": "<time>Z"}), "more than one", id="any time"),
        pytest.param(entry(becomes={"value": {"a": ["<hash>"]}}), "more than one", id="any hash"),
        pytest.param(entry(becomes={"value": {"<edge>": 1}}), "more than one", id="any link"),
        pytest.param(entry(becomes={"value": "<integer>"}), "more than one", id="any number"),
        pytest.param(
            entry(becomes={"value": "<time new upload 2>Z"}), "more than one", id="new time"
        ),
        pytest.param(entry(note="x"), "exactly the keys", id="unknown key"),
        pytest.param(entry(required_by=None), "required_by has", id="no citation"),
        pytest.param(entry(cited={"note": "x"}), "required_by has", id="unknown citation key"),
        pytest.param(entry(cited={"source": ""}), "source is not", id="no source"),
        pytest.param(entry(cited={"source": "a letter"}), "source is not", id="unknown source"),
        pytest.param(entry(cited={"section": " "}), "no section", id="no section"),
        pytest.param(entry(cited={"text": None}), "no text", id="no text"),
        pytest.param(entry(cited={"text": "word " * 50}), "text is longer", id="long text"),
        pytest.param(entry(cited={"text": "See 0a1b2c3d_x."}), "text holds", id="document id"),
        pytest.param(entry(cited={"text": "See T-" + "0001."}), "text holds", id="ticket id"),
        pytest.param(entry(cited={"text": "At https://x.org"}), "text holds", id="web address"),
        pytest.param(entry(cited={"text": "Ask a@x.org"}), "text holds", id="person"),
        pytest.param(entry(call="documents/99_x"), "no such call", id="unknown call"),
        pytest.param("x", "exactly the keys", id="not an entry"),
    ],
)
def test_bad_entry_fails(bad: Any, fault: str) -> None:
    found = faults(bad)
    assert len(found) == 1 and fault in found[0]


def test_entry_excuses_exactly_one_time() -> None:
    """The time its placeholder stands for, and no other, whether it was stored or not."""
    names = invented_names()
    stored, later = "2001-01-01T00:20:00.5", "2001-01-01T00:30:00.5"
    names.bind("time", "opening3.updated_at", stored)
    named = entry(at="/changed_at", becomes={"value": "<time opening3.updated_at>Z"})
    moved = entry(at="/expires_at", becomes={"value": "<time new upload 1>Z"})
    assert faults(named, moved) == []

    def left(one: dict[str, Any], text: str, known: Any = None) -> list[str]:
        found = compare({}, {one["at"][1:]: text}, names)
        found = [replace(f, call=CALL) for f in found]
        return [f.message for f in apply_differences([one], found, known or names.copy())]

    refused = ["field added", "listed difference was not found"]
    assert left(named, f"{stored}Z") == []
    for wrong in (later, "2001-01-01T00:20:00", "1999-01-01T00:00:00.5", "2099-01-01T00:00:00.5"):
        assert left(named, f"{wrong}Z") == refused
    # A value version 3 showed in another place, here as the expiry of an upload.
    names.bind("time", "new upload 1", later)
    assert left(moved, f"{later}Z") == []
    assert left(moved, f"{stored}Z") == refused
    assert left(moved, "2099-01-01T00:00:00.5Z") == refused
    # Where the other place is gone, the first use settles which value it is.
    fresh = invented_names()
    assert left(moved, "2099-01-01T00:00:00.5Z", fresh) == refused
    assert left(moved, f"{later}Z", fresh) == []
    assert fresh.by_name["<time new upload 1>"] == later


def test_listed_difference_is_used_in_a_replay() -> None:
    recordings = read_sequence("documents")
    played = invented_play(recordings)
    body = json.loads(json.dumps(played[0].answer.body))  # type: ignore[union-attr]
    del body["is_linear"]
    played[0] = replace(played[0], answer=Answer(200, body))
    assert [f.path for f in check(recordings, played)] == ["/is_linear"]
    assert check(recordings, played, [entry()]) == []
    unused = check(recordings, invented_play(recordings), [entry()])
    assert [f.message for f in unused] == ["listed difference was not found"]


def test_repeated_entry_fails() -> None:
    assert faults(entry(), entry(becomes={"value": 1})) == ["entry 1: repeated"]


@pytest.mark.parametrize("data", [None, [], {}, {"differences": None}, {"differences": [], "x": 1}])
def test_file_of_another_shape_fails(data: Any) -> None:
    assert difference_faults(data, RECORDED) != []


def test_committed_file_is_valid() -> None:
    read_differences(DIFFERENCES, read_all())

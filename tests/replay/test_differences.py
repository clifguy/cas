"""The list of accepted differences: strict, cited and used."""

from __future__ import annotations

from typing import Any

import pytest

from tests.replay.comparison import Finding, apply_differences, difference_faults, read_differences
from tests.replay.replay import DIFFERENCES, read_all

CALL = "documents/01_read_chain_rest"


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
    return difference_faults({"differences": list(entries)}, [CALL])


MISSING = Finding("/is_linear", "field missing", True, call=CALL)
CHANGED = Finding("/is_linear", "value changed", True, False, call=CALL)


def test_listed_difference_is_accepted() -> None:
    assert faults(entry()) == []
    assert faults(entry(cited={"source": "CAS-ADR-042"})) == []
    assert apply_differences([entry()], [MISSING]) == []
    assert apply_differences([entry(becomes={"value": False})], [CHANGED]) == []


@pytest.mark.parametrize("value", [True, 0, None, "false"])
def test_wrong_new_value_is_not_excused(value: Any) -> None:
    left = apply_differences([entry(becomes={"value": value})], [CHANGED])
    assert [f.message for f in left] == ["value changed", "listed difference was not found"]


def test_entry_excuses_its_own_path_and_call_only() -> None:
    for other in (
        Finding("/is_linear/0", "field missing", True, call=CALL),
        Finding("/is_linear", "field missing", True, call="documents/02_read_chain_mcp"),
        CHANGED,
    ):
        assert other in apply_differences([entry()], [other])


def test_unused_entry_fails() -> None:
    [left] = apply_differences([entry()], [])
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


def test_repeated_entry_fails() -> None:
    assert faults(entry(), entry(becomes={"value": 1})) == ["entry 1: repeated"]


@pytest.mark.parametrize("data", [None, [], {}, {"differences": None}, {"differences": [], "x": 1}])
def test_file_of_another_shape_fails(data: Any) -> None:
    assert difference_faults(data, [CALL]) != []


def test_committed_file_is_valid() -> None:
    read_differences(DIFFERENCES, read_all())

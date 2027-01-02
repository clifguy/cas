"""The comparison itself: every planted fault is named, and nothing else is."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest

from tests.replay.comparison import (
    RULES,
    Answer,
    Finding,
    Names,
    UnreadableAnswer,
    compare,
    compare_answer,
    outcome,
    read_rules,
    rule_faults,
)
from tests.replay.planted import STARTED, invented_names, invented_play
from tests.replay.replay import Played, check, read_all, read_sequence

CHAIN_REST = "documents/01_read_chain_rest"
CHAIN_MCP = "documents/02_read_chain_mcp"
STORE_REST = "documents/03_store_version_rest"
REFUSED_REST = "documents/05_refuse_duplicate_rest"
REFUSED_MCP = "documents/06_refuse_duplicate_mcp"


def planted(call: str, change: Callable[[Any], Any]) -> list[tuple[str, str, str]]:
    """Damage one answer of the recorded sequence, and return what the check reports."""
    recordings = read_sequence("documents")
    played: list[Played] = []
    for one in invented_play(recordings):
        assert one.answer is not None
        if one.call == call:
            body = copy.deepcopy(one.answer.body)
            status = change(body)
            one = replace(one, answer=Answer(one.answer.status if status is None else status, body))
        played.append(one)
    return [(f.call, f.path, f.message) for f in check(recordings, played)]


def _swap_ids(body: Any) -> None:
    first, last = body["chain"][0], body["chain"][2]
    first["id"], last["id"] = last["id"], first["id"]


def _drop(key: str) -> Callable[[Any], None]:
    return lambda body: body.pop(key) and None


def _put(key: str, value: Any) -> Callable[[Any], None]:
    return lambda body: body.update({key: value})


def _null_scope(body: Any) -> None:
    body["document"]["authority_scope"] = None


@pytest.mark.parametrize(
    ("call", "change", "expected"),
    [
        pytest.param(
            call,
            _swap_ids,
            [("/chain/0/id", "id differs"), ("/chain/2/id", "id differs")],
            id=f"two ids swapped {surface}",
        )
        for call, surface in ((CHAIN_REST, "REST"), (CHAIN_MCP, "MCP"))
    ]
    + [
        pytest.param(
            CHAIN_REST, _drop("is_linear"), [("/is_linear", "field missing")], id="field missing"
        ),
        pytest.param(CHAIN_MCP, _put("extra", 1), [("/extra", "field added")], id="field added"),
        pytest.param(
            STORE_REST,
            _null_scope,
            [("/document/authority_scope", "null where the recording has no field")],
            id="null where a field was absent",
        ),
        pytest.param(STORE_REST, lambda b: 200, [("status", "status changed")], id="status REST"),
        pytest.param(
            REFUSED_MCP, lambda b: "error", [("status", "status changed")], id="status MCP"
        ),
        pytest.param(
            REFUSED_REST,
            _put("code", "duplicate"),
            [("/code", "error code changed")],
            id="code REST",
        ),
        pytest.param(
            REFUSED_MCP,
            _put("error", "duplicate"),
            [("/error", "error code changed")],
            id="code MCP",
        ),
        pytest.param(
            CHAIN_REST,
            lambda b: b["chain"].reverse(),
            [("/chain", "list order changed")],
            id="order",
        ),
        pytest.param(
            CHAIN_REST,
            lambda b: b["chain"].append(b["chain"][0]),
            [("/chain/3", "item added")],
            id="item added",
        ),
        pytest.param(
            CHAIN_REST,
            lambda b: b["chain"].pop() and None,
            [("/chain/2", "item missing")],
            id="item missing",
        ),
    ],
)
def test_planted_fault_is_named(
    call: str, change: Callable[[Any], Any], expected: list[tuple[str, str]]
) -> None:
    assert planted(call, change) == [(call, path, message) for path, message in expected]


def test_call_that_was_not_replayed_is_named() -> None:
    recordings = read_sequence("documents")
    played = [p for p in invented_play(recordings) if p.call != CHAIN_MCP]
    assert [(f.call, f.message) for f in check(recordings, played)] == [(CHAIN_MCP, "not replayed")]
    assert len(check(recordings, [])) == len(recordings) >= 6


def test_call_without_a_recording_or_sent_twice_is_named() -> None:
    recordings = read_sequence("documents")
    played = invented_play(recordings)
    extra = replace(played[0], call="documents/99_other")
    found = check(recordings, [*played, extra, played[0]])
    assert [(f.call, f.message) for f in found] == [
        ("documents/99_other", "has no recording"),
        (CHAIN_REST, "replayed twice"),
    ]


def test_undamaged_answers_match() -> None:
    for name in {call.partition("/")[0] for call in read_all()}:
        recordings = read_sequence(name)
        assert check(recordings, invented_play(recordings)) == []


def test_finding_names_call_path_and_both_values() -> None:
    finding = Finding("/a", "value changed", 1, 2, call="documents/01_x")
    assert str(finding) == "documents/01_x /a: value changed (recorded 1, found 2)"


@pytest.mark.parametrize(
    ("recorded", "found"),
    [(1, True), (1, "1"), (1, 1.0), (True, 1), (0, False), (None, ""), ("", None)],
)
def test_type_change_is_reported(recorded: Any, found: Any) -> None:
    assert [f.message for f in compare({"a": recorded}, {"a": found}, invented_names())] == [
        "value changed"
    ]


def test_utc_spelling_is_compared() -> None:
    names = invented_names()
    names.bind("time", "x", "2001-01-01T00:00:00.5")
    assert compare("<time x>Z", "2001-01-01T00:00:00.5Z", names) == []
    assert compare("<time x>Z", "2001-01-01T00:00:00.5+00:00", names) != []


def test_one_value_cannot_stand_for_two_placeholders() -> None:
    a, b = "0a1b2c3d_x", "0a1b2c3e_x"
    recorded = ["<document new 1>_x", "<document new 2>_x", "<document new 1>_x"]
    assert compare(recorded, [a, b, a], invented_names()) == []
    assert compare(recorded, [a, a, a], invented_names()) != []
    assert compare(recorded, [a, b, b], invented_names()) != []
    both = "<document new 1>_x <document new 2>_x"
    assert compare(both, f"{a} {b}", invented_names()) == []
    assert compare(both, f"{a} {a}", invented_names()) != []


def test_known_placeholder_is_not_bound_by_an_answer() -> None:
    """A stored value that the run never stored cannot be supplied by the answer."""
    found = compare("<document opening3>_x", "0a1b2c3d_x", invented_names())
    assert [f.message for f in found] == ["document is not the stored one"]


def test_named_value_cannot_appear_as_a_new_one() -> None:
    names = invented_names()
    names.bind("document", "opening1", "0a1b2c3d")
    assert compare("<document new 1>_x", "0a1b2c3d_x", names) != []


@pytest.mark.parametrize(
    ("field", "ahead", "message"),
    [
        ("created_at", timedelta(hours=-1), "time is outside the run"),
        ("created_at", timedelta(minutes=30), None),
        ("created_at", timedelta(hours=2), "time is outside the run"),
        ("expires_at", timedelta(hours=2), None),
        ("expires_at", timedelta(hours=26), "time is outside the run"),
    ],
)
def test_time_never_stored_must_fall_within_the_run(
    field: str, ahead: timedelta, message: str | None
) -> None:
    text = (STARTED + ahead).isoformat()
    found = compare({field: "<time new 1>+00:00"}, {field: text}, invented_names())
    assert [f.message for f in found] == ([] if message is None else [message])


def test_placeholder_in_a_key_matches() -> None:
    names = invented_names()
    recorded = {"<hash new 1>": {"a": 1}, "<hash new 2>": {"a": 2}}
    answer = {"b" * 64: {"a": 2}, "a" * 64: {"a": 1}}
    assert compare(recorded, answer, names) == []
    assert names.by_value["a" * 64] == "<hash new 1>"
    assert len(compare(recorded, {"a" * 64: {"a": 1}, "b" * 64: {"a": 3}}, invented_names())) == 2
    assert len(compare(recorded, {**answer, "c" * 64: {"a": 1}}, invented_names())) == 1


def test_unlisted_kind_is_compared_exactly() -> None:
    for first, second in (
        ("2001-02-03", "2001-02-04"),
        ("0a1b2c3d", "0a1b2c3e"),
        ("a" * 40, "b" * 40),
        ("3.20.0", "3.20.1"),
        ("00000000-0000-0000-0000-000000000000", "11111111-2222-3333-4444-555555555555"),
    ):
        names = invented_names()
        assert names.copy().render(first, mint=True) == first
        assert compare(first, second, names) != []


@pytest.mark.parametrize("kind", [k for k, rule in RULES.kinds.items() if rule["patterns"]])
def test_each_kind_matches_its_example_only(kind: str) -> None:
    rule = RULES.kinds[kind]
    assert f"<{kind}>" in invented_names().render(rule["example"])
    assert invented_names().render(rule["near_miss"]) == rule["near_miss"]


def test_transfer_id_must_have_its_form() -> None:
    """Its field says what it is, but not every text in that field is one."""
    names = invented_names()
    for wrong in ("x", "AbCdEfGhIjKl", "AbCdEfGhIj!", ""):
        found = compare({"transfer_id": "<token new 1>"}, {"transfer_id": wrong}, names)
        assert [f.message for f in found] == ["value changed"]
    good = {"transfer_id": "AbCdEfGhIjK"}
    assert compare({"transfer_id": "<token new 1>"}, good, names) == []


def test_headers_are_compared() -> None:
    recording = _recording({}) | {"headers": {"retry-after": "5"}}
    for headers, expected in (
        ({"retry-after": "5"}, []),
        ({"retry-after": "6"}, [("headers/retry-after", "value changed")]),
        ({}, [("headers/retry-after", "field missing")]),
        ({"retry-after": "5", "x-new": "1"}, [("headers/x-new", "field added")]),
    ):
        found = compare_answer(recording, Answer(200, {}, headers), invented_names())
        assert [(f.path, f.message) for f in found] == expected


def test_build_inside_a_longer_number_is_not_replaced() -> None:
    names = invented_names()
    names.bind("build", "release", "3.20.1")
    assert names.render("v 3.20.1, 3.20.10 and 13.20.1") == "v <build release>, 3.20.10 and 13.20.1"


def test_host_and_user_are_replaced_in_their_own_field_only() -> None:
    names = invented_names()
    names.bind_field("host", "database host", "localhost")
    names.bind_field("user", "database user", "localhost")
    answer = {"host": "localhost", "user": "localhost", "name": "localhost"}
    recorded = names.render(answer)
    assert recorded == {
        "host": "<place database host>",
        "user": "<place database user>",
        "name": "localhost",
    }
    assert compare(recorded, answer, names) == []
    assert compare(recorded, {**answer, "host": "elsewhere"}, names) != []


def test_answer_holding_placeholder_text_is_refused() -> None:
    for text in ("see <document opening3>", "<integer>"):
        with pytest.raises(UnreadableAnswer):
            invented_names().render({"a": text}, mint=True)


def test_unfillable_request_is_an_error() -> None:
    with pytest.raises(ValueError, match="nothing in this run is called <document nobody>"):
        invented_names().fill({"id": "<document nobody>_x"})


# --- varying numbers and unordered lists ------------------------------------------


def _rules(**lists: list[dict[str, str]]) -> Any:
    data = {
        "kinds": dict(RULES.kinds),
        "future_times": [],
        "ignored_headers": [],
        "varying_numbers": [],
        "unordered": [],
    }
    return read_rules(data | lists)


def _recording(body: Any) -> dict[str, Any]:
    return {"operation": "stats", "status": 200, "body": body}


def _entry(path: str) -> dict[str, str]:
    return {"operation": "stats", "path": path, "reason": "it varies"}


@pytest.mark.parametrize(
    ("value", "passes"),
    [(5, True), (0, True), (-1, False), ("5", False), (1.5, False), (True, False), (None, False)],
)
def test_varying_number(value: Any, passes: bool) -> None:
    found = compare({"size": "<integer>"}, {"size": value}, invented_names())
    assert (found == []) is passes
    if not passes:
        assert found[0].message == "varying number has the wrong type or is negative"


def test_varying_number_must_be_present() -> None:
    found = compare({"size": "<integer>"}, {}, invented_names())
    assert [f.message for f in found] == ["field missing"]


def test_varying_number_list_and_recordings_agree() -> None:
    used = [_recording({"size": "<integer>", "rows": [{"n": "<number>"}]})]
    both = _rules(varying_numbers=[_entry("/size"), _entry("/rows/0/n")])
    assert rule_faults(both, used) == []
    one = _rules(varying_numbers=[_entry("/size"), _entry("/gone")])
    assert rule_faults(one, used) == [
        "varying number not used: stats /gone",
        "varying number not listed: stats /rows/0/n",
    ]


def test_committed_lists_are_used() -> None:
    assert rule_faults(RULES, read_all().values()) == []


def test_unordered_list_needs_an_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    recording, answer = _recording({"rows": [1, 2, 3]}), Answer(200, {"rows": [3, 1, 2]})
    found = compare_answer(recording, answer, invented_names())
    assert [f.message for f in found] == ["list order changed"]
    monkeypatch.setattr(
        "tests.replay.comparison.RULES", _rules(unordered=[_entry("/rows")]), raising=True
    )
    assert compare_answer(recording, answer, invented_names()) == []
    wrong = Answer(200, {"rows": [3, 1, 4]})
    assert compare_answer(recording, wrong, invented_names()) != []


def test_unused_unordered_entry_fails() -> None:
    rules = _rules(unordered=[_entry("/rows")])
    assert rule_faults(rules, [_recording({"rows": []})]) == []
    assert rule_faults(rules, [_recording({"row": []})]) == ["unordered list not used: stats /rows"]


@pytest.mark.parametrize("change", [{"reason": ""}, {"path": "/rows/*"}, {"note": "x"}])
def test_bad_list_entry_is_refused(change: dict[str, str]) -> None:
    for name in ("varying_numbers", "unordered"):
        with pytest.raises(ValueError, match=name):
            _rules(**{name: [_entry("/rows") | change]})


# --- outcomes ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("surface", "status", "body", "expected"),
    [
        ("rest", 409, {"code": "duplicate_content"}, {"refused": "duplicate_content"}),
        ("rest", 500, {"content_type": "text/plain", "text": "Oh"}, {"refused": "Oh"}),
        ("rest", 302, None, {"refused": "no code"}),
        ("mcp", "ok", {"error": "gone", "message": "m"}, {"refused": "gone"}),
        ("mcp", "ok", {"code": "gone", "message": "m"}, {"refused": "gone"}),
        ("mcp", "error", {"text": "Unknown tool: x"}, {"refused": "Unknown tool: x"}),
        (
            "rest",
            200,
            {"results": [{"error": None}, {"error": {"code": "gone"}}]},
            {"succeeded": True, "item_errors": {"/results/1/error": "gone"}},
        ),
        (
            "rest",
            200,
            {"content_type": "text/event-stream", "events": [{"errors": [{"code": "bad"}]}]},
            {"succeeded": True, "item_errors": {"/events/0/errors/0": "bad"}},
        ),
        (
            "mcp",
            "ok",
            {"error": "partly"},
            {"succeeded": True, "item_errors": {"/error": "partly"}},
        ),
        ("rest", 200, {"pipeline_error": "failed"}, {"succeeded": True}),
        ("mcp", "ok", {"chain": []}, {"succeeded": True}),
    ],
    ids=[
        "REST refusal",
        "REST crash",
        "REST redirect",
        "MCP refusal marked ok",
        "MCP refusal with code",
        "unknown tool",
        "failed item",
        "failed file in a stream",
        "MCP error without a message",
        "state of a document",
        "success",
    ],
)
def test_outcome_is_read(surface: str, status: Any, body: Any, expected: dict[str, Any]) -> None:
    assert outcome(surface, Answer(status, body)) == expected


def test_message_never_holds_a_value_of_the_run() -> None:
    recordings = {"s/01_x": _recording({"id": "<document new 1>_a"})}
    answer = Answer(200, {"id": "0a1b2c3d_b", "x": "0a1b2c3e_c"})
    names: Names = invented_names()
    shown = json.dumps([str(f) for f in check(recordings, [Played("s/01_x", answer, names)])])
    assert "<document>_b" in shown and "0a1b2c3" not in shown

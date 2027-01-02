"""The vocabulary table agrees with the published contract and with the v4 fixtures.

``docs/fs/vocabulary.yaml`` lists the names v4 renames, moves or removes, and most
of its new ones, with a state for each place a v3 name is published. These tests
hold it to three things:

- the two API specifications and the MCP catalog, which show what is published
- the rename list in ``tests/fixtures/v4_contract/renames.md``, pair by pair
- the ingest schema and the examples beside that list, whose new names need a row

The planted faults use names and states of their own where they can, so they keep
working as states in the table change.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from sage._tool_naming import TOOL_ALIASES
from tests.helpers import vocabulary
from tests.helpers.spec_loading import load_yaml
from tests.helpers.vocabulary import (
    READ,
    REFUSAL,
    ROOT,
    SEND,
    Rename,
    entries,
    last_name,
    load_table,
    problems,
    published,
    rename_pairs,
    resolve,
)

FIXTURES = ROOT / "tests/fixtures/v4_contract"
DOCUMENT_TYPES = ROOT / "docs/fs/sage/document_types.schema.json"

Table = dict[str, Any]


@pytest.fixture
def table() -> Table:
    """A fresh copy of the committed table, safe to plant a fault in."""
    return load_table()


def _check(table: Table) -> list[str]:
    return problems(table, *published())


# ---------------------------------------------------------------------------
# The table and what is published
# ---------------------------------------------------------------------------


def test_table_has_no_problems(table: Table) -> None:
    """The check has nothing to report. The helper's docstring says what it cannot show."""
    assert _check(table) == []


def test_table_refuses_a_repeated_key(tmp_path: Path) -> None:
    """A location given two states is an error, not silently the last of them."""
    path = tmp_path / "table.yaml"
    path.write_text('at:\n  "core:A.x": pending\n  "core:A.y": done\n', encoding="utf-8")
    assert load_table(path) == {"at": {"core:A.x": "pending", "core:A.y": "done"}}

    path.write_text('at:\n  "core:A.x": pending\n  "core:A.x": done\n', encoding="utf-8")
    with pytest.raises(yaml.constructor.ConstructorError, match="repeated key 'core:A.x'"):
        load_table(path)


def _plant(location: str, state: Any) -> Callable[[Table], None]:
    """Add a name removed from one schema or tool, pending on any other surface with it."""
    surface, place = location.split(":", 1)
    others = {f"{other}:{place}" for other in vocabulary.SURFACES if other != surface}
    at = {location: state} | dict.fromkeys(sorted(others & published().names), "pending")
    return lambda table: table["removed"].append({"names": [last_name(location)], "at": at})


def _plant_nouns(*nouns: Table) -> Callable[[Table], None]:
    return lambda table: table["nouns"].extend(nouns)


def _retires(name: str, place: str) -> Table:
    return {
        "name": name,
        "means": f"The meaning of {name}.",
        "retire": [{"name": "planted", "at": {place: "done"}}],
    }


_TEST = "tests/test_vocabulary.py::test_table_has_no_problems"

#: Each published in v3 and v4 alike, one for each part of the three files.
_STILL_PUBLISHED = {
    "core": "core:Document.title",
    "app": "app:LoginChallengeResponse.authorization_url",
    "mcp-argument": "mcp:traverse.direction",
    "mcp-refusal": "mcp:VaultNotFoundErrorDetail.vault_id",
}

_FAULTS: list[Any] = [
    *(
        pytest.param(
            _plant(place, state),
            f"{place}: is marked {state} but is still published",
            id=f"{state}-{part}",
        )
        for state in ("done", "removed")
        for part, place in _STILL_PUBLISHED.items()
    ),
    pytest.param(
        _plant("core:Document.title", None),
        "core:Document.title: has state None, not one of pending, done, removed",
        id="no-state",
    ),
    pytest.param(
        _plant("core:Document.title", "renamed"),
        "core:Document.title: has state 'renamed', not one of pending, done, removed",
        id="unknown-state",
    ),
    pytest.param(
        lambda table: table["removed"].append({"names": ["title"], "at": ["core:Document.title"]}),
        "core:Document.title: has state None, not one of pending, done, removed",
        id="locations-without-states",
    ),
    pytest.param(
        lambda table: table["removed"].append({"name": "planted"}),
        "removed: planted: has no location and so no state",
        id="no-location",
    ),
    pytest.param(
        _plant_nouns({"name": "v4", "means": "Planted.", "retire": [{"name": "planted"}]}),
        "nouns: planted: has no location and so no state",
        id="no-location-under-a-noun",
    ),
    pytest.param(
        lambda table: table["moves"].append({"name": "planted", "to": "files[].planted"}),
        "moves: planted: has no location and so no state",
        id="no-location-and-no-noun",
    ),
    pytest.param(
        _plant("core:Planted.field", "pending"),
        "core:Planted.field: is pending but is not published, and is not marked unpublished",
        id="pending-not-published",
    ),
    pytest.param(
        _plant("core:Document.title", {"state": "pending", "unpublished": _TEST}),
        "core:Document.title: is marked unpublished but is published",
        id="marked-unpublished-but-published",
    ),
    pytest.param(
        _plant("mcp:traverse>key", {"state": "pending", "unpublished": f"{_TEST}_at_all"}),
        f"mcp:traverse>key: names a test that does not exist: {_TEST}_at_all",
        id="no-such-test",
    ),
    pytest.param(
        _plant_nouns(
            {"name": "planted_a", "means": "One planted meaning."},
            {"name": "planted_b", "means": "one  planted\nmeaning."},
        ),
        "planted_b: has the same meaning as planted_a",
        id="two-names-by-meaning",
    ),
    pytest.param(
        _plant_nouns(
            _retires("planted_a", "core:Gone.planted"), _retires("planted_b", "app:Gone.planted")
        ),
        "app:Gone.planted: planted becomes both planted_a and planted_b",
        id="two-names-by-location",
    ),
    pytest.param(
        lambda table: table["removed"].extend(
            {"name": "planted", "at": {"core:Gone.planted": state}} for state in ("done", "removed")
        ),
        "core:Gone.planted: is listed twice for planted",
        id="listed-twice",
    ),
]


@pytest.mark.parametrize(("plant", "expected"), _FAULTS)
def test_check_refuses(table: Table, plant: Callable[[Table], None], expected: str) -> None:
    """One planted fault gives exactly the one message that names it."""
    assert _check(table) == []
    plant(table)
    assert _check(table) == [expected]


@pytest.mark.parametrize(
    "location",
    [
        "core:Document.title",  # a specification property
        "core:delete_edge?edge_id",  # a parameter
        "core:/sage_vaults/{vault_id}/documents",  # a path
        "core:delete_edge",  # an operation
        "mcp:update_metadata.items.document_id",  # an argument inside a list
        "mcp:delete_edge",  # a tool
        "mcp:VaultNotFoundError",  # a refusal
    ],
)
def test_every_form_of_location_is_indexed(location: str) -> None:
    """The index shows each form of location that the table's header describes."""
    assert location in published().names


def test_references_in_tool_arguments_are_followed() -> None:
    """An argument is indexed where a caller writes it, also when its schema is shared."""
    node = {"properties": {"old": {"enum": ["a"]}, "children": {"$ref": "#/$defs/Node"}}}
    arguments = {"properties": {"items": {"$ref": "#/$defs/Node"}}, "$defs": {"Node": node}}
    errors = {"org.sage/errorSchema": {"$defs": {}}}
    tool = {"name": "planted", "inputSchema": arguments, "_meta": errors}
    index = vocabulary._Index()
    index.add_catalog({"surfaces": {"sage": [tool]}})
    assert index.names == {
        "mcp:planted",
        "mcp:planted.items",
        "mcp:planted.items.old",
        "mcp:planted.items.children",
    }
    assert index.values == {("a", "mcp:planted.items.old")}


def test_objects_written_inside_a_path_are_indexed() -> None:
    """A property of an inline request or response is indexed under its operation."""

    def body(name: str) -> Table:
        return {"content": {"application/json": {"schema": {"properties": {name: {}}}}}}

    operation = {
        "operationId": "act",
        "requestBody": body("sent"),
        "responses": {"200": body("read")},
    }
    index = vocabulary._Index()
    index.add_specification(
        "core", {"components": {"schemas": {}}, "paths": {"/act": {"post": operation}}}
    )
    assert index.names == {"core:/act", "core:act", "core:act.sent", "core:act.read"}


def test_a_marked_location_passes_only_with_its_marker(table: Table) -> None:
    """What no file shows is accepted with a covering test, and reported without one."""
    _plant("mcp:traverse>key", {"state": "pending", "unpublished": _TEST})(table)
    assert _check(table) == []
    table["removed"][-1]["at"] = {"mcp:traverse>key": "pending"}
    assert _check(table) == [
        "mcp:traverse>key: is pending but is not published, and is not marked unpublished"
    ]


_MISSING = "but the table gives no state for it"


@pytest.mark.parametrize(
    ("section", "row", "names", "values", "expected"),
    [
        pytest.param(
            "nouns",
            {"name": "v4", "means": "Planted.", "retire": [{"name": "old", "at": {}}]},
            {"core:A.old", "core:B?old", "mcp:b.items.old", "app:C.old"},
            set(),
            [
                f"app:C.old: old is published there, {_MISSING}",
                f"core:B?old: old is published there, {_MISSING}",
                f"mcp:b.items.old: old is published there, {_MISSING}",
            ],
            id="noun",
        ),
        pytest.param(
            "values",
            {"name": "old", "use": "v4", "at": {}},
            {"core:A"},
            {("old", "core:A.old"), ("old", "core:A.status"), ("other", "core:A.code")},
            [f"core:A.status: old is published there, {_MISSING}"],
            id="value",
        ),
        *(
            pytest.param(
                section,
                {"name": "Old", "use": "New", "at": {"core:Old": "pending"}},
                {"core:Old", "app:Old", "app:Older", "app:A.Old"},
                set(),
                [f"app:Old: is published, {_MISSING}"],
                id=section,
            )
            for section in ("operations", "schemas", "schemas_replaced", "schemas_unused")
        ),
    ],
)
def test_every_published_place_needs_a_state(
    section: str,
    row: Table,
    names: set[str],
    values: set[tuple[str, str]],
    expected: list[str],
) -> None:
    """A renamed name that is published at a place the table does not give is reported."""
    row = copy.deepcopy(row)
    given = row["retire"][0] if section == "nouns" else row
    if not given["at"]:
        given["at"] = {"core:A.old": "pending"}
    assert problems({section: [row]}, names, values) == expected


def test_a_kept_place_needs_no_state_and_may_not_have_one() -> None:
    """A word that means something else at a place is kept there, not retired."""
    old = {"name": "old", "at": {"core:A.old": "pending"}, "keep": ["core:B.old"]}
    table = {"nouns": [{"name": "v4", "means": "Planted.", "retire": [old]}]}
    names = {"core:A.old", "core:B.old"}
    assert problems(table, names, set()) == []
    old["keep"].append("core:A.old")
    both = "core:A.old: old is retired there, and kept there or on another surface"
    assert problems(table, names, set()) == [both]
    old["keep"][-1] = "app:A.old"
    assert problems(table, names | {"app:A.old"}, set()) == [both]


def _places_nothing_else_shows() -> set[str]:
    """The locations the helper's docstring says can be dropped without a report."""
    return {f"core:Bulk{part}ItemResult.error.error" for part in ("Lifecycle", "Link", "Metadata")}


def test_dropping_any_other_location_is_reported(table: Table, listed: set[Rename]) -> None:
    """Each pending location is missed, by the check, the rename list or the alias table."""
    unreported = set()
    for _, _, row in list(vocabulary._rows(table)):
        for place, state in list((row.get("at") or {}).items()):
            if (state["state"] if isinstance(state, dict) else state) != "pending":
                continue
            del row["at"][place]
            if not _check(table) and rename_pairs(table) == listed and _aliases_match(table):
                unreported.add(place)
            row["at"][place] = state
    assert unreported <= _places_nothing_else_shows()


def _aliases_match(table: Table) -> bool:
    """Whether the retired tool names still pending are exactly the ones still accepted."""
    row = next(row for row in table["operations"] if row.get("listed_as") == "`maint_*` names")
    pending = {
        entry.location for entry in entries({"operations": [row]}) if entry.state == "pending"
    }
    return pending == {f"mcp:{alias}" for alias in TOOL_ALIASES}


def test_retired_tool_names_match_the_alias_table(table: Table) -> None:
    """No file shows the accepted old tool names, so they are compared with the alias table."""
    assert _aliases_match(table)


_MARKED = {"state": "pending", "unpublished": _TEST}


@pytest.mark.parametrize(
    ("section", "row", "expected"),
    [
        (
            "removed",
            {"names": ["source_path"], "at": {"core:Document.title": "pending"}},
            [
                "core:Document.title: is not a place of source_path",
                "core:Document.source_path: belongs to a row that gives no state for it",
            ],
        ),
        (
            "moves",
            {"name": "needs_review", "to": "x", "at": {"core:IngestRequest.agent": "pending"}},
            [
                "core:IngestRequest.agent: is not a place of needs_review",
                "core:IngestRequest.needs_review: belongs to a row that gives no state for it",
                "mcp:ingest_document.needs_review: belongs to a row that gives no state for it",
            ],
        ),
        (
            "routes",
            {
                "operation": "chain",
                "name": "{d}/chain",
                "use": "{d}/chains",
                "at": {"core:/sage_vaults/{vault_id}/documents": "pending"},
            },
            ["core:/sage_vaults/{vault_id}/documents: is not a place of {d}/chain"],
        ),
        (
            "schemas",
            {"name": "Absent", "use": "New", "at": {"core:Document": "pending"}},
            ["core:Document: is not a place of Absent"],
        ),
        (
            "nouns",
            {"name": "absent", "at": {"core:Document.title": "pending"}},
            ["core:Document.title: is not a place of absent"],
        ),
        (
            "nouns",
            {"name": "absent", "at": {"mcp:travers>absent": _MARKED}},
            ["mcp:travers>absent: mcp:travers is not published, so absent cannot be there"],
        ),
        (
            "nouns",
            {"name": "absent", "listed_at": "`traverse`", "at": {"mcp:chain>absent": _MARKED}},
            ["mcp:traverse>: absent is listed for this tool but has no state"],
        ),
        (
            "removed",
            {"names": ["a", "b"], "at": {"mcp:chain>a": _MARKED}},
            ["mcp:chain>b: belongs to a row that gives no state for it"],
        ),
        (
            "values",
            {"name": "absent", "at": {"core:VaultNotFoundErrorDetail.vault_id": _MARKED}},
            [
                f"{surface}:VaultNotFoundErrorDetail.vault_id: belongs to a row that gives no "
                "state for it"
                for surface in ("app", "mcp")
            ],
        ),
        (
            "values",
            {"name": "absent", "at": {"core:Absent.field": _MARKED}},
            ["core:Absent.field: core:Absent.field is not published, so absent cannot be there"],
        ),
    ],
)
def test_wrong_and_missing_places_are_reported(
    section: str, row: Table, expected: list[str]
) -> None:
    """A place that cannot hold the row's name is reported, and so is one the row implies."""
    if section == "nouns":
        row = {"name": "v4", "means": "Planted.", "retire": [row]}
    assert _check({section: [row]}) == expected


def test_implied_places_follow_a_renamed_schema() -> None:
    """A place that a row implies is looked for under the v4 name of its schema."""
    at = {"core:Old.gone": "pending", "app:Old.gone": "pending"}
    table = {
        "schemas": [{"name": "Old", "use": "New", "at": {"core:Old": "done", "app:Old": "done"}}],
        "removed": [{"names": ["gone"], "at": at}],
    }
    names = {"core:New", "core:New.gone", "app:New", "app:New.gone"}
    assert problems(table, names, set()) == []
    del at["app:Old.gone"]
    assert problems(table, names, set()) == [
        "app:Old.gone: belongs to a row that gives no state for it"
    ]


@pytest.mark.parametrize("state", ["done", "removed"])
def test_a_finished_location_may_outlive_what_held_it(state: str) -> None:
    """The tool around an unpublished key has to be published only while the key is pending."""
    marked = {"state": "pending", "unpublished": _TEST}
    table = {"removed": [{"name": "key", "at": {"mcp:old_tool>key": marked}}]}
    assert problems(table, set(), set()) == [
        "mcp:old_tool>key: mcp:old_tool is not published, so key cannot be there"
    ]
    marked["state"] = state
    assert problems(table, set(), set()) == []


def test_the_committed_table_misses_no_place_of_a_name(table: Table) -> None:
    """Dropping any one place of a name that has several is reported by its location."""
    row = next(
        row
        for noun in table["nouns"]
        for row in noun.get("retire", [])
        if row["name"] == "current_state"
    )
    places = [place for place in row["at"] if place in published().names]
    if len(places) < 2:
        pytest.skip("this name is no longer published in several places")
    for place in places:
        state = row["at"].pop(place)
        assert _check(table) == [f"{place}: current_state is published there, {_MISSING}"]
        row["at"][place] = state


# ---------------------------------------------------------------------------
# Schemas that are renamed, and names that return
# ---------------------------------------------------------------------------

_METADATA_SCHEMAS = {
    f"BulkMetadata{part}": f"UpdateMetadata{part}"
    for part in ("Request", "Item", "ItemResult", "Response")
}
_FIELD = "core:BulkMetadataItem.expected_version"


def _rename_metadata_schemas(table: Table) -> tuple[set[str], set[tuple[str, str]]]:
    """Publish the multi-record metadata schemas under their v4 names, and say so.

    The unused schemas that hold two of those names in v3 are gone. One field
    inside a renamed schema still has its v3 name.
    """
    names, values = (set(part) for part in published())

    def renamed(location: str) -> str:
        component, rest = vocabulary._split(location)
        surface, _, schema = component.partition(":")
        return f"{surface}:{_METADATA_SCHEMAS.get(schema, schema)}{rest}"

    if "core:BulkMetadataRequest" in names:
        unused = {f"core:{name}" for name in vocabulary.MAY_RETURN}
        names = {name for name in names if vocabulary._split(name)[0] not in unused}
        for noun in table["nouns"]:
            for row in noun.get("retire", []):
                for place in row["at"]:
                    if vocabulary._split(place)[0] in unused:
                        row["at"][place] = "removed"
    names = {renamed(name) for name in names} | {"core:UpdateMetadataItem.expected_version"}
    values = {(value, renamed(place)) for value, place in values}

    _set_states(table, "schemas", _METADATA_SCHEMAS, "done")
    _set_states(table, "schemas_unused", vocabulary.MAY_RETURN, "removed")
    for noun in table["nouns"]:
        for row in noun.get("retire", []):
            if _FIELD in row["at"]:
                row["at"][_FIELD] = "pending"
    return names, values


def _set_states(table: Table, section: str, schemas: Any, state: str) -> None:
    for row in table[section]:
        if row["name"] in schemas:
            row["at"] = dict.fromkeys(row["at"], state)


def test_locations_follow_a_renamed_schema(table: Table, monkeypatch: pytest.MonkeyPatch) -> None:
    """Once a schema's rename is done, its fields are looked for under the v4 name."""
    assert resolve(_FIELD, {"schemas": []}) == _FIELD
    names, values = _rename_metadata_schemas(table)
    assert resolve(_FIELD, table) == "core:UpdateMetadataItem.expected_version"
    assert problems(table, names, values) == []

    # Without the rename the pending field is looked for where it no longer is.
    lost = f"{_FIELD}: is pending but is not published, and is not marked unpublished"
    monkeypatch.setattr(vocabulary, "_resolve", lambda location, renamed: location)
    assert lost in problems(table, names, values)
    monkeypatch.undo()
    _set_states(table, "schemas", ["BulkMetadataItem"], "pending")
    assert lost in problems(table, names, values)


def test_a_schema_is_followed_on_its_own_surface_only() -> None:
    """A rename done on one surface moves nothing on another, nor a longer name."""
    table = {
        "schemas": [{"name": "Old", "use": "New", "at": {"core:Old": "done", "app:Old": "pending"}}]
    }
    assert resolve("core:Old.field.inner", table) == "core:New.field.inner"
    assert resolve("core:Old", table) == "core:New"
    assert resolve("app:Old.field", table) == "app:Old.field"
    assert resolve("core:Older.field", table) == "core:Older.field"
    assert resolve("core:/Old/{id}", table) == "core:/Old/{id}"


def test_values_follow_a_renamed_schema() -> None:
    """A value still pending is looked for under the v4 name of its schema."""
    table = {
        "schemas": [{"name": "Old", "use": "New", "at": {"core:Old": "done"}}],
        "values": [{"name": "was", "use": "is", "at": {"core:Old.status": "pending"}}],
    }
    names = {"core:New", "core:New.status"}
    assert problems(table, names, {("was", "core:New.status")}) == []
    table["values"][0]["at"] = {"core:Old.status": "done"}
    assert problems(table, names, {("was", "core:New.status")}) == [
        "core:Old.status: is marked done but is still published"
    ]


def test_a_name_returns_only_on_the_surface_that_was_renamed() -> None:
    """A rename done in one API does not let a removed name return in the other."""
    served = {"name": "BulkMetadataRequest", "use": "UpdateMetadataRequest"}
    unused = {"name": "UpdateMetadataRequest", "reused_for": "BulkMetadataRequest"}
    table = {
        "schemas": [served | {"at": {"app:BulkMetadataRequest": "done"}}],
        "schemas_unused": [unused | {"at": {"core:UpdateMetadataRequest": "removed"}}],
    }
    assert problems(table, {"core:UpdateMetadataRequest"}, set()) == [
        "core:UpdateMetadataRequest: is marked removed but is still published"
    ]


def test_only_two_removed_names_may_return(table: Table) -> None:
    """Two removed schema names may be published again, once the schema they serve has moved."""
    names, values = _rename_metadata_schemas(table)
    assert {f"core:{name}" for name in vocabulary.MAY_RETURN} <= names
    assert problems(table, names, values) == []

    early = copy.deepcopy(table)
    _set_states(early, "schemas", ["BulkMetadataRequest"], "pending")
    still = "core:UpdateMetadataRequest: is marked removed but is still published"
    assert still in problems(early, names, values)

    renamed_instead = copy.deepcopy(table)
    _set_states(renamed_instead, "schemas_unused", ["UpdateMetadataRequest"], "done")
    still = "core:UpdateMetadataRequest: is marked done but is still published"
    assert problems(renamed_instead, names, values) == [still]

    third = {"name": "Document", "at": {"core:Document": "removed"}}
    table["schemas_unused"].append(third)
    still = "core:Document: is marked removed but is still published"
    assert problems(table, names, values) == [still]
    third["reused_for"] = "Planted"
    table["schemas"].append({"name": "Planted", "use": "Document", "at": {"core:Planted": "done"}})
    assert problems(table, names, values) == [
        still,
        "Document: may not be used again after it is removed",
    ]


# ---------------------------------------------------------------------------
# The rename list
# ---------------------------------------------------------------------------

_LOCATED = (SEND, READ, REFUSAL, "Other values (silent)")
_MOVED = "Arguments that move into a `files` entry"
_REMOVED = "Removed response fields (silent)"
_RULE_UNDER_A_HEADER = re.compile(r"^\|[-|]+\|$")

#: The schemas the list means by "The `Batch*` ingest schemas". Written out,
#: because the published files stop showing them when they are replaced.
_BATCH_SCHEMAS = (
    "BatchIngestFileError",
    "BatchIngestFileMetadata",
    "BatchIngestParsedMetadata",
    "BatchIngestUploadMetadata",
    "BatchPipelineFailure",
    "BatchUploadTooLargeError",
    "BatchUploadTooLargeErrorDetail",
)


def _cell(text: str) -> list[str]:
    """The names a cell lists, or the whole cell when it is a phrase."""
    return re.findall(r"`([^`]+)`", text) if re.fullmatch(r"`[^`]+`(, `[^`]+`)*", text) else [text]


def _listed_rows(markdown: str) -> Iterator[tuple[str, list[str]]]:
    """Every table row of the rename list, with the heading it is under."""
    heading = ""
    lines = markdown.splitlines()
    for number, line in enumerate(lines):
        if line.startswith("## "):
            heading = line.removeprefix("## ")
        elif line.startswith("|") and not _RULE_UNDER_A_HEADER.match(line):
            if not _RULE_UNDER_A_HEADER.match(lines[number + 1]):
                yield heading, [cell.strip() for cell in line.strip("|").split(" | ")]


def _listed_pairs(markdown: str) -> set[Rename]:
    """Every pair of the rename list, one for each name in a cell that lists several."""
    pairs: set[Rename] = set()
    for heading, cells in _listed_rows(markdown):
        if heading == "REST paths":
            operation, v3, v4 = (_cell(cell)[0] for cell in cells)
            pairs.add(Rename(heading, v3, v4, frozenset([operation])))
            continue
        old, new, where = _cell(cells[0]), _cell(cells[1]), frozenset[str]()
        if heading in _LOCATED:
            # A note on where the field comes from, not another location.
            where = frozenset(_cell(re.sub(r" \(from `\w+`\)", "", cells[2])))
        if heading == _MOVED:
            if cells[2] != "Not published at the top level":
                where = frozenset(_cell(cells[2]))
            if cells[1] == "The same name in `files[]`":
                new = [f"files[].{name}" for name in old]
        if heading == _REMOVED:
            # What to use instead, which is always a phrase.
            new = [cells[1]]
        if len(new) == 1:
            new = new * len(old)
        pairs |= {Rename(heading, v3, v4, where) for v3, v4 in zip(old, new, strict=True)}

    def sentence(pattern: str) -> list[str]:
        match = re.search(pattern, markdown)
        assert match, f"the rename list no longer has the sentence {pattern!r}"
        return re.findall(r"`([^`]+)`", match[1])

    replaced = sentence(r"\n(The `Batch\*` ingest schemas, [^.]*) are replaced by ")
    assert replaced[0] == "Batch*"
    for heading, found in (
        ("Error codes (silent)", sentence(r"\nNo longer returned: ([^.]*)\.")),
        ("Schemas replaced", [*_BATCH_SCHEMAS, *replaced[1:]]),
        ("Schemas removed as unused", sentence(r"Removed as unused: ([^.]*)\.")),
        ("Schema names used again", sentence(r"The names ([^.]*) are then reused ")),
    ):
        pairs |= {Rename(heading, name, None) for name in found}
    return pairs


@pytest.fixture(scope="module")
def listed() -> set[Rename]:
    """The pairs of the rename list."""
    return _listed_pairs((FIXTURES / "renames.md").read_text(encoding="utf-8"))


def test_rename_list_matches_the_table(table: Table, listed: set[Rename]) -> None:
    """The table and the rename list hold the same pairs, at the same places."""
    pairs = rename_pairs(table)
    assert {"only in the list": listed - pairs, "only in the table": pairs - listed} == {
        "only in the list": set(),
        "only in the table": set(),
    }


def _noun(table: Table, name: str) -> Table:
    return next(noun for noun in table["nouns"] if noun["name"] == name)


def _drop_a_pair(table: Table) -> None:
    del _noun(table, "document_date")["retire"][0]


def _change_a_v4_name(table: Table) -> None:
    next(row for row in table["schemas"] if row["name"] == "DiscoverHit")["use"] = "SearchRow"


def _add_a_pair(table: Table) -> None:
    table["operations"].append({"name": "chain", "use": "chains"})


def _drop_a_replaced_schema(table: Table) -> None:
    rows = table["schemas_replaced"]
    rows[:] = [row for row in rows if row["name"] != "BatchPipelineFailure"]


def _drop_a_place(table: Table) -> None:
    del _noun(table, "max_depth")["retire"][0]["at"]["mcp:traverse.depth"]


_DATES = ("BatchIngestParsedMetadata.date", "ParsedMetadata.date")
_MCP_DATE = "bulk_ingest_document.files.parsed_metadata.date"


@pytest.mark.parametrize(
    ("plant", "only_listed", "only_in_table"),
    [
        (
            _drop_a_pair,
            {
                Rename(SEND, "date", "document_date", frozenset([*_DATES, _MCP_DATE])),
                Rename(READ, "date", "document_date", frozenset([_DATES[1]])),
            },
            set(),
        ),
        (
            _change_a_v4_name,
            {Rename("Schema names", "DiscoverHit", "SearchHit")},
            {Rename("Schema names", "DiscoverHit", "SearchRow")},
        ),
        (_add_a_pair, set(), {Rename("Operations and tools", "chain", "chains")}),
        (
            _drop_a_replaced_schema,
            {Rename("Schemas replaced", "BatchPipelineFailure", None)},
            set(),
        ),
        (
            _drop_a_place,
            {
                Rename(
                    SEND,
                    "depth",
                    "max_depth",
                    frozenset(["TraverseRequest.depth", "traverse.depth"]),
                )
            },
            {Rename(SEND, "depth", "max_depth", frozenset(["TraverseRequest.depth"]))},
        ),
    ],
)
def test_comparison_shows_each_difference(
    table: Table,
    listed: set[Rename],
    plant: Callable[[Table], None],
    only_listed: set[Rename],
    only_in_table: set[Rename],
) -> None:
    """One planted difference between list and table is reported, and nothing else."""
    plant(table)
    pairs = rename_pairs(table)
    assert (listed - pairs, pairs - listed) == (only_listed, only_in_table)


# ---------------------------------------------------------------------------
# New names in v4
# ---------------------------------------------------------------------------

#: Arguments, fields and values of the operations other than ingest. The fixtures
#: show only the ones in an example.
_OTHER_OPERATIONS = {
    "fields": set(
        """
        adapters body_length config_sections config_version count delivery description directory
        doc_type doc_type_definition doc_types document_count edge_id files items last_modified_at
        lifecycle_states limit max_depth name offset projects read_meta response_mode size_bytes
        staging_edge_id status total_available truncated updated_at valid_values vault_id warnings
        write_to_path
        """.split()
    ),
    "values": {"confirmed", "dismissed", "full", "light"},
}

#: Names in the fixtures or the set above that v3 already published for the same
#: concept, so they need no row. Kept as a list, because "has a row or is
#: published" would stop asking for the row of a new name once v4 publishes it.
PUBLISHED_IN_V3 = {
    "fields": set(
        """
        adapters agent authority_scope available_vaults body_length body_present confidence_tier
        config_version created created_at created_by delivery description detail directory
        dispatched_at doc_type doc_types document dry_run dry_run_error dry_run_validated edge_type
        entries error event_type example expires_at extracted_fields failed_count fields file_index
        filename files force inventory_complete items label lifecycle_states limit matches max_bytes
        metadata_confirmed method name needs_review no_readable_text_count offset pipeline_status
        predecessor_id project projects read_meta reason relocated_from requirements
        resolved_doc_type resolved_source_type response_mode results sage_status server_build
        skipped_pdf_count source source_modified_at source_path source_type success success_count
        successor_id tier3_metadata tier3_validated title token_header total total_files transfer_id
        truncated unavailable_vaults updated_at uploads url value vault_config_fingerprint vaults
        warnings would_create written_to
        """.split()
    ),
    "values": set(
        """
        PUT X-Upload-Token audio docx email full image light markdown onenote pdf pptx
        progress started structured_data teams_chat upload_required video xlsx
        vault_not_found
        """.split()
    ),
    "schemas": {"DocumentId", "EdgeWarning", "ProgressEvent", "UploadRecipe"},
}

#: Keys of a stored vault configuration, which an answer shows as they are.
VAULT_CONFIGURATION_KEYS = {"metadata_schema", "source_types"}

_ELLIPSIS = "..."


def _declared(schema: Any) -> Iterator[tuple[str, str]]:
    """Every property a schema declares and every string value it allows."""
    if isinstance(schema, list):
        for item in schema:
            yield from _declared(item)
    elif isinstance(schema, dict):
        for keyword, content in schema.items():
            if keyword == "properties":
                for name, sub in content.items():
                    yield "fields", name
                    yield from _declared(sub)
            elif keyword in ("enum", "const"):
                for value in content if isinstance(content, list) else [content]:
                    if isinstance(value, str):
                        yield "values", value
            elif keyword != "required":
                yield from _declared(content)


def _used(body: Any) -> Iterator[tuple[str, str]]:
    """Every key of an example, and every status and refusal code it gives."""
    if isinstance(body, list):
        for item in body:
            yield from _used(item)
    elif isinstance(body, dict):
        for name, content in body.items():
            yield "fields", name
            if name in ("code", "status") and isinstance(content, str):
                yield "values", content
            yield from _used(content)


def _names_in_v4() -> dict[str, set[str]]:
    """Every name the v4 ingest schema, the examples and the other operations use."""
    found = {kind: set(names) for kind, names in _OTHER_OPERATIONS.items()}
    schema = load_yaml(FIXTURES / "ingest_documents.schema.yaml")
    found["schemas"] = set(schema["$defs"])
    bodies = [
        json.loads(block)
        for block in re.findall(
            r"```json\n(.*?)```", (FIXTURES / "responses.md").read_text(encoding="utf-8"), re.S
        )
    ]
    for path in sorted((FIXTURES / "examples").glob("*.json")):
        example = json.loads(path.read_text(encoding="utf-8"))
        bodies += [example.get("request"), example["response"]]
    for kind, name in [*_declared(list(schema["$defs"].values())), *_used(bodies)]:
        found[kind].add(name)
    for names in found.values():
        names.discard(_ELLIPSIS)
    return found


def _names_with_a_row(table: Table) -> dict[str, set[str]]:
    """Every v4 name the table holds."""
    new = {kind: {row["name"] for row in table["new"][kind]} for kind in table["new"]}
    used = {
        section: {row["use"] for row in table[section] if row.get("use")}
        for section in ("schemas", "values")
    }
    retired = [(noun, row) for noun in table["nouns"] for row in noun.get("retire", [])]
    return {
        "fields": {noun["name"] for noun in table["nouns"]}
        | {row.get("use", noun["name"]) for noun, row in retired},
        "values": new["values"] | new["codes"] | used["values"],
        "schemas": new["schemas"] | used["schemas"],
    }


def _without_a_row(table: Table) -> dict[str, set[str]]:
    rows = _names_with_a_row(table)
    missing = {
        kind: names - rows[kind] - PUBLISHED_IN_V3[kind] for kind, names in _names_in_v4().items()
    }
    missing["fields"] -= VAULT_CONFIGURATION_KEYS
    return {kind: names for kind, names in missing.items() if names}


def test_every_introduced_name_has_a_row(table: Table) -> None:
    """A new name in the ingest schema, an example or another changed operation has a row."""
    assert _without_a_row(table) == {}


@pytest.mark.parametrize(
    ("section", "name", "kind"),
    [
        ("nouns", "config_sections", "fields"),
        ("nouns", "doc_type_definition", "fields"),
        ("values", "separate", "values"),
        ("codes", "likely_version_undeclared", "values"),
        ("schemas", "RefusalResponse", "schemas"),
    ],
)
def test_a_dropped_row_is_missed(table: Table, section: str, name: str, kind: str) -> None:
    """Each kind of row is asked for by the name it holds."""
    rows = table["nouns"] if section == "nouns" else table["new"][section]
    rows[:] = [row for row in rows if row["name"] != name]
    assert _without_a_row(table) == {kind: {name}}


def test_names_without_a_row_are_published(table: Table) -> None:
    """The names excused from a row are published, used by v4, and have none."""
    names, values = published()
    shown = {
        "fields": {last_name(name) for name in names},
        "values": {value for value, _ in values},
        "schemas": {name.split(":", 1)[1] for name in names},
    }
    rows = _names_with_a_row(table)
    in_v4 = _names_in_v4()
    for kind, excused in PUBLISHED_IN_V3.items():
        assert excused - shown[kind] == set(), f"{kind} that are not published"
        assert excused & rows[kind] == set(), f"{kind} that have a row"
        assert excused - in_v4[kind] == set(), f"{kind} that v4 does not use"


def test_configuration_keys_are_declared_for_document_types() -> None:
    """The names excused as stored configuration are declared as such."""
    schema = json.loads(DOCUMENT_TYPES.read_text(encoding="utf-8"))
    declared = {name for kind, name in _declared(schema) if kind == "fields"}
    assert VAULT_CONFIGURATION_KEYS - declared == set()

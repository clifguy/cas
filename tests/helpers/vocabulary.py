"""The vocabulary table, read against the names the published contract shows.

``docs/fs/vocabulary.yaml`` lists the names v4 renames, moves or removes, and most
of its new ones, and keeps one state for each place a v3 name is published. This
module loads that table, indexes the two API specifications and the MCP catalog,
and reports where the two disagree. It also gives the table's renames in the form in which
``tests/fixtures/v4_contract/renames.md`` lists them.

The header of the table explains its rows, its locations and its states.

What a clean report does not show:

- that a location is missing once its name is no longer published there. Only the
  comparison with the rename list still covers it, and that ignores the surface.
- that the code key of a refused item is missing from one of its three REST
  locations, ``core:Bulk...ItemResult.error.error``. No file shows that key.
- that a row with ``names`` gives the wrong schema or tool, when the one it gives
  publishes a field of that name.
- that a place under ``keep`` belongs there, when it is kept on every surface.
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Hashable, Iterable, Iterator, Mapping
from collections.abc import Set as AbstractSet
from functools import lru_cache
from pathlib import Path
from typing import Any, NamedTuple

import yaml

from tests.helpers.spec_loading import SafeLoader, load_yaml

ROOT = Path(__file__).resolve().parents[2]
TABLE = ROOT / "docs/fs/vocabulary.yaml"
CORE_SPEC = ROOT / "docs/fs/sage/sage_core_api.openapi.yaml"
APP_SPEC = ROOT / "docs/fs/cas_app_api.openapi.yaml"
MCP_CATALOG = ROOT / "docs/fs/sage/sage_mcp_tools.catalog.json"

SURFACES = ("core", "app", "mcp")
STATES = ("pending", "done", "removed")
GONE = ("done", "removed")

#: The only names that may be published again once they have been removed.
MAY_RETURN = ("UpdateMetadataRequest", "UpdateMetadataResponse")

#: Sections whose rows say under which v4 name a v3 name goes on.
_RENAMING = ("nouns", "operations", "routes", "schemas", "values")
#: Sections whose ``name`` is an operation or a schema, which needs a state on
#: every surface that publishes it. ``_is_field`` tells which rows name an argument
#: or field instead: it needs a state everywhere too. Only the names in ``moves``,
#: and those a row lists under ``names``, stay in use elsewhere.
_WHOLE_NAMES = ("operations", "schemas", "schemas_replaced", "schemas_unused")
#: What the paths in the table abbreviate.
_PATH_PARTS = {
    "{d}": "{v}/documents/{document_id}",
    "{v}": "/sage_vaults/{vault_id}",
}
#: Every section that retires names, apart from ``nouns``, which nests them.
_SECTIONS = (*_WHOLE_NAMES, "routes", "moves", "removed", "values")

_HTTP_METHODS = ("get", "post", "put", "patch", "delete")
#: Schema keywords whose content names nothing a caller sends or reads.
_NOT_SCHEMAS = frozenset(
    {
        "$defs",
        "const",
        "default",
        "description",
        "discriminator",
        "enum",
        "example",
        "examples",
        "required",
    }
)


# ---------------------------------------------------------------------------
# The table
# ---------------------------------------------------------------------------


class _UniqueKeyLoader(SafeLoader):
    """The safe loader, except that a repeated key is an error.

    YAML keeps the last of two equal keys without a word, so a merge could
    leave one location with two states and the table would show only one.
    """

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Hashable, Any]:
        """Build the mapping, refusing a key that occurs twice."""
        seen: set[Any] = set()
        for key_node, _ in node.value:
            if key_node.value in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f"repeated key {key_node.value!r}", key_node.start_mark
                )
            seen.add(key_node.value)
        return super().construct_mapping(node, deep=deep)


def load_table(path: Path = TABLE) -> dict[str, Any]:
    """The vocabulary table at ``path``."""
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader)  # noqa: S506


class Entry(NamedTuple):
    """One location of one v3 name."""

    section: str
    name: str | None
    use: str | None
    location: str
    state: Any
    unpublished: str | None


def _rows(table: Mapping[str, Any]) -> Iterator[tuple[str, str | None, Mapping[str, Any]]]:
    """Every row that retires a name, with its section and v4 name."""
    for noun in table.get("nouns", []):
        for row in noun.get("retire", []):
            yield "nouns", row.get("use", noun["name"]), row
    for section in _SECTIONS:
        for row in table.get(section, []):
            yield section, row.get("use"), row


def entries(table: Mapping[str, Any]) -> Iterator[Entry]:
    """Every location in the table. A location written without a state has state None."""
    for section, use, row in _rows(table):
        locations = row.get("at") or {}
        if not isinstance(locations, Mapping):
            locations = dict.fromkeys(locations)
        for location, state in locations.items():
            unpublished = None
            if isinstance(state, Mapping):
                unpublished = state.get("unpublished")
                state = state.get("state")
            yield Entry(section, row.get("name"), use, location, state, unpublished)


def _split(location: str) -> tuple[str, str]:
    """A location's surface and component, and whatever follows them."""
    match = re.match(r"(\w+:\w+)(.*)", location)
    return (match[1], match[2]) if match else (location, "")


def _renamed_schemas(table: Mapping[str, Any]) -> dict[str, str]:
    """Each schema location whose rename is done, with the location it has now."""
    return {
        entry.location: f"{entry.location.split(':')[0]}:{entry.use}"
        for entry in entries(table)
        if entry.section == "schemas" and entry.state == "done"
    }


def resolve(location: str, table: Mapping[str, Any]) -> str:
    """Where ``location``, written with its v3 schema name, is published now.

    Once the rename of a schema is done on a surface, everything inside it is
    published there under the schema's v4 name.
    """
    return _resolve(location, _renamed_schemas(table))


def _resolve(location: str, renamed: Mapping[str, str]) -> str:
    component, rest = _split(location)
    return renamed.get(component, component) + rest


# ---------------------------------------------------------------------------
# What is published
# ---------------------------------------------------------------------------


class Published(NamedTuple):
    """Every published location, and every published value with its location."""

    names: frozenset[str]
    values: frozenset[tuple[str, str]]


class _Index:
    """Collects names and values while walking the three files."""

    def __init__(self) -> None:
        self.names: set[str] = set()
        self.values: set[tuple[str, str]] = set()

    def walk(self, schema: Any, at: str, root: Any = None, seen: tuple[str, ...] = ()) -> None:
        """Record each property below ``at``, and each value one may take.

        References are followed only when ``root`` is given: a component of a
        specification has locations of its own, but a tool's input schema is
        read as one tree.
        """
        if isinstance(schema, list):
            for item in schema:
                self.walk(item, at, root, seen)
            return
        if not isinstance(schema, dict):
            return
        reference = schema.get("$ref")
        if root is not None and isinstance(reference, str) and reference not in seen:
            self.walk(_target(reference, root), at, root, (*seen, reference))
        enum = schema.get("enum")
        for value in [*(enum if isinstance(enum, list) else []), schema.get("const")]:
            if isinstance(value, str):
                self.values.add((value, at))
        for keyword, content in schema.items():
            if keyword == "properties" and isinstance(content, dict):
                for name, sub in content.items():
                    self.names.add(f"{at}.{name}")
                    self.walk(sub, f"{at}.{name}", root, seen)
            elif keyword not in _NOT_SCHEMAS:
                self.walk(content, at, root, seen)

    def add_specification(self, surface: str, spec: Mapping[str, Any]) -> None:
        """Index one OpenAPI specification."""
        for component, schema in spec["components"]["schemas"].items():
            self.names.add(f"{surface}:{component}")
            self.walk(schema, f"{surface}:{component}")
        for path, item in spec["paths"].items():
            self.names.add(f"{surface}:{path}")
            for method, operation in item.items():
                if method not in _HTTP_METHODS:
                    continue
                at = f"{surface}:{operation['operationId']}"
                self.names.add(at)
                for parameter in [*item.get("parameters", []), *operation.get("parameters", [])]:
                    parameter = _dereference(parameter, spec)
                    self.names.add(f"{at}?{parameter['name']}")
                    self.walk(parameter.get("schema"), f"{at}?{parameter['name']}")
                for body in [operation.get("requestBody"), *operation["responses"].values()]:
                    for media in (_dereference(body, spec) or {}).get("content", {}).values():
                        self.walk(media.get("schema"), at)

    def add_catalog(self, catalog: Mapping[str, Any]) -> None:
        """Index the MCP catalog: tools, arguments, and the refusals they declare."""
        refusals: dict[str, Any] = {}
        for tool in (tool for tools in catalog["surfaces"].values() for tool in tools):
            at = f"mcp:{tool['name']}"
            self.names.add(at)
            self.walk(tool["inputSchema"], at, root=tool["inputSchema"])
            for component, schema in tool["_meta"]["org.sage/errorSchema"]["$defs"].items():
                if refusals.get(component) != schema:
                    refusals[component] = schema
                    self._add_refusal(component, schema)

    def _add_refusal(self, component: str, schema: Mapping[str, Any]) -> None:
        """Index one refusal schema, with the key of its code at one shared location."""
        part = _Index()
        part.walk(schema, f"mcp:{component}")
        code_keys = {
            f"mcp:{component}.{key}"
            for key in ("error", "code")
            if component.endswith("Error") and key in schema.get("properties", {})
        }
        self.names.add(f"mcp:{component}")
        self.names |= part.names - code_keys
        self.names |= {f"mcp:refusal.{location.rsplit('.')[-1]}" for location in code_keys}
        self.values |= {
            (value, f"mcp:{component}.code" if location in code_keys else location)
            for value, location in part.values
        }


def _target(reference: str, root: Any) -> Any:
    for key in reference.removeprefix("#/").split("/"):
        root = root[key]
    return root


def _dereference(node: Any, root: Any) -> Any:
    while isinstance(node, dict) and "$ref" in node:
        node = _target(node["$ref"], root)
    return node


@lru_cache(maxsize=1)
def published() -> Published:
    """Everything the two specifications and the MCP catalog publish."""
    index = _Index()
    index.add_specification("core", load_yaml(CORE_SPEC))
    index.add_specification("app", load_yaml(APP_SPEC))
    index.add_catalog(json.loads(MCP_CATALOG.read_text(encoding="utf-8")))
    return Published(frozenset(index.names), frozenset(index.values))


@lru_cache(maxsize=None)
def last_name(location: str) -> str | None:
    """The argument or field a location ends in, or None when it names neither."""
    parts = re.split(r"[.?>]", location.split(":", 1)[1])
    return parts[-1] if len(parts) > 1 and "/" not in location else None


# ---------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------


@lru_cache(maxsize=None)
def _tests_in(path: Path) -> frozenset[str]:
    """Every test function in a file, as pytest writes it after the file name."""
    if not path.is_file():
        return frozenset()
    found: set[str] = set()

    def visit(body: Iterable[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                visit(node.body, f"{prefix}{node.name}::")
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                found.add(prefix + node.name)

    visit(ast.parse(path.read_text(encoding="utf-8")).body, "")
    return frozenset(found)


def _test_exists(test: Any) -> bool:
    path, _, name = str(test).partition("::")
    return name.rsplit("::")[-1].startswith("test_") and name in _tests_in(ROOT / path)


def problems(
    table: Mapping[str, Any], names: AbstractSet[str], values: AbstractSet[tuple[str, str]]
) -> list[str]:
    """Every way the table disagrees with itself or with what is published."""
    renamed = _renamed_schemas(table)
    return [
        *_state_problems(table, names, values, renamed),
        *_double_names(table),
        *_wrong_places(table, names, renamed),
        *_missing_companions(table, names, renamed),
        *_places_without_a_state(table, names, values, renamed),
        *_wrong_returns(table),
    ]


def _state_problems(
    table: Mapping[str, Any],
    names: AbstractSet[str],
    values: AbstractSet[tuple[str, str]],
    renamed: Mapping[str, str],
) -> Iterator[str]:
    for section, _, row in _rows(table):
        # A moved argument whose name also changes has its state under the noun.
        if not row.get("at") and not (section == "moves" and _moved_under_a_noun(table, row)):
            label = row.get("name") or row.get("listed_as")
            yield f"{section}: {label}: has no location and so no state"
    returned = _returned(table)
    for section, name, _, location, state, unpublished in entries(table):
        if state not in STATES:
            yield f"{location}: has state {state!r}, not one of {', '.join(STATES)}"
            continue
        now = location if section.startswith("schemas") else _resolve(location, renamed)
        shown = (name, now) in values if section == "values" else now in names
        if state in GONE and shown and not (state == "removed" and location in returned):
            yield f"{location}: is marked {state} but is still published"
        if state == "pending" and not shown and unpublished is None:
            yield f"{location}: is pending but is not published, and is not marked unpublished"
        if unpublished is not None and shown:
            yield f"{location}: is marked unpublished but is published"
        if unpublished is not None and not _test_exists(unpublished):
            yield f"{location}: names a test that does not exist: {unpublished}"


def _double_names(table: Mapping[str, Any]) -> Iterator[str]:
    by_meaning: dict[str, str] = {}
    for noun in table.get("nouns", []):
        meaning = " ".join(noun["means"].lower().split())
        first = by_meaning.setdefault(meaning, noun["name"])
        if first != noun["name"]:
            yield f"{noun['name']}: has the same meaning as {first}"
    by_place: dict[tuple[str | None, str], str | None] = {}
    listed: set[tuple[str | None, str]] = set()
    for section, name, use, location, _, _ in entries(table):
        if (name, location) in listed:
            yield f"{location}: is listed twice for {name}"
        listed.add((name, location))
        if section in _RENAMING:
            place = location.split(":", 1)[1].replace("?", ".")
            first = by_place.setdefault((name, place), use)
            if first != use:
                yield f"{location}: {name} becomes both {first} and {use}"


def _moved_places(name: str) -> tuple[str, str]:
    """Where v3 published an argument of its single ingest."""
    return f"core:IngestRequest.{name}", f"mcp:ingest_document.{name}"


def _moved_under_a_noun(table: Mapping[str, Any], row: Mapping[str, Any]) -> set[str]:
    """The places of a moved argument that have their state under a noun."""
    return {
        entry.location
        for entry in entries(table)
        if entry.section == "nouns" and entry.name == row["name"]
    } & set(_moved_places(row["name"]))


def _is_field(section: str, row: Mapping[str, Any]) -> bool:
    """Whether the row's ``name`` is an argument or field that goes everywhere."""
    if section == "operations":
        return "name" in row and "listed_as" in row
    return section in ("nouns", "removed") and "name" in row


def _wrong_places(
    table: Mapping[str, Any], names: AbstractSet[str], renamed: Mapping[str, str]
) -> Iterator[str]:
    """Locations that cannot be a place of their row's name."""
    for section, _, row in _rows(table):
        name = row.get("name")
        for location in row.get("at") or ():
            surface, place = location.split(":", 1)
            if section == "moves":
                fits = location in _moved_places(row["name"])
            elif section == "routes":
                path = row["name"]
                for short, full in _PATH_PARTS.items():
                    path = path.replace(short, full)
                fits = place == path
            elif "names" in row:
                fits = last_name(location) in row["names"]
            elif _is_field(section, row):
                fits = last_name(location) == name
            elif section in _WHOLE_NAMES and name:
                fits = place == name
            else:
                fits = True
            if not fits:
                yield f"{location}: is not a place of {name or ', '.join(row.get('names', ()))}"
    for section, name, _, location, state, unpublished in entries(table):
        if unpublished is None or state != "pending" or section in _WHOLE_NAMES:
            continue
        # The file shows what holds the key, or the field that takes the value.
        holder = location if section == "values" else re.sub(r"(>.*|\.\w+)$", "", location)
        if _resolve(holder, renamed) not in names:
            yield f"{location}: {holder} is not published, so {name} cannot be there"


def _missing_companions(
    table: Mapping[str, Any], names: AbstractSet[str], renamed: Mapping[str, str]
) -> Iterator[str]:
    """Places that follow from the rest of a row and have no state."""
    for section, _, row in _rows(table):
        at = set(row.get("at") or ())
        expected: set[str] = set()
        if section == "moves":
            expected = set(_moved_places(row["name"])) - _moved_under_a_noun(table, row)
        elif "names" in row:
            # Each name, in each schema or tool the row gives, on each surface.
            holders = {re.sub(r"\w+$", "", location.split(":", 1)[1]) for location in at}
            expected = {
                f"{s}:{holder}{n}" for s in SURFACES for holder in holders for n in row["names"]
            }
        elif section == "values":
            marked = {place for place in at if isinstance(row["at"], Mapping)}
            marked = {place for place in marked if isinstance(row["at"][place], Mapping)}
            expected = {f"{s}:{place.split(':', 1)[1]}" for s in SURFACES for place in marked}
        for place in sorted(expected - at):
            if _resolve(place, renamed) in names or (place.startswith("mcp:") and ">" in place):
                yield f"{place}: belongs to a row that gives no state for it"
        if section == "nouns":
            for tool in re.findall(r"\w+", row.get("listed_at", "")):
                if f"mcp:{tool}" in names and not any(p.startswith(f"mcp:{tool}>") for p in at):
                    yield f"mcp:{tool}>: {row['name']} is listed for this tool but has no state"


def _places_without_a_state(
    table: Mapping[str, Any],
    names: AbstractSet[str],
    values: AbstractSet[tuple[str, str]],
    renamed: Mapping[str, str],
) -> Iterator[str]:
    stated: dict[tuple[bool, str | None], set[str]] = {}
    kept: dict[tuple[bool, str | None], set[str]] = {}
    whole: dict[str | None, set[str]] = {}
    for section, _, row in _rows(table):
        places = {_resolve(location, renamed) for location in row.get("at") or ()}
        if section == "values" or _is_field(section, row):
            key = (section == "values", row.get("name"))
            stated.setdefault(key, set()).update(places)
            keep = {_resolve(location, renamed) for location in row.get("keep") or ()}
            kept.setdefault(key, set()).update(keep)
        elif section in _WHOLE_NAMES and row.get("name"):
            whole.setdefault(row["name"], set()).update(row.get("at") or ())
    for key in stated:
        kept_anywhere = _without_surface(kept[key])
        for place in sorted(stated[key]):
            if place.split(":", 1)[1] in kept_anywhere:
                yield f"{place}: {key[1]} is retired there, and kept there or on another surface"
    shown = {((False, last_name(place)), place) for place in names}
    shown |= {((True, value), place) for value, place in values}
    known = {(key, place) for key in stated for place in stated[key] | kept[key]}
    for key, place in sorted((pair for pair in shown - known if pair[0] in stated), key=str):
        yield f"{place}: {key[1]} is published there, but the table gives no state for it"
    for name, places in whole.items():
        for surface in SURFACES:
            place = f"{surface}:{name}"
            if place in names and place not in places:
                yield f"{place}: is published, but the table gives no state for it"


def _returned(table: Mapping[str, Any]) -> set[str]:
    """The removed locations whose name another schema has now taken over."""
    done = {
        (surface, entry.name, entry.use)
        for entry in entries(table)
        if entry.section == "schemas" and entry.state == "done"
        for surface in [entry.location.split(":")[0]]
    }
    return {
        location
        for section, _, row in _rows(table)
        if section == "schemas_unused" and row.get("name") in MAY_RETURN
        for location in row.get("at") or ()
        if (location.split(":")[0], row.get("reused_for"), row["name"]) in done
    }


def _wrong_returns(table: Mapping[str, Any]) -> Iterator[str]:
    for _, _, row in _rows(table):
        if "reused_for" in row and row.get("name") not in MAY_RETURN:
            yield f"{row.get('name')}: may not be used again after it is removed"


# ---------------------------------------------------------------------------
# The rename list
# ---------------------------------------------------------------------------


class Rename(NamedTuple):
    """One pair of the rename list, under the heading that lists it.

    ``where`` holds what the list says beside the pair: the v3 locations without
    their surface, the operation of a path, or the code that refuses a moved
    argument. It is empty where the list says nothing more.
    """

    section: str
    v3: str
    v4: str | None
    where: frozenset[str] = frozenset()


SEND = "Arguments (send)"
READ = "Response fields (read, silent)"
REFUSAL = "Fields inside a refusal's `detail` (read, silent)"

_SENT_ENDINGS = ("Request", "ItemMetadata", "UploadMetadata", "FileMetadata")
#: Components a caller sends although their names do not end like a request.
_SENT = frozenset(
    {
        "BatchIngestParsedMetadata",
        "BulkLifecycleItem",
        "BulkLinkItem",
        "BulkMetadataItem",
        "IngestFileItem",
        "ParsedMetadata",
    }
)
#: Sent to an ingest, and also returned by a directory listing.
_SENT_AND_READ = "ParsedMetadata"
#: Renamed fields of schemas that are replaced whole. The list names the schemas only.
_NOT_LISTED = ("BatchIngestFileError.", "ReabstractSummaryEvent.")


def _noun_sections(location: str) -> tuple[str, ...]:
    """The headings under which the rename list shows a location of a noun."""
    surface, rest = location.split(":", 1)
    component = re.split(r"[.?]", rest)[0]
    if component == _SENT_AND_READ:
        return SEND, READ
    if "?" in rest or component[0].islower() or component in _SENT:
        return (SEND,)
    if component.endswith(_SENT_ENDINGS):
        return (SEND,)
    return (REFUSAL,) if "Error" in component else (READ,)


def _without_surface(locations: Iterable[str]) -> frozenset[str]:
    return frozenset(location.split(":", 1)[1] for location in locations)


def rename_pairs(table: Mapping[str, Any]) -> set[Rename]:
    """Every pair the table holds, in the form in which the rename list gives it."""
    pairs: set[Rename] = set()
    for section, use, row in _rows(table):
        name = row.get("listed_as", row.get("name"))
        use = row.get("listed_use", use)
        listed_at = frozenset([row["listed_at"]] if "listed_at" in row else [])
        at = row.get("at") or ()
        match section:
            case "nouns" if listed_at:
                pairs.add(Rename(READ, name, use, listed_at))
            case "nouns":
                places: dict[str, set[str]] = {}
                for location in at:
                    if not location.split(":", 1)[1].startswith(_NOT_LISTED):
                        for heading in _noun_sections(location):
                            places.setdefault(heading, set()).add(location)
                for heading, found in places.items():
                    pairs.add(Rename(heading, name, use, _without_surface(found)))
            case "operations":
                pairs.add(Rename("Operations and tools", name, use))
            case "routes":
                pairs.add(Rename("REST paths", name, use, frozenset([row["operation"]])))
            case "moves":
                refused_with = row.get("refused_with")
                code = frozenset([refused_with] if refused_with else [])
                pairs.add(Rename("Arguments that move into a `files` entry", name, row["to"], code))
            case "removed":
                pairs.add(Rename("Removed response fields (silent)", name, use))
            case "values" if at and all(location.endswith(".code") for location in at):
                pairs.add(Rename("Error codes (silent)", name, use))
            case "values":
                where = listed_at or _without_surface(at)
                pairs.add(Rename("Other values (silent)", name, use, where))
            case "schemas":
                pairs.add(Rename("Schema names", name, use))
            case "schemas_replaced":
                pairs.add(Rename("Schemas replaced", name, None))
            case "schemas_unused":
                pairs.add(Rename("Schemas removed as unused", name, None))
                if "reused_for" in row:
                    pairs.add(Rename("Schema names used again", name, None))
    return pairs

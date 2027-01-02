"""The client's request and response types are generated from the specifications.

``app/src/api/types.ts`` is what ``scripts.generate_app_types`` renders from the Core
and App specifications and the vault configuration schemas. These tests hold the
committed file to that, pin the rendering rules on small invented schemas, and keep the
client's own types to a closed list.
"""

from __future__ import annotations

import re
from typing import Any, Final

import pytest

from scripts import generate_app_types as generator

APP_TYPES = generator.TARGET.with_name("appTypes.ts")

# What the client defines for itself, and why no specification could supply it.
CLIENT_TYPES: Final[dict[str, str]] = {
    "VaultUnavailableReason": "a name for one generated property's values",
    "BulkItemErrorEnvelope": "published as an open object",
    "VaultConfig": "the sections and the version, which two documents publish",
    "DefaultVaultConfig": "published as an open object",
    "REABSTRACT_FAILURE_OUTCOMES": "a grouping of generated values",
}


def _specs(**schemas: dict[str, Any]) -> dict[str, Any]:
    return {generator.CORE: {"components": {"schemas": schemas}}}


@pytest.fixture
def render(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Render invented Core components; the first one is the type the client names."""

    def run(
        omitted_arms: dict | None = None,
        omitted_properties: dict | None = None,
        widened: dict | None = None,
        own_properties_only: dict | None = None,
        **schemas: dict[str, Any],
    ) -> str:
        name = next(iter(schemas))
        monkeypatch.setattr(
            generator, "TYPES", {name: (generator.CORE, f"/components/schemas/{name}")}
        )
        monkeypatch.setattr(generator, "OMITTED_ARMS", omitted_arms or {})
        monkeypatch.setattr(generator, "OMITTED_PROPERTIES", omitted_properties or {})
        monkeypatch.setattr(generator, "WIDENED", widened or {})
        monkeypatch.setattr(generator, "OWN_PROPERTIES_ONLY", own_properties_only or {})
        for table in ("EVENTS", "QUERIES"):
            monkeypatch.setattr(generator, table, {})
        monkeypatch.setattr(generator, "ERROR_CODES", ())
        return generator.render(_specs(**schemas)).removeprefix(generator.HEADER).strip()

    return run


def _object(required: tuple[str, ...] = (), **properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "required": list(required), "properties": properties}


def _ref(name: str) -> dict[str, str]:
    return {"$ref": f"#/components/schemas/{name}"}


def test_the_committed_file_matches_the_specifications() -> None:
    assert generator.TARGET.read_text(encoding="utf-8") == generator.render(), (
        "run python -m scripts.generate_app_types --write"
    )


def test_the_check_refuses_a_stale_file(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "types.ts"
    monkeypatch.setattr(generator, "TARGET", target)
    monkeypatch.setattr(generator, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(generator, "render", lambda: "current\n")
    target.write_text("current\n")
    assert generator.main(["--check"]) == 0
    target.write_text("stale\n")
    assert generator.main(["--check"]) == 1
    assert "--write" in capsys.readouterr().err
    assert generator.main(["--write"]) == 0
    assert target.read_text() == "current\n"


def test_a_property_is_optional_exactly_when_it_is_not_required(render: Any) -> None:
    text = render(
        Row=_object(
            ("a", "b"),
            a={"type": "string"},
            b={"type": ["integer", "null"]},
            c={"type": "boolean"},
            d={"type": ["string", "null"]},
        )
    )
    assert text == (
        "export interface Row {\n"
        "  a: string;\n"
        "  b: number | null;\n"
        "  c?: boolean;\n"
        "  d?: string | null;\n"
        "}"
    )


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "number"}, "number"),
        ({"enum": ["x", "y"]}, "'x' | 'y'"),
        ({"type": "boolean", "enum": [True]}, "true"),
        ({"const": "x"}, "'x'"),
        ({"type": "number", "enum": [0, 0.5, 1]}, "0 | 0.5 | 1"),
        ({"type": "number", "const": 1}, "1"),
        ({"type": "integer", "enum": [1, 2]}, "1 | 2"),
        ({"type": ["string", "null"], "enum": ["x", "y"]}, "'x' | 'y'"),
        ({"type": ["string", "null"], "enum": ["x", None]}, "'x' | null"),
        ({}, "unknown"),
        ({"type": "object"}, "Record<string, unknown>"),
        ({"type": "object", "additionalProperties": {"type": "integer"}}, "Record<string, number>"),
        ({"type": "object", "propertyNames": {"enum": ["x"]}}, "Partial<Record<'x', unknown>>"),
        ({"type": "object", "propertyNames": {"pattern": "^x"}}, "Record<string, unknown>"),
        ({"type": "string", "not": {"pattern": "x"}}, "string"),
        ({"type": "array", "items": {"type": "string"}}, "string[]"),
        ({"type": "array", "items": {"enum": ["x", "y"]}}, "('x' | 'y')[]"),
        ({"anyOf": [{"type": "string"}, {"type": "null"}]}, "string | null"),
        ({"anyOf": [_ref("Kind"), {"type": "string", "pattern": "^t3:[a-z]+$"}]},
         "Kind | `t3:${string}`"),
        ({"type": "array", "items": _ref("Row")}, "Row[]"),
        (_ref("Id"), "string"),
    ],
)  # fmt: skip
def test_each_schema_form_has_one_rendering(
    render: Any, schema: dict[str, Any], expected: str
) -> None:
    text = render(
        Row=_object(("p",), p=schema),
        Kind={"type": "string", "enum": ["x"]},
        Id={"type": "string", "pattern": "^[0-9a-f]+$"},
    )
    assert re.search(r"^  p: (.*);$", text, re.M)[1] == expected


def test_a_component_reached_by_reference_is_declared(render: Any) -> None:
    text = render(Row=_object(p=_ref("Inner")), Inner=_object(q={"type": "string"}))
    assert "export interface Inner {\n  q?: string;\n}" in text


@pytest.mark.parametrize("schema", [{"allOf": [_ref("Row")]}, {"type": "file"}])
def test_an_unknown_schema_form_is_refused(render: Any, schema: dict[str, Any]) -> None:
    with pytest.raises(generator.UnsupportedSchemaError):
        render(Row=_object(p=schema))


def test_an_exception_applies_only_where_it_names(render: Any) -> None:
    row = _object(
        p={"anyOf": [_ref("Kept"), _ref("Dropped")]}, q={"type": "string"}, r={"enum": ["x"]}
    )
    text = render(
        omitted_arms={("Row", "p"): (("Dropped",), "reason")},
        omitted_properties={("Row", "q"): "reason"},
        widened={("Row", "r"): ("string", "reason")},
        Row=row,
        Kept=_object(q={"type": "string"}),
        Dropped=_object(q={"type": "string"}),
    )
    assert text == (
        "export interface Row {\n  p?: Kept;\n  r?: 'x' | string;\n}\n\n"
        "export interface Kept {\n  q?: string;\n}"
    )


@pytest.mark.parametrize("kind", ["omitted_arms", "omitted_properties", "widened"])
def test_an_exception_that_matches_nothing_is_refused(render: Any, kind: str) -> None:
    entry = {"omitted_arms": (("X",), "r"), "omitted_properties": "r", "widened": ("X", "r")}
    with pytest.raises(generator.UnsupportedSchemaError, match="gone"):
        render(**{kind: {("Row", "gone"): entry[kind]}}, Row=_object(p={"type": "string"}))


def test_an_omitted_component_the_property_no_longer_holds_is_refused(render: Any) -> None:
    with pytest.raises(generator.UnsupportedSchemaError, match="Dropped"):
        render(
            omitted_arms={("Row", "p"): (("Dropped", "Other"), "reason")},
            Row=_object(p={"anyOf": [_ref("Kept"), _ref("Other")]}),
            Kept=_object(q={"type": "string"}),
            Other=_object(q={"type": "string"}),
        )


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ({"enum": ["x"]}, {"enum": ["x", "y"]}),
        ({"enum": ["x"]}, {"enum": ["x", None]}),
        ({"enum": ["x"]}, {"type": "integer"}),
        ({"enum": ["x"]}, {"type": "object"}),
    ],
)
def test_a_change_to_a_widened_property_still_shows(
    render: Any, before: dict[str, Any], after: dict[str, Any]
) -> None:
    widened = {("Row", "p"): ("string", "reason")}
    assert render(widened=widened, Row=_object(p=before)) != render(
        widened=widened, Row=_object(p=after)
    )


@pytest.mark.parametrize("schema", [{"type": "string"}, {"type": ["integer", "string"]}, {}])
def test_widening_what_the_schema_already_allows_is_refused(
    render: Any, schema: dict[str, Any]
) -> None:
    with pytest.raises(generator.UnsupportedSchemaError, match="already allows string"):
        render(widened={("Row", "p"): ("string", "reason")}, Row=_object(p=schema))


@pytest.mark.parametrize(
    "keyword",
    ["allOf", "anyOf", "oneOf", "$ref", "if", "not", "patternProperties", "dependentSchemas"],
)
@pytest.mark.parametrize("nested", [False, True])
def test_properties_beside_a_combining_keyword_are_refused(
    render: Any, keyword: str, nested: bool
) -> None:
    """Rendering the listed properties alone would leave out what the keyword adds."""
    part: Any = [_object(q={})] if keyword.endswith("Of") else _object(q={})
    combined = _object(p={"type": "string"}) | {keyword: "#/x" if keyword == "$ref" else part}
    with pytest.raises(generator.UnsupportedSchemaError, match=re.escape(keyword)):
        render(Row=_object(r=combined) if nested else combined)


@pytest.mark.parametrize(
    "part",
    [
        {"oneOf": [_ref("Arm")]},
        {"allOf": [{"if": _object(p={"const": "x"}), "then": _object(r={"const": "y"})}]},
    ],
)
def test_a_listed_type_may_combine_only_its_own_properties(
    render: Any, part: dict[str, Any]
) -> None:
    listed = {"own_properties_only": {"Row": "reason"}}
    own = _object(p={"type": "string"}, r={"type": "string"})
    arm = _object(p={"const": "x"})
    assert "  p?: string;\n  r?: string;\n}" in render(**listed, Row=own | part, Arm=arm)
    with pytest.raises(generator.UnsupportedSchemaError, match="'r'"):
        render(
            **listed,
            Row=_object(p={"type": "string"}) | part,
            Arm=_object(p={}, r={}),
        )
    with pytest.raises(generator.UnsupportedSchemaError, match="match nothing: .'Row'"):
        render(**listed, Row=own, Arm=arm)


@pytest.mark.parametrize(
    "schema",
    [
        pytest.param(_object(q={}) | {"additionalProperties": {}}, id="others of any kind"),
        pytest.param(
            _object(q={}) | {"additionalProperties": {"type": "string"}}, id="others of one kind"
        ),
        pytest.param(
            _object(q={}) | {"propertyNames": {"enum": ["q"]}}, id="names beside properties"
        ),
        pytest.param(_object(("gone",), q={}), id="required but not listed"),
        pytest.param({"type": "object", "required": ["gone"]}, id="required, none listed"),
        pytest.param({"properties": {"q": {}}}, id="properties without a type"),
        pytest.param({"type": "string", "properties": {"q": {}}}, id="properties of a string"),
        pytest.param({"type": "string", "items": {}}, id="items of a string"),
        pytest.param({"type": "array", "prefixItems": [{}]}, id="unread keyword"),
        pytest.param({"type": "string", "nullable": True}, id="older nullable form"),
        pytest.param({"type": "string", "not": {"const": "x"}}, id="values ruled out"),
        pytest.param({"$ref": "#/components/schemas/Id", "type": "null"}, id="type beside $ref"),
        pytest.param({"anyOf": [{"type": "string"}], "type": "null"}, id="type beside anyOf"),
        pytest.param({"anyOf": [{}], "oneOf": [{}]}, id="anyOf beside oneOf"),
        pytest.param({"enum": ["x"], "type": "integer"}, id="type other than enum"),
        pytest.param({"const": "x", "type": "integer"}, id="type other than const"),
        pytest.param({"enum": ["x"], "const": "x"}, id="enum beside const"),
    ],
)
@pytest.mark.parametrize("place", ["property", "component"])
def test_a_form_that_would_go_unwritten_is_refused(
    render: Any, place: str, schema: dict[str, Any]
) -> None:
    """Ignored, it could change in a specification and leave the generated file the same."""
    used = schema if place == "property" else _ref("Used")
    with pytest.raises(generator.UnsupportedSchemaError):
        render(Row=_object(p=used), Used=schema, Id={"type": "string"})


@pytest.mark.parametrize(
    ("schema", "value"),
    [
        ({"type": "integer", "enum": [1, 0.5]}, "0.5"),
        ({"type": "number", "enum": [1, True]}, "True"),
        ({"type": "string", "enum": ["x", None]}, "None"),
        ({"type": "array", "const": ["x"]}, "['x']"),
        ({"const": ["x"]}, "['x']"),
        ({"enum": ["x", {"a": 1}]}, "{'a': 1}"),
    ],
)
def test_a_value_that_cannot_be_written_is_named(
    render: Any, schema: dict[str, Any], value: str
) -> None:
    with pytest.raises(generator.UnsupportedSchemaError, match=re.escape(f"the value {value}")):
        render(Row=_object(p=schema))


@pytest.mark.parametrize("keyword", ["deprecated", "readOnly", "$comment", "multipleOf"])
@pytest.mark.parametrize("component", [False, True])
def test_a_refused_keyword_says_what_to_do(
    render: Any, monkeypatch: pytest.MonkeyPatch, keyword: str, component: bool
) -> None:
    """Following the message is enough: listed, the keyword changes nothing."""
    plain = _object(q={"type": "string"}) if component else {"type": "number"}
    marked = plain | {keyword: 1}
    expected = rf"{re.escape(keyword)}.*add it to _NOT_WRITTEN.*rendering"
    with pytest.raises(generator.UnsupportedSchemaError, match=expected):
        render(Row=marked if component else _object(p=marked))
    monkeypatch.setattr(generator, "_NOT_WRITTEN", generator._NOT_WRITTEN | {keyword})
    assert render(Row=marked if component else _object(p=marked)) == render(
        Row=plain if component else _object(p=plain)
    )


def test_a_nullable_object_is_written_in_place_and_refused_as_a_component(render: Any) -> None:
    """A property can be ``{ ... } | null``; an interface cannot."""
    nullable = _object(q={"type": "string"}) | {"type": ["object", "null"]}
    assert "  p?: {\n    q?: string;\n  } | null;" in render(Row=_object(p=nullable))
    with pytest.raises(generator.UnsupportedSchemaError, match="Used is not always an object"):
        render(Row=_object(p=_ref("Used")), Used=nullable)


@pytest.mark.parametrize(
    ("change", "expected"),
    [({"type": ["string", "null"]}, "string | null"), ({"enum": ["t3:a"]}, "'t3:a'")],
)
def test_a_prefix_is_written_only_for_a_plain_string(
    render: Any, change: dict[str, Any], expected: str
) -> None:
    arm = {"type": "string", "pattern": "^t3:[a-z]+$"}
    assert "p?: `t3:${string}`;" in render(Row=_object(p={"anyOf": [arm]}))
    assert f"p?: {expected};" in render(Row=_object(p={"anyOf": [arm | change]}))


def _stream(description: str) -> dict[str, Any]:
    body = {"schema": {"type": "string", "description": description}}
    return {
        generator.CORE: {
            "paths": {"/s": {"post": {"responses": {"200": {"content": {
                "text/event-stream": body
            }}}}}},
            "components": {"schemas": {"Step": _object(a={}), "End": _object(b={})}},
        }
    }  # fmt: skip


@pytest.fixture
def one_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("TYPES", "OMITTED_ARMS", "OMITTED_PROPERTIES", "WIDENED", "OWN_PROPERTIES_ONLY"):
        monkeypatch.setattr(generator, name, {})
    monkeypatch.setattr(generator, "QUERIES", {})
    monkeypatch.setattr(generator, "ERROR_CODES", ())
    address = (generator.CORE, "/paths/~1s/post/responses/200")
    monkeypatch.setattr(generator, "EVENTS", {"Event": address})


@pytest.mark.usefixtures("one_stream")
def test_a_stream_carries_the_events_its_description_names() -> None:
    both = generator.render(_stream("components.schemas.Step, then components.schemas.End."))
    assert "export type Event = Step | End;" in both
    assert "export interface End {\n  b?: unknown;\n}" in both
    one = generator.render(_stream("components.schemas.Step."))
    assert "export type Event = Step;" in one
    assert "interface End" not in one


@pytest.mark.usefixtures("one_stream")
@pytest.mark.parametrize("text", ["components.schemas.Gone.", "Events.", ""])
def test_a_stream_naming_no_published_event_is_refused(text: str) -> None:
    with pytest.raises(generator.UnsupportedSchemaError, match="Event: its stream names"):
        generator.render(_stream(text))


def test_every_event_type_arrives_on_a_stream() -> None:
    """An event no stream names any more would leave the client reading what never comes.

    An event's declaration is found by its name, so name each one ``...Event`` in
    ``TYPES`` when the specification does not.
    """
    text = generator.render()
    unions = [
        re.search(rf"^export type {name} = (.*);$", text, re.M)[1] for name in generator.EVENTS
    ]
    carried = {event for union in unions for event in union.split(" | ")}
    assert carried == set(re.findall(r"^export interface (\w+Event) ", text, re.M))


def test_one_name_for_two_different_shapes_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The specifications each have their own components, and may use one name twice."""
    specs = generator.load_specs()
    monkeypatch.delitem(generator.TYPES, "AppIngestPreview")
    with pytest.raises(generator.UnsupportedSchemaError, match="IngestPreview"):
        generator.render(specs)


def _query_specs(*parameters: dict[str, Any]) -> dict[str, Any]:
    return {
        generator.CORE: {
            "paths": {"/q": {"get": {"parameters": list(parameters)}}},
            "components": {"parameters": {"Id": {"name": "id", "in": "path"}}, "schemas": {}},
        }
    }


@pytest.fixture
def one_query(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("TYPES", "EVENTS", "OMITTED_ARMS", "OMITTED_PROPERTIES", "WIDENED"):
        monkeypatch.setattr(generator, name, {})
    monkeypatch.setattr(generator, "OWN_PROPERTIES_ONLY", {})
    monkeypatch.setattr(generator, "ERROR_CODES", ())
    monkeypatch.setattr(generator, "QUERIES", {"Query": (generator.CORE, "/paths/~1q/get")})


@pytest.mark.usefixtures("one_query")
def test_a_query_declares_the_query_parameters_alone() -> None:
    text = generator.render(
        _query_specs(
            {"$ref": "#/components/parameters/Id"},
            {"name": "X-Header", "in": "header", "schema": {"type": "string"}},
            {"name": "a", "in": "query", "required": True, "schema": {"type": "string"}},
            {"name": "b", "in": "query", "schema": {"type": "integer"}},
        )
    )
    assert "export interface Query {\n  a: string;\n  b?: number;\n}" in text


@pytest.mark.usefixtures("one_query")
def test_a_query_with_no_query_parameter_is_refused() -> None:
    with pytest.raises(generator.UnsupportedSchemaError, match="Query"):
        generator.render(_query_specs({"$ref": "#/components/parameters/Id"}))


def test_a_code_only_one_server_publishes_is_refused() -> None:
    specs = generator.load_specs()
    source, pointer = generator.ERROR_CODES[1]
    mapping = specs[source]["components"]["schemas"]["ErrorResponse"]["discriminator"]["mapping"]
    assert pointer.endswith("ErrorResponse/discriminator/mapping")
    del mapping["auth_required"]
    with pytest.raises(generator.UnsupportedSchemaError, match="auth_required"):
        generator.render(specs)


@pytest.mark.parametrize(
    ("table", "name"),
    [("TYPES", "VaultStats"), ("EVENTS", "IngestEvent"), ("QUERIES", "PendingMetadataQuery")],
)
def test_an_address_that_publishes_nothing_is_named(
    monkeypatch: pytest.MonkeyPatch, table: str, name: str
) -> None:
    monkeypatch.setitem(getattr(generator, table), name, (generator.CORE, "/paths/~1gone/get"))
    with pytest.raises(generator.UnsupportedSchemaError, match=rf"/paths/~1gone/get.*{name}"):
        generator.render()


def test_a_missing_error_code_list_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(generator, "ERROR_CODES", ((generator.CORE, "/components/gone"),))
    with pytest.raises(generator.UnsupportedSchemaError, match=r"/components/gone.*ERROR_CODES"):
        generator.render()


def test_a_reference_to_nothing_is_not_called_listed(render: Any) -> None:
    with pytest.raises(generator.UnsupportedSchemaError, match="schemas/Gone, which a schema"):
        render(Row=_object(p=_ref("Gone")))


def _addresses(source: str) -> tuple[list[str], list[str]]:
    """The server addresses in TypeScript source, and the lines naming one unreadably.

    An address is a whole string, or a template whose interpolations become ``{}``; its
    query is dropped. Comments are not read. An address after an interpolation, as in
    ``${base}/app/x``, has no readable beginning, so its line is returned instead.
    """
    source = re.sub(r"/\*.*?\*/|(?<![:'\"`])//[^\n]*", "", source, flags=re.S)
    addresses, unread = [], []
    for mention in re.finditer(r"/sage_vaults\b|(?<=['\"`}])/app/", source):
        quote, address, depth = source[mention.start() - 1], "", 0
        at = mention.start()
        while quote in "'\"`" and at < len(source) and (depth or source[at] != quote):
            if not depth and source.startswith("${", at):
                address, depth, at = address + "{}", 1, at + 2
                continue
            depth += (source[at] == "{") - (source[at] == "}") if depth else 0
            address += "" if depth or source[at] == "}" else source[at]
            at += 1
        if address:
            addresses.append(address.partition("?")[0])
        else:
            start = source.rfind("\n", 0, mention.start()) + 1
            unread.append(source[start:].partition("\n")[0].strip())
    return addresses, unread


@pytest.mark.parametrize(
    ("source", "addresses"),
    [
        ("get('/app/scan');", ["/app/scan"]),
        ("get(`/sage_vaults/${segment(id)}/edges`);", ["/sage_vaults/{}/edges"]),
        ("get(`/sage_vaults?${queryString({ limit: 1, q: { a: 1 } })}`);", ["/sage_vaults"]),
        ("get(`/sage_vaults/${segment({ id })}/edges`);", ["/sage_vaults/{}/edges"]),
        ("get(`/sage_vaults/${id ? `${id}` : 'x'}/edges`);", ["/sage_vaults/{}/edges"]),
        ("get(url); // as '/app/gone' was", []),
        ("// '/app/gone'\n/* `/sage_vaults/gone`\n */ get('/app/scan');", ["/app/scan"]),
        ("get('https://host'); get('/app/scan');", ["/app/scan"]),
        ("import x from '../app/x';", []),
    ],
)
def test_an_address_is_read_however_it_is_written(source: str, addresses: list[str]) -> None:
    assert _addresses(source) == (addresses, [])


@pytest.mark.parametrize("path", ["/app/scan", "/sage_vaults"])
def test_an_address_without_a_readable_beginning_is_reported(path: str) -> None:
    assert _addresses(f"a();\n  get(`${{base}}{path}`);") == ([], [f"get(`${{base}}{path}`);"])


def test_every_address_the_client_calls_is_published() -> None:
    """The type-check cannot see an address, so each one is compared with the paths."""
    published = {
        re.sub(r"\{\w+\}", "{}", path)
        for name in (generator.CORE, generator.APP)
        for path in generator.load_specs()[name]["paths"]
    }
    source = generator.REPO_ROOT / "app" / "src"
    read = 0
    unpublished: list[str] = []
    unread: list[str] = []
    for file in sorted(source.rglob("*.ts*")):
        name = file.relative_to(source).as_posix()
        if "test" in name:
            continue
        addresses, lines = _addresses(file.read_text(encoding="utf-8"))
        read += len(addresses)
        unpublished += [f"{name}: {each}" for each in addresses if each not in published]
        unread += [f"{name}: {line}" for line in lines]
    assert not unpublished, "neither specification publishes these addresses"
    assert not unread, "write each address as one string, so that it can be compared"
    assert read > 20


def _exports(source: str) -> set[str]:
    """The names a module exports, refusing an export written in any form but three."""
    source = re.sub(r"/\*.*?\*/|//[^\n]*", "", source, flags=re.S)
    names = []
    for statement in re.findall(r"\bexport\b[^\n]*", source):
        name = re.match(r"export (?:interface|type|const) (\w+)", statement)
        assert name, f"write this as an interface, type or const: {statement}"
        names.append(name[1])
    return set(names)


@pytest.mark.parametrize(
    "statement",
    [
        "export enum Extra { A }",
        "export class Extra {}",
        "export type { Document } from './types';",
        "export declare interface Extra { a: string }",
        "export * from './types';",
        "export { Extra };",
        "export default Extra;",
        "const a = 1; export enum Extra { A }",
    ],
)
def test_an_export_in_another_form_is_refused(statement: str) -> None:
    source = APP_TYPES.read_text(encoding="utf-8")
    with pytest.raises(AssertionError, match="write this as"):
        _exports(f"{source}\n{statement}\n")


def test_the_client_defines_only_the_types_listed() -> None:
    source = APP_TYPES.read_text(encoding="utf-8")
    exported = _exports(source)
    assert exported == set(CLIENT_TYPES)
    generated = re.findall(r"^export \w+ (\w+)", generator.render(), re.M)
    assert not exported & set(generated)

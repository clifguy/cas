"""Generate the web client's request and response types from the API specifications.

``app/src/api/types.ts`` holds one TypeScript declaration for each shape the client
exchanges with the server, derived from the Core and App specifications and from the
vault configuration schemas the Core specification delegates to (CAS-ADR-008). A test
compares the committed file with what this module renders.

A property is optional exactly when its schema does not require it.

Usage::

    python -m scripts.generate_app_types           # print the file
    python -m scripts.generate_app_types --write   # rewrite the committed file
    python -m scripts.generate_app_types --check   # exit 1 if the file is stale
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Final

import yaml

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[1]
TARGET: Final[Path] = REPO_ROOT / "app" / "src" / "api" / "types.ts"

CORE: Final[str] = "sage/sage_core_api.openapi.yaml"
APP: Final[str] = "cas_app_api.openapi.yaml"
CONFIG: Final[str] = "sage/vault_config.schema.json"
SOURCES: Final[tuple[str, ...]] = (
    CORE,
    APP,
    CONFIG,
    "sage/document_types.schema.json",
    "sage/lifecycle.schema.json",
)

HEADER: Final[str] = (
    "// Generated from docs/fs by scripts/generate_app_types.py; do not edit.\n"
    "// Types the client defines for itself are in appTypes.ts.\n"
)

_COMPONENTS: Final[str] = "/components/schemas/"

# A schema's address: the source file and the JSON pointer inside it.
Address = tuple[str, str]


def _core(name: str) -> Address:
    return (CORE, _COMPONENTS + name)


def _app(name: str) -> Address:
    return (APP, _COMPONENTS + name)


# The declarations the client uses, by the name it uses. A component one of these
# refers to is declared too, under its own name unless it is listed here.
TYPES: Final[dict[str, Address]] = {
    # Vaults
    "VaultListResponse": _core("VaultListResponse"),
    "VaultSummary": _core("VaultSummary"),
    "DocTypeEntry": _core("VaultDocTypeEntry"),
    "LifecycleState": _core("VaultLifecycleState"),
    "AdapterInfo": _core("VaultAdapterInfo"),
    "VaultStats": _core("VaultStatsResponse"),
    "CreateVaultRequest": _core("CreateVaultRequest"),
    "UpdateVaultConfigRequest": _core("UpdateVaultConfigRequest"),
    "UpdateConfigResponse": _core("UpdateVaultConfigResponse"),
    # Vault configuration: the Core specification publishes the sections as defined by
    # the configuration schemas.
    "VaultConfigSections": (CONFIG, ""),
    "VaultIdentityConfig": (CONFIG, "/properties/vault"),
    "VaultAbstractionConfig": (CONFIG, "/properties/abstraction"),
    "DocumentTypesConfig": ("sage/document_types.schema.json", ""),
    "DocTypeConfig": ("sage/document_types.schema.json", "/properties/doc_types/items"),
    "LifecycleConfig": ("sage/lifecycle.schema.json", ""),
    "LifecycleStateConfig": ("sage/lifecycle.schema.json", "/properties/states/items"),
    "LifecycleTransitionConfig": ("sage/lifecycle.schema.json", "/properties/transitions/items"),
    "VaultConfigResponse": (
        CORE,
        "/paths/~1sage_vaults~1{vault_id}~1config/get/responses/200/content"
        "/application~1json/schema",
    ),
    # Documents
    "Document": _core("Document"),
    "OpenDocumentResponse": _core("OpenDocumentResponse"),
    "DocumentDownloadUrlResponse": _core("DocumentDownloadUrlResponse"),
    "UpdateMetadataRequest": _core("UpdateMetadataRequest"),
    "ReprocessingRequest": _core("ReprocessingRequest"),
    "ReabstractStartedResponse": _core("ReabstractStartedResponse"),
    # Search
    "DiscoverRequest": _core("DiscoverRequest"),
    "DiscoverResponse": _core("DiscoverResponse"),
    # Graph
    "ChainResponse": _core("ChainResponse"),
    "TraverseRequest": _core("TraverseRequest"),
    "TraverseResponse": _core("TraverseResponse"),
    "EdgeVocabulary": _core("EdgeVocabulary"),
    "LinkRequest": _core("LinkRequest"),
    # Review
    "PendingMetadataPage": _core("PendingMetadataPage"),
    "PendingMetadata": _core("PendingMetadataItem"),
    "StagingEdgeListResponse": _core("StagingEdgeListResponse"),
    "StagingEdgeUpdateRequest": _core("StagingEdgeUpdateRequest"),
    "StagingEdgeConfirmResponse": _core("StagingEdgeConfirmResponse"),
    "StagingEdgeDismissResponse": _core("StagingEdgeDismissResponse"),
    # Bulk operations
    "BulkLifecycleRequest": _core("BulkLifecycleRequest"),
    "BulkLifecycleResponse": _core("BulkLifecycleResponse"),
    "BulkMetadataRequest": _core("BulkMetadataRequest"),
    "BulkMetadataResponse": _core("BulkMetadataResponse"),
    "BulkLinkRequest": _core("BulkLinkRequest"),
    "BulkLinkResponse": _core("BulkLinkResponse"),
    # Batch ingest by upload
    "BatchIngestUploadForm": (
        CORE,
        "/paths/~1sage_vaults~1{vault_id}~1documents:batch/post/requestBody/content"
        "/multipart~1form-data/schema",
    ),
    "BatchIngestUploadMetadata": _core("BatchIngestUploadMetadata"),
    "BatchProgressEvent": _core("ProgressEvent"),
    "BatchSummaryEvent": _core("SummaryEvent"),
    "BatchDocumentsCreated": _core("DocumentsCreated"),
    # Maintenance
    "ReabstractRequest": _core("ReabstractRequest"),
    "ReabstractReport": _core("ReabstractReport"),
    "ReabstractProgressEvent": _core("ReabstractProgressEvent"),
    "ReabstractSummaryEvent": _core("ReabstractSummaryEvent"),
    "OptimizeContentStoreReport": _core("OptimizeContentStoreReport"),
    # The web backend's own routes
    "ScanRequest": _app("ScanRequest"),
    "ScanResponse": _app("ScanResponse"),
    "ScanResultItem": _app("ScanResultResponse"),
    "ParsedMetadataItem": _app("ParsedMetadata"),
    "IngestFileItem": _app("IngestFileItem"),
    "AppIngestRequest": _app("IngestRequest"),
    "IngestProgressEvent": _app("ProgressEvent"),
    "IngestSummaryEvent": _app("SummaryEvent"),
    "AppIngestPreview": _app("IngestPreview"),
    "UserClaims": _app("UserClaims"),
    "SessionInfo": _app("SessionInfoResponse"),
    "LoginChallenge": _app("LoginChallengeResponse"),
    # Refusals. Each server publishes its own error body.
    "ErrorResponse": _core("ErrorResponse"),
    "AppErrorResponse": _app("ErrorResponse"),
    "BatchUploadTooLargeErrorDetail": _core("BatchUploadTooLargeErrorDetail"),
    "InvalidParameterErrorDetail": _core("InvalidParameterErrorDetail"),
}


def _stream(source: str, path: str) -> Address:
    return (source, f"/paths/{path.replace('/', '~1')}/post/responses/200")


# What one event of a stream can be. A stream's body is published as a string, and the
# response's description names the components its events conform to.
EVENTS: Final[dict[str, Address]] = {
    "BatchIngestEvent": _stream(CORE, "/sage_vaults/{vault_id}/documents:batch"),
    "ReabstractEvent": _stream(CORE, "/sage_vaults/{vault_id}/maintenance/reabstract-deferred"),
    "IngestEvent": _stream(APP, "/app/ingest"),
}

# The query parameters of the operations the client sends any to.
QUERIES: Final[dict[str, Address]] = {
    "PendingMetadataQuery": (CORE, "/paths/~1sage_vaults~1{vault_id}~1pending-metadata/get"),
    "DefaultVaultConfigQuery": (CORE, "/paths/~1sage_vaults~1default-config/get"),
}

# Where each server lists the codes its refusals carry. Both publish the same ones.
ERROR_CODES: Final[tuple[Address, ...]] = (
    (CORE, _COMPONENTS + "ErrorResponse/discriminator/mapping"),
    (APP, _COMPONENTS + "ErrorResponse/discriminator/mapping"),
)

_FULL_ROWS: Final[str] = "the client asks for full document rows, so no other row arrives"
_ALIAS: Final[str] = "an alias of document_id; the server refuses an item that sends both"
_FIXTURE: Final[str] = "the client's test fixtures hold a value the schema does not allow"
_COMMON: Final[str] = "the client reads only the fields that every refusal has"

# Places where the client's type is deliberately not the schema's, each with the reason.
# (type, property) -> the component the property can also hold and the client never gets.
OMITTED_ARMS: Final[dict[tuple[str, str], tuple[tuple[str, ...], str]]] = {
    ("DiscoverHit", "document"): (("DocumentSummaryLight",), _FULL_ROWS),
    ("DiscoverResponse", "results"): (("EdgeHit", "FacetHit"), _FULL_ROWS),
    ("PendingMetadataPage", "items"): (("DocumentSummaryLight",), _FULL_ROWS),
}
# (type, property) -> why the property is not declared.
OMITTED_PROPERTIES: Final[dict[tuple[str, str], str]] = {
    ("BulkLifecycleItem", "doc_id"): _ALIAS,
    ("BulkMetadataItem", "doc_id"): _ALIAS,
}
# (type, property) -> a type allowed beside the schema's own, and why. Both are written,
# so a change to the schema's type still changes the file.
WIDENED: Final[dict[tuple[str, str], tuple[str, str]]] = {
    ("DiscoverResponse", "mode"): ("string", _FIXTURE),
    ("Document", "pipeline_status"): ("string", _FIXTURE),
    ("UpdateConfigResponse", "status"): ("string", _FIXTURE),
    ("VaultIdentityConfig", "visibility"): ("string", _FIXTURE),
    ("VaultIdentityConfig", "description"): ("null", _FIXTURE),
}
# type -> why its own properties are enough, when its schema also combines others. The
# combined part may narrow those properties; one that adds a property is still refused.
OWN_PROPERTIES_ONLY: Final[dict[str, str]] = {
    "LifecycleTransitionConfig": "the combined part only says which values go together",
    "ErrorResponse": _COMMON,
    "AppErrorResponse": _COMMON,
}

# Keywords that add to or vary a schema's properties.
_COMBINING: Final[frozenset[str]] = frozenset(
    {"$ref", "allOf", "anyOf", "oneOf", "if", "then", "else", "not"}
)
# The keywords each form of schema is written from. The first one present decides the
# form; a schema with none of them is written from its type.
_FORMS: Final[dict[str, frozenset[str]]] = {
    "$ref": frozenset(),
    "oneOf": frozenset(),
    "anyOf": frozenset(),
    "const": frozenset({"type"}),
    "enum": frozenset({"type"}),
}
_TYPE_KEYWORDS: Final[dict[str, frozenset[str]]] = {
    "object": frozenset({"properties", "required", "additionalProperties", "propertyNames"}),
    "array": frozenset({"items"}),
}
# Keywords that leave a schema's shape alone: they limit its values or describe it. Any
# other keyword a form is not written from is refused, so that no change to a schema's
# shape goes unnoticed.
_NOT_WRITTEN: Final[frozenset[str]] = frozenset(
    {
        "$schema",
        "$id",
        "$defs",
        "title",
        "description",
        "default",
        "examples",
        "discriminator",
        "x-mcp-tool-errors",
        "format",
        "pattern",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "minItems",
        "maxItems",
        "uniqueItems",
        "contains",
        "minContains",
        "maxContains",
        "minProperties",
        "maxProperties",
    }
)
# The types a listed value can have. Other values have no TypeScript literal here.
_VALUE_TYPES: Final[dict[type, frozenset[str]]] = {
    str: frozenset({"string"}),
    bool: frozenset({"boolean"}),
    int: frozenset({"integer", "number"}),
    float: frozenset({"number"}),
    type(None): frozenset({"null"}),
}
_EVENT: Final[re.Pattern[str]] = re.compile(r"components\.schemas\.(\w+)")


class UnsupportedSchemaError(ValueError):
    """A schema uses a form this module has no TypeScript rendering for."""


def load_specs(root: Path = REPO_ROOT) -> dict[str, Any]:
    """Every source document, parsed, by its path under ``docs/fs``."""
    return {
        name: yaml.safe_load((root / "docs" / "fs" / name).read_text(encoding="utf-8"))
        for name in SOURCES
    }


class _Renderer:
    def __init__(self, specs: dict[str, Any]) -> None:
        self._specs = specs
        self._names = {id(self._at(address)): name for name, address in TYPES.items()}
        self._pending = list(TYPES.items())
        self._used: set[object] = set()

    def render(self) -> str:
        declared = {name: self._events(name, address) for name, address in EVENTS.items()}
        declared |= {name: self._query(name, address) for name, address in QUERIES.items()}
        if ERROR_CODES:
            declared["ErrorCode"] = self._error_codes()
        while self._pending:
            name, address = self._pending.pop(0)
            text = self._declaration(name, address)
            if declared.setdefault(name, text) != text:
                raise UnsupportedSchemaError(f"{name} differs between specifications; list both")
        listed = {*OMITTED_ARMS, *OMITTED_PROPERTIES, *WIDENED, *OWN_PROPERTIES_ONLY}
        if unused := listed - self._used:
            raise UnsupportedSchemaError(
                f"exceptions that match nothing: {sorted(map(str, unused))}"
            )
        return HEADER + "".join(f"\n{text}\n" for text in declared.values())

    def _at(self, address: Address) -> dict[str, Any]:
        node = self._specs[address[0]]
        try:
            for part in address[1].split("/")[1:]:
                node = node[part.replace("~1", "/").replace("~0", "~")]
        except KeyError:
            tables = (TYPES, EVENTS, QUERIES)
            names = [name for table in tables for name, at in table.items() if at == address]
            names += ["ERROR_CODES"] if address in ERROR_CODES else []
            origin = f"listed for {names}" if names else "which a schema refers to"
            raise UnsupportedSchemaError(
                f"{address[0]} publishes nothing at {address[1]}, {origin}"
            ) from None
        return node

    def _events(self, name: str, address: Address) -> str:
        source = address[0]
        response = self._at(address)
        body = response["content"]["text/event-stream"]
        parts = (response, body, body.get("schema", {}))
        text = " ".join(part.get("description", "") for part in parts)
        events = list(dict.fromkeys(_EVENT.findall(text)))
        published = self._specs[source]["components"]["schemas"]
        if not events or not published.keys() >= set(events):
            raise UnsupportedSchemaError(f"{name}: its stream names {events}, not all published")
        arms = [self._reference(f"#{_COMPONENTS}{event}", source, "") for event in events]
        return f"export type {name} = {_union(arms)};"

    def _query(self, name: str, address: Address) -> str:
        parameters = [
            self._at((address[0], parameter["$ref"][1:])) if "$ref" in parameter else parameter
            for parameter in self._at(address).get("parameters", [])
        ]
        query = [parameter for parameter in parameters if parameter["in"] == "query"]
        if not query:
            raise UnsupportedSchemaError(f"{name}: {address[1]} takes no query parameters")
        schema = {
            "properties": {parameter["name"]: parameter["schema"] for parameter in query},
            "required": [parameter["name"] for parameter in query if parameter.get("required")],
        }
        return f"export interface {name} {self._object(schema, address[0], name, '')}"

    def _error_codes(self) -> str:
        published = [set(self._at(address)) for address in ERROR_CODES]
        if differ := set.union(*published) - set.intersection(*published):
            raise UnsupportedSchemaError(f"not every server publishes the codes {sorted(differ)}")
        return (
            "export type ErrorCode ="
            + "".join(f"\n  | {_literal(code)}" for code in sorted(published[0]))
            + ";"
        )

    def _declaration(self, name: str, address: Address) -> str:
        schema = self._at(address)
        if "properties" in schema:
            if name in OWN_PROPERTIES_ONLY and (combined := _COMBINING & schema.keys()):
                self._used.add(name)
                parts = [schema[key] for key in sorted(combined)]
                if added := self._property_names(parts, address[0]) - schema["properties"].keys():
                    raise UnsupportedSchemaError(f"{name} also combines {sorted(added)}")
                schema = {key: value for key, value in schema.items() if key not in combined}
            self._refuse_unwritten(schema, name)
            if schema["type"] != "object":
                raise UnsupportedSchemaError(f"{name} is not always an object")
            return f"export interface {name} {self._object(schema, address[0], name, '')}"
        return f"export type {name} = {self._shape(schema, address[0], '')};"

    def _property_names(self, node: Any, source: str) -> set[str]:
        """Every property the combined schemas name, at the level of the whole."""
        if isinstance(node, list):
            return set().union(*(self._property_names(part, source) for part in node))
        names = set(node.get("properties", {}))
        if "$ref" in node:
            names |= self._property_names(self._at((source, node["$ref"][1:])), source)
        for key in ("allOf", "anyOf", "oneOf", "if", "then", "else", "not"):
            names |= self._property_names(node.get(key, []), source)
        return names

    def _refuse_unwritten(self, schema: dict[str, Any], where: str) -> None:
        """Refuse a schema that says more about its shape than would be written."""
        form = next((key for key in _FORMS if key in schema), "type")
        kinds = schema.get("type", [])
        kinds = set(kinds if isinstance(kinds, list) else [kinds])
        read = {form} | _FORMS.get(form, frozenset())
        if form == "type":
            read |= set().union(*(_TYPE_KEYWORDS.get(kind, set()) for kind in kinds))
        if "not" in schema and _NOT_WRITTEN.issuperset(schema["not"]):
            read.add("not")  # It rules out some values of the same type.
        if extra := schema.keys() - _NOT_WRITTEN - read:
            raise UnsupportedSchemaError(
                f"{where}: beside {form}, {sorted(extra)} would go unwritten. If a keyword "
                "leaves the shape alone, add it to _NOT_WRITTEN; otherwise give it a rendering"
            )
        if unlisted := set(schema.get("required", [])) - schema.get("properties", {}).keys():
            raise UnsupportedSchemaError(f"{where} requires {sorted(unlisted)}, not listed")
        others = schema.get("additionalProperties")
        described = "propertyNames" in schema or others not in (None, True, False)
        if "properties" in schema and described:
            raise UnsupportedSchemaError(f"{where} lists properties and describes others")
        if form in ("const", "enum"):
            for value in schema["enum"] if form == "enum" else [schema["const"]]:
                allowed = _VALUE_TYPES.get(type(value), frozenset())
                if not allowed & (kinds or allowed):
                    raise UnsupportedSchemaError(
                        f"{where} lists the value {value!r}, which is not a plain value "
                        "of a type the schema allows"
                    )

    def _reference(self, ref: str, source: str, indent: str) -> str:
        file, _, pointer = ref.partition("#")
        if file:
            source = str(Path(source).parent / file)
            if source not in self._specs:
                # A configuration section the client passes through unread.
                return "Record<string, unknown>"
        schema = self._at((source, pointer))
        component = pointer.removeprefix(_COMPONENTS)
        if component != pointer and "/" not in component and {"properties", "enum"} & set(schema):
            if id(schema) not in self._names:
                self._names[id(schema)] = component
                self._pending.append((component, (source, pointer)))
        return self._type(schema, source, indent)

    def _type(
        self, schema: dict[str, Any], source: str, indent: str, omit: dict[str, bool] | None = None
    ) -> str:
        return self._names.get(id(schema)) or self._shape(schema, source, indent, omit)

    def _shape(
        self, schema: dict[str, Any], source: str, indent: str, omit: dict[str, bool] | None = None
    ) -> str:
        self._refuse_unwritten(schema, f"{source}: {str(schema)[:200]}")
        if "$ref" in schema:
            return self._reference(schema["$ref"], source, indent)
        for key in ("oneOf", "anyOf"):
            if key in schema:
                arms = []
                for arm in schema[key]:
                    component = arm.get("$ref", "").rpartition("/")[2]
                    if omit and component in omit:
                        omit[component] = True
                    else:
                        arms.append(_prefixed(arm) or self._type(arm, source, indent))
                return _union(arms)
        if "const" in schema:
            return _literal(schema["const"])
        if "enum" in schema:
            return _union([_literal(value) for value in schema["enum"]])
        kinds = schema.get("type")
        if kinds is None:
            return "unknown"
        kinds = kinds if isinstance(kinds, list) else [kinds]
        return _union([self._kind(kind, schema, source, indent, omit) for kind in kinds])

    def _kind(
        self,
        kind: str,
        schema: dict[str, Any],
        source: str,
        indent: str,
        omit: dict[str, bool] | None,
    ) -> str:
        if kind in ("string", "boolean", "null"):
            return kind
        if kind in ("integer", "number"):
            return "number"
        if kind == "array":
            item = self._type(schema.get("items", {}), source, indent, omit)
            return f"({item})[]" if " | " in item and not item.endswith("}") else f"{item}[]"
        if kind != "object":
            raise UnsupportedSchemaError(f"type {kind!r} in {source}")
        if "properties" in schema:
            return self._object(schema, source, None, indent)
        extra = schema.get("additionalProperties", True)
        value = "unknown" if extra is True else self._type(extra, source, indent)
        names = self._type(schema.get("propertyNames", {}), source, indent)
        if names in ("unknown", "string"):
            return f"Record<string, {value}>"
        return f"Partial<Record<{names}, {value}>>"

    def _object(self, schema: dict[str, Any], source: str, name: str | None, indent: str) -> str:
        inner = indent + "  "
        required = schema.get("required", [])
        lines = []
        for key, value in schema["properties"].items():
            site = (name or "", key)
            if site in OMITTED_PROPERTIES:
                self._used.add(site)
                continue
            omit = dict.fromkeys(OMITTED_ARMS[site][0], False) if site in OMITTED_ARMS else {}
            kind = self._type(value, source, inner, omit)
            if omit:
                self._used.add(site)
                if gone := [component for component, found in omit.items() if not found]:
                    raise UnsupportedSchemaError(f"{site} no longer holds the omitted {gone}")
            if site in WIDENED:
                self._used.add(site)
                extra = WIDENED[site][0]
                if {extra, "unknown"} & set(kind.split(" | ")):
                    raise UnsupportedSchemaError(f"{site} already allows {extra}; drop the entry")
                kind = f"{kind} | {extra}"
            lines.append(f"{inner}{key}{'' if key in required else '?'}: {kind};")
        if schema.get("additionalProperties") is True:
            lines.append(f"{inner}[key: string]: unknown;")
        return "\n".join(["{", *lines, indent + "}"])


def _prefixed(arm: dict[str, Any]) -> str | None:
    """The template type of a union arm whose pattern fixes a ``word:`` prefix."""
    if arm.keys() - _NOT_WRITTEN != {"type"} or arm["type"] != "string":
        return None
    match = re.match(r"\^(\w+:)\[", arm.get("pattern", ""))
    return f"`{match[1]}${{string}}`" if match else None


def _literal(value: object) -> str:
    return "'" + value + "'" if isinstance(value, str) else json.dumps(value)


def _union(arms: list[str]) -> str:
    return "unknown" if "unknown" in arms else " | ".join(dict.fromkeys(arms))


def render(specs: dict[str, Any] | None = None) -> str:
    """The text of ``types.ts`` for these specifications, or for the committed ones."""
    return _Renderer(load_specs() if specs is None else specs).render()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="rewrite the committed file")
    mode.add_argument("--check", action="store_true", help="exit 1 if the file is stale")
    args = parser.parse_args(argv)
    text = render()
    if args.write:
        TARGET.write_text(text, encoding="utf-8")
    elif args.check:
        if TARGET.read_text(encoding="utf-8") != text:
            print(
                f"{TARGET.relative_to(REPO_ROOT)} does not match the specifications; "
                "run python -m scripts.generate_app_types --write",
                file=sys.stderr,
            )
            return 1
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())

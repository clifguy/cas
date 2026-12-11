#!/usr/bin/env python3
"""Classify the difference between two snapshots of the published contract.

CAS-ADR-008 makes every change a patch unless it crosses a minor boundary, and
names a mechanical comparison of the published contract as the primary detector
of the two boundaries a comparison can see:

- **capability** -- a caller can do something it could not do before: a new
  operation or tool, parameter, accepted value, or response field;
- **caller-adaptation** -- a caller must change what it does: a removal, a
  rename, a new required input, a narrowed schema, a changed default.

The published contract is three artifacts: the SAGE Core API and CAS Application
API OpenAPI specifications, and the MCP tool catalog covering both MCP surfaces.
This module compares a pair of snapshots of each and reports every observable
difference as a finding carrying one of those categories. It reads documents
only; resolving which revisions to compare, and what to do with the findings,
belongs to its callers.

**What it cannot see is deliberately left unseen.** Descriptive text --
descriptions, summaries, titles, examples, vendor extensions -- never produces a
finding, and neither do the contract version or the order of keys and set-like
lists. Semantic changes behind an unchanged shape, and every operator-facing
change, are outside any comparison of documents and remain the author's
judgment.

**Where direction is ambiguous it reports the adaptation.** A component schema
may be read by a request and a response at once, so this module does not work
out which side a change reaches: an added property is a capability and a newly
required one an adaptation, wherever they sit. Both categories are minor, so
the classification a finding forces is right either way, and the owner can
downgrade a finding that is not one through the change record's override.

**An added response is classified by what it answers.** An added success
response is a capability; an added refusal -- any status outside 2xx, or an
error code a tool newly publishes -- is an adaptation, because a caller must now
handle it, and so is a removed code a caller already handled. For the same
reason an arm added to a refusal union -- a schema only non-2xx responses
reach -- is an adaptation, while a union widened anywhere else, a success
response included, is a capability. A refusal the server
already returned and the contract merely did not list is a patch, which only
the owner's override can say.

**A deprecation is a finding of its own** (CAS-ADR-008 clause 8). Marking an
operation, parameter, response header, or schema ``deprecated: true`` -- a
schema at any position, the MCP input schemas included -- or opening an MCP tool
or parameter description with ``Deprecated:``, is a caller adaptation: it
announces one. The mark is read only there. Elsewhere ``deprecated`` stays descriptive,
and a description that merely mentions deprecation is text.
DEPRECATION_REQUIRED_KINDS names the adaptations that withdraw or change what
callers use, which must follow a deprecation.

Usage::

    python -m scripts.contract_diff OLD_SPEC.yaml NEW_SPEC.yaml
    python -m scripts.contract_diff --mcp OLD_CATALOG.json NEW_CATALOG.json

Exit status is 0 when the snapshots differ in no contract-visible way, 1 when a
finding is reported.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import yaml

CAPABILITY: Final[str] = "capability"
CALLER_ADAPTATION: Final[str] = "caller-adaptation"

# How an MCP description marks its tool or parameter deprecated: MCP tool
# metadata has no deprecated flag, and a client that truncates descriptions keeps
# the start. A parameter's input schema may also carry JSON Schema's own
# ``deprecated`` flag, which counts as well; the two at one parameter are one
# finding.
DEPRECATED_PREFIX: Final[str] = "Deprecated:"

# The adaptations that withdraw or change something callers use -- a removal (a
# rename is a removal beside an addition), a narrowed input, a changed default --
# and so must follow a deprecation of their target. Held only where the finding
# is a caller adaptation: an optional request body added is a capability.
#
# Left out: an added refusal response and an added or removed error code, which
# the rule's operational form leaves to review; a change that
# cannot coexist with its old form (security, an operation id); and a changed
# shape the comparison cannot read as a withdrawal (a retargeted reference, a
# changed keyword, a replaced schema).
DEPRECATION_REQUIRED_KINDS: Final[frozenset[str]] = frozenset(
    {
        "artifact-removed",
        "operation-removed",
        "tool-removed",
        "tool-moved",
        "parameter-removed",
        "property-removed",
        "component-removed",
        "media-type-removed",
        "header-removed",
        "request-body-removed",
        "request-body-added",
        "response-removed",
        "output-schema-removed",
        "branch-removed",
        "required-parameter-added",
        "parameter-made-required",
        "request-body-made-required",
        "required-added",
        "type-narrowed",
        "enum-value-removed",
        "constraint-tightened",
        "default-changed",
    }
)

# Keywords that describe a schema or operation without constraining it.
_IGNORED_KEYS: Final[frozenset[str]] = frozenset(
    {
        "description",
        "summary",
        "title",
        "example",
        "examples",
        "externalDocs",
        "$comment",
        "$schema",
        "$id",
        "deprecated",
        # Folded into the type set by ``_type_set``.
        "nullable",
    }
)

# Bounds whose lower value admits less, and whose higher value admits less.
_UPPER_BOUNDS: Final[frozenset[str]] = frozenset(
    {"maxLength", "maxItems", "maxProperties", "maximum", "exclusiveMaximum"}
)
_LOWER_BOUNDS: Final[frozenset[str]] = frozenset(
    {"minLength", "minItems", "minProperties", "minimum", "exclusiveMinimum"}
)

# Keywords whose presence constrains and whose absence does not.
_PRESENCE_CONSTRAINTS: Final[frozenset[str]] = frozenset(
    {"pattern", "format", "multipleOf", "uniqueItems", "contentMediaType", "const"}
)

# Keywords whose value is a set: order carries no meaning.
_SET_VALUED: Final[frozenset[str]] = frozenset({"enum", "required", "type"})

_HANDLED_SCHEMA_KEYS: Final[frozenset[str]] = (
    frozenset(
        {
            "$ref",
            "type",
            "enum",
            "properties",
            "required",
            "additionalProperties",
            "items",
            "prefixItems",
            "anyOf",
            "oneOf",
            "allOf",
            "default",
            "$defs",
            "definitions",
        }
    )
    | _UPPER_BOUNDS
    | _LOWER_BOUNDS
    | _PRESENCE_CONSTRAINTS
)

_HTTP_METHODS: Final[tuple[str, ...]] = (
    "get",
    "put",
    "post",
    "delete",
    "patch",
    "options",
    "head",
    "trace",
)


@dataclass(frozen=True)
class Finding:
    """One contract-visible difference and the minor category it falls in."""

    surface: str
    pointer: str
    kind: str
    category: str

    def render(self) -> str:
        return f"{self.category}: {self.kind} at {self.surface}:{self.pointer}"


@dataclass(frozen=True)
class Contract:
    """A snapshot of the published contract; an absent artifact is ``None``."""

    sage_core_api: dict[str, Any] | None
    cas_app_api: dict[str, Any] | None
    mcp_catalog: dict[str, Any] | None


# ---------------------------------------------------------------------------
# Canonical comparison
# ---------------------------------------------------------------------------


def _is_ignored(key: str) -> bool:
    return key in _IGNORED_KEYS or key.startswith("x-")


def _strip(value: Any, key: str | None = None, *, marks: bool = False) -> Any:
    """The value with descriptive keys removed and set-like lists sorted.

    With ``marks``, ``deprecated`` is kept, so two schemas equal but for a
    deprecation still compare unequal.
    """
    if isinstance(value, dict):
        stripped = {
            k: _strip(v, k, marks=marks)
            for k, v in value.items()
            if not _is_ignored(k) or (marks and k == "deprecated")
        }
        types = _type_set(value)
        if types is not None:
            stripped["type"] = sorted(types)
        return stripped
    if isinstance(value, list):
        items = [_strip(v, marks=marks) for v in value]
        if key in _SET_VALUED:
            return sorted(items, key=_canon)
        return items
    return value


def _canon(value: Any, *, marks: bool = False) -> str:
    return json.dumps(_strip(value, marks=marks), sort_keys=True, ensure_ascii=False)


def _diff_deprecated(old: Any, new: Any, pointer: str, out: _Collector) -> None:
    """A ``deprecated: true`` mark newly set or withdrawn on one element."""
    was = isinstance(old, dict) and old.get("deprecated") is True
    now = isinstance(new, dict) and new.get("deprecated") is True
    _report_deprecation(was, now, pointer, out)


def _diff_deprecated_prefix(old: Any, new: Any, pointer: str, out: _Collector) -> None:
    """An MCP description newly opening with, or no longer opening with, the mark."""
    _report_deprecation(_opens_deprecated(old), _opens_deprecated(new), pointer, out)


def _opens_deprecated(node: Any) -> bool:
    description = node.get("description") if isinstance(node, dict) else None
    return isinstance(description, str) and description.startswith(DEPRECATED_PREFIX)


def _report_deprecation(was: bool, now: bool, pointer: str, out: _Collector) -> None:
    if now and not was:
        out.add(pointer, "deprecation-added", CALLER_ADAPTATION)
    elif was and not now:
        out.add(pointer, "deprecation-withdrawn", CAPABILITY)


def _type_set(schema: dict[str, Any]) -> frozenset[str] | None:
    """The types a schema admits, or ``None`` when it does not constrain type.

    The OpenAPI 3.0 ``nullable: true`` is read as admitting ``null``, so moving a
    declaration to the 3.1 ``type: [..., "null"]`` spelling is not a change.
    """
    if "type" not in schema:
        return None
    declared = schema["type"]
    types = set(declared if isinstance(declared, list) else [declared])
    if schema.get("nullable") is True:
        types.add("null")
    return frozenset(types)


# ---------------------------------------------------------------------------
# JSON Schema
# ---------------------------------------------------------------------------


class _Collector:
    def __init__(
        self,
        surface: str,
        old_document: dict[str, Any] | None = None,
        new_document: dict[str, Any] | None = None,
    ) -> None:
        self.surface = surface
        self.old_document = old_document
        self.new_document = new_document
        self.findings: list[Finding] = []
        self._refusal_schemas: frozenset[str] | None = None

    def add(self, pointer: str, kind: str, category: str) -> None:
        finding = Finding(self.surface, pointer, kind, category)
        if finding not in self.findings:
            self.findings.append(finding)

    def is_refusal(self, pointer: str) -> bool:
        """Whether a location describes only refusals: what a non-2xx response carries.

        That is a schema under an operation's non-2xx response, or a component
        schema reached from such a response and from no request and no success
        response.
        """
        parts = pointer.split("/")
        if parts[0] == "paths" and "responses" in parts:
            status = parts[parts.index("responses") + 1]
            return not status.startswith("2")
        if parts[:2] == ["components", "schemas"] and len(parts) > 2:
            if self._refusal_schemas is None:
                self._refusal_schemas = _refusal_schemas(self.new_document or {})
            return parts[2] in self._refusal_schemas
        return False


def _refusal_schemas(spec: dict[str, Any]) -> frozenset[str]:
    """Component schemas reached from a non-2xx response and nothing else."""
    components = spec.get("components") or {}

    def reached(roots: list[Any]) -> set[str]:
        pending: list[str] = []

        def collect(node: Any) -> None:
            if isinstance(node, dict):
                ref = node.get("$ref")
                if isinstance(ref, str) and ref.startswith("#/components/"):
                    pending.append(ref)
                for value in node.values():
                    collect(value)
            elif isinstance(node, list):
                for value in node:
                    collect(value)

        collect(roots)
        seen: set[str] = set()
        while pending:
            ref = pending.pop()
            if ref in seen:
                continue
            seen.add(ref)
            section, _, name = ref.removeprefix("#/components/").partition("/")
            collect((components.get(section) or {}).get(name))
        prefix = "#/components/schemas/"
        return {ref.removeprefix(prefix) for ref in seen if ref.startswith(prefix)}

    refusals: list[Any] = []
    others: list[Any] = []
    for item in (spec.get("paths") or {}).values():
        if not isinstance(item, dict):
            continue
        others.append(item.get("parameters"))
        for method in _HTTP_METHODS:
            operation = item.get(method)
            if not isinstance(operation, dict):
                continue
            others.extend([operation.get("parameters"), operation.get("requestBody")])
            for status, response in (operation.get("responses") or {}).items():
                (others if str(status).startswith("2") else refusals).append(response)
    return frozenset(reached(refusals) - reached(others))


_WIDENING_COMPOSITIONS: Final[tuple[str, ...]] = ("anyOf", "oneOf")
_COMPOSITIONS: Final[frozenset[str]] = frozenset({"anyOf", "oneOf", "allOf"})
COMPOSITION_KEYS: Final[frozenset[str]] = _COMPOSITIONS


def canonical_shape(value: Any) -> str:
    """The shape the comparison matches a composition branch by, prose aside."""
    return _canon(value)


def _sole_composition(schema: dict[str, Any]) -> str | None:
    """The widening composition a schema consists of, when it constrains nothing else."""
    constraining = {key for key in schema if not _is_ignored(key)}
    if len(constraining) == 1:
        (key,) = constraining
        if key in _WIDENING_COMPOSITIONS and isinstance(schema[key], list):
            return key
    return None


def _lift_to_composition(
    old: dict[str, Any], new: dict[str, Any]
) -> tuple[str, list[Any], list[Any]] | None:
    """Read a bare schema opposite a composition as the one-branch composition of itself.

    Declaring a reference nullable moves it inside ``anyOf`` beside a null branch.
    Compared as written, the reference leaves the top level and reads as
    retargeted; compared as branches, the unchanged reference matches and the
    null branch is the widening it is.
    """
    old_key, new_key = _sole_composition(old), _sole_composition(new)
    if new_key and not old_key and not (_COMPOSITIONS & set(old)):
        return new_key, [old], new[new_key]
    if old_key and not new_key and not (_COMPOSITIONS & set(new)):
        return old_key, old[old_key], [new]
    return None


def _diff_schema(old: Any, new: Any, pointer: str, out: _Collector) -> None:
    if _canon(old, marks=True) == _canon(new, marks=True):
        return
    if not isinstance(old, dict) or not isinstance(new, dict):
        out.add(pointer, "schema-changed", CALLER_ADAPTATION)
        return
    _diff_deprecated(old, new, pointer, out)
    lifted = _lift_to_composition(old, new)
    if lifted is not None:
        key, old_branches, new_branches = lifted
        _diff_branches(old_branches, new_branches, key, pointer, out)
        return
    if old.get("$ref") != new.get("$ref"):
        # A reference and the shape it names are the same contract: resolve each
        # side once, against its own document, and report only a change of shape.
        old_shape = _resolve_schema(out.old_document, old)
        new_shape = _resolve_schema(out.new_document, new)
        if _canon(old_shape) != _canon(new_shape):
            out.add(pointer, "ref-retargeted", CALLER_ADAPTATION)
        return

    _diff_type(old, new, pointer, out)
    _diff_enum(old, new, pointer, out)
    _diff_properties(old, new, pointer, out)
    _diff_required(old, new, pointer, out)
    _diff_additional_properties(old, new, pointer, out)
    _diff_bounds(old, new, pointer, out)
    _diff_presence_constraints(old, new, pointer, out)

    if _canon(old.get("default")) != _canon(new.get("default")) or (
        ("default" in old) != ("default" in new)
    ):
        out.add(f"{pointer}/default", "default-changed", CALLER_ADAPTATION)

    for key in ("items",):
        _diff_optional_subschema(old, new, key, pointer, out)
    _diff_positional(old.get("prefixItems"), new.get("prefixItems"), f"{pointer}/prefixItems", out)
    for key in ("anyOf", "oneOf", "allOf"):
        _diff_branches(old.get(key), new.get(key), key, pointer, out)
    for key in ("$defs", "definitions"):
        _diff_named_schemas(old.get(key) or {}, new.get(key) or {}, f"{pointer}/{key}", out)

    for key in sorted((set(old) | set(new)) - _HANDLED_SCHEMA_KEYS):
        if _is_ignored(key):
            continue
        if _canon(old.get(key)) != _canon(new.get(key)) or ((key in old) != (key in new)):
            out.add(f"{pointer}/{key}", "keyword-changed", CALLER_ADAPTATION)
        # The structural walk does not descend into these keywords (``not``,
        # ``patternProperties``, ``if`` and the like), so a deprecation marked
        # anywhere beneath one is read here.
        _diff_marks_beneath(old.get(key), new.get(key), f"{pointer}/{key}", out)


def _diff_marks_beneath(old: Any, new: Any, pointer: str, out: _Collector) -> None:
    """Every deprecation mark newly set or withdrawn in two parallel subtrees."""
    if isinstance(old, dict) and isinstance(new, dict):
        _diff_deprecated(old, new, pointer, out)
        for key in sorted(set(old) & set(new)):
            _diff_marks_beneath(old[key], new[key], f"{pointer}/{key}", out)
    elif isinstance(old, list) and isinstance(new, list):
        for index, (old_item, new_item) in enumerate(zip(old, new, strict=False)):
            _diff_marks_beneath(old_item, new_item, f"{pointer}/{index}", out)


def _diff_type(old: dict[str, Any], new: dict[str, Any], pointer: str, out: _Collector) -> None:
    old_types, new_types = _type_set(old), _type_set(new)
    if old_types == new_types:
        return
    at = f"{pointer}/type"
    if old_types is None:
        out.add(at, "type-narrowed", CALLER_ADAPTATION)
    elif new_types is None or new_types > old_types:
        out.add(at, "type-widened", CAPABILITY)
    else:
        out.add(at, "type-narrowed", CALLER_ADAPTATION)


def _diff_enum(old: dict[str, Any], new: dict[str, Any], pointer: str, out: _Collector) -> None:
    if "enum" not in old and "enum" not in new:
        return
    at = f"{pointer}/enum"
    if "enum" not in old:
        out.add(at, "constraint-tightened", CALLER_ADAPTATION)
        return
    if "enum" not in new:
        out.add(at, "constraint-loosened", CAPABILITY)
        return
    old_values = {_canon(v): v for v in old["enum"]}
    new_values = {_canon(v): v for v in new["enum"]}
    if set(new_values) - set(old_values):
        out.add(at, "enum-value-added", CAPABILITY)
    # One finding per removed value, the value in the pointer, so a deprecation
    # of one value covers the removal of that value and no other. The value is
    # escaped as a JSON Pointer token, so a value holding "/" is never read as
    # the child of a shorter one.
    for key in sorted(set(old_values) - set(new_values)):
        value = old_values[key]
        token = (value if isinstance(value, str) else key).replace("~", "~0").replace("/", "~1")
        out.add(f"{at}/{token}", "enum-value-removed", CALLER_ADAPTATION)


def _diff_properties(
    old: dict[str, Any], new: dict[str, Any], pointer: str, out: _Collector
) -> None:
    old_props = old.get("properties") or {}
    new_props = new.get("properties") or {}
    for name in sorted(set(new_props) - set(old_props)):
        out.add(f"{pointer}/properties/{name}", "property-added", CAPABILITY)
    for name in sorted(set(old_props) - set(new_props)):
        out.add(f"{pointer}/properties/{name}", "property-removed", CALLER_ADAPTATION)
    for name in sorted(set(old_props) & set(new_props)):
        _diff_schema(old_props[name], new_props[name], f"{pointer}/properties/{name}", out)


def _diff_required(old: dict[str, Any], new: dict[str, Any], pointer: str, out: _Collector) -> None:
    old_required = set(old.get("required") or [])
    new_required = set(new.get("required") or [])
    for name in sorted(new_required - old_required):
        out.add(f"{pointer}/required/{name}", "required-added", CALLER_ADAPTATION)
    for name in sorted(old_required - new_required):
        out.add(f"{pointer}/required/{name}", "required-removed", CAPABILITY)


def _diff_additional_properties(
    old: dict[str, Any], new: dict[str, Any], pointer: str, out: _Collector
) -> None:
    old_ap = old.get("additionalProperties", True)
    new_ap = new.get("additionalProperties", True)
    if _canon(old_ap, marks=True) == _canon(new_ap, marks=True):
        return
    at = f"{pointer}/additionalProperties"
    if isinstance(old_ap, dict) and isinstance(new_ap, dict):
        _diff_schema(old_ap, new_ap, at, out)
    elif old_ap is False or new_ap is True:
        out.add(at, "constraint-loosened", CAPABILITY)
    else:
        out.add(at, "constraint-tightened", CALLER_ADAPTATION)


def _diff_bounds(old: dict[str, Any], new: dict[str, Any], pointer: str, out: _Collector) -> None:
    for key in sorted(_UPPER_BOUNDS | _LOWER_BOUNDS):
        if key not in old and key not in new:
            continue
        at = f"{pointer}/{key}"
        if key not in old:
            out.add(at, "constraint-tightened", CALLER_ADAPTATION)
        elif key not in new:
            out.add(at, "constraint-loosened", CAPABILITY)
        elif old[key] != new[key]:
            numeric = all(
                isinstance(v, (int, float)) and not isinstance(v, bool)
                for v in (old[key], new[key])
            )
            if not numeric:
                out.add(at, "constraint-tightened", CALLER_ADAPTATION)
            elif (key in _UPPER_BOUNDS) == (new[key] < old[key]):
                out.add(at, "constraint-tightened", CALLER_ADAPTATION)
            else:
                out.add(at, "constraint-loosened", CAPABILITY)


def _diff_presence_constraints(
    old: dict[str, Any], new: dict[str, Any], pointer: str, out: _Collector
) -> None:
    for key in sorted(_PRESENCE_CONSTRAINTS):
        old_on = key in old and old[key] is not False
        new_on = key in new and new[key] is not False
        at = f"{pointer}/{key}"
        if new_on and (not old_on or _canon(old[key]) != _canon(new[key])):
            out.add(at, "constraint-tightened", CALLER_ADAPTATION)
        elif old_on and not new_on:
            out.add(at, "constraint-loosened", CAPABILITY)


def _diff_optional_subschema(
    old: dict[str, Any], new: dict[str, Any], key: str, pointer: str, out: _Collector
) -> None:
    at = f"{pointer}/{key}"
    if key in old and key in new:
        _diff_schema(old[key], new[key], at, out)
    elif key in new:
        out.add(at, "constraint-tightened", CALLER_ADAPTATION)
    elif key in old:
        out.add(at, "constraint-loosened", CAPABILITY)


def _diff_positional(old: Any, new: Any, pointer: str, out: _Collector) -> None:
    if old is None and new is None:
        return
    if not isinstance(old, list) or not isinstance(new, list) or len(old) != len(new):
        if _canon(old) != _canon(new):
            out.add(pointer, "keyword-changed", CALLER_ADAPTATION)
        return
    for index, (old_item, new_item) in enumerate(zip(old, new, strict=True)):
        _diff_schema(old_item, new_item, f"{pointer}/{index}", out)


def _diff_branches(old: Any, new: Any, key: str, pointer: str, out: _Collector) -> None:
    """Compare composition branches as a multiset.

    Branches identical on both sides are matched first, so reordering or
    inserting a branch does not misreport every later one as changed; the
    unmatched remainders are then paired in order and compared.
    """
    old_list = old if isinstance(old, list) else []
    new_list = new if isinstance(new, list) else []
    if not old_list and not new_list:
        return
    unmatched_new = list(range(len(new_list)))
    unmatched_old: list[int] = []
    for i, branch in enumerate(old_list):
        match = next(
            (
                j
                for j in unmatched_new
                if _canon(new_list[j], marks=True) == _canon(branch, marks=True)
            ),
            None,
        )
        if match is None:
            unmatched_old.append(i)
        else:
            unmatched_new.remove(match)
    for i, j in zip(unmatched_old, unmatched_new, strict=False):
        _diff_schema(old_list[i], new_list[j], f"{pointer}/{key}/{j}", out)
    if key == "allOf":
        # Every allOf branch constrains, so adding one tightens the schema and
        # dropping one loosens it; branch-added and branch-removed name a union.
        for j in unmatched_new[len(unmatched_old) :]:
            out.add(f"{pointer}/{key}/{j}", "constraint-tightened", CALLER_ADAPTATION)
        for i in unmatched_old[len(unmatched_new) :]:
            out.add(f"{pointer}/{key}/{i}", "constraint-loosened", CAPABILITY)
        return
    for j in unmatched_new[len(unmatched_old) :]:
        at = f"{pointer}/{key}/{j}"
        # A widened refusal is a new refusal a caller must now handle.
        category = CAPABILITY if not out.is_refusal(at) else CALLER_ADAPTATION
        out.add(at, "branch-added", category)
    for i in unmatched_old[len(unmatched_new) :]:
        out.add(f"{pointer}/{key}/{i}", "branch-removed", CALLER_ADAPTATION)


def _diff_named_schemas(
    old: dict[str, Any], new: dict[str, Any], pointer: str, out: _Collector
) -> None:
    for name in sorted(set(old) - set(new)):
        out.add(f"{pointer}/{name}", "component-removed", CALLER_ADAPTATION)
    for name in sorted(set(old) & set(new)):
        _diff_schema(old[name], new[name], f"{pointer}/{name}", out)


# ---------------------------------------------------------------------------
# OpenAPI
# ---------------------------------------------------------------------------


def _resolve(spec: dict[str, Any], node: Any, section: str) -> Any:
    """A local ``#/components/<section>/<name>`` reference, followed once."""
    if not isinstance(node, dict) or "$ref" not in node:
        return node
    prefix = f"#/components/{section}/"
    ref = node["$ref"]
    if not isinstance(ref, str) or not ref.startswith(prefix):
        return node
    return ((spec.get("components") or {}).get(section) or {}).get(ref[len(prefix) :], node)


def _resolve_schema(document: dict[str, Any] | None, schema: dict[str, Any]) -> dict[str, Any]:
    """A bare local component-schema reference replaced by the schema it names."""
    if document is None or set(schema) != {"$ref"}:
        return schema
    resolved = _resolve(document, schema, "schemas")
    return resolved if isinstance(resolved, dict) else schema


def _parameters(
    spec: dict[str, Any], path_item: dict[str, Any], operation: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    """An operation's parameters keyed by location and name, path level first."""
    merged: dict[str, dict[str, Any]] = {}
    for raw in [*(path_item.get("parameters") or []), *(operation.get("parameters") or [])]:
        param = _resolve(spec, raw, "parameters")
        if isinstance(param, dict) and "name" in param:
            merged[f"{param.get('in', '')}:{param['name']}"] = param
    return merged


def _diff_parameter(
    old: dict[str, Any], new: dict[str, Any], pointer: str, out: _Collector
) -> None:
    _diff_deprecated(old, new, pointer, out)
    old_required = bool(old.get("required"))
    new_required = bool(new.get("required"))
    if new_required and not old_required:
        out.add(pointer, "parameter-made-required", CALLER_ADAPTATION)
    elif old_required and not new_required:
        out.add(pointer, "parameter-made-optional", CAPABILITY)
    _diff_schema(old.get("schema") or {}, new.get("schema") or {}, f"{pointer}/schema", out)
    for key in sorted((set(old) | set(new)) - {"name", "in", "required", "schema"}):
        if _is_ignored(key):
            continue
        if _canon(old.get(key)) != _canon(new.get(key)):
            out.add(f"{pointer}/{key}", "keyword-changed", CALLER_ADAPTATION)


def _diff_content(old: Any, new: Any, pointer: str, out: _Collector) -> None:
    old_content = old if isinstance(old, dict) else {}
    new_content = new if isinstance(new, dict) else {}
    for media in sorted(set(new_content) - set(old_content)):
        out.add(f"{pointer}/content/{media}", "media-type-added", CAPABILITY)
    for media in sorted(set(old_content) - set(new_content)):
        out.add(f"{pointer}/content/{media}", "media-type-removed", CALLER_ADAPTATION)
    for media in sorted(set(old_content) & set(new_content)):
        _diff_schema(
            (old_content[media] or {}).get("schema") or {},
            (new_content[media] or {}).get("schema") or {},
            f"{pointer}/content/{media}/schema",
            out,
        )


def _diff_request_body(
    old_spec: dict[str, Any],
    new_spec: dict[str, Any],
    old_op: dict[str, Any],
    new_op: dict[str, Any],
    pointer: str,
    out: _Collector,
) -> None:
    old_body = _resolve(old_spec, old_op.get("requestBody"), "requestBodies")
    new_body = _resolve(new_spec, new_op.get("requestBody"), "requestBodies")
    at = f"{pointer}/requestBody"
    if old_body is None and new_body is None:
        return
    if old_body is None:
        required = bool(new_body.get("required"))
        out.add(
            at,
            "request-body-added",
            CALLER_ADAPTATION if required else CAPABILITY,
        )
        return
    if new_body is None:
        out.add(at, "request-body-removed", CALLER_ADAPTATION)
        return
    if new_body.get("required") and not old_body.get("required"):
        out.add(at, "request-body-made-required", CALLER_ADAPTATION)
    elif old_body.get("required") and not new_body.get("required"):
        out.add(at, "request-body-made-optional", CAPABILITY)
    _diff_content(old_body.get("content"), new_body.get("content"), at, out)


def _added_response_category(status: str) -> str:
    """An added success is something a caller can now get; an added refusal is not.

    Every status outside 2xx -- ``default`` and a ``4XX`` range included -- is a
    refusal a caller must now handle. Whether the server already returned it,
    which would make the declaration a patch, is invisible to a comparison of
    documents and is the owner's to say through the change record's override.
    """
    return CAPABILITY if status.startswith("2") else CALLER_ADAPTATION


def _diff_responses(
    old_spec: dict[str, Any],
    new_spec: dict[str, Any],
    old_op: dict[str, Any],
    new_op: dict[str, Any],
    pointer: str,
    out: _Collector,
) -> None:
    old_responses = old_op.get("responses") or {}
    new_responses = new_op.get("responses") or {}
    for status in sorted(set(map(str, new_responses)) - set(map(str, old_responses))):
        out.add(f"{pointer}/responses/{status}", "response-added", _added_response_category(status))
    for status in sorted(set(map(str, old_responses)) - set(map(str, new_responses))):
        out.add(f"{pointer}/responses/{status}", "response-removed", CALLER_ADAPTATION)
    old_by_status = {str(k): v for k, v in old_responses.items()}
    new_by_status = {str(k): v for k, v in new_responses.items()}
    for status in sorted(set(old_by_status) & set(new_by_status)):
        at = f"{pointer}/responses/{status}"
        old_raw, new_raw = old_by_status[status], new_by_status[status]
        if isinstance(old_raw, dict) and isinstance(new_raw, dict):
            if old_raw.get("$ref") != new_raw.get("$ref"):
                out.add(at, "ref-retargeted", CALLER_ADAPTATION)
                continue
        old_response = _resolve(old_spec, old_raw, "responses") or {}
        new_response = _resolve(new_spec, new_raw, "responses") or {}
        _diff_content(old_response.get("content"), new_response.get("content"), at, out)
        _diff_headers(old_response.get("headers"), new_response.get("headers"), at, out)


def _diff_headers(old: Any, new: Any, pointer: str, out: _Collector) -> None:
    """Response headers, compared by case-insensitive name as parameters are."""
    old_headers = {str(k).lower(): v for k, v in (old or {}).items()}
    new_headers = {str(k).lower(): v for k, v in (new or {}).items()}
    for name in sorted(set(new_headers) - set(old_headers)):
        out.add(f"{pointer}/headers/{name}", "header-added", CAPABILITY)
    for name in sorted(set(old_headers) - set(new_headers)):
        out.add(f"{pointer}/headers/{name}", "header-removed", CALLER_ADAPTATION)
    for name in sorted(set(old_headers) & set(new_headers)):
        at = f"{pointer}/headers/{name}"
        old_header = _resolve(out.old_document or {}, old_headers[name], "headers") or {}
        new_header = _resolve(out.new_document or {}, new_headers[name], "headers") or {}
        _diff_deprecated(old_header, new_header, at, out)
        if new_header.get("required") and not old_header.get("required"):
            out.add(at, "header-made-required", CALLER_ADAPTATION)
        elif old_header.get("required") and not new_header.get("required"):
            out.add(at, "header-made-optional", CALLER_ADAPTATION)
        _diff_schema(
            old_header.get("schema") or {}, new_header.get("schema") or {}, f"{at}/schema", out
        )


def _operations(spec: dict[str, Any]) -> dict[tuple[str, str], tuple[dict, dict]]:
    found: dict[tuple[str, str], tuple[dict, dict]] = {}
    for path, item in (spec.get("paths") or {}).items():
        if not isinstance(item, dict):
            continue
        for method in _HTTP_METHODS:
            if isinstance(item.get(method), dict):
                found[(path, method)] = (item, item[method])
    return found


def diff_openapi(old: dict[str, Any], new: dict[str, Any], *, surface: str) -> list[Finding]:
    """Every contract-visible difference between two OpenAPI documents."""
    out = _Collector(surface, old, new)
    old_ops, new_ops = _operations(old), _operations(new)

    for path, method in sorted(set(new_ops) - set(old_ops)):
        out.add(f"paths/{path}/{method}", "operation-added", CAPABILITY)
    for path, method in sorted(set(old_ops) - set(new_ops)):
        out.add(f"paths/{path}/{method}", "operation-removed", CALLER_ADAPTATION)

    for key in sorted(set(old_ops) & set(new_ops)):
        path, method = key
        pointer = f"paths/{path}/{method}"
        (old_item, old_op), (new_item, new_op) = old_ops[key], new_ops[key]
        _diff_deprecated(old_op, new_op, pointer, out)

        old_params = _parameters(old, old_item, old_op)
        new_params = _parameters(new, new_item, new_op)
        for name in sorted(set(new_params) - set(old_params)):
            required = bool(new_params[name].get("required"))
            out.add(
                f"{pointer}/parameters/{name}",
                "required-parameter-added" if required else "parameter-added",
                CALLER_ADAPTATION if required else CAPABILITY,
            )
        for name in sorted(set(old_params) - set(new_params)):
            out.add(f"{pointer}/parameters/{name}", "parameter-removed", CALLER_ADAPTATION)
        for name in sorted(set(old_params) & set(new_params)):
            _diff_parameter(old_params[name], new_params[name], f"{pointer}/parameters/{name}", out)

        _diff_request_body(old, new, old_op, new_op, pointer, out)
        _diff_responses(old, new, old_op, new_op, pointer, out)

        if old_op.get("operationId") != new_op.get("operationId"):
            out.add(f"{pointer}/operationId", "operation-id-changed", CALLER_ADAPTATION)
        if _canon(old_op.get("security")) != _canon(new_op.get("security")):
            out.add(f"{pointer}/security", "security-changed", CALLER_ADAPTATION)

    old_components = old.get("components") or {}
    new_components = new.get("components") or {}
    _diff_named_schemas(
        old_components.get("schemas") or {},
        new_components.get("schemas") or {},
        "components/schemas",
        out,
    )
    for section in ("parameters", "requestBodies", "responses"):
        old_section = old_components.get(section) or {}
        new_section = new_components.get(section) or {}
        for name in sorted(set(old_section) - set(new_section)):
            out.add(f"components/{section}/{name}", "component-removed", CALLER_ADAPTATION)
    if _canon(old_components.get("securitySchemes")) != _canon(
        new_components.get("securitySchemes")
    ) or _canon(old.get("security")) != _canon(new.get("security")):
        out.add("security", "security-changed", CALLER_ADAPTATION)

    return out.findings


# ---------------------------------------------------------------------------
# MCP tool catalog
# ---------------------------------------------------------------------------


def _tools(catalog: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    return {
        (surface, tool["name"]): tool
        for surface, tools in (catalog.get("surfaces") or {}).items()
        for tool in tools
    }


def diff_mcp_catalog(old: dict[str, Any], new: dict[str, Any]) -> list[Finding]:
    """Every contract-visible difference between two MCP tool catalogs.

    A tool's name, input schema, output schema, the refusal codes its error
    schema publishes, and the surface that lists it are contract; its
    description, title, and annotations are not, save that a tool or parameter
    description newly opening with ``Deprecated:`` is a deprecation.
    """
    out = _Collector("mcp")
    old_tools, new_tools = _tools(old), _tools(new)
    added = set(new_tools) - set(old_tools)
    removed = set(old_tools) - set(new_tools)

    moved_to: set[tuple[str, str]] = set()
    for surface, name in sorted(removed):
        destination = next(
            (key for key in sorted(added) if key[1] == name and key not in moved_to), None
        )
        if destination is None:
            out.add(f"{surface}/{name}", "tool-removed", CALLER_ADAPTATION)
        else:
            moved_to.add(destination)
            out.add(f"{surface}/{name}", "tool-moved", CALLER_ADAPTATION)
    for surface, name in sorted(added - moved_to):
        out.add(f"{surface}/{name}", "tool-added", CAPABILITY)

    for key in sorted(set(old_tools) & set(new_tools)):
        surface, name = key
        pointer = f"{surface}/{name}"
        old_tool, new_tool = old_tools[key], new_tools[key]
        _diff_deprecated_prefix(old_tool, new_tool, pointer, out)
        old_inputs = (old_tool.get("inputSchema") or {}).get("properties") or {}
        new_inputs = (new_tool.get("inputSchema") or {}).get("properties") or {}
        for name in sorted(set(old_inputs) & set(new_inputs)):
            _diff_deprecated_prefix(
                old_inputs[name], new_inputs[name], f"{pointer}/inputSchema/properties/{name}", out
            )
        _diff_schema(
            old_tool.get("inputSchema") or {},
            new_tool.get("inputSchema") or {},
            f"{pointer}/inputSchema",
            out,
        )
        old_output, new_output = old_tool.get("outputSchema"), new_tool.get("outputSchema")
        if old_output is None and new_output is not None:
            out.add(f"{pointer}/outputSchema", "output-schema-added", CAPABILITY)
        elif old_output is not None and new_output is None:
            out.add(f"{pointer}/outputSchema", "output-schema-removed", CALLER_ADAPTATION)
        elif old_output is not None:
            _diff_schema(old_output, new_output, f"{pointer}/outputSchema", out)

        old_codes, new_codes = _error_codes(old_tool), _error_codes(new_tool)
        for code in sorted(new_codes - old_codes):
            out.add(f"{pointer}/errors/{code}", "error-code-added", CALLER_ADAPTATION)
        for code in sorted(old_codes - new_codes):
            out.add(f"{pointer}/errors/{code}", "error-code-removed", CALLER_ADAPTATION)

    return out.findings


def _error_codes(tool: dict[str, Any]) -> set[str]:
    """The refusal codes a tool publishes in its error schema's discriminator."""
    schema = (tool.get("_meta") or {}).get("org.sage/errorSchema") or {}
    return set((schema.get("discriminator") or {}).get("mapping") or {})


# ---------------------------------------------------------------------------
# Whole contract
# ---------------------------------------------------------------------------


def diff_contracts(old: Contract, new: Contract) -> tuple[list[Finding], list[str]]:
    """Findings across all three artifacts, and notes on what was not compared.

    An artifact absent from the older snapshot has no baseline and produces a
    note rather than findings: the change that starts publishing an artifact
    declares what already existed. One absent from the newer snapshot is a
    removal of the whole surface.
    """
    findings: list[Finding] = []
    notes: list[str] = []
    pairs = (
        ("sage_core_api", old.sage_core_api, new.sage_core_api),
        ("cas_app_api", old.cas_app_api, new.cas_app_api),
        ("mcp", old.mcp_catalog, new.mcp_catalog),
    )
    for label, old_doc, new_doc in pairs:
        if old_doc is None and new_doc is None:
            continue
        if old_doc is None:
            notes.append(f"{label}: no baseline at the older revision; not compared")
            continue
        if new_doc is None:
            findings.append(Finding(label, "", "artifact-removed", CALLER_ADAPTATION))
            continue
        if label == "mcp":
            findings.extend(diff_mcp_catalog(old_doc, new_doc))
        else:
            findings.extend(diff_openapi(old_doc, new_doc, surface=label))
    return findings, notes


def _load(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    return json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("old", type=Path, help="the older snapshot")
    parser.add_argument("new", type=Path, help="the newer snapshot")
    parser.add_argument(
        "--mcp", action="store_true", help="compare MCP tool catalogs rather than OpenAPI documents"
    )
    args = parser.parse_args(argv)

    old, new = _load(args.old), _load(args.new)
    findings = diff_mcp_catalog(old, new) if args.mcp else diff_openapi(old, new, surface="openapi")
    for finding in findings:
        print(finding.render())
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())

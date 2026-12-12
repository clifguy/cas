"""ROOT Harness schemas name SAGE operations that exist.

A policy's ``permitted_operations`` lists the SAGE operations an agent may
call, and the event-stream and interrupt schemas give SAGE operation names as
examples of what their ``tool_name`` and ``operation`` fields carry. Each name
must be a live operation: a SAGE Core API operationId or a registered MCP tool,
whose names coincide by CAS-ADR-033. A retired name would let a policy grant,
or appear to deny, an operation no surface serves, and would teach a reader of
the event or interrupt schema a name no surface answers to.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from sage._tool_naming import SERVER_ASSIGNMENT
from tests.helpers.spec_loading import load_yaml

_FS = Path(__file__).resolve().parents[2] / "docs" / "fs"
_ROOT = _FS / "root_harness"

#: Properties whose descriptions give SAGE operation names as examples.
_OPERATION_FIELDS = frozenset({"tool_name", "operation"})

#: A parenthesized example list in a description, and the names inside it.
_PARENTHESIZED = re.compile(r"\(([^()]*)\)")
_NAME = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)*\b")
_NOT_NAMES = frozenset({"e", "g", "i"})


def _sage_operation_names() -> set[str]:
    spec = load_yaml(_FS / "sage" / "sage_core_api.openapi.yaml")
    operation_ids = {
        op["operationId"]
        for item in spec["paths"].values()
        for op in item.values()
        if isinstance(op, dict) and "operationId" in op
    }
    return operation_ids | set(SERVER_ASSIGNMENT)


def _example_names(node: object) -> list[str]:
    """SAGE operation names given as examples under an operation field."""
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key in _OPERATION_FIELDS and isinstance(value, dict):
                description = value.get("description", "")
                if "SAGE" in description:
                    for group in _PARENTHESIZED.findall(description):
                        found += [n for n in _NAME.findall(group) if n not in _NOT_NAMES]
            found += _example_names(value)
    elif isinstance(node, list):
        for item in node:
            found += _example_names(item)
    return found


def test_policy_permitted_operations_name_live_sage_operations() -> None:
    schema = json.loads((_ROOT / "policy.schema.json").read_text())
    enum = schema["properties"]["policies"]["items"]["properties"]["permitted_operations"]["items"][
        "enum"
    ]
    live = _sage_operation_names()

    assert "search" in live  # the comparison set is the populated live vocabulary
    assert enum, "permitted_operations declares no operations"
    assert sorted(set(enum) - live) == []


@pytest.mark.parametrize("schema_name", ["event_stream.schema.json", "interrupt.schema.json"])
def test_operation_examples_name_live_sage_operations(schema_name: str) -> None:
    names = _example_names(json.loads((_ROOT / schema_name).read_text()))

    assert "update_lifecycles" in names  # the extraction reaches the example lists
    assert sorted(set(names) - _sage_operation_names()) == []

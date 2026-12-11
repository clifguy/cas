"""ROOT Harness policies name SAGE operations that exist.

A policy's ``permitted_operations`` lists the SAGE operations an agent may
call. Each value must name a live operation: a SAGE Core API operationId or a
registered MCP tool, whose names coincide by CAS-ADR-033. A retired name would
let a policy grant, or appear to deny, an operation no surface serves.
"""

from __future__ import annotations

import json
from pathlib import Path

from sage._tool_naming import SERVER_ASSIGNMENT
from tests.helpers.spec_loading import load_yaml

_FS = Path(__file__).resolve().parents[2] / "docs" / "fs"


def _sage_operation_names() -> set[str]:
    spec = load_yaml(_FS / "sage" / "sage_core_api.openapi.yaml")
    operation_ids = {
        op["operationId"]
        for item in spec["paths"].values()
        for op in item.values()
        if isinstance(op, dict) and "operationId" in op
    }
    return operation_ids | set(SERVER_ASSIGNMENT)


def test_policy_permitted_operations_name_live_sage_operations() -> None:
    schema = json.loads((_FS / "root_harness" / "policy.schema.json").read_text())
    enum = schema["properties"]["policies"]["items"]["properties"]["permitted_operations"]["items"][
        "enum"
    ]
    live = _sage_operation_names()

    assert "search" in live  # the comparison set is the populated live vocabulary
    assert enum, "permitted_operations declares no operations"
    assert sorted(set(enum) - live) == []

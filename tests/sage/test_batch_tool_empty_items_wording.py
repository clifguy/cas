"""Batch descriptions agree with the empty-list behavior covered by transport tests."""

import json
import re
from pathlib import Path

import yaml

FS = Path(__file__).resolve().parents[2] / "docs/fs"
MINIMUM = re.compile(r"\b(?:N\s*>=\s*1|one or more|at least one)\b", re.IGNORECASE)


def _has_items(schema):
    return schema.get("properties", {}).get("items", {}).get("type") == "array"


def _batch_tools():
    catalog = json.loads((FS / "sage/sage_mcp_tools.catalog.json").read_text())
    return [
        tool
        for tools in catalog["surfaces"].values()
        for tool in tools
        if _has_items(tool["inputSchema"])
    ]


def _batch_operations(path):
    spec = yaml.safe_load(path.read_text())

    def resolve(node):
        if "$ref" not in node:
            return node
        target = spec
        for key in node["$ref"].removeprefix("#/").split("/"):
            target = target[key]
        return target

    for route in spec["paths"].values():
        for operation in route.values():
            if not isinstance(operation, dict) or "requestBody" not in operation:
                continue
            content = resolve(operation["requestBody"])["content"]
            if any(_has_items(resolve(media.get("schema", {}))) for media in content.values()):
                yield operation


def _check_rule(name, text, sentence):
    normalized = " ".join(text.replace("`", "").split())
    assert not MINIMUM.search(normalized), name
    assert normalized.count("Empty items is valid") == 1, name
    assert sentence in normalized, name


def test_batch_roster():
    names = {tool["name"] for tool in _batch_tools()}
    assert {"update_lifecycles", "update_metadata", "create_edges"} <= names


def test_batch_tool_wording():
    for tool in _batch_tools():
        _check_rule(
            tool["name"],
            tool["description"],
            "Empty items is valid: empty results, all counts zero.",
        )


def test_batch_operation_wording():
    assert not list(_batch_operations(FS / "cas_app_api.openapi.yaml"))
    operations = list(_batch_operations(FS / "sage/sage_core_api.openapi.yaml"))
    assert {op["operationId"] for op in operations} == {tool["name"] for tool in _batch_tools()}
    for op in operations:
        _check_rule(
            op["operationId"],
            op["summary"] + " " + op["description"],
            "Empty items is valid: the response carries an empty results array "
            "and all counts are zero.",
        )

"""Traversal display choices across paths, directions and store row orders."""

import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import httpx
import pytest
import yaml

from sage import mcp_server
from sage.models.enums import EdgeType, ResolutionPolicy
from sage.models.schemas import Edge, TraversalNode, TraverseRequest
from sage.services import graph_ops
from tests.sage.test_retracts import _id, _seed_docs


async def _edge(store, source, target, key, day, kind=EdgeType.REFERENCES):
    anchored = kind != EdgeType.SUPERSEDES
    edge = Edge(
        id=str(UUID(int=key)),
        source_id=_id(source),
        target_id=_id(target),
        edge_type=kind,
        resolution_policy=ResolutionPolicy.TRANSITIVE_BOTH if anchored else ResolutionPolicy.NONE,
        source_valid_from_version=_id(source) if anchored else None,
        target_valid_from_version=_id(target) if anchored else None,
        created_at=datetime(2026, 1, day, tzinfo=UTC),
    )
    await store.insert_edge(edge)
    return edge.id


def _order(store, monkeypatch):
    traverse = store.traverse

    def apply(reverse):
        async def ordered(**kwargs):
            return sorted(await traverse(**kwargs), key=lambda row: row["edge_id"], reverse=reverse)

        monkeypatch.setattr(store, "traverse", ordered)

    return apply


async def _nodes(service, direction="both"):
    result = await service.traverse(
        TraverseRequest(start_id=_id("a"), direction=direction, depth=3)
    )
    return {n.document.id: n for n in result.nodes}


@pytest.mark.parametrize("tie", [False, True])
async def test_edge_shown_in_either_order(graph_store, graph_ops_service, monkeypatch, tie):
    await _seed_docs(graph_store, _id("a"), _id("b"))
    small = await _edge(graph_store, "a", "b", 1, 1)
    large = await _edge(graph_store, "a", "b", 2, 1 if tie else 2, EdgeType.DEPENDS_ON)
    order = _order(graph_store, monkeypatch)
    for reverse in (False, True):
        order(reverse)
        node = (await _nodes(graph_ops_service, "outbound"))[_id("b")]
        assert node.edge.id == (small if tie else large)
        assert node.edge_counts == {"references": 1, "depends_on": 1}


async def test_newer_indirect_edge_does_not_change_depth(
    graph_store, graph_ops_service, monkeypatch
):
    await _seed_docs(graph_store, *map(_id, "abc"))
    await _edge(graph_store, "a", "c", 1, 1)
    await _edge(graph_store, "a", "b", 2, 2)
    via = await _edge(graph_store, "b", "c", 3, 3)
    order = _order(graph_store, monkeypatch)
    for reverse in (False, True):
        order(reverse)
        node = (await _nodes(graph_ops_service, "outbound"))[_id("c")]
        assert (node.depth, node.edge.id, node.edge_counts) == (1, via, {"references": 2})


async def test_lineage_tie_reports_other_endpoint(graph_store, graph_ops_service):
    await _seed_docs(graph_store, _id("a"), _id("p"))
    await _edge(graph_store, "a", "p", 1, 1, EdgeType.SUPERSEDES)
    back = await _edge(graph_store, "p", "a", 2, 2)
    nodes = await _nodes(graph_ops_service)
    assert set(nodes) == {_id("p")}
    node = nodes[_id("p")]
    assert (node.depth, node.edge.id, node.edge_counts) == (
        1,
        back,
        {"references": 1, "supersedes": 1},
    )


async def test_outbound_overflow_omits_start_in_both(graph_store, graph_ops_service, monkeypatch):
    await _seed_docs(graph_store, *map(_id, "abcd"))
    for key, (a, b) in enumerate(("ab", "ba", "bc", "cd"), 1):
        await _edge(graph_store, a, b, key, key)
    monkeypatch.setattr(graph_ops, "TRAVERSE_ROW_CAP", 3)
    result = await graph_ops_service.traverse(
        TraverseRequest(start_id=_id("a"), direction="both", depth=3)
    )
    assert result.truncated
    assert {n.document.id: n.depth for n in result.nodes} == {_id("b"): 1, _id("c"): 2}


async def test_start_on_cycle_depends_on_direction(graph_store, graph_ops_service):
    await _seed_docs(graph_store, *map(_id, "abc"))
    for key, (a, b) in enumerate(("ab", "bc", "ca"), 1):
        await _edge(graph_store, a, b, key, key)
    for direction, expected in [
        ("both", {"b": 1, "c": 1}),
        ("outbound", {"b": 1, "c": 2, "a": 3}),
        ("inbound", {"c": 1, "b": 2, "a": 3}),
    ]:
        nodes = await _nodes(graph_ops_service, direction)
        assert {k: v.depth for k, v in nodes.items()} == {_id(k): v for k, v in expected.items()}
        assert sum(node.edge_counts["references"] for node in nodes.values()) == 3


async def test_edge_and_cycle_on_both_surfaces(app_with_one_vault, tool_payload, monkeypatch):
    store = mcp_server._vaults["test_vault"].graph_store
    await _seed_docs(store, *map(_id, "abc"))
    await _edge(store, "a", "b", 1, 1)
    newest = await _edge(store, "a", "b", 2, 2, EdgeType.DEPENDS_ON)
    await _edge(store, "b", "c", 3, 1)
    back = await _edge(store, "c", "a", 4, 2)
    order = _order(store, monkeypatch)
    body = {"start_id": _id("a"), "direction": "both", "depth": 3}

    def shown(payload):
        return {n["document"]["id"]: (n["depth"], n["edge"]["id"]) for n in payload["nodes"]}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_with_one_vault), base_url="http://testserver"
    ) as client:
        for reverse in (False, True):
            order(reverse)
            rest = await client.post("/sage_vaults/test_vault/traverse", json=body)
            assert rest.status_code == 200, rest.text
            tool = tool_payload(
                await mcp_server.mcp.call_tool("traverse", {"vault_id": "test_vault", **body})
            )
            assert shown(rest.json()) == shown(tool) == {_id("b"): (1, newest), _id("c"): (1, back)}


def test_traversal_display_contract():
    folder = Path(__file__).resolve().parents[2] / "docs/fs/sage"
    spec = yaml.safe_load((folder / "sage_core_api.openapi.yaml").read_text())
    tools = json.loads((folder / "sage_mcp_tools.catalog.json").read_text())["surfaces"]["sage"]
    tool = next(t for t in tools if t["name"] == "traverse")
    op = next(v["post"] for k, v in spec["paths"].items() if k.endswith("/traverse"))
    schemas = spec["components"]["schemas"]
    for text in (tool["description"], mcp_server.traverse.__doc__, op["description"]):
        text = " ".join(text.replace("`", "").split())
        assert "selecting the winner" not in text
        assert "newest visible edge" in text and "smaller edge id" in text
        assert "never lists the start" in text
    for text in (
        TraverseRequest.model_fields["direction"].description,
        schemas["TraverseRequest"]["properties"]["direction"]["description"],
        tool["inputSchema"]["properties"]["direction"]["description"],
    ):
        assert "both" in text and "never lists the start" in text
    for text in (
        TraversalNode.model_fields["edge"].description,
        schemas["TraversalNode"]["properties"]["edge"]["description"],
    ):
        assert "created_at" in text and "smaller edge id" in text

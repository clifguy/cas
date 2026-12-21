"""A visible edge cannot extend a path that resolution has suppressed."""

import uuid
from datetime import UTC, datetime

import pytest

from sage.models.enums import EdgeType, ResolutionPolicy
from sage.models.schemas import Edge, LinkRequest, TraverseRequest
from sage.services import graph_ops
from tests.sage.test_merged_from import _seed_ab_worked_example
from tests.sage.test_retracts import _id, _seed_docs, _seed_retract_setup, _seed_supersedes_chain


@pytest.fixture
async def graph_ops_service(graph_store, minimal_config, define_test_edge_types):
    registry = await define_test_edge_types(bundles_with=ResolutionPolicy.NONE)
    return graph_ops.GraphOpsService(graph_store, minimal_config, registry)


async def _hop(store, source: str, target: str, *, bad_anchor: bool = False) -> str:
    # Only direct insertion can reproduce a stored anchor outside its lineage.
    edge = Edge(
        id=str(uuid.uuid4()),
        source_id=_id(source),
        target_id=_id(target),
        edge_type=EdgeType.COVERS if bad_anchor else EdgeType.BUNDLES_WITH,
        resolution_policy=ResolutionPolicy.TRANSITIVE_BOTH if bad_anchor else ResolutionPolicy.NONE,
        source_valid_from_version=_id("a99") if bad_anchor else None,
        target_valid_from_version=_id(target) if bad_anchor else None,
        created_at=datetime.now(UTC),
    )
    await store.insert_edge(edge)
    return edge.id


async def _walk(service, start: str, depth: int = 2):
    return await service.traverse(
        TraverseRequest(start_id=_id(start), direction="outbound", depth=depth, debug=True)
    )


async def test_node_behind_an_anchor_suppressed_hop_is_not_returned(graph_store, graph_ops_service):
    await _seed_docs(graph_store, _id("a1"), _id("b1"), _id("c1"))
    await _hop(graph_store, "a1", "b1", bad_anchor=True)
    last = await _hop(graph_store, "b1", "c1")

    assert _id("c1") in {n.document.id for n in (await _walk(graph_ops_service, "b1")).nodes}
    result = await _walk(graph_ops_service, "a1")
    assert any(e.event_type == "anchor_miss" for e in result.resolution_path)
    assert _id("c1") not in {n.document.id for n in result.nodes}
    assert last not in {n.edge.id for n in result.nodes}


async def test_node_behind_a_retracted_hop_is_not_returned(graph_store, graph_ops_service):
    await _seed_retract_setup(graph_store, graph_ops_service)
    await _seed_docs(graph_store, _id("c1"))
    last = await _hop(graph_store, "b2", "c1")

    assert last in {n.edge.id for n in (await _walk(graph_ops_service, "a3")).nodes}
    result = await _walk(graph_ops_service, "a8")
    assert _id("c1") not in {n.document.id for n in result.nodes}
    assert last not in {n.edge.id for n in result.nodes}


async def test_node_behind_a_tombstoned_hop_is_not_returned(graph_store, graph_ops_service):
    covers = await _seed_ab_worked_example(graph_store, graph_ops_service)
    await _seed_docs(graph_store, _id("merge"), _id("a9"), _id("c1"))
    await graph_ops_service._create_edge_strict(
        LinkRequest(source_id=_id("merge"), target_id=_id("a8"), edge_type=EdgeType.MERGED_FROM)
    )
    await _seed_supersedes_chain(graph_store, [_id("a8"), _id("a9")])
    last = await _hop(graph_store, "b2", "c1")

    assert last in {n.edge.id for n in (await _walk(graph_ops_service, "a8")).nodes}
    result = await _walk(graph_ops_service, "a9")
    assert any(
        e.event_type == "tombstone_applied" and e.edge_id == covers for e in result.resolution_path
    )
    assert _id("c1") not in {n.document.id for n in result.nodes}
    assert last not in {n.edge.id for n in result.nodes}


async def test_node_with_a_surviving_alternative_path_keeps_its_shortest_surviving_depth(
    graph_store, graph_ops_service
):
    await _seed_docs(graph_store, _id("a1"), _id("b1"), _id("c1"), _id("via"))
    await _hop(graph_store, "a1", "b1", bad_anchor=True)
    await _hop(graph_store, "a1", "via")
    await _hop(graph_store, "via", "b1")
    last = await _hop(graph_store, "b1", "c1")

    result = await _walk(graph_ops_service, "a1", 3)
    assert any(e.event_type == "anchor_miss" for e in result.resolution_path)
    assert [(n.depth, n.edge.id) for n in result.nodes if n.document.id == _id("c1")] == [(3, last)]


async def test_pruning_leaves_the_row_cap_and_truncation_unchanged(
    graph_store, graph_ops_service, monkeypatch
):
    await _seed_docs(graph_store, _id("a1"), _id("b1"), _id("c1"), _id("d1"))
    hidden = {await _hop(graph_store, "a1", name, bad_anchor=True) for name in ("b1", "c1")}
    await _hop(graph_store, "a1", "d1")
    monkeypatch.setattr(graph_ops, "TRAVERSE_ROW_CAP", 2)

    result = await _walk(graph_ops_service, "a1")
    assert result.truncated
    assert hidden.isdisjoint(n.edge.id for n in result.nodes)


async def test_surviving_edges_keep_encounter_order_across_depths(
    graph_store, graph_ops_service, monkeypatch
):
    await _seed_docs(graph_store, _id("a1"), _id("b1"), _id("c1"))
    direct = await _hop(graph_store, "a1", "c1")
    await _hop(graph_store, "a1", "b1")
    via = await _hop(graph_store, "b1", "c1")
    traverse = graph_store.traverse

    # Keep the shortest depth and newest edge whichever row arrives first.
    for reverse in (False, True):

        async def joined_rows(reverse=reverse, **kwargs):
            # Exercise a legal join order without relying on the query plan.
            rows = await traverse(**kwargs)
            return sorted(rows, key=lambda row: row["edge_id"] == direct, reverse=reverse)

        monkeypatch.setattr(graph_store, "traverse", joined_rows)
        result = await _walk(graph_ops_service, "a1")
        (node,) = [n for n in result.nodes if n.document.id == _id("c1")]
        assert node.depth == 1
        assert node.edge.id == via
        assert node.edge_counts == {"bundles_with": 2}


@pytest.mark.parametrize("direction", ["inbound", "both"])
async def test_inbound_walk_extends_only_surviving_hops(graph_store, graph_ops_service, direction):
    await _seed_docs(graph_store, *map(_id, ("a1", "b1", "c1", "d1", "e1")))
    if direction == "both":
        await _hop(graph_store, "a1", "b1")
    await _hop(graph_store, "b1", "a1", bad_anchor=True)
    hidden = await _hop(graph_store, "c1", "b1")
    await _hop(graph_store, "d1", "a1")
    visible = await _hop(graph_store, "e1", "d1")

    result = await graph_ops_service.traverse(
        TraverseRequest(start_id=_id("a1"), direction=direction, depth=2, debug=True)
    )
    assert any(e.event_type == "anchor_miss" for e in result.resolution_path)
    assert hidden in {n.edge.id for n in (await _walk(graph_ops_service, "c1")).nodes}
    expected = {_id("d1"), _id("e1")}
    if direction == "both":
        expected.add(_id("b1"))
    assert {n.document.id for n in result.nodes} == expected
    assert hidden not in {n.edge.id for n in result.nodes}
    assert [(n.edge.id, n.depth) for n in result.nodes if n.document.id == _id("e1")] == [
        (visible, 2)
    ]


async def test_corrected_depth_orders_nodes_by_surviving_distance(
    graph_store, graph_ops_service, monkeypatch
):
    await _seed_docs(graph_store, *map(_id, ("a1", "b1", "c1", "via", "d1")))
    await _hop(graph_store, "a1", "b1", bad_anchor=True)
    await _hop(graph_store, "a1", "via")
    await _hop(graph_store, "b1", "c1")
    await _hop(graph_store, "via", "b1")
    await _hop(graph_store, "via", "d1")
    traverse = graph_store.traverse

    async def by_level(**kwargs):
        rows = await traverse(**kwargs)
        return sorted(rows, key=lambda r: (r["depth"], r["doc_id"] != _id("c1")))

    monkeypatch.setattr(graph_store, "traverse", by_level)
    result = await _walk(graph_ops_service, "a1", 3)
    assert any(e.event_type == "anchor_miss" for e in result.resolution_path)
    assert {n.document.id: n.depth for n in result.nodes} == {
        _id("via"): 1,
        _id("b1"): 2,
        _id("d1"): 2,
        _id("c1"): 3,
    }
    assert [n.depth for n in result.nodes] == [1, 2, 2, 3]


async def test_truncation_keeps_the_parent_when_the_join_returns_it_last(
    graph_store, graph_ops_service, monkeypatch
):
    await _seed_docs(graph_store, *map(_id, ("c1", "d1", "a1", "b1")))
    await _hop(graph_store, "a1", "b1")
    await _hop(graph_store, "b1", "c1")
    await _hop(graph_store, "c1", "d1")
    traverse = graph_store.traverse

    async def parent_last(**kwargs):
        rows = await traverse(**kwargs)
        return sorted(rows, key=lambda r: r["depth"] == 1)

    monkeypatch.setattr(graph_store, "traverse", parent_last)
    monkeypatch.setattr(graph_ops, "TRAVERSE_ROW_CAP", 2)
    result = await _walk(graph_ops_service, "a1", 3)
    assert result.truncated
    assert [(n.document.id, n.depth) for n in result.nodes] == [(_id("b1"), 1), (_id("c1"), 2)]

"""Version-aware traversal and retractions for auxiliary edges (CAS-ADR-063)."""

from contextlib import asynccontextmanager
from inspect import signature

import pytest

from sage.adapters.interfaces import GraphStore
from sage.adapters.stubs import StubGraphStore
from sage.api.errors import EdgeAnchorPolicyViolationError
from sage.models.edge_registry import EdgeTypeRegistry
from sage.models.enums import EdgeType, ResolutionPolicy
from sage.models.schemas import LinkRequest, TraverseRequest
from sage.services.graph_ops import GraphOpsService, endpoint_anchors
from sage.storage.postgres.graph_store import PostgresGraphStore
from sage.storage.postgres.pool import pool_from_conninfo
from tests.sage.test_graph_ops import _id, _make_doc

_A, _B, _A2, _B2 = map(_id, ("walk_a", "walk_b", "walk_a2", "walk_b2"))
_AUX = EdgeType.COVERS
_POLICIES = [
    (ResolutionPolicy.NONE, False, False),
    (ResolutionPolicy.TRANSITIVE_SOURCE, True, False),
    (ResolutionPolicy.TRANSITIVE_TARGET, False, True),
    (ResolutionPolicy.TRANSITIVE_BOTH, True, True),
]


async def _link(service, source, target, name, **anchors):
    return (
        await service._create_edge_strict(
            LinkRequest(source_id=source, target_id=target, edge_type=name, **anchors)
        )
    ).edge


async def _seed(store, service):
    for doc_id in (_A, _B, _A2, _B2):
        await store.insert_document(_make_doc(doc_id))
    await _link(service, _A2, _A, EdgeType.SUPERSEDES)
    await _link(service, _B2, _B, EdgeType.SUPERSEDES)


@pytest.fixture
async def walk(graph_store, minimal_config, define_test_edge_types):
    async def build(policy=ResolutionPolicy.TRANSITIVE_BOTH):
        registry = await define_test_edge_types(covers=policy)
        service = GraphOpsService(graph_store, minimal_config, registry)
        await _seed(graph_store, service)
        source, target = endpoint_anchors(policy, _A, _B)
        edge = await _link(
            service,
            _A,
            _B,
            _AUX,
            source_valid_from_version=source,
            target_valid_from_version=target,
        )
        return service, edge

    return build


async def _matches(service, start, direction, name, *, filtered=True):
    response = await service.traverse(
        TraverseRequest(
            start_id=start, direction=direction, edge_type=name if filtered else None, depth=1
        )
    )
    return {
        node.document.id: node.edge_counts[name]
        for node in response.nodes
        if name in node.edge_counts
    }


async def _retract(service, edge, source, anchor):
    return await _link(
        service,
        source,
        None,
        EdgeType.RETRACTS,
        retracted_edge_id=edge.id,
        source_valid_from_version=anchor,
    )


@pytest.mark.parametrize(
    ("policy", "outbound", "inbound"), _POLICIES, ids=[p.value for p, _, _ in _POLICIES]
)
async def test_filtered_walk_of_an_auxiliary_type_follows_its_policy(
    walk, policy, outbound, inbound
):
    service, _ = await walk(policy)
    assert await _matches(service, _A, "outbound", _AUX) == {_B: 1}
    assert await _matches(service, _B, "inbound", _AUX) == {_A: 1}
    assert await _matches(service, _A2, "outbound", _AUX) == ({_B: 1} if outbound else {})
    assert await _matches(service, _B2, "inbound", _AUX) == ({_A: 1} if inbound else {})


async def test_retraction_suppresses_a_transitive_auxiliary_edge(walk):
    service, edge = await walk()
    assert await _matches(service, _A2, "outbound", _AUX) == {_B: 1}
    await _retract(service, edge, _A2, _A2)
    assert await _matches(service, _A2, "outbound", _AUX) == {}
    assert await _matches(service, _A, "outbound", _AUX) == {_B: 1}
    assert await _matches(service, _B2, "inbound", _AUX) == {_A: 1}


async def test_retracts_edge_aimed_at_an_auxiliary_edge_keeps_its_source_anchor_rule(walk):
    service, edge = await walk()
    with pytest.raises(EdgeAnchorPolicyViolationError, match="source_valid_from_version"):
        await _retract(service, edge, _A2, None)
    with pytest.raises(EdgeAnchorPolicyViolationError, match="source_valid_from_version"):
        await _retract(service, edge, _A2, _B)
    with pytest.raises(EdgeAnchorPolicyViolationError, match="target_id"):
        await _link(
            service,
            _A2,
            _B,
            EdgeType.RETRACTS,
            retracted_edge_id=edge.id,
            source_valid_from_version=_A,
        )
    retract = await _retract(service, edge, _A2, _A)
    assert retract.resolution_policy == ResolutionPolicy.NONE
    assert retract.target_id is None
    assert retract.target_valid_from_version is None
    assert retract.source_valid_from_version == _A
    assert retract.retracted_edge_id == edge.id


async def test_unfiltered_walk_keeps_main_results_for_standard_types(walk):
    service, _ = await walk()
    await _link(service, _A, _B, EdgeType.DERIVED_FROM, source_valid_from_version=_A)
    assert await _matches(service, _A2, "outbound", EdgeType.DERIVED_FROM, filtered=False) == {
        _B: 1
    }
    assert await _matches(service, _B2, "inbound", EdgeType.DERIVED_FROM, filtered=False) == {_A: 1}
    assert await _matches(service, _A2, "inbound", EdgeType.SUPERSEDES, filtered=False) == {_A2: 1}
    assert await _matches(service, _B2, "outbound", EdgeType.SUPERSEDES, filtered=False) == {_B: 1}


async def test_retraction_does_not_suppress_a_standard_none_edge(walk, graph_store):
    service, _ = await walk()
    edge = await graph_store.find_edge_by_natural_key(_A2, _A, EdgeType.SUPERSEDES)
    assert edge is not None and edge.resolution_policy == ResolutionPolicy.NONE
    assert await _matches(service, _A2, "outbound", EdgeType.SUPERSEDES) == {_A: 1}
    await _retract(service, edge, _A2, _A2)
    assert await _matches(service, _A2, "outbound", EdgeType.SUPERSEDES) == {_A: 1}


async def test_unfiltered_walk_does_not_show_a_none_auxiliary_edge_from_a_successor(
    walk, graph_store
):
    service, _ = await walk(ResolutionPolicy.NONE)
    assert await _matches(service, _A, "outbound", _AUX, filtered=False) == {_B: 1}
    assert await _matches(service, _B, "inbound", _AUX, filtered=False) == {_A: 1}
    assert await _matches(service, _A2, "outbound", _AUX, filtered=False) == {}
    assert await _matches(service, _B2, "inbound", _AUX, filtered=False) == {}

    # An ineligible inherited first hop never enters the recursive walk.
    upstream = _id("walk_upstream")
    await graph_store.insert_document(_make_doc(upstream))
    await _link(
        service,
        upstream,
        _A,
        EdgeType.REFERENCES,
        source_valid_from_version=upstream,
        target_valid_from_version=_A,
    )
    for start, reaches_upstream in ((_B, True), (_B2, False)):
        result = await service.traverse(
            TraverseRequest(start_id=start, direction="inbound", depth=2)
        )
        assert (upstream in {node.document.id for node in result.nodes}) is reaches_upstream


@pytest.mark.parametrize(
    ("policy", "outbound", "inbound"), _POLICIES, ids=[p.value for p, _, _ in _POLICIES]
)
async def test_unfiltered_walk_matches_filtered_walk_for_each_auxiliary_policy(
    walk, policy, outbound, inbound
):
    service, _ = await walk(policy)
    for start, direction, expected in (
        (_A, "outbound", {_B: 1}),
        (_A2, "outbound", {_B: 1} if outbound else {}),
        (_B, "inbound", {_A: 1}),
        (_B2, "inbound", {_A: 1} if inbound else {}),
    ):
        filtered = await _matches(service, start, direction, _AUX)
        assert filtered == expected, (policy, direction, start)
        assert await _matches(service, start, direction, _AUX, filtered=False) == filtered, (
            policy,
            direction,
            start,
        )


async def test_retraction_suppresses_a_none_auxiliary_edge(walk):
    service, edge = await walk(ResolutionPolicy.NONE)
    assert await _matches(service, _A, "outbound", _AUX) == {_B: 1}
    await _retract(service, edge, _A, _A)
    assert await _matches(service, _A, "outbound", _AUX) == {}
    assert await _matches(service, _A, "outbound", _AUX, filtered=False) == {}
    assert await _matches(service, _B, "inbound", _AUX) == {_A: 1}
    assert await _matches(service, _B, "inbound", _AUX, filtered=False) == {_A: 1}


@asynccontextmanager
async def _open_walk(pg_dsn, pg_schema, config):
    async with pool_from_conninfo(pg_dsn, search_path=f"{pg_schema},public") as pool:
        store = PostgresGraphStore(pool)
        await store.initialize()
        registry = EdgeTypeRegistry.from_definitions(await store.list_edge_type_definitions())
        yield GraphOpsService(store, config, registry)
        await store.close()


async def _pool_results(service):
    return [
        await _matches(service, _A, "outbound", _AUX, filtered=True),
        await _matches(service, _A, "outbound", _AUX, filtered=False),
        await _matches(service, _A2, "outbound", _AUX, filtered=False),
        await _matches(service, _B2, "inbound", _AUX, filtered=False),
        await _matches(service, _B, "inbound", _AUX, filtered=False),
        await _matches(service, _A2, "outbound", EdgeType.INSTANTIATED_FROM, filtered=False),
        await _matches(service, _B2, "inbound", EdgeType.INSTANTIATED_FROM, filtered=False),
    ]


async def test_auxiliary_walk_results_survive_a_new_pool(
    define_test_edge_types, pg_dsn, pg_schema, minimal_config, graph_store
):
    await define_test_edge_types(
        covers=ResolutionPolicy.NONE, instantiated_from=ResolutionPolicy.TRANSITIVE_TARGET
    )
    async with _open_walk(pg_dsn, pg_schema, minimal_config) as service:
        await _seed(graph_store, service)
        edge = await _link(service, _A, _B, _AUX)
        await _link(service, _A, _B, EdgeType.INSTANTIATED_FROM, target_valid_from_version=_B)
        before = await _pool_results(service)
        await _retract(service, edge, _A, _A)
    async with _open_walk(pg_dsn, pg_schema, minimal_config) as reopened:
        after = await _pool_results(reopened)
    assert before == [{_B: 1}, {_B: 1}, {}, {}, {_A: 1}, {}, {_A: 1}]
    assert after == [{}, {}, {}, {}, {_A: 1}, {}, {_A: 1}]


async def test_stub_traverse_accepts_the_new_signature_and_stays_unsupported():
    with pytest.raises(NotImplementedError, match="traverse"):
        await StubGraphStore().traverse(
            _A, None, "outbound", 1, row_limit=5, inherited_types=(_AUX,)
        )
    assert signature(StubGraphStore.traverse) == signature(GraphStore.traverse)
    assert signature(StubGraphStore.traverse) == signature(
        PostgresGraphStore.traverse, eval_str=True
    )

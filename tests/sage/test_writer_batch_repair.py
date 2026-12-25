"""Postgres checks for batch version-chain repair."""

import pytest

from sage.adapters.interfaces import Chunk
from sage.models.enums import EdgeType
from sage.models.schemas import LinkRequest, SetLifecycleRequest
from sage.services.batch_inference import (
    EdgeInferenceEngine,
    InferenceItem,
    ParsedMetadata,
    PlannedEdge,
    resolve_and_execute,
)
from tests.helpers.writer_schedules import Seam
from tests.sage.test_lifecycle_doc_type_scoping import _doc


@pytest.fixture
async def repair(graph_store, graph_ops_service, minimal_config, stub_content_store):
    versions = tuple(
        _doc(name, None, lifecycle_status=state)
        for name, state in (
            ("newest", "active"),
            ("middle", "active"),
            ("oldest", "archived"),
            ("independent_new", "active"),
            ("independent_old", "active"),
        )
    )
    for doc in versions:
        await graph_store.insert_document(doc)
        await stub_content_store.index_chunks(
            doc.id,
            [
                Chunk(
                    document_id=doc.id,
                    heading_path="",
                    content=doc.title,
                    chunk_index=0,
                    lifecycle_status=doc.lifecycle_status,
                )
            ],
        )
    a, b, c, d, e = (doc.id for doc in versions)
    old = (
        await graph_ops_service._create_edge_strict(
            LinkRequest(
                source_id=a,
                target_id=c,
                edge_type="supersedes",
                rationale="[version_chain] inferred",
                rationale_kind="version_chain",
            )
        )
    ).edge
    a_ref, b_ref, c_ref = [
        InferenceItem(ref, ref != "middle.md", ParsedMetadata(title="chain", version=version))
        for ref, version in ((a, "v3"), ("middle.md", "v2"), (c, "v1"))
    ]
    engine = EdgeInferenceEngine(
        minimal_config.edge_inference, graph_ops_service._edge_type_registry
    )
    plan = engine.build_edge_plan([b_ref], [a_ref, c_ref], [old])
    assert [(edge.source_ref, edge.target_ref) for edge in plan.edges] == [
        ("middle.md", c),
        (a, "middle.md"),
    ]
    assert [removal.edge_id for removal in plan.removals] == [old.id]
    plan.edges.append(PlannedEdge(d, e, EdgeType.SUPERSEDES, 1, "version_chain", "independent"))
    return plan, old, (a, b, c, d, e)


async def _assert_lifecycle(graph_store, content_store, doc_id, state):
    document = await graph_store.get_document(doc_id)
    chunks = await content_store.get_all_chunks(doc_id)
    assert document.lifecycle_status == state
    assert [chunk.lifecycle_status for chunk in chunks] == [state]


@pytest.mark.parametrize("replacement", ["absent", "existing", "unlinked"])
async def test_batch_repair_converges_replacement(
    repair,
    graph_store,
    graph_ops_service,
    lifecycle_service,
    lock_manager,
    stub_content_store,
    replacement,
):
    plan, old, (newest, middle, oldest, independent, predecessor) = repair
    if replacement != "absent":
        duplicate = (
            await graph_ops_service._create_edge_strict(
                LinkRequest(source_id=newest, target_id=middle, edge_type="supersedes")
            )
        ).edge
        if replacement == "unlinked":
            assert (await graph_ops_service.unlink(duplicate.id)).deleted

    result = await resolve_and_execute(
        plan,
        {"middle.md": middle},
        graph_store,
        graph_ops_service,
        lifecycle_service,
        lock_manager,
        stub_content_store,
    )

    assert [edge.target_id for edge in await graph_store.get_edges_by_source(newest)] == [middle]
    assert [edge.target_id for edge in await graph_store.get_edges_by_source(middle)] == [oldest]
    assert await graph_store.get_edge(old.id) is None
    assert await graph_store.find_edge_by_natural_key(independent, predecessor, "supersedes")
    assert result.edges_created == {"supersedes": 2 if replacement == "existing" else 3}
    assert result.edges_removed == 1
    assert result.edges_dropped == 0
    assert not result.warnings
    for target in (middle, oldest, predecessor):
        await _assert_lifecycle(graph_store, stub_content_store, target, "archived")


async def _run(plan, middle, *services):
    return await resolve_and_execute(plan, {"middle.md": middle}, *services)


@pytest.mark.parametrize("overlap", [False, True])
@pytest.mark.parametrize("change", ["unlink", "reactivate", "complete"])
async def test_batch_repair_overlap_ends_as_if_the_batch_ran_first(
    repair,
    graph_store,
    graph_ops_service,
    lifecycle_service,
    lock_manager,
    stub_content_store,
    monkeypatch,
    change,
    overlap,
):
    """A write that lands mid-repair leaves the state it would leave afterwards."""
    plan, old, (newest, middle, oldest, independent, predecessor) = repair
    duplicate = None
    if change == "unlink":
        link = LinkRequest(source_id=newest, target_id=middle, edge_type="supersedes")
        duplicate = (await graph_ops_service._create_edge_strict(link)).edge

    async def write():
        if duplicate is not None:
            assert (await graph_ops_service.unlink(duplicate.id)).deleted
            return
        for action in ("reactivate", "complete")[: 1 if change == "reactivate" else 2]:
            await lifecycle_service._set_lifecycle(oldest, SetLifecycleRequest(action=action))

    batch = _run(
        plan,
        middle,
        graph_store,
        graph_ops_service,
        lifecycle_service,
        lock_manager,
        stub_content_store,
    )
    if overlap:
        # The point each decision has been made and its write has not.
        seam = (
            Seam(
                monkeypatch,
                graph_store,
                "update_document",
                when=lambda doc_id, *args, **kwargs: doc_id == middle,
            )
            if change == "unlink"
            else Seam(
                monkeypatch,
                graph_ops_service,
                "_create_edge",
                when=lambda request, **kwargs: request.target_id == oldest,
            )
        )
        async with seam.holding(batch) as writer:
            await write()
        result = await writer
    else:
        result = await batch
        await write()

    replaced = [] if change == "unlink" else [middle]
    assert [edge.target_id for edge in await graph_store.get_edges_by_source(newest)] == replaced
    assert [edge.target_id for edge in await graph_store.get_edges_by_source(middle)] == [oldest]
    assert await graph_store.get_edge(old.id) is None
    assert await graph_store.find_edge_by_natural_key(independent, predecessor, "supersedes")
    assert result.edges_created == {"supersedes": 2 if change == "unlink" else 3}
    assert (result.edges_removed, result.edges_dropped, result.warnings) == (1, 0, [])
    landed = {"unlink": "archived", "reactivate": "active", "complete": "completed"}[change]
    await _assert_lifecycle(graph_store, stub_content_store, middle, "archived")
    await _assert_lifecycle(graph_store, stub_content_store, oldest, landed)


async def test_batch_repair_withholds_group_when_landed_target_disappears(
    repair,
    graph_store,
    graph_ops_service,
    lifecycle_service,
    lock_manager,
    stub_content_store,
    monkeypatch,
):
    plan, _, (newest, middle, oldest, independent, predecessor) = repair
    seam = Seam(
        monkeypatch,
        graph_ops_service,
        "_create_edge",
        when=lambda request, **kwargs: request.target_id == oldest,
    )
    batch = _run(
        plan,
        middle,
        graph_store,
        graph_ops_service,
        lifecycle_service,
        lock_manager,
        stub_content_store,
    )
    async with seam.holding(batch) as writer:
        await graph_store.remove_document(oldest)
        await stub_content_store.remove_document(oldest)
    result = await writer

    assert await graph_store.get_document(oldest) is None
    assert not await graph_store.get_edges_by_source(newest)
    assert not await graph_store.get_edges_by_source(middle)
    assert await graph_store.find_edge_by_natural_key(independent, predecessor, "supersedes")
    assert result.edges_created == {"supersedes": 1}
    assert (result.edges_removed, result.edges_dropped) == (0, 2)
    assert [warning.reason for warning in result.warnings] == [
        "edge_creation_failed",
        "chain_repair_withheld",
    ]
    await _assert_lifecycle(graph_store, stub_content_store, middle, "active")
    await _assert_lifecycle(graph_store, stub_content_store, predecessor, "archived")

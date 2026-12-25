"""Bulk writes whose document or endpoint is purged while an item is running.

A purge runs in another process, so it is not held off by the per-document
locks. The item that lost its document reports a typed refusal, and the items
after it still apply.
"""

import asyncio
import reprlib
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from sage.models.schemas import (
    BulkLifecycleRequest,
    BulkLinkRequest,
    BulkMetadataRequest,
    IngestRequest,
    SetLifecycleRequest,
    StagingEdge,
)
from tests.helpers.writer_schedules import Seam, assert_refused, blocked_on, outcome
from tests.sage.test_lifecycle_doc_type_scoping import _doc


@pytest.fixture
async def documents(graph_store):
    docs = {name: _doc(name, "note") for name in ("lost", "other", "later")}
    for doc in docs.values():
        await graph_store.insert_document(doc)
    return {name: doc.id for name, doc in docs.items()}


def _link(source, target, edge_type):
    anchors = (
        {"source_valid_from_version": source, "target_valid_from_version": target}
        if edge_type == "references"
        else {}
    )
    return {"source_id": source, "target_id": target, "edge_type": edge_type, **anchors}


def _assert_item_refused_and_rest_applied(result, lost):
    assert not isinstance(result, Exception), (
        f"one lost document aborted the whole batch: {reprlib.repr(result)}"
    )
    assert [item.status for item in result.results] == ["error", "success"]
    assert result.results[0].error["error"] == "document_not_found"
    assert result.results[0].error["detail"]["document_id"] == lost


@pytest.mark.parametrize("overlap", [False, True])
@pytest.mark.parametrize("action", ["complete", "supersede-target", "supersede-source"])
async def test_bulk_lifecycle_survives_a_purged_document(
    graph_store, lifecycle_service, documents, monkeypatch, action, overlap
):
    lost, other, later = documents["lost"], documents["other"], documents["later"]
    item = {
        "complete": {"document_id": lost, "action": "complete"},
        "supersede-target": {"document_id": lost, "action": "supersede", "successor_id": other},
        "supersede-source": {"document_id": other, "action": "supersede", "successor_id": lost},
    }[action]
    request = BulkLifecycleRequest(items=[item, {"document_id": later, "action": "complete"}])
    if overlap:
        write = "update_document" if action == "complete" else "supersede_atomic"
        seam = Seam(monkeypatch, graph_store, write)
        async with seam.holding(lifecycle_service.bulk_set_lifecycle(request)) as writer:
            await graph_store.remove_document(lost)
        result = await outcome(writer)
    else:
        await graph_store.remove_document(lost)
        result = await outcome(lifecycle_service.bulk_set_lifecycle(request))
    _assert_item_refused_and_rest_applied(result, lost)
    assert (await graph_store.get_document(later)).lifecycle_status == "completed"
    assert (await graph_store.get_document(other)).lifecycle_status == "active"


@pytest.mark.parametrize("overlap", [False, True])
async def test_bulk_metadata_survives_a_purged_document(
    graph_store, metadata_service, documents, monkeypatch, overlap
):
    lost, later = documents["lost"], documents["later"]
    request = BulkMetadataRequest(
        items=[{"document_id": lost, "title": "New"}, {"document_id": later, "title": "New"}]
    )
    if overlap:
        seam = Seam(monkeypatch, graph_store, "update_document")
        async with seam.holding(metadata_service.bulk_update_metadata(request)) as writer:
            await graph_store.remove_document(lost)
        result = await outcome(writer)
    else:
        await graph_store.remove_document(lost)
        result = await outcome(metadata_service.bulk_update_metadata(request))
    _assert_item_refused_and_rest_applied(result, lost)
    assert (await graph_store.get_document(later)).title == "New"


@pytest.mark.parametrize("overlap", [False, True])
@pytest.mark.parametrize("edge_type", ["references", "supersedes"])
async def test_bulk_links_survive_a_purged_endpoint(
    graph_store, graph_ops_service, documents, monkeypatch, edge_type, overlap
):
    lost, other, later = documents["lost"], documents["other"], documents["later"]
    request = BulkLinkRequest(
        items=[
            _link(other, lost, edge_type),
            _link(other, later, edge_type),
        ]
    )
    if overlap:
        seam = Seam(monkeypatch, graph_store, "insert_edge")
        async with seam.holding(graph_ops_service.create_edges(request)) as writer:
            await graph_store.remove_document(lost)
        result = await outcome(writer)
    else:
        await graph_store.remove_document(lost)
        result = await outcome(graph_ops_service.create_edges(request))
    _assert_item_refused_and_rest_applied(result, lost)
    assert await graph_store.find_edge_by_natural_key(other, later, edge_type)


async def test_a_purge_that_meets_a_new_link_leaves_no_orphan(
    graph_store, graph_ops_service, documents, monkeypatch
):
    """The link commits first; the document and the link then stay or go together."""
    lost, other = documents["lost"], documents["other"]
    seam = Seam(monkeypatch, graph_store, "_exec_insert_edge", after=True)
    request = BulkLinkRequest(items=[_link(other, lost, "references")])
    async with seam.holding(graph_ops_service.create_edges(request)) as writer:
        purge = asyncio.create_task(graph_store.remove_document(lost))
        await blocked_on(graph_store, seam.backend_pid, purge)
    await outcome(purge)
    assert (await outcome(writer)).success_count == 1
    kept = await graph_store.get_document(lost) is not None
    linked = await graph_store.find_edge_by_natural_key(other, lost, "references") is not None
    assert kept == linked


@pytest.mark.parametrize("edge_type", ["references", "supersedes"])
async def test_a_link_waits_out_a_purge_and_names_the_lost_document(
    graph_store, graph_ops_service, documents, monkeypatch, edge_type
):
    """The purge holds its lock first, so the link blocks on it and then loses."""
    lost, other, later = documents["lost"], documents["other"], documents["later"]
    seam = Seam(
        monkeypatch,
        graph_ops_service._store,
        # Before the first row lock either way: a supersession locks its chain earlier.
        "_keep_chain_acyclic" if edge_type == "supersedes" else "_exec_insert_edge",
        when=lambda conn, edge, *replacing: edge.target_id == lost,
    )
    request = BulkLinkRequest(items=[_link(other, lost, edge_type), _link(other, later, edge_type)])
    async with seam.holding(graph_ops_service.create_edges(request)) as writer:
        async with graph_store._pool.connection() as purge, purge.transaction():
            await purge.execute("DELETE FROM documents WHERE id = %s", (lost,))
            pid = purge.info.backend_pid
            seam.waiting = False
            seam.release.set()
            await blocked_on(graph_store, pid, writer)
        seam.waiting = True
        result = await outcome(writer)
    _assert_item_refused_and_rest_applied(result, lost)


async def test_a_metadata_item_waits_out_a_purge(graph_store, metadata_service, documents):
    lost, later = documents["lost"], documents["later"]
    request = BulkMetadataRequest(
        items=[{"document_id": lost, "title": "New"}, {"document_id": later, "title": "New"}]
    )
    async with graph_store._pool.connection() as purge, purge.transaction():
        await purge.execute("DELETE FROM documents WHERE id = %s", (lost,))
        writer = asyncio.create_task(metadata_service.bulk_update_metadata(request))
        await blocked_on(graph_store, purge.info.backend_pid, writer)
    _assert_item_refused_and_rest_applied(await outcome(writer), lost)


@pytest.mark.parametrize("lose", ["lost", "other"])
async def test_a_duplicate_link_whose_endpoint_is_purged_names_it(
    graph_store, graph_ops_service, documents, monkeypatch, lose
):
    """The insert meets the existing edge, and the purge then takes both away."""
    lost, other, later = documents["lost"], documents["other"], documents["later"]
    link = _link(other, lost, "references")
    assert (await graph_ops_service.create_edges(BulkLinkRequest(items=[link]))).success_count == 1
    seam = Seam(
        monkeypatch,
        graph_store,
        "find_edge_by_natural_key",
        when=lambda source, target, edge_type: target == lost,
    )
    ok = _link(later, later, "references") | {
        "source_id": later,
        "target_id": lost if lose == "other" else other,
        "target_valid_from_version": lost if lose == "other" else other,
    }
    async with seam.holding(
        graph_ops_service.create_edges(BulkLinkRequest(items=[link, ok]))
    ) as writer:
        await graph_store.remove_document(documents[lose])
    _assert_item_refused_and_rest_applied(await outcome(writer), documents[lose])


@pytest.mark.parametrize("lose", ["lost", "other"])
async def test_a_duplicate_supersede_whose_document_is_purged_names_it(
    graph_store, graph_ops_service, lifecycle_service, documents, monkeypatch, lose
):
    """The supersede meets the existing edge, and the purge then takes both away."""
    lost, other, later = documents["lost"], documents["other"], documents["later"]
    link = BulkLinkRequest(items=[_link(other, lost, "supersedes")])
    assert (await graph_ops_service.create_edges(link)).success_count == 1
    seam = Seam(monkeypatch, graph_store, "find_edge_by_natural_key")
    request = BulkLifecycleRequest(
        items=[
            {"document_id": lost, "action": "supersede", "successor_id": other},
            {"document_id": later, "action": "complete"},
        ]
    )
    async with seam.holding(lifecycle_service.bulk_set_lifecycle(request)) as writer:
        await graph_store.remove_document(documents[lose])
    _assert_item_refused_and_rest_applied(await outcome(writer), documents[lose])


async def test_a_merge_whose_endpoint_is_purged_is_refused_by_name(
    graph_store, graph_ops_service, documents, monkeypatch
):
    lost, other, later = documents["lost"], documents["other"], documents["later"]
    seam = Seam(monkeypatch, graph_store, "merge_atomic")
    items = [
        {"source_id": other, "target_id": target, "edge_type": "merged_from"}
        for target in (lost, later)
    ]
    async with seam.holding(graph_ops_service.create_edges(BulkLinkRequest(items=items))) as writer:
        await graph_store.remove_document(lost)
    _assert_item_refused_and_rest_applied(await outcome(writer), lost)


@pytest.mark.parametrize("seam_name", ["get_heading_paths", "update_document_surface_text"])
async def test_metadata_survives_a_purge_after_its_commit(
    graph_store, metadata_service, documents, monkeypatch, seam_name
):
    lost, later = documents["lost"], documents["later"]
    request = BulkMetadataRequest(
        items=[{"document_id": lost, "title": "New"}, {"document_id": later, "title": "New"}]
    )
    seam = Seam(monkeypatch, metadata_service._content, seam_name)
    async with seam.holding(metadata_service.bulk_update_metadata(request)) as writer:
        await graph_store.remove_document(lost)
    _assert_item_refused_and_rest_applied(await outcome(writer), lost)


@pytest.mark.parametrize("action", ["complete", "supersede"])
async def test_lifecycle_survives_a_purge_after_its_commit(
    graph_store, lifecycle_service, documents, monkeypatch, action
):
    """The write commits, and the row goes before it can be read back."""
    lost, other, later = documents["lost"], documents["other"], documents["later"]
    item = {"document_id": lost, "action": action}
    if action == "supersede":
        item["successor_id"] = other
    request = BulkLifecycleRequest(items=[item, {"document_id": later, "action": "complete"}])
    write = "update_document" if action == "complete" else "supersede_atomic"
    committed = asyncio.Event()
    original = getattr(graph_store, write)
    read = graph_store.get_document

    async def purging_read(doc_id):
        if doc_id == lost and committed.is_set():
            await graph_store.remove_document(lost)
        return await read(doc_id)

    async def marked(*args, **kwargs):
        committed.set()
        return await original(*args, **kwargs)

    monkeypatch.setattr(graph_store, write, marked)
    monkeypatch.setattr(graph_store, "get_document", purging_read)
    result = await outcome(lifecycle_service.bulk_set_lifecycle(request))
    _assert_item_refused_and_rest_applied(result, lost)


async def test_a_single_lifecycle_change_on_a_purged_document_is_refused(
    graph_store, lifecycle_service, documents, monkeypatch
):
    lost = documents["lost"]
    seam = Seam(monkeypatch, graph_store, "update_document")
    async with seam.holding(
        lifecycle_service._set_lifecycle(lost, SetLifecycleRequest(action="complete"))
    ) as writer:
        await graph_store.remove_document(lost)
    assert_refused(await outcome(writer), "document_not_found", 404, document_id=lost)


async def test_an_ingest_whose_predecessor_is_purged_is_refused(
    tmp_vault_dir, graph_store, ingestion_service, monkeypatch
):
    """The new version and the supersede share one transaction, so neither lands."""
    sources = tmp_vault_dir / "sources"
    for name in ("old.md", "new.md"):
        (sources / name).write_text(f"# {name}\n\nBody of {name}.")
    old = (await ingestion_service.ingest(IngestRequest(source="old.md"))).document
    seam = Seam(monkeypatch, graph_store, "insert_with_supersede_atomic")
    new = IngestRequest(source="new.md", predecessor_id=old.id)
    async with seam.holding(ingestion_service.ingest(new)) as writer:
        await graph_store.remove_document(old.id)
    assert_refused(await outcome(writer), "document_not_found", 404, document_id=old.id)
    assert await graph_store.get_total_document_count() == 0


async def test_a_colliding_update_of_a_purged_document_reports_it_absent(graph_store, monkeypatch):
    """The update meets another document's unique value, and its own row then goes."""
    await graph_store.ensure_tier3_unique_index("note", "ref")
    holder = _doc("holder", "note").model_copy(update={"tier3_metadata": {"ref": "R1"}})
    lost = _doc("lost", "note")
    for doc in (holder, lost):
        await graph_store.insert_document(doc)
    seam = Seam(monkeypatch, graph_store, "get_document")
    async with seam.holding(
        graph_store.update_document(lost.id, {"tier3_metadata": {"ref": "R1"}})
    ) as writer:
        await graph_store.remove_document(lost.id)
    assert await outcome(writer) is None


@pytest.mark.parametrize("endpoint", ["source_id", "target_id"])
async def test_a_staged_candidate_with_a_lost_endpoint_names_it(graph_store, documents, endpoint):
    lost, other = documents["lost"], documents["other"]
    await graph_store.remove_document(lost)
    ends = {"source_id": other, "target_id": other, endpoint: lost}
    edge = StagingEdge(
        id=str(uuid4()),
        edge_type="references",
        inference_evidence="e",
        confidence_tier=2,
        created_at=datetime.now(timezone.utc),
        **ends,
    )
    with pytest.raises(Exception) as refused:
        await graph_store.insert_staging_edge(edge)
    assert type(refused.value).__name__ == "EdgeEndpointMissing", repr(refused.value)
    assert refused.value.document_id == lost


@pytest.mark.parametrize("call", ["lifecycle", "metadata", "link"])
async def test_an_unexpected_failure_still_ends_the_call(
    graph_store,
    lifecycle_service,
    metadata_service,
    graph_ops_service,
    documents,
    monkeypatch,
    call,
):
    """Only a typed refusal belongs to one item; carrying on would hide a failing store."""
    other, later = documents["other"], documents["later"]

    async def broken(*args, **kwargs):
        raise RuntimeError("the store is failing")

    monkeypatch.setattr(graph_store, "insert_edge" if call == "link" else "update_document", broken)
    if call == "lifecycle":
        items = [{"document_id": other, "action": "complete"}]
        writing = lifecycle_service.bulk_set_lifecycle(BulkLifecycleRequest(items=items))
    elif call == "metadata":
        items = [{"document_id": other, "title": "New"}]
        writing = metadata_service.bulk_update_metadata(BulkMetadataRequest(items=items))
    else:
        items = [_link(other, later, "references")]
        writing = graph_ops_service.create_edges(BulkLinkRequest(items=items))
    with pytest.raises(RuntimeError, match="the store is failing"):
        await writing

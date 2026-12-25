"""The shared per-document purge primitive and the chain-shape helpers.

``_purge_one`` is audit-first and coordinates two single-store removals with no
cross-store atomicity (CAS-ADR-042); its result object must make a partial
failure fully traceable. The chain-shape helpers are storage-agnostic and are
unit-tested directly on the ``{"documents", "edges"}`` dict shape that
``GraphStore.chain_walk`` returns.
"""

import pytest

from sage.adapters.stubs import StubContentStore, StubGraphStore
from sage.maintenance._internal import (
    _chain_head_ids,
    _chain_is_linear,
    _order_chain_from_head,
    _purge_one,
)


class _GraphRemoveFails(StubGraphStore):
    """Stub graph store whose ``remove_document`` always raises."""

    async def remove_document(self, document_id: str) -> None:
        raise RuntimeError("simulated graph failure")


class _CallOrderGraph(StubGraphStore):
    """Stub graph store recording each ``remove_document`` into a shared log."""

    def __init__(self, calls: list) -> None:
        super().__init__()
        self._calls = calls

    async def remove_document(self, document_id: str) -> None:
        self._calls.append(("remove_document", document_id))
        await super().remove_document(document_id)


class _CallOrderSink:
    """Audit sink recording each append into a shared log."""

    def __init__(self, calls: list) -> None:
        self._calls = calls

    async def append(self, record) -> None:
        self._calls.append(("append", dict(record)))


class _AppendFailsSink:
    """Audit sink whose ``append`` always raises."""

    async def append(self, record) -> None:
        raise RuntimeError("simulated audit sink failure")


class _ContentRemoveFails(StubContentStore):
    """Stub content store whose ``remove_document`` always raises."""

    async def remove_document(self, document_id: str) -> None:
        raise RuntimeError("simulated content failure")


# ---------------------------------------------------------------------------
# _purge_one: audit shape and grouping ids
# ---------------------------------------------------------------------------


async def test_audit_carries_batch_id_when_supplied(
    stub_graph, stub_content, stub_audit_sink, make_doc, audit_records
):
    doc = make_doc("d")
    await stub_graph.insert_document(doc)

    result = await _purge_one(
        document_id=doc.id,
        graph_store=stub_graph,
        content_store=stub_content,
        audit_sink=stub_audit_sink,
        reason="r",
        operation="purge_batch",
        batch_id="BATCH-1",
    )

    assert result.succeeded
    (record,) = audit_records()
    assert record["batch_id"] == "BATCH-1"
    assert "chain_id" not in record


async def test_audit_carries_chain_id_when_supplied(
    stub_graph, stub_content, stub_audit_sink, make_doc, audit_records
):
    doc = make_doc("d")
    await stub_graph.insert_document(doc)

    await _purge_one(
        document_id=doc.id,
        graph_store=stub_graph,
        content_store=stub_content,
        audit_sink=stub_audit_sink,
        reason="r",
        operation="purge_chain",
        chain_id="CHAIN-1",
    )

    (record,) = audit_records()
    assert record["chain_id"] == "CHAIN-1"
    assert "batch_id" not in record


async def test_audit_omits_grouping_ids_when_none(
    stub_graph, stub_content, stub_audit_sink, make_doc, audit_records
):
    """A ``None`` grouping id must be absent from the record, not JSON null."""
    doc = make_doc("d")
    await stub_graph.insert_document(doc)

    await _purge_one(
        document_id=doc.id,
        graph_store=stub_graph,
        content_store=stub_content,
        audit_sink=stub_audit_sink,
        reason="r",
        operation="purge_document",
    )

    (record,) = audit_records()
    assert "batch_id" not in record
    assert "chain_id" not in record


async def test_missing_document_returns_failure_and_writes_no_audit(
    stub_graph, stub_content, stub_audit_sink, audit_records
):
    result = await _purge_one(
        document_id="deadbeef_missing",
        graph_store=stub_graph,
        content_store=stub_content,
        audit_sink=stub_audit_sink,
        reason="r",
        operation="purge_document",
    )
    assert result.succeeded is False
    assert result.audit_written is False
    assert audit_records() == []


# ---------------------------------------------------------------------------
# _purge_one: audit-first + weakest-binding partial-failure traceability
# ---------------------------------------------------------------------------


async def test_audit_append_precedes_graph_removal(stub_content, make_doc):
    """The sink append happens exactly once and strictly before the graph
    removal — the CAS-ADR-029 audit-first invariant, asserted on call order so
    a remove-then-append reordering fails."""
    calls: list = []
    graph = _CallOrderGraph(calls)
    doc = make_doc("d")
    await graph.insert_document(doc)
    remove = stub_content.remove_document

    async def recorded(document_id):
        calls.append(("remove_content", document_id))
        await remove(document_id)

    stub_content.remove_document = recorded

    result = await _purge_one(
        document_id=doc.id,
        graph_store=graph,
        content_store=stub_content,
        audit_sink=_CallOrderSink(calls),
        reason="r",
        operation="purge_document",
    )

    assert result.succeeded
    kinds = [kind for kind, _ in calls]
    assert kinds == ["append", "remove_content", "remove_document", "remove_content"]
    (_, record) = calls[0]
    assert record["document_id"] == doc.id
    assert record["operation"] == "purge_document"


async def test_failing_audit_append_aborts_before_any_store_mutation(
    stub_graph, stub_content, make_doc
):
    """No audit, no destruction: a sink whose append raises propagates the
    error and the document survives — ``remove_document`` is never reached."""
    doc = make_doc("d")
    await stub_graph.insert_document(doc)

    with pytest.raises(RuntimeError, match="simulated audit sink failure"):
        await _purge_one(
            document_id=doc.id,
            graph_store=stub_graph,
            content_store=stub_content,
            audit_sink=_AppendFailsSink(),
            reason="r",
            operation="purge_document",
        )

    assert await stub_graph.get_document(doc.id) is not None


async def test_audit_written_before_graph_delete(
    stub_content, stub_audit_sink, make_doc, audit_records
):
    """When the graph cascade fails, the audit record is already appended and the
    result reports graph_committed=False -- the worst case is audit-with-no-delete,
    never delete-with-no-audit."""
    graph = _GraphRemoveFails()
    doc = make_doc("d")
    await graph.insert_document(doc)

    result = await _purge_one(
        document_id=doc.id,
        graph_store=graph,
        content_store=stub_content,
        audit_sink=stub_audit_sink,
        reason="r",
        operation="purge_document",
    )

    assert result.succeeded is False
    assert result.audit_written is True
    assert result.graph_committed is False
    assert result.content_removed is True
    (record,) = audit_records()
    assert record["document_id"] == doc.id
    # The document row survives the failed cascade.
    assert await graph.get_document(doc.id) is not None


async def test_content_failure_leaves_the_document_to_find(
    stub_graph, stub_audit_sink, make_doc, audit_records
):
    """Content removal comes first, so when it fails the row is still there and the
    same command finds the document again."""
    content = _ContentRemoveFails()
    doc = make_doc("d")
    await stub_graph.insert_document(doc)

    result = await _purge_one(
        document_id=doc.id,
        graph_store=stub_graph,
        content_store=content,
        audit_sink=stub_audit_sink,
        reason="r",
        operation="purge_document",
    )

    assert result.succeeded is False
    assert result.graph_committed is False
    assert result.content_removed is False
    assert result.audit_written is True
    assert await stub_graph.get_document(doc.id) is not None
    assert len(audit_records()) == 1


async def test_a_failed_second_removal_names_what_may_be_left(
    stub_graph, stub_content, stub_audit_sink, make_doc
):
    """The row is gone by then, so nothing finds the document again: the message is all there is."""
    doc = make_doc("d")
    await stub_graph.insert_document(doc)
    remove, removals = stub_content.remove_document, []

    async def lost_the_second_time(document_id):
        removals.append(document_id)
        if len(removals) == 2:
            raise OSError("connection lost")
        await remove(document_id)

    stub_content.remove_document = lost_the_second_time

    result = await _purge_one(
        document_id=doc.id,
        graph_store=stub_graph,
        content_store=stub_content,
        audit_sink=stub_audit_sink,
        reason="r",
        operation="purge_document",
    )

    assert (result.succeeded, result.graph_committed, result.content_removed) == (
        False,
        True,
        False,
    )
    assert await stub_graph.get_document(doc.id) is None
    for words in ("connection lost", doc.id, "passages", "may remain", "will not find"):
        assert words in result.error.lower()


# ---------------------------------------------------------------------------
# Chain-shape helpers (pure)
# ---------------------------------------------------------------------------

_LINEAR_DOCS = [{"doc_id": "v1"}, {"doc_id": "v2"}, {"doc_id": "v3"}]
# supersedes: source is newer -> v3 supersedes v2 supersedes v1; head = v3.
_LINEAR_EDGES = [
    {"source_id": "v3", "target_id": "v2"},
    {"source_id": "v2", "target_id": "v1"},
]

_BRANCHED_DOCS = [{"doc_id": "v3"}, {"doc_id": "v2a"}, {"doc_id": "v2b"}]
_BRANCHED_EDGES = [
    {"source_id": "v3", "target_id": "v2a"},
    {"source_id": "v3", "target_id": "v2b"},
]


def test_chain_head_ids_linear_is_single_newest():
    assert _chain_head_ids(_LINEAR_DOCS, _LINEAR_EDGES) == ["v3"]


def test_chain_is_linear_true_for_linear():
    assert _chain_is_linear(_LINEAR_DOCS, _LINEAR_EDGES) is True


def test_chain_is_linear_false_for_branched():
    assert _chain_is_linear(_BRANCHED_DOCS, _BRANCHED_EDGES) is False


@pytest.mark.parametrize("rows", [["a", "b", "c", "h"], ["h", "a", "b", "c"]])
def test_removing_members_from_the_end_never_cuts_one_off_from_the_head(rows):
    """The store returns members in no promised order; ``b`` heads another branch."""
    edges = [
        {"source_id": "h", "target_id": "c"},
        {"source_id": "b", "target_id": "c"},
        {"source_id": "b", "target_id": "a"},
    ]
    ordered = _order_chain_from_head([{"doc_id": r} for r in rows], edges, "h")
    assert ordered == ["h", "c", "b", "a"]


def test_order_chain_from_head_is_head_first():
    assert _order_chain_from_head(_LINEAR_DOCS, _LINEAR_EDGES, "v3") == ["v3", "v2", "v1"]

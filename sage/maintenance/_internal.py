"""Shared internals for the out-of-band purge scripts.

Holds the per-document purge primitive that ``sage.maintenance.purge_document``,
``sage.maintenance.purge_batch``, and ``sage.maintenance.purge_chain`` all call,
the storage-agnostic chain-shape helpers used by ``purge_chain``, and the
store-acquisition helper the three CLIs use to obtain a live graph/content store
pair for a vault.

This module is internal to the ``sage.maintenance`` package; nothing outside it
should import it, and nothing on the SAGE request surface (``sage.mcp_server``,
``sage.api``) may import the package at all -- document removal is absent from
that surface by the No-Delete Invariant (CAS-ADR-029), and the import-topology
test enforces the boundary.

Convention: the per-document cascade writes the audit record -- through the
storage binding's purge-audit sink -- **before** it mutates either store. The
worst-case partial-failure outcome is "audit record with no delete", never
"delete with no audit record". The graph store and content store are removed in
separate coordinated operations with no cross-store atomicity (CAS-ADR-042
weakest-binding); the result object records how far the cascade got so a
partial failure is fully traceable.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sage.config import STORED_CONFIG_CONTEXT, VaultConfig

if TYPE_CHECKING:
    from sage.adapters.interfaces import ContentStore, GraphStore
    from sage.models.schemas import Document
    from sage.storage_binding import PurgeAuditSink, VaultStorageHandle, VaultStorageProvisioner


@dataclass(frozen=True)
class _PurgeOneResult:
    """Outcome of a single per-document purge.

    ``audit_written`` / ``graph_committed`` / ``content_removed`` say how far a
    failed purge got. With ``graph_committed`` false the document's row is still
    there, with its content chunks or without, and running the same purge again
    finishes it. With ``graph_committed`` true and ``content_removed`` false only
    the last step failed: the row is gone, so a rerun does not find the document,
    and passages a server wrote during the purge may remain.
    """

    document_id: str
    succeeded: bool
    error: str | None
    audit_written: bool
    graph_committed: bool
    content_removed: bool


def _audit_record(
    doc: Document,
    reason: str,
    operation: str,
    batch_id: str | None = None,
    chain_id: str | None = None,
) -> dict[str, Any]:
    """Build the audit record for one document purge.

    ``batch_id`` / ``chain_id`` are included only when supplied: single-document
    callers pass neither, batch callers pass a shared ``batch_id``, chain callers
    pass a shared ``chain_id``. A ``None`` id is *omitted* from the record, never
    serialized as JSON ``null``, so an auditor can distinguish the three modes.
    """
    record: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "operation": operation,
        "document_id": doc.id,
        "title": doc.title,
        "source_path": doc.source_path,
        "source_content_hash": doc.source_content_hash,
        "doc_type": doc.doc_type,
        "reason": reason,
    }
    if batch_id is not None:
        record["batch_id"] = batch_id
    if chain_id is not None:
        record["chain_id"] = chain_id
    return record


async def _purge_one(
    *,
    document_id: str,
    graph_store: GraphStore,
    content_store: ContentStore,
    audit_sink: PurgeAuditSink,
    reason: str,
    operation: str,
    batch_id: str | None = None,
    chain_id: str | None = None,
) -> _PurgeOneResult:
    """Audit-first per-document cascade: content chunks, graph footprint, content again.

    The caller owns all precondition checks (existence, staging edges, pipeline
    status, typed confirmation). This helper does not validate; it executes:
    fetch the document, append its audit record through the sink, remove its
    content chunks, remove its graph footprint in one transaction, then remove
    its content chunks once more. Each store removal is a separate coordinated
    operation (no cross-store atomicity, CAS-ADR-042).

    The content goes before the row because every purge finds its targets by the
    row: when the first content removal or the graph removal fails, the same
    purge run again finds the document and removes what is left. The second
    content removal takes what a running server published between the first two;
    without the row nothing more can be published. When only that one fails, a
    rerun does not find the document, and the error says what may remain.

    A failed audit append propagates before any store mutation -- no audit, no
    destruction.
    """
    doc = await graph_store.get_document(document_id)
    if doc is None:
        return _PurgeOneResult(
            document_id=document_id,
            succeeded=False,
            error="document not found",
            audit_written=False,
            graph_committed=False,
            content_removed=False,
        )

    await audit_sink.append(
        _audit_record(doc, reason, operation, batch_id=batch_id, chain_id=chain_id)
    )

    try:
        await content_store.remove_document(document_id)
    except Exception as exc:  # noqa: BLE001 -- operator tool surfaces any store error
        return _PurgeOneResult(
            document_id=document_id,
            succeeded=False,
            error=f"content delete failed: {exc}",
            audit_written=True,
            graph_committed=False,
            content_removed=False,
        )

    try:
        await graph_store.remove_document(document_id)
    except Exception as exc:  # noqa: BLE001 -- operator tool surfaces any store error
        return _PurgeOneResult(
            document_id=document_id,
            succeeded=False,
            error=f"graph cascade failed: {exc}",
            audit_written=True,
            graph_committed=False,
            content_removed=True,
        )

    try:
        await content_store.remove_document(document_id)
    except Exception as exc:  # noqa: BLE001 -- operator tool surfaces any store error
        return _PurgeOneResult(
            document_id=document_id,
            succeeded=False,
            error=(
                f"last content delete failed: {exc}. The document's row is gone. Passages a "
                f"server wrote during the purge may remain under document id {document_id}; "
                "running the purge again will not find them"
            ),
            audit_written=True,
            graph_committed=True,
            content_removed=False,
        )

    return _PurgeOneResult(
        document_id=document_id,
        succeeded=True,
        error=None,
        audit_written=True,
        graph_committed=True,
        content_removed=True,
    )


async def list_staging_edge_ids_for(graph_store: GraphStore, document_id: str) -> list[str]:
    """Ids of staging edges that reference ``document_id`` at either end."""
    return [
        s.id
        for s in await graph_store.list_staging_edges()
        if document_id in (s.source_id, s.target_id)
    ]


# ─── Chain-shape helpers (storage-agnostic) ─────────────────────────
#
# These operate on the ``{"documents": [...], "edges": [...]}`` shape that
# ``GraphStore.chain_walk`` returns: each document dict carries ``doc_id`` and
# each edge dict carries ``source_id`` / ``target_id``. They compute the head,
# linearity, and a deterministic head-first order without touching the store.


def _build_adjacency(
    documents: list[dict[str, Any]], edges: list[dict[str, str]]
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Return (successors, predecessors) keyed by doc_id.

    For an edge ``source -> target``, ``target`` is a successor of ``source`` and
    ``source`` is a predecessor of ``target``. For supersedes the source is the
    newer version, so the head (newest) has no predecessors.
    """
    successors: dict[str, set[str]] = {d["doc_id"]: set() for d in documents}
    predecessors: dict[str, set[str]] = {d["doc_id"]: set() for d in documents}
    for e in edges:
        successors.setdefault(e["source_id"], set()).add(e["target_id"])
        predecessors.setdefault(e["target_id"], set()).add(e["source_id"])
    return successors, predecessors


def _chain_is_linear(documents: list[dict[str, Any]], edges: list[dict[str, str]]) -> bool:
    """True iff every node has at most one predecessor and at most one successor."""
    successors, predecessors = _build_adjacency(documents, edges)
    return all(
        len(successors[d["doc_id"]]) <= 1 and len(predecessors[d["doc_id"]]) <= 1 for d in documents
    )


def _chain_head_ids(documents: list[dict[str, Any]], edges: list[dict[str, str]]) -> list[str]:
    """Doc ids with zero inbound edges of the named type -- the chain's heads.

    For a linear supersedes chain this is exactly one id (the newest version).
    For a branched chain (multiple roots) it can be multiple ids.
    """
    _, predecessors = _build_adjacency(documents, edges)
    return sorted(d["doc_id"] for d in documents if not predecessors.get(d["doc_id"]))


def _order_chain_from_head(
    documents: list[dict[str, Any]],
    edges: list[dict[str, str]],
    head_id: str,
) -> list[str]:
    """Head-first ordering of chain member ids via a depth-first successor walk.

    Branches are visited in sorted-id order for deterministic output. Members the
    walk does not reach, such as another head, follow in the order a walk along
    the edges in either direction finds them. Every member after the first is
    therefore joined to one listed before it, so removing members from the end
    never cuts one off from ``head_id``.
    """
    successors, predecessors = _build_adjacency(documents, edges)
    ordered: list[str] = []
    visited: set[str] = set()
    stack: list[str] = [head_id]
    while stack:
        node = stack.pop()
        if node in visited:
            continue
        visited.add(node)
        ordered.append(node)
        # Reverse-sorted so smaller ids are popped (visited) first.
        for succ in sorted(successors.get(node, set()), reverse=True):
            if succ not in visited:
                stack.append(succ)
    for node in ordered:  # grows as it is walked
        for neighbour in sorted(successors[node] | predecessors[node]):
            if neighbour not in visited:
                visited.add(neighbour)
                ordered.append(neighbour)
    return ordered


# ─── Store acquisition ──────────────────────────────────────────────


async def resolve_vault_config(
    provisioner: VaultStorageProvisioner,
    vault_id: str,
) -> VaultConfig | None:
    """Load validation-ready configuration from the vault's PostgreSQL row."""
    row = await provisioner.read_vault_config(vault_id)
    if row is None:
        return None
    return VaultConfig.model_validate(row[0], context=STORED_CONFIG_CONTEXT)


async def open_vault_stores(
    vault_id: str,
    *,
    provisioner: VaultStorageProvisioner | None = None,
) -> tuple[GraphStore, ContentStore, PurgeAuditSink, VaultStorageHandle] | None:
    """Open the stores for a vault with a row. The caller closes the handle."""
    if provisioner is None:
        from sage.mcp_init import load_stack_config_or_default, resolve_stack_storage_provisioner

        provisioner = resolve_stack_storage_provisioner(load_stack_config_or_default())

    config = await resolve_vault_config(provisioner, vault_id)
    if config is None:
        return None
    brain_root = Path(config.vault.brain_root).expanduser()

    audit_sink = provisioner.purge_audit_sink(vault_id)
    handle = await provisioner.open_vault_storage(
        vault_id, brain_root, need_graph=True, need_content=True
    )
    return handle.graph_store, handle.content_store, audit_sink, handle

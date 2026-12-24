"""Forced re-ingests beside other writers of the document they reuse.

Some cases overlap two writers, some run the same calls in sequence, and two
cancel a single writer before its job is queued.
"""

import asyncio
import copy
from types import SimpleNamespace

import pytest

from sage.config import VaultConfig
from sage.models.enums import SourceType
from sage.models.schemas import (
    IngestRequest,
    SetLifecycleRequest,
    UpdateMetadataRequest,
)
from sage.services.metadata import MetadataService
from tests.helpers.pipeline_wait import TERMINAL_PIPELINE_STATES, await_pipeline_idle
from tests.helpers.writer_schedules import Seam, assert_refused, outcome, queued_on
from tests.sage.test_lifecycle_doc_type_scoping import WORK_ITEM, _scoped
from tests.sage.test_supersede_precondition_table_driven import _build_services, _seed_file


async def _processed(store, ingestion, doc_id):
    """Wait until the document's pipeline has succeeded; a failed one times out."""
    await await_pipeline_idle(
        store, doc_id, service=ingestion, accept=TERMINAL_PIPELINE_STATES - {"failed"}
    )


@pytest.fixture
async def vault(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_vault_config_dict,
):
    """Two settled documents and the services that write them."""
    raw = _scoped(copy.deepcopy(minimal_vault_config_dict))
    raw["document_types"]["doc_types"].append(
        {
            "value": "record",
            "label": "Record",
            "metadata_schema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {"ref": {"type": "string"}},
            },
        }
    )
    config = VaultConfig.model_validate(raw)
    lifecycle, ingestion = _build_services(
        config,
        graph_store,
        lock_manager,
        stub_content_store,
        stub_embedding_provider,
        stub_abstraction_provider,
    )
    metadata = MetadataService(graph_store, lock_manager, config, stub_content_store)
    ids = []
    for name in ("old.md", "new.md"):
        _seed_file(tmp_vault_dir, name, f"# {name}\n\nBody of {name}.")
        result = await ingestion.ingest(
            IngestRequest(
                source=name, source_type=SourceType.MARKDOWN, metadata={"doc_type": WORK_ITEM}
            )
        )
        await _processed(graph_store, ingestion, result.document.id)
        ids.append(result.document.id)
    try:
        yield SimpleNamespace(
            root=tmp_vault_dir,
            store=graph_store,
            content=stub_content_store,
            ingestion=ingestion,
            lifecycle=lifecycle,
            metadata=metadata,
            old=ids[0],
            new=ids[1],
        )
    finally:
        await ingestion.stop_worker()


def _force(source="new.md", **fields):
    return IngestRequest(source=source, source_type=SourceType.MARKDOWN, force=True, **fields)


def _reuse_write(monkeypatch, vault, doc_id):
    """Hold the forced re-ingest just before it writes the document it reuses."""
    return Seam(
        monkeypatch,
        vault.store,
        "update_document",
        when=lambda target, *args, **kwargs: (
            target == doc_id and kwargs.get("processing_stage") == "indexing"
        ),
    )


async def _document_count(vault):
    return await vault.store.get_total_document_count()


# --- Pin selection ---------------------------------------------------------


@pytest.mark.parametrize("pin", ["old", "absent"])
async def test_pin_invalid_from_the_start_is_refused(vault, pin):
    pinned = vault.old if pin == "old" else "0000000a_absent"
    result = await outcome(vault.ingestion.ingest(_force(document_id=pinned)))
    assert_refused(
        result,
        "force_reingest_pin_mismatch",
        409,
        document_id=pinned,
        existing_document_id=vault.new,
    )
    assert await _document_count(vault) == 2


# --- Purge of either endpoint ----------------------------------------------


async def test_target_purged_before_a_superseding_reuse_is_refused(vault, monkeypatch):
    seam = _reuse_write(monkeypatch, vault, vault.new)
    async with seam.holding(vault.ingestion.ingest(_force(predecessor_id=vault.old))) as writer:
        await vault.store.remove_document(vault.new)
    result = await outcome(writer)
    assert_refused(result, "document_not_found", 404, document_id=vault.new)
    assert (await vault.store.get_document(vault.old)).lifecycle_status == "active"
    assert vault.new not in vault.ingestion._inflight


@pytest.mark.parametrize("change", ["purge", "archive"])
async def test_predecessor_lost_before_the_reuse_write_names_the_recovery(
    vault, monkeypatch, change
):
    seam = _reuse_write(monkeypatch, vault, vault.new)
    request = _force(predecessor_id=vault.old)
    async with seam.holding(vault.ingestion.ingest(request)) as writer:
        if change == "purge":
            await vault.store.remove_document(vault.old)
        else:
            await vault.lifecycle._set_lifecycle(vault.old, SetLifecycleRequest(action="archive"))
    result = await outcome(writer)
    if change == "purge":
        assert_refused(result, "document_not_found", 404, document_id=vault.old)
    else:
        assert_refused(
            result,
            "supersede_target_not_active",
            409,
            predecessor_id=vault.old,
            current_state="archived",
        )
    assert f"Document {vault.new} was updated" in result.message
    assert "run recompute_pipeline on it" in result.message
    assert await vault.store.find_edge_by_natural_key(vault.new, vault.old, "supersedes") is None
    await vault.ingestion.recompute_pipeline(vault.new)
    await _processed(vault.store, vault.ingestion, vault.new)


# --- Competing edits of the reused document --------------------------------


@pytest.mark.parametrize("edit", ["block", "retype"])
async def test_reuse_after_a_competing_edit_validates_against_it(vault, edit):
    """A forced re-ingest is checked against the document as last written."""
    if edit == "block":
        await vault.lifecycle._set_lifecycle(vault.new, SetLifecycleRequest(action="block"))
        request = _force(metadata={"doc_type": "note"})
        refusal = ("lifecycle_state_not_applicable", 409)
        detail = {"current_state": "blocked", "doc_type": "note"}
    else:
        # The payload fits the type the document had, and not the one it has now.
        for doc_type in ("record", "note"):
            await vault.metadata._update_metadata(
                vault.new, UpdateMetadataRequest(doc_type=doc_type)
            )
        request = _force(tier3_metadata={"ref": "R-1"})
        refusal, detail = ("tier3_schema_violation", 400), {"doc_type": "note"}
    edited = await vault.store.get_document(vault.new)
    result = await outcome(vault.ingestion.ingest(request))
    assert_refused(result, *refusal, **detail)
    assert await vault.store.get_document(vault.new) == edited


# --- Successors and moves --------------------------------------------------


@pytest.mark.parametrize("overlap", [False, True])
async def test_forced_update_of_the_head_ends_as_if_the_successor_landed_first(
    vault, monkeypatch, overlap
):
    head = await vault.store.get_document(vault.old)
    _seed_file(vault.root, "next.md", "# next\n\nA new version.")
    successor = IngestRequest(
        source="next.md",
        source_type=SourceType.MARKDOWN,
        predecessor_id=head.id,
        expected_head_version=head.version_token,
    )
    forced = _force("old.md", metadata={"title": "Renamed"})
    if overlap:
        seam = Seam(monkeypatch, vault.store, "insert_with_supersede_atomic")
        async with seam.holding(vault.ingestion.ingest(successor)) as writer:
            # Its pipeline stamps status under the lock the successor holds.
            await vault.ingestion.ingest(forced, wait_for_pipeline=False)
        result = await writer
        await _processed(vault.store, vault.ingestion, head.id)
    else:
        result = await vault.ingestion.ingest(successor)
        await vault.ingestion.ingest(forced)
    stored = await vault.store.get_document(head.id)
    assert (stored.lifecycle_status, stored.title) == ("archived", "Renamed")
    assert int(stored.version_token) == int(head.version_token) + 2
    assert result.is_new and result.document.title == "next"
    edges = await vault.store.get_edges_by_target(head.id, "supersedes")
    assert [edge.source_id for edge in edges] == [result.document.id]


async def test_new_successor_waits_out_another_successor(vault, monkeypatch):
    head = await vault.store.get_document(vault.old)
    requests = []
    for name in ("one.md", "two.md"):
        _seed_file(vault.root, name, f"# {name}\n\nA new version in {name}.")
        requests.append(
            IngestRequest(
                source=name,
                source_type=SourceType.MARKDOWN,
                predecessor_id=head.id,
                expected_head_version=head.version_token,
            )
        )
    seam = Seam(monkeypatch, vault.store, "insert_with_supersede_atomic")
    async with seam.holding(vault.ingestion.ingest(requests[0])) as first:
        second = asyncio.create_task(vault.ingestion.ingest(requests[1]))
        await queued_on(vault.ingestion._locks.lock(head.id), second)
    winner, loser = await outcome(first), await outcome(second)
    assert winner.is_new
    assert_refused(
        loser,
        "stale_chain_head",
        409,
        predecessor_id=head.id,
        expected_head_version=head.version_token,
        current_head_id=winner.document.id,
    )
    assert len(await vault.store.get_edges_by_target(head.id, "supersedes")) == 1


@pytest.mark.parametrize("overlap", [False, True])
async def test_request_for_the_old_path_does_not_undo_a_pinned_move(vault, monkeypatch, overlap):
    """An admitted request for the old path leaves the path the move settled."""
    _seed_file(vault.root, "moved.md", "# new.md\n\nBody of new.md.")
    move = _force("moved.md", document_id=vault.new)
    stay = _force("new.md", metadata={"title": "Renamed"})
    if overlap:
        seam = _reuse_write(monkeypatch, vault, vault.new)
        async with seam.holding(vault.ingestion.ingest(stay)) as writer:
            await vault.ingestion.ingest(move)
        await writer
    else:
        await vault.ingestion.ingest(stay)
        await vault.ingestion.ingest(move)
    await _processed(vault.store, vault.ingestion, vault.new)
    stored = await vault.store.get_document(vault.new)
    assert (stored.source_path, stored.title) == ("moved.md", "Renamed")
    assert await _document_count(vault) == 2


async def test_request_for_the_old_path_after_a_move_is_refused(vault):
    _seed_file(vault.root, "moved.md", "# new.md\n\nBody of new.md.")
    await vault.ingestion.ingest(_force("moved.md", document_id=vault.new))
    result = await outcome(vault.ingestion.ingest(_force("new.md")))
    assert_refused(
        result,
        "force_reingest_path_mismatch",
        409,
        existing_document_id=vault.new,
        existing_source_path="moved.md",
        new_source_path="new.md",
    )
    assert (await vault.store.get_document(vault.new)).source_path == "moved.md"
    assert await _document_count(vault) == 2


# --- Cancellation before the job is queued ---------------------------------


async def test_cancelled_recovery_releases_the_claim(vault, monkeypatch):
    await vault.store.update_document(
        vault.new, {"pipeline_status": "indexing_complete"}, advance_version=False
    )
    seam = Seam(
        monkeypatch,
        vault.store,
        "update_document",
        when=lambda target, *args, **kwargs: target == vault.new,
    )
    writer = asyncio.create_task(vault.ingestion.recover_incomplete_documents())
    async with asyncio.timeout(10):
        await seam.reached.wait()
    assert vault.new in vault.ingestion._inflight
    writer.cancel()
    assert isinstance(await outcome(writer), asyncio.CancelledError)
    assert vault.new not in vault.ingestion._inflight, "a claim outlived its cancelled caller"
    await vault.ingestion.recompute_pipeline(vault.new)
    await _processed(vault.store, vault.ingestion, vault.new)


async def test_cancelled_reuse_leaves_a_recoverable_document(vault, monkeypatch):
    seam = Seam(
        monkeypatch,
        vault.store,
        "update_document",
        when=lambda target, *args, **kwargs: kwargs.get("processing_stage") == "indexing",
        after=True,
    )
    writer = asyncio.create_task(vault.ingestion.ingest(_force(), wait_for_pipeline=False))
    async with asyncio.timeout(10):
        await seam.reached.wait()
    writer.cancel()
    assert isinstance(await outcome(writer), asyncio.CancelledError)
    stored = await vault.store.get_document(vault.new)
    assert stored.pipeline_status == "projection_complete"
    assert vault.new not in vault.ingestion._inflight
    await vault.ingestion.recompute_pipeline(vault.new)
    await _processed(vault.store, vault.ingestion, vault.new)


@pytest.mark.parametrize("operation", ["reabstract", "recompute_pipeline"])
async def test_cancellation_before_the_job_is_queued_releases_the_claim(
    vault, monkeypatch, operation
):
    seam = Seam(monkeypatch, vault.store, "update_document")
    writer = asyncio.create_task(getattr(vault.ingestion, operation)(vault.new))
    async with asyncio.timeout(10):
        await seam.reached.wait()
    writer.cancel()
    assert isinstance(await outcome(writer), asyncio.CancelledError)
    assert vault.new not in vault.ingestion._inflight, "a claim outlived its cancelled caller"
    await vault.ingestion.recompute_pipeline(vault.new)
    await _processed(vault.store, vault.ingestion, vault.new)

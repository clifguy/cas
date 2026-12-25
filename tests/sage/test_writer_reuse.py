"""Forced re-ingests beside other writers of the document they reuse.

Some cases overlap two writers, some run the same calls in sequence, and some
cancel a single writer, before or after the write that starts its processing.
"""

import asyncio
import copy
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from sage.api.errors import SAGEError, translate_validation_error
from sage.config import VaultConfig
from sage.models.enums import PipelineStatus, SourceType
from sage.models.schemas import (
    IngestRequest,
    ListFieldPatch,
    SetLifecycleRequest,
    UpdateMetadataRequest,
)
from sage.services.filename_parser import ParsedMetadata
from sage.services.ingestion import IngestResult
from sage.services.metadata import MetadataService
from sage.source_adapters.markdown_adapter import MarkdownAdapter
from sage.storage.locks import DocumentLockManager
from sage.vault_source_binding import FilesystemVaultSourceStore
from tests.helpers.pipeline_wait import TERMINAL_PIPELINE_STATES, await_pipeline_idle
from tests.helpers.writer_schedules import LIMIT, Seam, assert_refused, outcome, queued_on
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
                "properties": {"ref": {"type": "string"}, "kind": {"type": "string"}},
            },
        }
    )
    raw["document_types"]["doc_types"].append(
        {
            "value": "numbered",
            "label": "Numbered",
            "metadata_schema": {
                "type": "object",
                "required": ["number"],
                "properties": {"number": {"type": "string"}},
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
    others = []
    try:
        yield SimpleNamespace(
            others=others,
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
        for service in (ingestion, *others):
            await service.stop_worker()


def _another_process(vault):
    """A service over the same stores that shares no lock or claim with the first."""
    first = vault.ingestion
    _, other = _build_services(
        first._config,
        vault.store,
        DocumentLockManager(),
        vault.content,
        first._embedding,
        first._abstraction,
    )
    vault.others.append(other)
    return other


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


@pytest.mark.parametrize("with_predecessor", [False, True])
async def test_pinned_target_purged_during_selection_is_refused(
    vault, monkeypatch, with_predecessor
):
    fields = {"predecessor_id": vault.old} if with_predecessor else {}
    request = _force(document_id=vault.new, **fields)
    seam = Seam(monkeypatch, vault.ingestion, "_resolve_force_target", after=True)
    async with seam.holding(vault.ingestion.ingest(request)) as writer:
        await vault.store.remove_document(vault.new)
    result = await outcome(writer)
    assert await _document_count(vault) == 1, "the pinned re-ingest created another document"
    assert_refused(result, "document_not_found", 404, document_id=vault.new)
    assert not vault.ingestion._inflight


async def test_unpinned_target_purged_during_selection_is_created_again(vault, monkeypatch):
    """Nothing holds the bytes any more, as if the purge had come first."""
    seam = Seam(monkeypatch, vault.ingestion, "_resolve_force_target", after=True)
    async with seam.holding(vault.ingestion.ingest(_force())) as writer:
        await vault.store.remove_document(vault.new)
    result = await outcome(writer)
    assert result.is_new
    assert await _document_count(vault) == 2


async def test_target_purged_before_its_allowance_is_checked_is_refused(vault, monkeypatch):
    """A missing document is not reported as one whose allowance does not fit."""
    seam = Seam(monkeypatch, vault.ingestion, "_refuse_uncovered_indexing")
    async with seam.holding(vault.ingestion.ingest(_force())) as writer:
        await vault.store.remove_document(vault.new)
    result = await outcome(writer)
    assert_refused(result, "document_not_found", 404, document_id=vault.new)
    assert not vault.ingestion._inflight


async def test_target_purged_before_the_reuse_write_is_refused(vault, monkeypatch):
    seam = _reuse_write(monkeypatch, vault, vault.new)
    async with seam.holding(vault.ingestion.ingest(_force())) as writer:
        await vault.store.remove_document(vault.new)
    result = await outcome(writer)
    assert_refused(result, "document_not_found", 404, document_id=vault.new)
    assert vault.new not in vault.ingestion._inflight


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


async def _queued_behind_the_reuse(monkeypatch, vault, doc_id, request, edit):
    """Run ``edit`` while a forced re-ingest is about to write; return both outcomes."""
    seam = _reuse_write(monkeypatch, vault, doc_id)
    async with seam.holding(vault.ingestion.ingest(request)) as writer:
        second = asyncio.create_task(edit)
        await queued_on(vault.ingestion._locks.lock(doc_id), second)
    return await outcome(writer), await outcome(second)


def _after_its_checks(monkeypatch, vault):
    """Hold a forced re-ingest between its allowance check and its write."""
    return Seam(monkeypatch, vault.ingestion, "_refuse_uncovered_indexing", after=True)


async def test_reuse_does_not_retype_a_document_out_of_its_new_state(vault, monkeypatch):
    """A state scoped to one type never holds a document of another."""
    forced, blocked = await _queued_behind_the_reuse(
        monkeypatch,
        vault,
        vault.new,
        _force(metadata={"doc_type": "note"}),
        vault.lifecycle._set_lifecycle(vault.new, SetLifecycleRequest(action="block")),
    )
    stored = await vault.store.get_document(vault.new)
    assert (stored.lifecycle_status, stored.doc_type) == ("active", "note")
    assert forced.document.id == vault.new
    assert isinstance(blocked, SAGEError)


async def test_reuse_does_not_write_metadata_for_a_type_the_document_left(vault, monkeypatch):
    """Typed metadata is stored only under the type whose schema admitted it."""
    await vault.metadata._update_metadata(vault.new, UpdateMetadataRequest(doc_type="record"))
    _forced, retyped = await _queued_behind_the_reuse(
        monkeypatch,
        vault,
        vault.new,
        _force(tier3_metadata={"ref": "R-1"}),
        vault.metadata._update_metadata(vault.new, UpdateMetadataRequest(doc_type="note")),
    )
    stored = await vault.store.get_document(vault.new)
    assert (stored.doc_type, stored.tier3_metadata) == ("record", {"ref": "R-1"})
    assert_refused(retyped, "tier3_doc_type_change_stale_keys", 400, new_doc_type="note")


@pytest.mark.parametrize("edit", ["block", "retype"])
async def test_an_edit_after_the_checks_decides_the_reuse(vault, monkeypatch, edit):
    if edit == "block":
        request = _force(metadata={"doc_type": "note"})
        refusal = ("lifecycle_state_not_applicable", 409)
        detail = {"current_state": "blocked", "doc_type": "note"}
    else:
        await vault.metadata._update_metadata(vault.new, UpdateMetadataRequest(doc_type="record"))
        request = _force(tier3_metadata={"ref": "R-1"})
        refusal, detail = ("tier3_schema_violation", 400), {"doc_type": "note"}
    seam = _after_its_checks(monkeypatch, vault)
    async with seam.holding(vault.ingestion.ingest(request)) as writer:
        if edit == "block":
            await vault.lifecycle._set_lifecycle(vault.new, SetLifecycleRequest(action="block"))
        else:
            await vault.metadata._update_metadata(vault.new, UpdateMetadataRequest(doc_type="note"))
        edited = await vault.store.get_document(vault.new)
    assert_refused(await outcome(writer), *refusal, **detail)
    assert await vault.store.get_document(vault.new) == edited
    assert not vault.ingestion._inflight


@pytest.mark.parametrize("when", ["in sequence", "queued", "after the checks"])
async def test_reuse_keeps_a_tag_added_while_it_ran(vault, monkeypatch, when):
    _emit_tags(monkeypatch, ["format:markdown"])
    edit = vault.metadata._update_metadata(
        vault.new, UpdateMetadataRequest(tags=ListFieldPatch(add=["kept"]))
    )
    if when == "in sequence":
        await edit
        await vault.ingestion.ingest(_force())
    elif when == "queued":
        results = await _queued_behind_the_reuse(monkeypatch, vault, vault.new, _force(), edit)
        assert not any(isinstance(result, BaseException) for result in results)
    else:
        seam = _after_its_checks(monkeypatch, vault)
        async with seam.holding(vault.ingestion.ingest(_force())) as writer:
            await edit
        await writer
    stored = await vault.store.get_document(vault.new)
    assert sorted(stored.tags) == ["format:markdown", "kept"]


async def test_a_reuse_refused_at_its_first_check_records_no_reason(vault, monkeypatch):
    await vault.lifecycle._set_lifecycle(vault.new, SetLifecycleRequest(action="block"))
    decisions = _spy(monkeypatch, vault.content, "authorize_reprocessing")
    request = _force(metadata={"doc_type": "note"}, config=_config(1024))
    result = await outcome(vault.ingestion.ingest(request))
    assert_refused(result, "lifecycle_state_not_applicable", 409, current_state="blocked")
    assert not decisions


# --- Other work on the reused document -------------------------------------


def _reuse_writes(monkeypatch, vault):
    """Record whether each write of a forced re-ingest landed."""
    answers = []
    update = vault.store.update_document

    async def recording(doc_id, updates, **kwargs):
        answer = await update(doc_id, updates, **kwargs)
        # Only an ingest writes this field.
        if "source_modified_at" in updates:
            answers.append(answer is not None)
        return answer

    monkeypatch.setattr(vault.store, "update_document", recording)
    return answers


def _spy(monkeypatch, target, name):
    calls = []
    original = getattr(target, name)

    async def recording(*args, **kwargs):
        calls.append(args)
        return await original(*args, **kwargs)

    monkeypatch.setattr(target, name, recording)
    return calls


def _config(tokens):
    return {"discovery_selection": {"max_tokens": tokens}}


async def test_reuse_overtaken_by_another_config_ends_as_if_it_came_last(vault, monkeypatch):
    """A re-ingest is checked against the allowance as it is when it writes."""
    other = _another_process(vault)
    seam = _reuse_write(monkeypatch, vault, vault.new)
    async with seam.holding(vault.ingestion.ingest(_force())) as writer:
        await other.ingest(_force(config=_config(4096)))
        await _processed(vault.store, other, vault.new)
    assert not isinstance(await outcome(writer), BaseException)
    stored = await vault.store.get_document(vault.new)
    assert (stored.pipeline_status, stored.pipeline_error) == ("abstraction_complete", None)
    assert not stored.adapter_config


@pytest.mark.parametrize(
    ("config", "overtaking"),
    [(None, [2048, 4096]), (_config(1024), [2048])],
    ids=["twice", "once under a changed config"],
)
async def test_reuse_overtaken_again_opens_one_allowance(vault, monkeypatch, config, overtaking):
    """One reason covers the whole call, so the allowance it opened is not opened again."""
    other = _another_process(vault)
    decisions = _spy(monkeypatch, vault.content, "authorize_reprocessing")
    seams = [_reuse_write(monkeypatch, vault, vault.new)]
    writer = asyncio.create_task(vault.ingestion.ingest(_force(config=config)))
    try:
        for tokens in overtaking:
            async with asyncio.timeout(LIMIT):
                await seams[-1].reached.wait()
            await other.ingest(_force(config=_config(tokens)))
            await _processed(vault.store, other, vault.new)
            overtaken = await vault.store.get_document(vault.new)
            # Placed after the overtaking write, so that it holds this call's next one.
            seams.append(_reuse_write(monkeypatch, vault, vault.new))
            seams[-2].release.set()
        async with asyncio.timeout(LIMIT):
            result = await outcome(writer)
    finally:
        for seam in seams:
            seam.release.set()
    assert_refused(
        result,
        "processing_allowance_unavailable",
        409,
        document_id=vault.new,
        allowance="embedding",
        reason="changed",
    )
    assert await vault.store.get_document(vault.new) == overtaken
    assert not vault.ingestion._inflight
    assert len({args[2] for args in decisions}) == len(overtaking) + 1


async def test_recompute_admitted_at_the_moment_of_the_write(vault, monkeypatch):
    other = _another_process(vault)
    answers = _reuse_writes(monkeypatch, vault)
    seam = _reuse_write(monkeypatch, vault, vault.new)
    request = _force(metadata={"title": "Renamed"})
    async with seam.holding(vault.ingestion.ingest(request)) as writer:
        await other.recompute_pipeline(vault.new)
        await _processed(vault.store, other, vault.new)
    result = await outcome(writer)
    assert result.document.title == "Renamed"
    assert result.document.pipeline_status == "abstraction_complete"
    assert answers == [False, True], "control: the recompute must overtake the first write"


async def test_reuse_checks_again_when_the_status_moves_at_the_same_attempt(vault, monkeypatch):
    """A job that ends at the attempt the call read has changed what it checked."""
    other = _another_process(vault)
    answers = _reuse_writes(monkeypatch, vault)
    checks = _spy(monkeypatch, vault.ingestion, "_refuse_uncovered_indexing")
    before = await vault.store.get_document(vault.new)
    seam = _reuse_write(monkeypatch, vault, vault.new)
    async with seam.holding(vault.ingestion.ingest(_force())) as writer:
        await other._stamp_pipeline_status(
            vault.new, PipelineStatus.FAILED, {"pipeline_error": "stopped"}
        )
        moved = await vault.store.get_document(vault.new)
        assert moved.pipeline_status != before.pipeline_status
        assert moved.processing_coverage.attempt == before.processing_coverage.attempt
    result = await outcome(writer)
    assert (answers, len(checks)) == ([False, True], 2)
    assert (result.document.pipeline_status, result.document.pipeline_error) == (
        "abstraction_complete",
        None,
    )


@pytest.mark.parametrize("tokens", [None, 1024], ids=["own config", "under a changed config"])
async def test_reuse_gives_up_when_every_write_is_overtaken(vault, monkeypatch, tokens):
    """The document is as it was; the reason given for another config stays recorded, once."""
    config = _config(tokens) if tokens else None
    decisions = _spy(monkeypatch, vault.content, "authorize_reprocessing")
    before = await vault.store.get_document(vault.new)
    update = vault.store.update_document
    lost = []

    async def overtaken(doc_id, updates, **kwargs):
        if kwargs.get("processing_stage") == "indexing":
            lost.append(doc_id)
            return None
        return await update(doc_id, updates, **kwargs)

    monkeypatch.setattr(vault.store, "update_document", overtaken)
    async with asyncio.timeout(LIMIT):
        result = await outcome(vault.ingestion.ingest(_force(config=config)))
    assert_refused(result, "vault_source_store_unavailable", 503, source_path="new.md")
    assert "other work kept changing" in result.message
    assert lost == [vault.new] * 3
    assert len({args[2] for args in decisions}) == (1 if tokens else 0)
    assert await vault.store.get_document(vault.new) == before
    assert not vault.ingestion._inflight


@pytest.mark.parametrize("at", ["next read", "next write"])
async def test_a_reuse_cancelled_after_losing_its_write_queues_nothing(vault, monkeypatch, at):
    """The work that won keeps the document, and finishes it."""
    other = _another_process(vault)
    queued = _handed_over(monkeypatch, vault.ingestion)
    working = Seam(monkeypatch, other, "_stage2_indexing", after=True)
    lost = _reuse_write(monkeypatch, vault, vault.new)
    seams = [working, lost]
    writer = asyncio.create_task(vault.ingestion.ingest(_force(), wait_for_pipeline=False))
    try:
        async with asyncio.timeout(LIMIT):
            await lost.reached.wait()
            await other.recompute_pipeline(vault.new)
            await working.reached.wait()
            winner = (await vault.store.get_document(vault.new)).processing_coverage.attempt
            if at == "next read":
                following = Seam(monkeypatch, vault.store, "get_document")
            else:
                following = _reuse_write(monkeypatch, vault, vault.new)
            seams.append(following)
            lost.release.set()
            await following.reached.wait()
            writer.cancel()
            assert isinstance(await outcome(writer), asyncio.CancelledError)
        assert not queued and not vault.ingestion._inflight
        stored = await vault.store.get_document(vault.new)
        assert stored.processing_coverage.attempt == winner
    finally:
        for seam in seams:
            seam.release.set()
    await _processed(vault.store, other, vault.new)


async def test_a_reuse_cancelled_while_it_waits_for_the_document_leaves_it(vault, monkeypatch):
    before = await vault.store.get_document(vault.new)
    queued = _handed_over(monkeypatch, vault.ingestion)
    lock = vault.ingestion._locks.lock(vault.new)
    async with lock:
        writer = asyncio.create_task(vault.ingestion.ingest(_force(), wait_for_pipeline=False))
        await queued_on(lock, writer)
        for _ in range(3):
            writer.cancel()
            await asyncio.sleep(0)
    assert isinstance(await outcome(writer), asyncio.CancelledError)
    assert await vault.store.get_document(vault.new) == before
    assert not lock.locked() and not queued and not vault.ingestion._inflight


@pytest.mark.parametrize("overlap", [False, True], ids=["in sequence", "overlap"])
async def test_crossed_supersessions_do_not_block_each_other(vault, monkeypatch, overlap):
    one = vault.ingestion.ingest(_force("new.md", predecessor_id=vault.old))
    two = vault.ingestion.ingest(_force("old.md", predecessor_id=vault.new))
    seams = []
    try:
        async with asyncio.timeout(LIMIT):
            if overlap:
                seams.append(_after_its_checks(monkeypatch, vault))
                first = asyncio.create_task(one)
                await seams[0].reached.wait()
                seams.append(_reuse_write(monkeypatch, vault, vault.old))
                second = asyncio.create_task(two)
                await seams[1].reached.wait()
                seams[0].release.set()
                await queued_on(vault.ingestion._locks.lock(vault.old), first)
                seams[1].release.set()
                results = [await outcome(first), await outcome(second)]
            else:
                results = [await outcome(one), await outcome(two)]
    finally:
        for seam in seams:
            seam.release.set()
    assert all(isinstance(result, (IngestResult, SAGEError)) for result in results), results
    assert not vault.ingestion._inflight


async def test_the_reuse_lock_is_held_only_for_the_write(vault, monkeypatch):
    lock = vault.ingestion._locks.lock(vault.new)
    held = {}

    def watch(target, name, label=None, when=lambda *args, **kwargs: True):
        original = getattr(target, name)

        async def watched(*args, **kwargs):
            if when(*args, **kwargs):
                held.setdefault(label or name, set()).add(lock.locked())
            return await original(*args, **kwargs)

        monkeypatch.setattr(target, name, watched)

    service = vault.ingestion
    watch(service, "_open_allowances")
    watch(service, "_refuse_uncovered_indexing")
    watch(service, "_prepare_forced_supersede")
    watch(vault.store, "supersede_atomic")
    watch(
        vault.store,
        "update_document",
        when=lambda *args, **kwargs: kwargs.get("processing_stage") == "indexing",
    )
    watch(
        vault.content,
        "publish_processing",
        when=lambda doc_id, attempt, dimensions, **kwargs: "source_retention" in dimensions,
    )
    project = MarkdownAdapter.project
    retain = FilesystemVaultSourceStore.retain_source

    def retaining(self, *args, **kwargs):
        held.setdefault("retain_source", set()).add(lock.locked())
        return retain(self, *args, **kwargs)

    async def projecting(self, *args, **kwargs):
        held.setdefault("project", set()).add(lock.locked())
        return await project(self, *args, **kwargs)

    monkeypatch.setattr(MarkdownAdapter, "project", projecting)
    monkeypatch.setattr(FilesystemVaultSourceStore, "retain_source", retaining)
    await service.ingest(_force(predecessor_id=vault.old, config=_config(4096)))
    assert held == {
        "retain_source": {False},
        "project": {False},
        "_prepare_forced_supersede": {False},
        "_open_allowances": {False},
        "_refuse_uncovered_indexing": {False},
        "update_document": {True},
        "supersede_atomic": {False},
        "publish_processing": {False},
    }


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
            second = asyncio.create_task(vault.ingestion.ingest(forced))
            await queued_on(vault.ingestion._locks.lock(head.id), second)
        result = await writer
        await second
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
            second = asyncio.create_task(vault.ingestion.ingest(move))
            await queued_on(vault.ingestion._locks.lock(vault.new), second)
        await writer
        await second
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


async def test_a_cancelled_reuse_finishes_its_document(vault, monkeypatch):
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


# --- Metadata a single ingest writes ---------------------------------------


def _patch_projection(monkeypatch, **extra):
    """Have the Markdown adapter report ``extra`` in its projection's metadata."""
    project = MarkdownAdapter.project

    async def projecting(self, path, config):
        projection = await project(self, path, config)
        projection.metadata.update(copy.deepcopy(extra))
        return projection

    monkeypatch.setattr(MarkdownAdapter, "project", projecting)


def _emit_tags(monkeypatch, tags):
    _patch_projection(monkeypatch, adapter_tags=tags)


def _extract_fields(monkeypatch, **fields):
    _patch_projection(monkeypatch, adapter_tier3_metadata=fields)


async def _as_record(vault, **tier3):
    await vault.metadata._update_metadata(vault.new, UpdateMetadataRequest(doc_type="record"))
    await vault.ingestion.ingest(_force(tier3_metadata=tier3))
    await _processed(vault.store, vault.ingestion, vault.new)
    return await vault.store.get_document(vault.new)


@pytest.mark.parametrize("dry_run", [False, True])
async def test_reuse_refuses_a_type_that_does_not_declare_the_stored_fields(vault, dry_run):
    before = await _as_record(vault, ref="R-1")
    result = await outcome(
        vault.ingestion.ingest(_force(metadata={"doc_type": "note"}, dry_run=dry_run))
    )
    assert_refused(
        result,
        "tier3_schema_violation",
        400,
        doc_type="note",
        instance={"ref": "R-1"},
    )
    assert await vault.store.get_document(vault.new) == before
    if not dry_run:
        cleared = _force(metadata={"doc_type": "note"}, tier3_metadata={})
        stored = (await vault.ingestion.ingest(cleared)).document
        assert (stored.doc_type, stored.tier3_metadata) == ("note", {})


@pytest.mark.parametrize("dry_run", [False, True])
async def test_a_type_read_from_the_filename_is_judged_too(vault, monkeypatch, dry_run):
    before = await _as_record(vault, ref="R-1")
    monkeypatch.setattr(
        vault.ingestion,
        "_parse_source_filename",
        lambda *args, **kwargs: ParsedMetadata(title="new", doc_type="note"),
    )
    result = await outcome(vault.ingestion.ingest(_force(needs_review=True, dry_run=dry_run)))
    assert_refused(result, "tier3_schema_violation", 400, doc_type="note", instance={"ref": "R-1"})
    assert await vault.store.get_document(vault.new) == before


async def test_a_dry_run_judges_a_type_change_without_the_filename_fields(vault, monkeypatch):
    """A field the filename supplies can complete the stored ones; a dry run cannot see it."""
    before = await _as_record(vault, ref="R-1")
    _extract_fields(monkeypatch, number="7")
    request = _force(metadata={"doc_type": "numbered"})
    result = await outcome(vault.ingestion.ingest(request.model_copy(update={"dry_run": True})))
    assert_refused(
        result, "tier3_schema_violation", 400, doc_type="numbered", instance={"ref": "R-1"}
    )
    assert await vault.store.get_document(vault.new) == before
    stored = (await vault.ingestion.ingest(request)).document
    assert (stored.doc_type, stored.tier3_metadata) == ("numbered", {"ref": "R-1", "number": "7"})


async def test_a_forced_retype_of_a_document_without_typed_metadata_is_accepted(vault):
    """The new type requires a field; nothing is held to a payload nobody gave."""
    request = _force(metadata={"doc_type": "numbered"})
    assert (await vault.ingestion.ingest(request.model_copy(update={"dry_run": True}))).dry_run
    stored = (await vault.ingestion.ingest(request)).document
    assert (stored.doc_type, stored.tier3_metadata) == ("numbered", None)


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ({"ref": "curated"}, {"ref": "curated", "kind": "from-filename"}),
        ({"ref": "curated", "kind": "curated"}, {"ref": "curated", "kind": "curated"}),
        ({}, {"ref": "from-filename", "kind": "from-filename"}),
    ],
    ids=["one-missing", "none-missing", "all-missing"],
)
async def test_the_adapter_fills_only_the_fields_the_document_lacks(
    vault, monkeypatch, stored, expected
):
    await _as_record(vault, **stored)
    _extract_fields(monkeypatch, ref="from-filename", kind="from-filename")
    await vault.ingestion.ingest(_force())
    assert (await vault.store.get_document(vault.new)).tier3_metadata == expected


@pytest.mark.parametrize(
    ("stored", "extracted"),
    [({"ref": "kept", "retired": "x"}, {"kind": "found"}), ({"ref": "kept"}, {"unknown": "found"})],
    ids=["stored-already-breaks-the-schema", "undeclared-field"],
)
async def test_filename_fields_that_do_not_fit_are_left_out(vault, monkeypatch, stored, extracted):
    """A fill that would not fit the type is left out, and a dry run agrees."""
    await _as_record(vault)
    await vault.store.update_document(vault.new, {"tier3_metadata": stored})
    _extract_fields(monkeypatch, **extracted)
    assert (await vault.ingestion.ingest(_force(dry_run=True))).dry_run
    await vault.ingestion.ingest(_force())
    assert (await vault.store.get_document(vault.new)).tier3_metadata == stored


@pytest.mark.parametrize("empty", [{"tags": []}, {"tags": ""}, {"codes": []}, {"codes": ""}])
async def test_reuse_clears_tags_beside_an_adapter_that_adds_its_own(vault, monkeypatch, empty):
    await vault.metadata._update_metadata(
        vault.new, UpdateMetadataRequest(tags=ListFieldPatch(add=["old"]))
    )
    _emit_tags(monkeypatch, ["from-source"])
    await vault.ingestion.ingest(_force(metadata=empty))
    assert (await vault.store.get_document(vault.new)).tags == ["from-source"]


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("dry_run", [False, True])
async def test_an_empty_doc_type_is_refused(vault, force, dry_run):
    before = await vault.store.get_document(vault.new)
    request = _force(metadata={"doc_type": ""}, dry_run=dry_run).model_copy(update={"force": force})
    assert_refused(await outcome(vault.ingestion.ingest(request)), "invalid_doc_type", 400)
    assert await vault.store.get_document(vault.new) == before


async def test_an_empty_doc_type_is_refused_for_a_new_file(vault, tmp_path):
    source = tmp_path / "novel.md"
    source.write_text("# novel\n\nBody.")
    files = sorted(p for p in vault.root.rglob("*") if p.is_file())
    request = IngestRequest(
        source=str(source), source_type=SourceType.MARKDOWN, metadata={"doc_type": ""}
    )
    assert_refused(await outcome(vault.ingestion.ingest(request)), "invalid_doc_type", 400)
    assert await _document_count(vault) == 2
    assert sorted(p for p in vault.root.rglob("*") if p.is_file()) == files


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize(
    "key",
    [
        "title",
        "doc_type",
        "project",
        "version_label",
        "authority_scope",
        "document_date",
        "unrecognized",
    ],
)
def test_a_list_for_a_single_valued_field_is_refused(key, force):
    with pytest.raises(ValidationError) as excinfo:
        IngestRequest(
            source="new.md",
            source_type=SourceType.MARKDOWN,
            force=force,
            metadata={key: ["a", "b"]},
        )
    refusal = translate_validation_error(excinfo.value)
    assert_refused(refusal, "invalid_parameter", 422, parameter=f"metadata.{key}")


@pytest.mark.parametrize("key", ["tags", "codes"])
def test_a_list_is_still_accepted_where_the_field_holds_one(key):
    assert _force(metadata={key: ["a", "b"]}).metadata == {key: ["a", "b"]}


async def test_a_forced_dry_run_without_a_payload_reports_no_typed_validation(vault):
    """The flag says whether the caller's own payload was checked, nothing more."""
    preview = await vault.ingestion.ingest(_force(metadata={"doc_type": "note"}, dry_run=True))
    assert (preview.resolved_doc_type, preview.tier3_validated) == ("note", False)


# --- Losing the document after the write -----------------------------------


def _receipt(monkeypatch, vault):
    """Hold the first publication of what an ingest retained."""
    return Seam(
        monkeypatch,
        vault.content,
        "publish_processing",
        when=lambda doc_id, attempt, dimensions, **kwargs: "source_retention" in dimensions,
    )


def _handed_over(monkeypatch, service):
    """Record each document whose job ``service`` queues."""
    queued = []
    hand_over = service._hand_over

    def recording(held, job):
        queued.append(job.document_id)
        hand_over(held, job)

    monkeypatch.setattr(service, "_hand_over", recording)
    return queued


@pytest.mark.parametrize("inline", [False, True])
@pytest.mark.parametrize("fresh", [False, True])
async def test_ingest_overtaken_after_its_write_reports_the_document(
    vault, monkeypatch, fresh, inline
):
    """The newer attempt finishes the document, and both callers are told so."""
    if fresh:
        _seed_file(vault.root, "fresh.md", "# fresh\n\nBody.")
        request = IngestRequest(source="fresh.md", source_type=SourceType.MARKDOWN)
    else:
        request = _force(metadata={"title": "Renamed"})
    other = _another_process(vault)
    queued = _handed_over(monkeypatch, vault.ingestion)
    seam = _receipt(monkeypatch, vault)
    async with seam.holding(vault.ingestion.ingest(request, wait_for_pipeline=inline)) as writer:
        rows = await vault.store.list_all_documents()
        doc_id = (
            next(d.id for d in rows if d.id not in (vault.old, vault.new)) if fresh else vault.new
        )
        await other.recompute_pipeline(doc_id)
        admitted = (await vault.store.get_document(doc_id)).processing_coverage.attempt
    result = await outcome(writer)
    assert not isinstance(result, BaseException), result
    assert (result.document.id, result.is_new) == (doc_id, fresh)
    assert result.document.title == ("fresh" if fresh else "Renamed")
    assert not queued and not vault.ingestion._inflight
    await _processed(vault.store, other, doc_id)
    assert (await vault.store.get_document(doc_id)).processing_coverage.attempt == admitted


@pytest.mark.parametrize("fresh", [False, True], ids=["forced", "fresh"])
async def test_ingest_purged_after_its_write_is_refused(vault, monkeypatch, fresh):
    """The caller is not handed a document that is gone, whether reused or new."""
    request = _force()
    if fresh:
        _seed_file(vault.root, "fresh.md", "# fresh\n\nBody.")
        request = IngestRequest(source="fresh.md", source_type=SourceType.MARKDOWN)
    seam = _receipt(monkeypatch, vault)
    async with seam.holding(vault.ingestion.ingest(request)) as writer:
        rows = {document.id for document in await vault.store.list_all_documents()}
        doc_id = (rows - {vault.old, vault.new}).pop() if fresh else vault.new
        await vault.store.remove_document(doc_id)
    assert_refused(await outcome(writer), "document_not_found", 404, document_id=doc_id)
    assert await vault.store.get_document(doc_id) is None
    assert not vault.ingestion._inflight


async def test_a_reuse_that_kept_no_file_and_is_overtaken_queues_nothing(
    vault, monkeypatch, tmp_path
):
    """Without a stored-source record nothing else says that the attempt moved."""
    outside = tmp_path / "outside" / "delivered.md"
    outside.parent.mkdir()
    outside.write_text("# new.md\n\nBody of new.md.")
    other = _another_process(vault)
    queued = _handed_over(monkeypatch, vault.ingestion)
    record = _receipt(monkeypatch, vault)
    written = Seam(
        monkeypatch,
        vault.store,
        "update_document",
        when=lambda target, *args, **kwargs: kwargs.get("processing_stage") == "indexing",
        after=True,
    )
    call = vault.ingestion.ingest(_force(str(outside)), wait_for_pipeline=False)
    async with written.holding(call) as writer:
        await other.recompute_pipeline(vault.new)
    result = await outcome(writer)
    assert not record.reached.is_set(), "control: the call must publish no stored-source record"
    assert (result.document.id, result.is_new) == (vault.new, False)
    assert not queued and not vault.ingestion._inflight
    await _processed(vault.store, other, vault.new)

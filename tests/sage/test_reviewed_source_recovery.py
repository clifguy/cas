"""Recovery of accepted retained-source work across failures and processes."""

import asyncio
from copy import copy

import pytest
from docx import Document as WordDocument

from sage.api.errors import RecomputePipelineAlreadyInFlightError, SourceDriftConflictError
from sage.models.enums import SourceType
from sage.source_adapters.audio_video_adapter import AudioAdapter
from tests.helpers.media_fixtures import wav
from tests.helpers.pipeline_wait import await_pipeline_idle
from tests.helpers.writer_schedules import Seam
from tests.sage.test_hybrid_abstraction_publication import register_test_calibration
from tests.sage.test_reviewed_source_drift import (
    _accept,
    _digest,
    _docx,
    _drift,
    _maintenance,
)
from tests.sage.test_text_before_first_heading_migration import vault as migration_vault  # noqa: F401


@pytest.fixture
def vault(request):
    return request.getfixturevalue("migration_vault")


async def _cancel_after_admission(vault, monkeypatch, service, review):
    seam = Seam(monkeypatch, vault.graph_store, "admit_source_drift", after=True)
    async with seam.holding(_accept(service, review)) as task:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.parametrize("change", ["bytes", "metadata"])
async def test_restart_settles_a_stale_review_and_allows_a_fresh_decision(
    vault, monkeypatch, change
):
    before, retained, _ = await _drift(vault)
    service = _maintenance(vault)
    review = (await service.preview_source_drift(before.id)).review
    await _cancel_after_admission(vault, monkeypatch, service, review)
    first = await vault.graph_store.source_drift_acceptance(before.id)
    if change == "bytes":
        retained.write_bytes(_docx("camellia"))
    else:
        await vault.graph_store.update_document(before.id, {"title": "Later title"})

    assert await vault.ingestion.recover_incomplete_documents() == 0
    settled = await vault.graph_store.source_drift_acceptance(before.id)
    assert settled.acceptance_token == first.acceptance_token
    assert settled.status == "failed"
    assert (await vault.graph_store.get_document(before.id)).pipeline_status == "failed"
    if change == "metadata":
        assert _digest(retained.read_bytes()) == review.observed_content_hash
        with pytest.raises(SourceDriftConflictError):
            await _accept(service, review)
    preview = await service.preview_source_drift(before.id)
    assert preview.eligible
    second_review = preview.review
    second = await _accept(service, second_review)
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    assert second.acceptance_token != first.acceptance_token
    assert (await vault.graph_store.source_drift_acceptance(before.id)).status == "complete"


async def test_live_cross_process_replay_does_not_replace_the_worker(vault, monkeypatch):
    before, _, _ = await _drift(vault)
    service = _maintenance(vault)
    review = (await service.preview_source_drift(before.id)).review
    vault.config.abstraction.max_generation_calls = 1
    other = copy(service)
    other._ingestion = copy(vault.ingestion)
    other._ingestion._inflight = {}
    other._ingestion._abstraction_queue = None
    other._ingestion._worker_task = None
    seam = Seam(monkeypatch, vault.ingestion, "_stage2_indexing")
    receipt = await _accept(service, review)
    async with asyncio.timeout(10):
        await seam.reached.wait()
    try:
        assert seam.waiting
        attempt = (await vault.graph_store.get_document(before.id)).processing_coverage.attempt
        with pytest.raises(SourceDriftConflictError):
            await _accept(other, review)
        assert (
            await vault.graph_store.get_document(before.id)
        ).processing_coverage.attempt == attempt
    finally:
        seam.release.set()
        await vault.ingestion._abstraction_queue.join()
        if other._ingestion._abstraction_queue is not None:
            await other._ingestion._abstraction_queue.join()
    final = await vault.graph_store.source_drift_acceptance(before.id)
    assert final.acceptance_token == receipt.acceptance_token
    assert final.status == "complete"


async def test_retry_reuses_abstract_when_generation_allowance_is_one(vault, monkeypatch):
    before, _, _ = await _drift(vault)
    service = _maintenance(vault)
    review = (await service.preview_source_drift(before.id)).review
    vault.config.abstraction.max_generation_calls = 1
    vault.abstraction.calls = 0

    async def fail(*_args, **_kwargs):
        raise RuntimeError("fixture embedding provider unavailable")

    with monkeypatch.context() as failure:
        failure.setattr(vault.ingestion._embedding, "embed", fail)
        first = await _accept(service, review)
        await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    assert (await vault.graph_store.source_drift_acceptance(before.id)).status == "failed"
    assert vault.abstraction.calls == 1
    await _accept(service, review)
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    final = await vault.graph_store.source_drift_acceptance(before.id)
    assert final.acceptance_token == first.acceptance_token
    assert final.status == "complete"
    assert vault.abstraction.calls == 1


async def test_exhausted_embedding_requires_a_separate_attributed_decision(vault, monkeypatch):
    before, _, _ = await _drift(vault)
    await vault.graph_store.update_document(
        before.id, {"adapter_config": {"discovery_selection": {"max_excerpts": 1}}}
    )
    service = _maintenance(vault)
    review = (await service.preview_source_drift(before.id)).review
    old_chunks = await vault.store.get_all_chunks(before.id)
    vault.embedder.embedded.clear()

    async def fail(*_args, **_kwargs):
        raise RuntimeError("fixture embedding provider unavailable")

    with monkeypatch.context() as failure:
        failure.setattr(vault.ingestion._embedding, "embed", fail)
        first = await _accept(service, review)
        await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    await _accept(service, review)
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    exhausted = await vault.graph_store.source_drift_acceptance(before.id)
    assert exhausted.status == "failed"
    assert "allowance exhausted" in exhausted.error
    assert vault.embedder.embedded == []
    assert await vault.store.get_all_chunks(before.id) == old_chunks
    await service.accept_source_drift(
        before.id,
        review,
        confirmed=True,
        reason="Original review",
        actor="budget-approver",
        reprocessing_decision="Authorize one fresh bounded allowance",
    )
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    settled = await vault.graph_store.source_drift_acceptance(before.id)
    assert settled.status == "complete"
    assert settled.acceptance_token == first.acceptance_token
    assert (settled.actor, settled.reason, settled.accepted_at) == (
        first.actor,
        first.reason,
        first.accepted_at,
    )
    assert len(vault.embedder.embedded) == 1
    async with vault.graph_store._pool.connection() as conn:
        saved = await conn.execute(
            "SELECT reprocessing_decisions FROM source_drift_acceptances "
            "WHERE acceptance_token = %s",
            (settled.acceptance_token,),
        )
        (decisions,) = await saved.fetchone()
    assert len(decisions) == 1
    assert decisions[0]["actor"] == "budget-approver"
    assert decisions[0]["reason"] == "Authorize one fresh bounded allowance"
    assert decisions[0]["at"]
    assert decisions[0]["embedding_accounting"]["tokens"] > 0
    assert decisions[0]["abstraction_accounting"]["calls"] == 1


async def test_later_ordinary_attempt_recovers_after_failed_acceptance(vault, monkeypatch):
    before, _, _ = await _drift(vault)
    service = _maintenance(vault)
    review = (await service.preview_source_drift(before.id)).review

    async def fail(*_args, **_kwargs):
        raise RuntimeError("fixture projection unavailable")

    with monkeypatch.context() as failure:
        failure.setattr(vault.ingestion, "_project_reviewed_source", fail)
        await _accept(service, review)
    assert (await vault.graph_store.source_drift_acceptance(before.id)).status == "failed"
    with monkeypatch.context() as failure:
        failure.setattr(vault.ingestion, "_enqueue_abstraction_job", lambda _job: None)
        await vault.ingestion.recompute_pipeline(before.id)
    vault.ingestion._inflight.clear()

    assert await vault.ingestion.recover_incomplete_documents() == 1
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    assert "foxglove" in " ".join(
        chunk.content.lower() for chunk in await vault.store.get_all_chunks(before.id)
    )


async def test_accepted_media_atomically_replaces_intrinsic_properties(vault, monkeypatch):
    vault.ingestion._adapters[SourceType.AUDIO] = AudioAdapter()
    document_id = await vault.ingest("field.wav", wav(seconds=1.5), SourceType.AUDIO)
    initial = await vault.graph_store.get_document(document_id)
    assert initial.media_properties.duration_seconds == 1.5
    retained = vault.root / "sources" / initial.source_path
    retained.write_bytes(wav(seconds=3.0))
    service = _maintenance(vault)
    preview = await service.preview_source_drift(document_id)
    seam = Seam(
        monkeypatch,
        vault.store,
        "publish_processing",
        when=lambda *_args, **kwargs: kwargs.get("accepted_source") is not None,
    )
    await _accept(service, preview.review)
    async with asyncio.timeout(10):
        await seam.reached.wait()
    try:
        assert (
            await vault.graph_store.get_document(document_id)
        ).media_properties.duration_seconds == 1.5
    finally:
        seam.release.set()
    await await_pipeline_idle(vault.graph_store, document_id, service=vault.ingestion)
    after = await vault.graph_store.get_document(document_id)
    assert (await vault.graph_store.source_drift_acceptance(document_id)).status == "complete"
    assert after.media_properties.duration_seconds == 3.0
    assert after.source_content_hash == initial.source_content_hash


async def test_accepted_hybrid_withholding_preserves_unavailable_quality(vault, monkeypatch):
    from sage.services import abstraction_publication

    before, retained, _ = await _drift(vault)
    service = _maintenance(vault)
    register_test_calibration(monkeypatch, abstraction_publication, "unsupported_identifier")
    vault.config.abstraction = vault.config.abstraction.model_copy(
        update={"hybrid_description": True, "withholding_classes": ["unsupported_identifier"]}
    )

    async def unsupported(*_args, **_kwargs):
        return "The selected excerpts describe item06886."

    monkeypatch.setattr(vault.ingestion._abstraction, "generate_abstract", unsupported)
    word = WordDocument()
    word.add_paragraph("The source explains pruning and preserves community resources. " * 30)
    word.save(retained)
    review = (await service.preview_source_drift(before.id)).review
    await _accept(service, review)
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)

    after = await vault.graph_store.get_document(before.id)
    assert (await vault.graph_store.source_drift_acceptance(before.id)).status == "complete"
    assert after.semantic_abstract is None
    assert after.processing_coverage.abstraction_quality.mode == "unavailable"
    assert after.processing_coverage.served_abstraction_generation is None


async def test_recovery_reclaims_an_expired_owner_without_displacing_a_live_lease(
    vault, monkeypatch
):
    before, _, _ = await _drift(vault)
    service = _maintenance(vault)
    review = (await service.preview_source_drift(before.id)).review

    async def lost_process(*_args):
        return None

    with monkeypatch.context() as process:
        # The process dies before it observes the committed admission. Its
        # database lease remains, but neither the projection nor worker ran.
        process.setattr(vault.graph_store, "release_source_drift_lease", lost_process)
        await _cancel_after_admission(vault, process, service, review)
    first = await vault.graph_store.source_drift_acceptance(before.id)
    attempt = (await vault.graph_store.get_document(before.id)).processing_coverage.attempt
    assert await vault.ingestion.recover_incomplete_documents() == 0
    assert (await vault.graph_store.get_document(before.id)).processing_coverage.attempt == attempt

    async with vault.graph_store._pool.connection() as conn:
        await conn.execute(
            "UPDATE source_drift_acceptances SET lease_until = "
            "clock_timestamp() - interval '1 second' "
            "WHERE acceptance_token = %s",
            (first.acceptance_token,),
        )
    assert await vault.ingestion.recover_incomplete_documents() == 1
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    settled = await vault.graph_store.source_drift_acceptance(before.id)
    assert settled.acceptance_token == first.acceptance_token
    assert settled.status == "complete"


async def test_temporary_source_read_failure_leaves_recovery_available(vault, monkeypatch):
    from sage import mcp_init

    before, _, _ = await _drift(vault)
    service = _maintenance(vault)
    store = service._vault_source_store()
    review = (await service.preview_source_drift(before.id)).review
    await _cancel_after_admission(vault, monkeypatch, service, review)

    def temporarily_unavailable(*_args):
        raise OSError("fixture: upstream read unavailable")

    with monkeypatch.context() as outage:
        outage.setattr(mcp_init, "resolve_stack_vault_source_store", lambda _stack: store)
        outage.setattr(store, "iter_review_source", temporarily_unavailable)
        assert await vault.ingestion.recover_incomplete_documents() == 0
    assert (await vault.graph_store.source_drift_acceptance(before.id)).status == "pending"
    assert await vault.ingestion.recover_incomplete_documents() == 1
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    assert (await vault.graph_store.source_drift_acceptance(before.id)).status == "complete"


async def test_completed_private_inference_is_reused_after_late_publication_failure(
    vault, monkeypatch
):
    before, _, _ = await _drift(vault)
    await vault.graph_store.update_document(
        before.id, {"adapter_config": {"discovery_selection": {"max_excerpts": 1}}}
    )
    service = _maintenance(vault)
    review = (await service.preview_source_drift(before.id)).review
    vault.config.abstraction.max_generation_calls = 1
    vault.abstraction.calls = 0
    vault.embedder.embedded.clear()
    old_chunks = await vault.store.get_all_chunks(before.id)
    publish = vault.store.publish_processing

    async def late_failure(*args, **kwargs):
        if kwargs.get("accepted_source") is not None:
            raise RuntimeError("fixture publication unavailable")
        return await publish(*args, **kwargs)

    with monkeypatch.context() as outage:
        outage.setattr(vault.store, "publish_processing", late_failure)
        first = await _accept(service, review)
        await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    assert (await vault.graph_store.source_drift_acceptance(before.id)).status == "failed"
    assert vault.abstraction.calls == len(vault.embedder.embedded) == 1
    assert await vault.store.get_all_chunks(before.id) == old_chunks

    await _accept(service, review)
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    final = await vault.graph_store.source_drift_acceptance(before.id)
    assert final.acceptance_token == first.acceptance_token
    assert final.status == "complete"
    assert vault.abstraction.calls == len(vault.embedder.embedded) == 1
    assert await vault.store.read_embedding_vectors(before.id, [0, 1])


async def test_explicit_reprocessing_is_refused_without_an_exhausted_receipt(vault):
    before, _, _ = await _drift(vault)
    service = _maintenance(vault)
    review = (await service.preview_source_drift(before.id)).review
    with pytest.raises(SourceDriftConflictError):
        await service.accept_source_drift(
            before.id,
            review,
            confirmed=True,
            reason="Original review",
            actor="fixture",
            reprocessing_decision="Premature retry allowance",
        )
    assert await vault.graph_store.get_document(before.id) == before
    assert await vault.graph_store.source_drift_acceptance(before.id) is None


async def test_restoring_ingest_original_is_reconciled_with_a_new_review(vault, tmp_path):
    original = _docx("larkspur")
    document_id = await vault.ingest("backup.docx", original, SourceType.DOCX)
    initial = await vault.graph_store.get_document(document_id)
    retained = vault.root / "sources" / initial.source_path
    retained.write_bytes(_docx("foxglove"))
    service = _maintenance(vault)
    first_review = (await service.preview_source_drift(document_id)).review
    first = await _accept(service, first_review)
    await await_pipeline_idle(vault.graph_store, document_id, service=vault.ingestion)
    retained.write_bytes(_docx("camellia"))
    backup = tmp_path / "operator" / "backup.docx"
    backup.parent.mkdir()
    backup.write_bytes(original)

    restored = await service.restore_vault_source_file(str(backup), document_id)
    assert restored.status == "restored" and not restored.record_refreshed
    preview = await service.preview_source_drift(document_id)
    assert preview.eligible and retained.read_bytes() == original
    assert preview.review.expected_content_hash == first.review.observed_content_hash
    assert preview.review.observed_content_hash == initial.source_content_hash
    second = await _accept(service, preview.review)
    await await_pipeline_idle(vault.graph_store, document_id, service=vault.ingestion)
    final = await vault.graph_store.source_drift_acceptance(document_id)
    assert final.acceptance_token == second.acceptance_token != first.acceptance_token
    assert final.status == "complete"
    assert (await service.preview_source_drift(document_id)).source_status == "intact"


@pytest.mark.parametrize("operation", ["reabstract", "recompute_pipeline", "rewrite_chunks"])
async def test_ordinary_generation_settles_abandoned_receipt_and_preserves_replay(
    vault, monkeypatch, operation
):
    before, _, _ = await _drift(vault)
    service = _maintenance(vault)
    review = (await service.preview_source_drift(before.id)).review
    await _cancel_after_admission(vault, monkeypatch, service, review)
    initial = await vault.graph_store.source_drift_acceptance(before.id)

    if operation == "rewrite_chunks":
        await vault.store.index_chunks(before.id, await vault.store.get_all_chunks(before.id))
    else:
        await getattr(vault.ingestion, operation)(before.id)
        await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    settled = await vault.graph_store.source_drift_acceptance(before.id)
    assert settled.acceptance_token == initial.acceptance_token
    assert settled.status == "failed"
    recovered = await vault.ingestion.recover_incomplete_documents()
    if operation == "rewrite_chunks":
        assert recovered == 1
        await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    else:
        assert recovered == 0

    replay = await _accept(service, review)
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    assert replay.acceptance_token == initial.acceptance_token
    assert (await vault.graph_store.source_drift_acceptance(before.id)).status == "complete"
    assert await vault.store.search_bm25("foxglove")


async def test_projection_failure_returns_its_own_receipt_after_later_acceptance(
    vault, monkeypatch
):
    before, retained, _ = await _drift(vault)
    service = _maintenance(vault)
    first_review = (await service.preview_source_drift(before.id)).review
    other = copy(service)
    other._ingestion = copy(vault.ingestion)
    other._ingestion._inflight = {}
    other._ingestion._worker_task = None
    other._ingestion._abstraction_queue = None

    async def fail_projection(*_args):
        raise ValueError("first projection only")

    monkeypatch.setattr(vault.ingestion, "_project_reviewed_source", fail_projection)
    seam = Seam(monkeypatch, vault.graph_store, "fail_source_drift", after=True)
    try:
        async with seam.holding(_accept(service, first_review, actor="first")) as first:
            settled = await vault.graph_store.source_drift_acceptance(before.id)
            assert settled.status == "failed"
            retained.write_bytes(_docx("dahlia"))
            second_review = (await other.preview_source_drift(before.id)).review
            second = await _accept(other, second_review, actor="second")
            await await_pipeline_idle(vault.graph_store, before.id, service=other._ingestion)
        assert await first == settled
        assert second.acceptance_token != settled.acceptance_token
        latest = await vault.graph_store.source_drift_acceptance(before.id)
        assert latest.acceptance_token == second.acceptance_token and latest.status == "complete"
    finally:
        await other._ingestion.stop_worker()


@pytest.mark.parametrize("first_status", ["complete", "pending"])
async def test_restamp_makes_the_intact_original_eligible_for_a_reviewed_rebuild(
    vault, tmp_path, monkeypatch, first_status
):
    from sage.config import StackDocumentStoreConfig
    from sage.services.vault_source_errors import wrap_vault_source_store
    from sage.vault_source_binding import DocumentStoreVaultSourceStore
    from tests.sage.test_reviewed_source_drift import _digest

    original = _docx("larkspur")
    document_id = await vault.ingest("backup.docx", original, SourceType.DOCX)

    class RestampingStoreClient:
        blob = _docx("foxglove")

        def source_item(self, *_args):
            return {"file": {}, "size": len(self.blob)}

        def stream_source_bytes(self, *_args):
            yield self.blob

        def hash_source_bytes(self, *_args):
            return _digest(self.blob)

        def upload_source(self, _vault_id, _source_path, file):
            assert file.read_bytes() == original
            self.blob = original + b" "

    client = RestampingStoreClient()
    store = wrap_vault_source_store(
        DocumentStoreVaultSourceStore(StackDocumentStoreConfig(), client=client)
    )
    service = _maintenance(vault)
    monkeypatch.setattr(service, "_vault_source_store", lambda: store)
    first_review = (await service.preview_source_drift(document_id)).review
    if first_status == "pending":
        await _cancel_after_admission(vault, monkeypatch, service, first_review)
    else:
        await _accept(service, first_review)
        await await_pipeline_idle(vault.graph_store, document_id, service=vault.ingestion)
        assert await vault.store.search_bm25("foxglove")
    first = await vault.graph_store.source_drift_acceptance(document_id)
    client.blob = _docx("camellia")
    backup = tmp_path / "backup.docx"
    backup.write_bytes(original)

    restored = await service.restore_vault_source_file(str(backup), document_id)
    assert restored.status == "restored" and restored.record_refreshed
    preview = await service.preview_source_drift(document_id)
    assert preview.source_status == "intact"
    assert preview.eligible
    assert preview.acceptance.status == ("failed" if first_status == "pending" else "complete")
    assert preview.review.expected_content_hash == preview.review.observed_content_hash
    assert preview.review.observed_content_hash != first.review.observed_content_hash
    second = await _accept(service, preview.review)
    await await_pipeline_idle(vault.graph_store, document_id, service=vault.ingestion)
    done = await service.preview_source_drift(document_id)
    assert done.acceptance.status == "complete"
    assert done.acceptance.acceptance_token == second.acceptance_token != first.acceptance_token
    assert not done.eligible
    assert await vault.store.search_bm25("larkspur")
    assert not await vault.store.search_bm25("foxglove")


async def test_truncated_remote_review_read_is_recoverable_and_does_not_skip_other_work(
    vault, monkeypatch
):
    await _assert_interrupted_remote_review_read(vault, monkeypatch, "stream")


@pytest.mark.parametrize("failure", ["json", "missing_item_facet", "null_item", "stat_connection"])
async def test_unusable_remote_item_metadata_leaves_all_reviewed_work_recoverable(
    vault, monkeypatch, failure
):
    await _assert_interrupted_remote_review_read(vault, monkeypatch, failure)


@pytest.mark.parametrize("failure", ["retry_item", "retry_content"])
async def test_dated_retry_header_does_not_skip_other_reviewed_work(vault, monkeypatch, failure):
    await _assert_interrupted_remote_review_read(vault, monkeypatch, failure)


async def _assert_interrupted_remote_review_read(vault, monkeypatch, failure):
    import httpx

    from sage import mcp_init
    from sage.config import StackDocumentStoreConfig
    from sage.services.vault_source_errors import wrap_vault_source_store
    from sage.vault_source_binding import DocumentStoreVaultSourceStore
    from sage.vault_source_document_store import SharePointGraphClient

    before, _, changed = await _drift(vault)
    other_id = await vault.ingest("other.docx", _docx("snapdragon"), SourceType.DOCX)
    other = await vault.graph_store.get_document(other_id)
    other_bytes = _docx("camellia")
    (vault.root / "sources" / other.source_path).write_bytes(other_bytes)
    service = _maintenance(vault)
    review = (await service.preview_source_drift(before.id)).review
    other_review = (await service.preview_source_drift(other_id)).review
    await _cancel_after_admission(vault, monkeypatch, service, review)
    await _cancel_after_admission(vault, monkeypatch, service, other_review)
    before_cut = await vault.graph_store.source_drift_acceptance(before.id)
    original_listing = vault.graph_store.list_all_documents

    async def affected_first():
        return sorted(await original_listing(), key=lambda document: document.id != before.id)

    monkeypatch.setattr(vault.graph_store, "list_all_documents", affected_first)
    retry_headers = {"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}

    class TruncatedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield changed[:100]
            raise httpx.RemoteProtocolError("truncated response")

    def answer(request):
        first = before.source_path in request.url.path
        data = changed if first else other_bytes
        if request.url.path.endswith(":/content"):
            if first and failure == "stream":
                return httpx.Response(200, stream=TruncatedStream())
            if first and failure == "retry_content":
                return httpx.Response(503, headers=retry_headers)
            return httpx.Response(200, content=data)
        if first and failure == "retry_item":
            return httpx.Response(503, headers=retry_headers)
        if first and failure == "json":
            return httpx.Response(200, content=b'{"file":')
        if first and failure == "missing_item_facet":
            return httpx.Response(200, json={"size": len(data)})
        if first and failure == "null_item":
            return httpx.Response(200, content=b"null")
        if first and failure == "stat_connection":
            raise httpx.ConnectError("metadata unavailable")
        return httpx.Response(200, json={"file": {}, "size": len(data)})

    with httpx.Client(transport=httpx.MockTransport(answer)) as http:
        client = SharePointGraphClient(
            site_id="site",
            drive_id="drive",
            root_path="sources",
            token_provider=lambda: "fixture",
            http_client=http,
        )
        store = wrap_vault_source_store(
            DocumentStoreVaultSourceStore(StackDocumentStoreConfig(), client=client)
        )
        with monkeypatch.context() as remote:
            remote.setattr(mcp_init, "resolve_stack_vault_source_store", lambda *_a, **_kw: store)
            preview = await service.preview_source_drift(before.id)
            assert preview.source_status == "unreadable" and not preview.eligible
            with pytest.raises(SourceDriftConflictError) as refusal:
                await _accept(service, review)
            assert refusal.value.detail["reason"] == "source is unreadable"
            assert await vault.ingestion.recover_incomplete_documents() == 1
            await await_pipeline_idle(vault.graph_store, other_id, service=vault.ingestion)
    assert (await vault.graph_store.source_drift_acceptance(other_id)).status == "complete"
    assert await vault.graph_store.source_drift_acceptance(before.id) == before_cut
    assert await vault.ingestion.recover_incomplete_documents() == 1
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    assert (await vault.graph_store.source_drift_acceptance(before.id)).status == "complete"


@pytest.mark.parametrize("reauthorize", [False, True])
async def test_changed_abstraction_scope_preserves_and_can_reauthorize_charges(
    vault, monkeypatch, reauthorize
):
    before, _, _ = await _drift(vault)
    service = _maintenance(vault)
    review = (await service.preview_source_drift(before.id)).review
    original_cap = vault.config.abstraction.max_generation_calls

    async def fail(*_args, **_kwargs):
        raise RuntimeError("fixture abstraction provider unavailable")

    with monkeypatch.context() as failure:
        failure.setattr(vault.ingestion._abstraction, "generate_abstract", fail)
        initial = await _accept(service, review)
        await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    original_calls = vault.abstraction.calls
    vault.config.abstraction.max_generation_calls = original_cap - 1
    await _accept(service, review)
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    mismatch = await vault.graph_store.source_drift_acceptance(before.id)
    assert mismatch.status == "failed" and "scope changed" in mismatch.error
    assert vault.abstraction.calls == original_calls
    if reauthorize:
        await service.accept_source_drift(
            before.id,
            review,
            confirmed=True,
            reason="Original review",
            actor="budget-approver",
            reprocessing_decision="Authorize the changed policy",
        )
    else:
        vault.config.abstraction.max_generation_calls = original_cap
        await _accept(service, review)
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    final = await vault.graph_store.source_drift_acceptance(before.id)
    assert final.status == "complete" and final.acceptance_token == initial.acceptance_token
    assert vault.abstraction.calls == original_calls + 1
    async with vault.graph_store._pool.connection() as conn:
        saved = await conn.execute(
            "SELECT reprocessing_decisions FROM source_drift_acceptances "
            "WHERE acceptance_token = %s",
            (initial.acceptance_token,),
        )
        (decisions,) = await saved.fetchone()
    if reauthorize:
        assert len(decisions) == 1
        assert decisions[0]["actor"] == "budget-approver"
        assert decisions[0]["abstraction_accounting"]["calls"] == 1
    else:
        assert decisions is None


async def test_ordinary_reabstract_cannot_reset_interrupted_reviewed_embedding_budget(
    vault, monkeypatch
):
    before, _, _ = await _drift(vault)
    await vault.graph_store.update_document(
        before.id, {"adapter_config": {"discovery_selection": {"max_excerpts": 1}}}
    )
    service = _maintenance(vault)
    review = (await service.preview_source_drift(before.id)).review
    vault.embedder.embedded.clear()

    with monkeypatch.context() as interrupted:
        seam = Seam(interrupted, vault.ingestion._embedding, "embed")
        async with seam.holding(_accept_and_wait_for_worker(vault, service, review)):
            await vault.ingestion.stop_worker()
    first = await vault.graph_store.source_drift_acceptance(before.id)
    assert first.status == "pending"
    assert vault.embedder.embedded == []

    await vault.ingestion.reabstract(before.id)
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    assert (await vault.graph_store.source_drift_acceptance(before.id)).status == "failed"

    await _accept(service, review)
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    exhausted = await vault.graph_store.source_drift_acceptance(before.id)
    assert exhausted.acceptance_token == first.acceptance_token
    assert exhausted.status == "failed" and "allowance exhausted" in exhausted.error
    assert vault.embedder.embedded == []

    await service.accept_source_drift(
        before.id,
        review,
        confirmed=True,
        reason="Original review",
        actor="budget-approver",
        reprocessing_decision="Authorize one fresh bounded allowance",
    )
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    done = await vault.graph_store.source_drift_acceptance(before.id)
    assert done.status == "complete" and done.acceptance_token == first.acceptance_token
    assert len(vault.embedder.embedded) == 1


async def _accept_and_wait_for_worker(vault, service, review):
    await _accept(service, review)
    await vault.ingestion._abstraction_queue.join()


async def test_changed_embedding_scope_requires_reviewed_reauthorization(vault, monkeypatch):
    before, _, _ = await _drift(vault)
    service = _maintenance(vault)
    review = (await service.preview_source_drift(before.id)).review
    vault.embedder.embedded.clear()

    async def fail(*_args, **_kwargs):
        raise RuntimeError("fixture embedding provider unavailable")

    with monkeypatch.context() as failure:
        failure.setattr(vault.ingestion._embedding, "embed", fail)
        initial = await _accept(service, review)
        await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    monkeypatch.setattr(vault.embedder, "_max_input_tokens", vault.embedder.max_input_tokens - 1)
    await _accept(service, review)
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    mismatch = await vault.graph_store.source_drift_acceptance(before.id)
    assert mismatch.status == "failed" and "scope changed" in mismatch.error
    assert vault.embedder.embedded == []
    await service.accept_source_drift(
        before.id,
        review,
        confirmed=True,
        reason="Original review",
        actor="budget-approver",
        reprocessing_decision="Use the changed embedding bound",
    )
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    final = await vault.graph_store.source_drift_acceptance(before.id)
    assert final.status == "complete" and final.acceptance_token == initial.acceptance_token
    assert vault.embedder.embedded
    async with vault.graph_store._pool.connection() as conn:
        saved = await conn.execute(
            "SELECT reprocessing_decisions FROM source_drift_acceptances "
            "WHERE acceptance_token = %s",
            (initial.acceptance_token,),
        )
        (decisions,) = await saved.fetchone()
    assert len(decisions) == 1 and decisions[0]["embedding_accounting"]["tokens"] > 0


async def test_ordinary_projection_taken_before_acceptance_cannot_admit_after_it(
    vault, monkeypatch
):
    vault.ship_adapters()
    vault.config.abstraction.enabled = False
    document_id = await vault.ingest("ledger.docx", _docx("larkspur"), SourceType.DOCX)
    before = await vault.graph_store.get_document(document_id)
    retained = vault.root / "sources" / before.source_path
    service = _maintenance(vault)
    ordinary = copy(vault.ingestion)
    ordinary._inflight = {}
    ordinary._abstraction_queue = None
    ordinary._worker_task = None
    seam = Seam(
        monkeypatch,
        vault.graph_store,
        "update_document",
        when=lambda *_args, **kwargs: kwargs.get("processing_stage") == "indexing",
    )
    try:
        async with seam.holding(ordinary.recompute_pipeline(document_id)) as delayed:
            assert await vault.store.search_bm25("larkspur")
            retained.write_bytes(_docx("foxglove"))
            review = (await service.preview_source_drift(document_id)).review
            await _accept(service, review)
            accepted = await await_pipeline_idle(
                vault.graph_store, document_id, service=vault.ingestion
            )
            assert await vault.store.search_bm25("foxglove")
        with pytest.raises(RecomputePipelineAlreadyInFlightError):
            await delayed
        assert await vault.graph_store.get_document(document_id) == accepted
        assert (await _accept(service, review)).status == "complete"
        assert await vault.store.search_bm25("foxglove")
        assert not await vault.store.search_bm25("larkspur")
    finally:
        if ordinary._abstraction_queue is not None:
            await ordinary._abstraction_queue.join()
        await ordinary.stop_worker()


async def test_fresh_review_after_metadata_change_preserves_prior_charges(vault, monkeypatch):
    from sage.models.schemas import UpdateMetadataRequest
    from sage.services.metadata import MetadataService

    before, retained, changed = await _drift(vault)
    service = _maintenance(vault)
    prior = (await service.preview_source_drift(before.id)).review
    vault.config.abstraction.max_generation_calls = 1

    async def fail(*_args, **_kw):
        raise RuntimeError("fixture provider unavailable after debit")

    with monkeypatch.context() as failure:
        failure.setattr(vault.abstraction, "generate_abstract", fail)
        first = await _accept(service, prior)
        await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    original_calls = vault.abstraction.calls

    metadata = MetadataService(vault.graph_store, vault.ingestion._locks, vault.config, vault.store)
    await metadata._update_metadata(
        before.id, UpdateMetadataRequest(version_label="Reviewed label")
    )
    assert retained.read_bytes() == changed
    with pytest.raises(SourceDriftConflictError):
        await _accept(service, prior)
    preview = await service.preview_source_drift(before.id)
    assert preview.source_status == "intact" and preview.eligible
    second = await _accept(service, preview.review, actor="current-reviewer")
    assert second.acceptance_token != first.acceptance_token
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    exhausted = await vault.graph_store.source_drift_acceptance(before.id)
    assert exhausted.status == "failed" and "allowance exhausted" in exhausted.error
    assert vault.abstraction.calls == original_calls

    await service.accept_source_drift(
        before.id,
        preview.review,
        confirmed=True,
        reason="Metadata re-review",
        actor="budget-approver",
        reprocessing_decision="Authorize a fresh bounded allowance",
    )
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    final = await vault.graph_store.source_drift_acceptance(before.id)
    assert final.status == "complete" and final.actor == second.actor == "current-reviewer"
    assert vault.abstraction.calls == original_calls + 1
    assert await vault.store.search_bm25("foxglove")
    async with vault.graph_store._pool.connection() as conn:
        saved = await conn.execute(
            "SELECT actor, abstraction_accounting FROM source_drift_acceptances "
            "WHERE acceptance_token = %s",
            (first.acceptance_token,),
        )
        actor, ledger = await saved.fetchone()
    assert actor == first.actor and ledger["calls"] == 1


async def test_ordinary_recompute_of_reviewed_bytes_still_finishes_after_metadata_edit(
    vault, monkeypatch
):
    from sage.models.schemas import UpdateMetadataRequest
    from sage.services.metadata import MetadataService

    before, _, _ = await _drift(vault)
    vault.ship_adapters()
    service = _maintenance(vault)
    review = (await service.preview_source_drift(before.id)).review
    await _cancel_after_admission(vault, monkeypatch, service, review)
    metadata = MetadataService(vault.graph_store, vault.ingestion._locks, vault.config, vault.store)
    await metadata._update_metadata(before.id, UpdateMetadataRequest(version_label="Current label"))
    assert await vault.ingestion.recover_incomplete_documents() == 0

    calls = vault.abstraction.calls
    assert (await vault.ingestion.recompute_pipeline(before.id))[
        "status"
    ] == "recompute_pipeline_started"
    complete = await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    assert complete.pipeline_status == "abstraction_complete"
    assert vault.abstraction.calls == calls + 1
    assert await vault.store.search_bm25("foxglove")
    await vault.ingestion.recompute_pipeline(before.id)
    again = await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    assert again.pipeline_status == "abstraction_complete"
    assert vault.abstraction.calls == calls + 2
    for dimension in ("inspection", "projection", "keyword_indexing", "passage_embeddings"):
        identity = getattr(again.processing_coverage, dimension).identity
        assert identity.source_hash == before.source_content_hash
        assert identity.configuration["inspected_source_hash"] == review.observed_content_hash


async def test_reviewed_surface_uses_new_inspection_when_abstract_disabled(vault):
    from sage.services.document_surface import compose_document_surface

    vault.ship_adapters()
    before, retained, _ = await _drift(vault)
    vault.config.abstraction.enabled = False
    retained.write_bytes(_docx("butternut-squash-gnocchi"))
    service = _maintenance(vault)
    review = (await service.preview_source_drift(before.id)).review
    await _accept(service, review)
    after = await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    assert after.semantic_abstract is None
    assert (
        before.processing_coverage.inspection.counts != after.processing_coverage.inspection.counts
    )
    async with vault.graph_store._pool.connection() as conn:
        row = await conn.execute(
            "SELECT orienting FROM document_surface WHERE document_id = %s", (before.id,)
        )
        (orienting,) = await row.fetchone()
    assert orienting == compose_document_surface(before.id, after).orienting


async def test_baseline_only_restamp_fences_an_older_ordinary_projection(vault, monkeypatch):
    before, retained, changed = await _drift(vault)
    service = _maintenance(vault)
    review = (await service.preview_source_drift(before.id)).review
    await _accept(service, review)
    accepted = await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    assert retained.read_bytes() == changed

    seam = Seam(
        monkeypatch,
        vault.graph_store,
        "update_document",
        when=lambda *_args, **kwargs: kwargs.get("processing_stage") == "indexing",
    )
    async with seam.holding(vault.ingestion.recompute_pipeline(before.id)) as ordinary:
        restored = _docx("larkspur") + b" "
        retained.write_bytes(restored)
        refreshed = await vault.graph_store.update_document(
            before.id, {"stored_content_hash": _digest(restored)}, advance_version=False
        )
        assert refreshed.version_token == accepted.version_token
        assert refreshed.processing_coverage.attempt > accepted.processing_coverage.attempt
    with pytest.raises(RecomputePipelineAlreadyInFlightError):
        await ordinary
    assert await vault.graph_store.get_document(before.id) == refreshed
    assert await vault.store.search_bm25("foxglove")
    preview = await service.preview_source_drift(before.id)
    assert preview.eligible and preview.source_status == "intact"
    await _accept(service, preview.review)
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    assert await vault.store.search_bm25("larkspur")
    assert not await vault.store.search_bm25("foxglove")


async def _seed(vault):
    vault.ship_adapters()
    vault.config.abstraction.enabled = False
    document_id = await vault.ingest("ledger.docx", _docx("larkspur"), SourceType.DOCX)
    return await vault.graph_store.get_document(document_id)


async def _replace(vault, prior):
    source = vault.root / "sources" / prior.source_path
    source.write_bytes(_docx("foxglove"))
    service = _maintenance(vault)
    review = (await service.preview_source_drift(prior.id)).review
    await _accept(service, review)
    await await_pipeline_idle(vault.graph_store, prior.id, service=vault.ingestion)
    assert await vault.store.search_bm25("foxglove")


async def test_forced_snapshot_cannot_override_completed_review(vault, monkeypatch):
    from sage.api.errors import SourceUnreadableError
    from sage.models.schemas import IngestRequest
    from sage.services import ingestion

    before = await _seed(vault)
    seam = Seam(
        monkeypatch,
        ingestion,
        "_run_inspected_projection",
        after=True,
        when=lambda _adapter, path, *_args, **_kwargs: path.name == "ledger.docx",
    )
    request = IngestRequest(
        source=before.source_path,
        source_type=SourceType.DOCX,
        force=True,
        document_id=before.id,
    )
    async with seam.holding(vault.ingestion.ingest(request)) as force:
        await _replace(vault, before)
    with pytest.raises(SourceUnreadableError):
        await force
    assert await vault.store.search_bm25("foxglove")
    assert not await vault.store.search_bm25("larkspur")


async def test_delayed_reindex_keeps_new_reviewed_chunks(vault, monkeypatch):
    from sage.services.selective_embedding import reindex_passages

    before = await _seed(vault)
    chunks = await vault.store.get_all_chunks(before.id)
    seam = Seam(monkeypatch, vault.store, "begin_processing_attempt")
    async with seam.holding(
        reindex_passages(
            vault.store,
            vault.embedder,
            before,
            chunks,
            decision="Explicit synthetic rewrite",
        )
    ) as reindex:
        await _replace(vault, before)
    assert not await reindex
    assert await vault.store.search_bm25("foxglove")
    assert not await vault.store.search_bm25("larkspur")


@pytest.mark.parametrize("publication_at", ["before_helper_read", "before_attempt_reservation"])
async def test_reindex_cannot_admit_chunks_read_while_reviewed_rebuild_is_pending(
    vault, monkeypatch, capsys, publication_at
):
    from scripts.reindex_chunks_with_heading_context import reindex_with_services

    vault.ship_adapters()
    vault.config.abstraction.enabled = False
    before, _, _ = await _drift(vault)
    service = _maintenance(vault)
    review = (await service.preview_source_drift(before.id)).review
    reviewed = Seam(monkeypatch, vault.ingestion, "_stage2_indexing")
    approval = await _accept(service, review)
    try:
        async with asyncio.timeout(10):
            await reviewed.reached.wait()
        pending = await vault.graph_store.get_document(before.id)
        assert await vault.store.search_bm25("larkspur")
        method = {
            "before_helper_read": "read_processing_artifacts",
            "before_attempt_reservation": "begin_processing_attempt",
        }[publication_at]
        seam = Seam(monkeypatch, vault.store, method)

        async def run_reindex():
            return await reindex_with_services(
                graph=vault.graph_store,
                store=vault.store,
                embedder=vault.embedder,
                execute=True,
                batch_size=8,
                reprocessing_decision="Fixture maintenance decision",
            )

        async with seam.holding(run_reindex()) as reindex:
            reviewed.release.set()
            completed = await await_pipeline_idle(
                vault.graph_store, before.id, service=vault.ingestion
            )
            before_coverage = pending.processing_coverage
            after_coverage = completed.processing_coverage
            assert before_coverage.attempt == after_coverage.attempt
            assert before_coverage.projection.generation != after_coverage.projection.generation
            assert (
                before_coverage.keyword_indexing.generation
                != after_coverage.keyword_indexing.generation
            )
            assert await vault.store.search_bm25("foxglove")
        assert await reindex == 0
        assert "Done. 0 document(s) re-indexed" in capsys.readouterr().out
        assert await vault.graph_store.get_document(before.id) == completed
        assert await vault.store.search_bm25("foxglove")
        assert not await vault.store.search_bm25("larkspur")
        replay = await _accept(service, review)
        assert replay.acceptance_token == approval.acceptance_token and replay.status == "complete"

        assert await run_reindex() == 0
        assert "Done. 1 document(s) re-indexed" in capsys.readouterr().out
        assert await vault.store.search_bm25("foxglove")
        assert not await vault.store.search_bm25("larkspur")
    finally:
        reviewed.release.set()
        await vault.ingestion._abstraction_queue.join()


async def _receipt_work(vault, document_id):
    async with vault.graph_store._pool.connection() as conn:
        result = await conn.execute(
            "SELECT a.acceptance_token, a.review, a.actor, a.reason, a.accepted_at, "
            "a.status, a.abstract_work, a.abstraction_accounting, a.embedding_accounting, "
            "(SELECT COUNT(*) FROM source_drift_vectors v WHERE "
            "v.acceptance_token = a.acceptance_token) AS vectors "
            "FROM source_drift_acceptances a WHERE a.document_id = %s ORDER BY a.reviewed_version",
            (document_id,),
        )
        return {row[0]: row[1:] for row in await result.fetchall()}


@pytest.mark.parametrize("replacement", ["record_edit", "new_bytes"])
async def test_superseding_review_keeps_audit_and_charges_but_retires_private_work(
    vault, monkeypatch, replacement
):
    from sage.models.schemas import UpdateMetadataRequest
    from sage.services.metadata import MetadataService

    before, retained, _ = await _drift(vault)
    service = _maintenance(vault)
    metadata = MetadataService(vault.graph_store, vault.ingestion._locks, vault.config, vault.store)

    async def fail_publication(*_args, **_kwargs):
        raise RuntimeError("fixture late publication failure")

    review = (await service.preview_source_drift(before.id)).review
    previous = []
    for index in range(2):
        with monkeypatch.context() as late_failure:
            late_failure.setattr(vault.store, "publish_processing", fail_publication)
            current = await _accept(service, review, actor=f"reviewer-{index}")
            await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
        rows = await _receipt_work(vault, before.id)
        saved = rows[current.acceptance_token]
        assert saved[4] == "failed" and saved[5] is not None and saved[-1] > 0
        assert saved[6]["calls"] == 1 and saved[7]["tokens"] > 0
        previous.append((current.acceptance_token, saved))
        if replacement == "record_edit":
            await metadata._update_metadata(
                before.id, UpdateMetadataRequest(version_label=f"Review edit {index}")
            )
        else:
            retained.write_bytes(_docx(f"camellia {index}"))
        preview = await service.preview_source_drift(before.id)
        assert preview.eligible
        review = preview.review

    calls_before = vault.abstraction.calls
    vectors_before = len(vault.embedder.embedded)
    final = await _accept(service, review)
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    rows = await _receipt_work(vault, before.id)
    assert rows[final.acceptance_token][4] == "complete"
    assert len(rows) == 3
    for token, saved in previous:
        settled = rows[token]
        assert settled[:5] == saved[:5] and settled[6:8] == saved[6:8]
    assert all(row[5] is None and row[-1] == 0 for row in rows.values())
    if replacement == "record_edit":
        assert vault.abstraction.calls == calls_before
        assert len(vault.embedder.embedded) == vectors_before
    else:
        assert vault.abstraction.calls == calls_before + 1
        assert len(vault.embedder.embedded) > vectors_before


@pytest.mark.parametrize("replacement", ["record_edit", "new_bytes"])
async def test_replacing_receipt_rolls_back_cache_retirement_if_cleanup_fails(
    vault, monkeypatch, replacement
):
    import psycopg

    from sage.models.schemas import UpdateMetadataRequest
    from sage.services.metadata import MetadataService

    before, retained, _ = await _drift(vault)
    service = _maintenance(vault)

    async def fail_publication(*_args, **_kwargs):
        raise RuntimeError("fixture late publication failure")

    with monkeypatch.context() as late_failure:
        late_failure.setattr(vault.store, "publish_processing", fail_publication)
        first = await _accept(service, (await service.preview_source_drift(before.id)).review)
        await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    rows = await _receipt_work(vault, before.id)
    assert rows[first.acceptance_token][5] is not None and rows[first.acceptance_token][-1] > 0
    if replacement == "record_edit":
        metadata = MetadataService(
            vault.graph_store, vault.ingestion._locks, vault.config, vault.store
        )
        await metadata._update_metadata(before.id, UpdateMetadataRequest(version_label="Edited"))
    else:
        retained.write_bytes(_docx("camellia"))
    prior_document = await vault.graph_store.get_document(before.id)
    preview = await service.preview_source_drift(before.id)
    assert preview.eligible
    fresh = preview.review

    async with vault.graph_store._pool.connection() as conn:
        await conn.execute(
            "CREATE FUNCTION fail_retired_vector_fixture() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN RAISE EXCEPTION 'fixture retirement refused'; END; $$"
        )
        await conn.execute(
            "CREATE TRIGGER fail_retired_vector_fixture BEFORE DELETE ON source_drift_vectors "
            "FOR EACH ROW EXECUTE FUNCTION fail_retired_vector_fixture()"
        )
    try:
        with pytest.raises(psycopg.errors.RaiseException, match="fixture retirement refused"):
            await _accept(service, fresh)
    finally:
        async with vault.graph_store._pool.connection() as conn:
            await conn.execute("DROP TRIGGER fail_retired_vector_fixture ON source_drift_vectors")
            await conn.execute("DROP FUNCTION fail_retired_vector_fixture()")
        if vault.ingestion._abstraction_queue is not None:
            await vault.ingestion._abstraction_queue.join()
    assert await vault.graph_store.get_document(before.id) == prior_document
    assert await _receipt_work(vault, before.id) == rows


async def test_displaced_worker_cannot_recreate_retired_private_work(vault, monkeypatch):
    before, retained, _ = await _drift(vault)
    service = _maintenance(vault)
    first_review = (await service.preview_source_drift(before.id)).review
    seam = Seam(monkeypatch, vault.store, "save_reviewed_vectors")

    other = copy(service)
    other._ingestion = copy(vault.ingestion)
    other._ingestion._inflight = {}
    other._ingestion._worker_task = None
    other._ingestion._abstraction_queue = None

    async def first_rebuild():
        await _accept(service, first_review)
        await vault.ingestion._abstraction_queue.join()

    try:
        async with seam.holding(first_rebuild()):
            current = await vault.graph_store.get_document(before.id)
            displaced_attempt = current.processing_coverage.attempt
            receipt = await vault.graph_store.source_drift_acceptance(before.id)
            original_work = (await _receipt_work(vault, before.id))[receipt.acceptance_token]
            assert original_work[5] is not None
            attempt = await vault.store.begin_processing_attempt(before.id)
            assert await vault.store.update_processing_status(
                before.id, attempt, {"pipeline_status": "abstraction_interrupted"}
            )
            retained.write_bytes(_docx("camellia"))
            next_review = (await other.preview_source_drift(before.id)).review
            replacement = await _accept(other, next_review)
            await await_pipeline_idle(vault.graph_store, before.id, service=other._ingestion)
            assert not await vault.store.save_reviewed_abstract(
                before.id, displaced_attempt, "obsolete", {"text": "obsolete"}
            )
        rows = await _receipt_work(vault, before.id)
        assert rows[replacement.acceptance_token][4] == "complete"
        historical = rows[receipt.acceptance_token]
        assert historical[4] == "failed"
        assert historical[:4] == original_work[:4] and historical[6:8] == original_work[6:8]
        assert historical[5] is None and historical[-1] == 0
        assert await vault.store.search_bm25("camellia")
    finally:
        await other._ingestion.stop_worker()

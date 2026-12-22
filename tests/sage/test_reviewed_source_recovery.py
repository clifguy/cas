"""Recovery of accepted retained-source work across failures and processes."""

import asyncio
from copy import copy

import pytest
from docx import Document as WordDocument

from sage.api.errors import SourceDriftConflictError
from sage.models.enums import SourceType
from sage.source_adapters.audio_video_adapter import AudioAdapter
from tests.helpers.media_fixtures import wav
from tests.helpers.pipeline_wait import await_pipeline_idle
from tests.helpers.writer_schedules import Seam
from tests.sage.test_hybrid_abstraction_publication import register_test_calibration
from tests.sage.test_reviewed_source_drift import (
    _accept,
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
        retained.write_bytes(_docx("camellia"))
    second_review = (await service.preview_source_drift(before.id)).review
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

    class TruncatedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield changed[:100]
            raise httpx.RemoteProtocolError("truncated response")

    def answer(request):
        first = before.source_path in request.url.path
        data = changed if first else other_bytes
        if request.url.path.endswith(":/content"):
            if first:
                return httpx.Response(200, stream=TruncatedStream())
            return httpx.Response(200, content=data)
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

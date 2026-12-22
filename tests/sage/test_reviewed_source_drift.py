"""Accept an exact reviewed retained source without replacing its document."""

from __future__ import annotations

import hashlib
from io import BytesIO

import pytest
from docx import Document as WordDocument

from sage.api.errors import SourceDriftConflictError, SourceDriftDecisionError
from sage.models.enums import SourceType
from sage.services.maintenance import MaintenanceService
from tests.helpers.pipeline_wait import await_pipeline_idle
from tests.sage.test_text_before_first_heading_migration import vault as migration_vault  # noqa: F401


@pytest.fixture
def vault(request):
    return request.getfixturevalue("migration_vault")


def _docx(word):
    document = WordDocument()
    document.add_paragraph(f"{word} holds the quarterly archive.")
    document.add_heading("Guide", level=1)
    document.add_paragraph(f"The {word} ledger records the deliveries.")
    stream = BytesIO()
    document.save(stream)
    return stream.getvalue()


def _digest(blob):
    return "sha256:" + hashlib.sha256(blob).hexdigest()


def _maintenance(vault):
    return MaintenanceService(
        vault_id=vault.config.vault.id,
        graph_store=vault.graph_store,
        config=vault.config,
        registry_service=None,
        content_store=vault.store,
        ingestion_service=vault.ingestion,
        vault_dir=vault.root,
    )


async def _drift(vault, *, legacy=False):
    document_id = await vault.ingest("ledger.docx", _docx("larkspur"), SourceType.DOCX)
    if legacy:
        await vault.graph_store.update_document(
            document_id, {"stored_content_hash": None}, advance_version=False
        )
    before = await vault.graph_store.get_document(document_id)
    retained = vault.root / "sources" / before.source_path
    changed = _docx("foxglove")
    retained.write_bytes(changed)
    return before, retained, changed


@pytest.mark.parametrize("legacy", [False, True])
async def test_preview_is_read_only_and_uses_effective_stored_digest(vault, legacy):
    before, retained, changed = await _drift(vault, legacy=legacy)
    assert before.stored_content_hash == (None if legacy else before.source_content_hash)
    initial_chunks = await vault.store.get_all_chunks(before.id)

    preview = await _maintenance(vault).preview_source_drift(before.id)

    assert preview.review.model_dump() == {
        "vault_id": vault.config.vault.id,
        "document_id": before.id,
        "source_path": before.source_path,
        "lifecycle_status": before.lifecycle_status,
        "version_token": before.version_token,
        "source_content_hash": before.source_content_hash,
        "stored_content_hash": before.stored_content_hash,
        "expected_content_hash": before.stored_content_hash or before.source_content_hash,
        "observed_content_hash": _digest(changed),
    }
    assert preview.eligible
    assert preview.acceptance is None
    assert await vault.graph_store.get_document(before.id) == before
    assert await vault.store.get_all_chunks(before.id) == initial_chunks
    assert before.id not in vault.ingestion._inflight
    assert retained.read_bytes() == changed


async def test_acceptance_rebuilds_after_real_migration_skip_and_is_idempotent(vault):
    document_id = await vault.ingest(
        "ledger.md",
        b"Larkspur holds the archive.\n\n# Guide\n\nLarkspur ledger.\n",
        SourceType.MARKDOWN,
    )
    await vault.graph_store.update_document(
        document_id, {"stored_content_hash": None}, advance_version=False
    )
    before = await vault.graph_store.get_document(document_id)
    retained = vault.root / "sources" / before.source_path
    changed = b"Foxglove holds the archive.\n\n# Guide\n\nFoxglove ledger.\n"
    retained.write_bytes(changed)
    service = _maintenance(vault)
    vault.ship_adapters()
    report = await vault.migrate()
    assert any(entry.document_id == before.id for entry in report.documents_not_repaired)
    assert before.id in await vault.graph_store.reprojection_skips()
    assert (await vault.graph_store.get_document(before.id)).stored_content_hash is None
    assert (
        "larkspur"
        in " ".join(c.content for c in await vault.store.get_all_chunks(before.id)).lower()
    )

    async def describe_reviewed_text(text, *_args):
        assert "Foxglove" in text
        assert "Larkspur" not in text
        return "Foxglove holds the quarterly archive."

    vault.ingestion._abstraction.generate_abstract = describe_reviewed_text
    preview = await service.preview_source_drift(before.id)
    result = await service.accept_source_drift(
        before.id, preview.review, confirmed=True, reason="Recovered copy reviewed", actor="fixture"
    )
    assert result.document_id == before.id
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    replay = await service.accept_source_drift(
        before.id, preview.review, confirmed=True, reason="Recovered copy reviewed", actor="fixture"
    )

    assert replay.acceptance_token == result.acceptance_token
    assert replay.status == "complete"
    assert replay.actor == "fixture"
    assert replay.reason == "Recovered copy reviewed"
    assert before.id not in await vault.graph_store.reprojection_skips()
    after = await vault.graph_store.get_document(before.id)
    assert after.source_content_hash == before.source_content_hash
    assert after.stored_content_hash == _digest(changed)
    for key in ("id", "source_path", "lifecycle_status", "version_label"):
        assert getattr(after, key) == getattr(before, key)
    chunks = await vault.store.get_all_chunks(before.id)
    assert {c.heading_path for c in chunks} == {"", "Guide"}
    assert all("foxglove" in c.content.lower() for c in chunks)
    assert set(await vault.store.read_embedding_vectors(before.id, [0, 1])) == {0, 1}
    assert "foxglove" in after.semantic_abstract.lower()
    assert retained.read_bytes() == changed
    clean = await service.verify_vault_source_files(check_hashes=True, document_ids=[before.id])
    assert clean.summary["hash_mismatch"] == 0
    retained.write_bytes(_docx("camellia"))
    drifted = await service.verify_vault_source_files(check_hashes=True, document_ids=[before.id])
    assert drifted.summary["hash_mismatch"] == 1


@pytest.mark.parametrize(
    "field",
    [
        "vault_id",
        "document_id",
        "source_path",
        "lifecycle_status",
        "version_token",
        "source_content_hash",
        "stored_content_hash",
        "expected_content_hash",
        "observed_content_hash",
        "confirmed",
        "reason",
        "changed",
        "missing",
        "linked",
    ],
)
async def test_stale_or_ineligible_acceptance_leaves_the_document_unchanged(vault, field):
    before, retained, changed = await _drift(vault)
    service = _maintenance(vault)
    preview = await service.preview_source_drift(before.id)
    review = preview.review
    confirmed, reason = True, "operator review"
    if field == "source_path":
        alternate = retained.with_name("alternate.docx")
        alternate.write_bytes(changed)
        assert alternate.read_bytes() == changed
        review = review.model_copy(
            update={"source_path": str(alternate.relative_to(vault.root / "sources"))}
        )
    elif field in type(review).model_fields:
        wrong = _digest(b"wrong") if field.endswith("_hash") else "wrong"
        review = review.model_copy(update={field: wrong})
    elif field == "confirmed":
        confirmed = False
    elif field == "reason":
        reason = " "
    elif field == "changed":
        retained.write_bytes(_docx("camellia"))
    elif field == "missing":
        retained.unlink()
    elif field == "linked":
        target = retained.with_name("linked.docx")
        target.write_bytes(changed)
        retained.unlink()
        retained.symlink_to(target)
    with pytest.raises((SourceDriftConflictError, SourceDriftDecisionError)) as refusal:
        await service.accept_source_drift(
            before.id, review, confirmed=confirmed, reason=reason, actor="fixture"
        )
    if field == "source_path":
        assert refusal.value.detail["reason"] == "review conflicts with the record or rebuild state"
    assert await vault.graph_store.get_document(before.id) == before
    assert before.id not in vault.ingestion._inflight


async def test_rest_preview_and_confirmed_acceptance_agree(vault):
    from httpx import ASGITransport, AsyncClient

    from sage.api.dependencies import get_maintenance_service, get_vault_id
    from sage.app import create_app
    from sage.models.schemas import SourceDriftAcceptance, SourceDriftPreview

    before, _, changed = await _drift(vault)
    service = _maintenance(vault)
    app = create_app()
    app.dependency_overrides[get_maintenance_service] = lambda: service
    app.dependency_overrides[get_vault_id] = lambda: vault.config.vault.id
    route = f"/sage_vaults/{vault.config.vault.id}/maintenance/source-drift/{before.id}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(route)
        assert response.status_code == 200, response.text
        preview = SourceDriftPreview.model_validate(response.json())
        body = {
            "review": preview.review.model_dump(mode="json"),
            "confirmed": True,
            "reason": "Reviewed",
        }
        refused = await client.post(route, json={**body, "actor": "caller supplied"})
        assert refused.status_code == 400, refused.text
        assert refused.json()["code"] == "unknown_parameter"
        response = await client.post(route, json=body)
        assert response.status_code == 200, response.text
        settled = SourceDriftAcceptance.model_validate(response.json())
        assert settled.actor == vault.config.vault.owner
        assert settled.review.observed_content_hash == _digest(changed)
        await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)


async def test_mcp_refuses_app_only_and_attributes_delegated_decision(vault, monkeypatch):
    from types import SimpleNamespace

    from sage import mcp_init, mcp_server
    from sage.auth import AuthenticatedPrincipal
    from sage.config import StackAuthConfig
    from sage.models.schemas import SourceDriftAcceptance, SourceDriftPreview
    from sage.request_identity import request_principal

    before, _, changed = await _drift(vault)
    service = _maintenance(vault)
    stack = mcp_init.get_stack_config()
    auth = StackAuthConfig(enabled=True, tenant_id="tenant", audience="audience")
    monkeypatch.setattr(
        mcp_init, "get_stack_config", lambda: stack.model_copy(update={"auth": auth})
    )
    monkeypatch.setitem(
        mcp_server._vaults, vault.config.vault.id, SimpleNamespace(maintenance_service=service)
    )
    vault_id = vault.config.vault.id
    app = AuthenticatedPrincipal(
        subject="app", roles=frozenset({"Sage.Reader"}), claims={"azp": "fixture-app"}
    )
    human = AuthenticatedPrincipal(
        subject="human",
        scopes=frozenset({"Sage.Access"}),
        claims={"scp": "Sage.Access", "tid": "tenant", "oid": "human"},
    )
    token = request_principal.set(human)
    try:
        preview = SourceDriftPreview.model_validate(
            await mcp_server.get_source_drift_preview(vault_id=vault_id, document_id=before.id)
        )
        args = {
            "vault_id": vault_id,
            "document_id": before.id,
            "confirmed": True,
            "reason": "Reviewed",
            "review": preview.review.model_dump(mode="json"),
        }
        request_principal.set(app)
        refused = await mcp_server.update_accepted_source_drift(**args)
        assert refused["error"] == "source_drift_maintenance_required"
        assert await vault.graph_store.source_drift_acceptance(before.id) is None
        request_principal.set(human)
        invalid = await mcp_server.update_accepted_source_drift(**{**args, "confirmed": "true"})
        assert invalid["error"] == "invalid_parameter"
        assert await vault.graph_store.source_drift_acceptance(before.id) is None
        approved = SourceDriftAcceptance.model_validate(
            await mcp_server.update_accepted_source_drift(**args)
        )
        assert approved.actor == "tenant:human"
        assert approved.review.observed_content_hash == _digest(changed)
        await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    finally:
        request_principal.reset(token)


async def _accept(service, review, *, actor="maintainer", reason="Reviewed"):
    return await service.accept_source_drift(
        review.document_id, review, confirmed=True, reason=reason, actor=actor
    )


async def test_completed_replay_checks_record_and_retained_bytes(vault):
    before, retained, changed = await _drift(vault)
    service = _maintenance(vault)
    review = (await service.preview_source_drift(before.id)).review
    accepted = await _accept(service, review)
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    complete = await _accept(service, review, actor="other", reason="Different reason")
    assert complete.acceptance_token == accepted.acceptance_token
    assert complete.status == "complete"
    assert before.id not in vault.ingestion._inflight
    assert (complete.actor, complete.reason) == ("maintainer", "Reviewed")
    assert complete.accepted_at == accepted.accepted_at

    retained.write_bytes(_docx("camellia"))
    with pytest.raises(SourceDriftConflictError, match="Cannot accept"):
        await _accept(service, review)
    retained.write_bytes(changed)
    await vault.graph_store.update_document(before.id, {"title": "Edited later"})
    with pytest.raises(SourceDriftConflictError, match="Cannot accept"):
        await _accept(service, review)
    assert await vault.graph_store.source_drift_acceptance(before.id) == complete


@pytest.mark.parametrize("recover", ["replay", "restart"])
async def test_cancelled_dispatch_releases_claim_and_recovers(vault, monkeypatch, recover):
    import asyncio

    from tests.helpers.writer_schedules import Seam

    before, retained, changed = await _drift(vault)
    service = _maintenance(vault)
    review = (await service.preview_source_drift(before.id)).review
    chunks = await vault.store.get_all_chunks(before.id)
    seam = Seam(monkeypatch, vault.graph_store, "admit_source_drift", after=True)
    async with seam.holding(_accept(service, review)) as task:
        pending = await vault.graph_store.source_drift_acceptance(before.id)
        assert seam.waiting and pending.status == "pending"
        assert await vault.store.get_all_chunks(before.id) == chunks
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert before.id not in vault.ingestion._inflight

    if recover == "restart":
        assert await vault.ingestion.recover_incomplete_documents() == 1
    else:
        replay = await _accept(service, review)
        assert replay.acceptance_token == pending.acceptance_token
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    complete = await vault.graph_store.source_drift_acceptance(before.id)
    assert complete.status == "complete"
    assert complete.acceptance_token == pending.acceptance_token
    assert retained.read_bytes() == changed


async def test_competing_acceptances_use_one_durable_decision(vault, monkeypatch):
    import asyncio
    from copy import copy

    from tests.helpers.writer_schedules import Seam, blocked_on, outcome

    before, _, _ = await _drift(vault)
    service = _maintenance(vault)
    review = (await service.preview_source_drift(before.id)).review
    other_service = copy(service)
    other_service._ingestion = copy(vault.ingestion)
    other_service._ingestion._inflight = {}
    seam = Seam(monkeypatch, vault.graph_store, "_exec_update_document")
    async with seam.holding(_accept(service, review, actor="first")) as first:
        second = asyncio.create_task(_accept(other_service, review, actor="second"))
        await blocked_on(vault.graph_store, seam.backend_pid, second)
        assert not second.done()

    accepted = await first
    assert isinstance(await outcome(second), SourceDriftConflictError)
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    complete = await vault.graph_store.source_drift_acceptance(before.id)
    assert complete.acceptance_token == accepted.acceptance_token
    assert complete.actor == "first"
    async with vault.graph_store._pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT COUNT(*) FROM source_drift_acceptances WHERE document_id = %s", (before.id,)
        )
        assert await cursor.fetchone() == (1,)


@pytest.mark.parametrize("write", ["edit", "purge"])
async def test_pending_publication_cannot_reach_a_different_record(vault, monkeypatch, write):
    import asyncio

    from tests.helpers.writer_schedules import Seam

    before, _, _ = await _drift(vault)
    service = _maintenance(vault)
    review = (await service.preview_source_drift(before.id)).review
    old_chunks = await vault.store.get_all_chunks(before.id)
    seam = Seam(
        monkeypatch,
        vault.store,
        "publish_processing",
        when=lambda *_args, **kwargs: kwargs.get("accepted_source") is not None,
    )
    await _accept(service, review)
    async with asyncio.timeout(10):
        await seam.reached.wait()
    try:
        assert seam.waiting
        if write == "edit":
            await vault.graph_store.update_document(before.id, {"title": "Later edit"})
        else:
            await vault.graph_store.remove_document(before.id)
            await vault.store.remove_document(before.id)
    finally:
        seam.release.set()
    await vault.ingestion._abstraction_queue.join()
    accepted = await vault.graph_store.source_drift_acceptance(before.id)
    if write == "edit":
        assert accepted.status == "failed"
        assert await vault.store.get_all_chunks(before.id) == old_chunks
        assert (await vault.graph_store.get_document(before.id)).title == "Later edit"
    else:
        assert accepted is None
        assert await vault.store.get_all_chunks(before.id) == []


@pytest.mark.parametrize("failed_stage", ["abstract", "embedding"])
async def test_failed_rebuild_keeps_served_results_until_successful_retry(
    vault,
    monkeypatch,
    failed_stage,
):
    before, _, _ = await _drift(vault)
    service = _maintenance(vault)
    review = (await service.preview_source_drift(before.id)).review
    initial = await vault.store.get_all_chunks(before.id)
    vault.ship_adapters()

    async def fail(*_args):
        raise RuntimeError("fixture provider lost")

    with monkeypatch.context() as failure:
        if failed_stage == "abstract":
            failure.setattr(vault.ingestion._abstraction, "generate_abstract", fail)
        else:
            failure.setattr(vault.ingestion._embedding, "embed", fail)
        first = await _accept(service, review)
        await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    failed = await vault.graph_store.source_drift_acceptance(before.id)
    assert failed.status == "failed" and "RuntimeError" in failed.error
    assert failed.acceptance_token == first.acceptance_token
    assert await vault.store.get_all_chunks(before.id) == initial
    assert (
        await vault.graph_store.get_document(before.id)
    ).semantic_abstract == before.semantic_abstract
    await _accept(service, review)
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    done = await vault.graph_store.source_drift_acceptance(before.id)
    assert done.acceptance_token == failed.acceptance_token

    assert done.status == "complete"
    assert await vault.store.read_embedding_vectors(before.id, [0, 1])
    assert any("foxglove" in c.content.lower() for c in await vault.store.get_all_chunks(before.id))


async def test_remote_archived_revision_rebuild_preserves_chain_neighbor_and_edges(
    vault,
    monkeypatch,
):
    from sage.adapters.stubs import SeededEmbeddingProvider
    from sage.config import StackDocumentStoreConfig
    from sage.models.schemas import IngestRequest
    from sage.services.vault_source_errors import wrap_vault_source_store
    from sage.vault_source_binding import DocumentStoreVaultSourceStore

    before, retained, changed = await _drift(vault)
    # A distinct revision and unrelated document prove rebuild scope and chain preservation.
    successor_file = vault.root / "sources" / "successor.docx"
    successor_file.write_bytes(_docx("pimpernel"))
    successor_ingest = await vault.ingestion.ingest(
        IngestRequest(
            source=successor_file.name,
            source_type=SourceType.DOCX,
            predecessor_id=before.id,
        )
    )
    successor = successor_ingest.document
    await await_pipeline_idle(vault.graph_store, successor.id, service=vault.ingestion)
    neighbor_id = await vault.ingest("neighbor.docx", _docx("hyacinth"), SourceType.DOCX)
    before = await vault.graph_store.get_document(before.id)
    successor = await vault.graph_store.get_document(successor.id)
    neighbor = await vault.graph_store.get_document(neighbor_id)
    neighbor_chunks = await vault.store.get_all_chunks(neighbor.id)
    edges = await vault.graph_store.get_edges_by_target(before.id)
    assert before.lifecycle_status == "archived"
    assert edges and any(edge.source_id == successor.id for edge in edges)

    class GraphFixture:
        def source_item(self, vault_id, source_path):
            assert (vault_id, source_path) == (vault.config.vault.id, before.source_path)
            return {"file": {}}

        def stream_source_bytes(self, vault_id, source_path):
            assert (vault_id, source_path) == (vault.config.vault.id, before.source_path)
            yield changed[:17]
            yield changed[17:]

    remote = wrap_vault_source_store(
        DocumentStoreVaultSourceStore(StackDocumentStoreConfig(), client=GraphFixture())
    )
    service = _maintenance(vault)
    monkeypatch.setattr(service, "_vault_source_store", lambda: remote)
    retained.unlink()
    vault.ship_adapters()
    embedder = SeededEmbeddingProvider()
    monkeypatch.setattr(vault.ingestion, "_embedding", embedder)

    review = (await service.preview_source_drift(before.id)).review
    assert review.observed_content_hash == _digest(changed)
    await _accept(service, review)
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)

    accepted = await vault.graph_store.source_drift_acceptance(before.id)
    assert accepted.status == "complete"
    after = await vault.graph_store.get_document(before.id)
    assert (after.id, after.lifecycle_status, after.source_path) == (
        before.id,
        before.lifecycle_status,
        before.source_path,
    )
    assert after.source_content_hash == before.source_content_hash
    assert await vault.graph_store.get_edges_by_target(before.id) == edges
    assert await vault.graph_store.get_document(successor.id) == successor
    assert await vault.graph_store.get_document(neighbor.id) == neighbor
    assert await vault.store.get_all_chunks(neighbor.id) == neighbor_chunks
    assert not retained.exists()
    hits = await vault.store.search_bm25("foxglove")
    assert {hit.document_id for hit in hits} == {before.id}
    assert not await vault.store.search_bm25("larkspur")
    vectors = await vault.store.read_embedding_vectors(before.id, [0, 1])
    assert set(vectors) == {0, 1}
    expected_text = "foxglove holds the quarterly archive."
    old_text = "larkspur holds the quarterly archive."
    expected_vector, old_vector = await SeededEmbeddingProvider().embed([expected_text, old_text])
    assert vectors[0] == pytest.approx(expected_vector)
    hits = await vault.store.search_semantic(expected_vector, limit=1)
    assert hits[0].document_id == before.id
    assert hits[0].score == pytest.approx(1.0)
    old_hits = await vault.store.search_semantic(old_vector)
    assert not any(hit.document_id == before.id and hit.score >= 0.999 for hit in old_hits)
    for dimension in ("inspection", "projection", "keyword_indexing", "passage_embeddings"):
        identity = getattr(after.processing_coverage, dimension).identity
        assert identity.source_hash == before.source_content_hash
        assert identity.configuration["inspected_source_hash"] == review.observed_content_hash
    assert after.processing_coverage.projection.generation == after.processing_coverage.attempt


async def test_failed_audit_insert_rolls_back_baseline_and_skip(vault):
    import psycopg

    before, _, _ = await _drift(vault)
    service = _maintenance(vault)
    await vault.graph_store.record_reprojection_skip(before.id, "0.7.0", "fixture")
    review = (await service.preview_source_drift(before.id)).review
    async with vault.graph_store._pool.connection() as conn:
        await conn.execute(
            """CREATE FUNCTION fail_audit_fixture() RETURNS trigger LANGUAGE plpgsql
               AS $$ BEGIN RAISE EXCEPTION 'fixture audit unavailable'; END; $$"""
        )
        await conn.execute(
            """CREATE TRIGGER fail_audit_fixture BEFORE INSERT ON source_drift_acceptances
               FOR EACH ROW EXECUTE FUNCTION fail_audit_fixture()"""
        )
    try:
        with pytest.raises(psycopg.errors.RaiseException, match="fixture audit unavailable"):
            await _accept(service, review)
    finally:
        async with vault.graph_store._pool.connection() as conn:
            await conn.execute("DROP TRIGGER fail_audit_fixture ON source_drift_acceptances")
            await conn.execute("DROP FUNCTION fail_audit_fixture()")
    assert await vault.graph_store.get_document(before.id) == before
    assert await vault.graph_store.reprojection_skips() == {before.id: "0.7.0"}
    assert await vault.graph_store.source_drift_acceptance(before.id) is None
    assert before.id not in vault.ingestion._inflight


async def test_empty_accepted_source_clears_previous_abstract(vault):
    before, retained, _ = await _drift(vault)
    assert before.semantic_abstract
    word = WordDocument()
    word.save(retained)
    vault.ship_adapters()
    service = _maintenance(vault)
    review = (await service.preview_source_drift(before.id)).review
    await _accept(service, review)
    await await_pipeline_idle(vault.graph_store, before.id, service=vault.ingestion)
    after = await vault.graph_store.get_document(before.id)
    accepted = await vault.graph_store.source_drift_acceptance(before.id)
    assert accepted.status == "complete"
    assert after.pipeline_status == "abstraction_skipped"
    assert after.semantic_abstract is None
    assert after.processing_coverage.served_abstraction_generation is None
    assert await vault.store.get_all_chunks(before.id) == []


@pytest.mark.parametrize(
    ("retained_name", "expected_snapshot", "before_bytes", "after_bytes"),
    [
        pytest.param(
            "quarterly ledger.TSV",
            "source.tsv",
            b"plant\tfield\noldcrop\twest\n",
            b"plant\tfield\nnewcrop\twest\n",
            id="tsv",
        ),
        pytest.param(
            "subject record.JSONL",
            "source.jsonl",
            b'{"plant":"oldcrop"}\n{"field":"west"}\n',
            b'{"plant":"newcrop"}\n{"field":"west"}\n',
            id="jsonl",
        ),
    ],
)
async def test_accepted_source_uses_a_private_name_and_preserves_the_parser(
    vault, retained_name, expected_snapshot, before_bytes, after_bytes
):
    from sage.source_adapters.structured_data_adapter import StructuredDataAdapter

    class RecordingAdapter(StructuredDataAdapter):
        def __init__(self):
            self.names = []

        async def project(self, source_path, config=None):
            self.names.append(source_path.name)
            return await super().project(source_path, config)

    adapter = RecordingAdapter()
    vault.ingestion._adapters[SourceType.STRUCTURED_DATA] = adapter
    document_id = await vault.ingest(retained_name, before_bytes, SourceType.STRUCTURED_DATA)
    initial = await vault.graph_store.get_document(document_id)
    retained = vault.root / "sources" / initial.source_path
    assert retained.name != expected_snapshot
    retained.write_bytes(after_bytes)
    adapter.names.clear()

    service = _maintenance(vault)
    review = (await service.preview_source_drift(document_id)).review
    await _accept(service, review)
    await await_pipeline_idle(vault.graph_store, document_id, service=vault.ingestion)

    assert adapter.names == [expected_snapshot]
    accepted = await vault.graph_store.source_drift_acceptance(document_id)
    assert accepted.status == "complete"
    assert {hit.document_id for hit in await vault.store.search_bm25("newcrop")} == {document_id}
    assert not await vault.store.search_bm25("oldcrop")
    assert (await vault.graph_store.get_document(document_id)).source_path == initial.source_path
    assert retained.read_bytes() == after_bytes

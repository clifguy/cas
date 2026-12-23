"""Work a document's processing allowance does not cover is refused before it starts.

A document has one allowance for generated abstracts and one for embeddings,
each opened for one description of the processing: the source bytes, the adapter
and its effective configuration (CAS-ADR-059). These tests ask for work outside
that description, or beyond what is left, and check that the caller is told so
while the document is still exactly as it was.
"""

from __future__ import annotations

import json

import pytest
from httpx import ASGITransport, AsyncClient

from sage.adapters.content_store_postgres import PostgresContentStore
from sage.adapters.stubs import (
    StubAbstractionProvider,
    StubContentStore,
    StubEmbeddingProvider,
)
from sage.api.errors import SAGEError
from sage.app import create_app
from sage.mcp_server import _vaults, build_partitioned_server
from sage.models.enums import SourceType
from sage.models.schemas import IngestRequest
from sage.source_adapters.markdown_adapter import MarkdownAdapter
from sage.source_adapters.structured_data_adapter import StructuredDataAdapter
from scripts.reindex_chunks_with_heading_context import reindex_with_services
from tests.helpers.pipeline_wait import await_pipeline_idle
from tests.sage.conftest import initialize_services_for_test
from tests.sage.test_adapters import requires_docx
from tests.sage.test_text_before_first_heading_migration import _observed
from tests.sage.test_text_before_first_heading_migration import vault as _shared_vault

pytestmark = pytest.mark.asyncio

vault = _shared_vault

COMPLETE = ("abstraction_complete", None)
TEXT = b"# Guide\n\nBody.\n"
KEPT = "abstract_not_regenerated_allowance_spent"


@pytest.fixture(autouse=True)
def shipped(vault, monkeypatch):
    async def no_backoff(_seconds):
        return None

    vault.ship_adapters()
    vault.ingestion._adapters[SourceType.STRUCTURED_DATA] = StructuredDataAdapter()
    monkeypatch.setattr(vault.ingestion, "_sleep_for_backoff", no_backoff)


async def _document(vault, document_id):
    return await vault.graph_store.get_document(document_id)


async def _state(vault, document_id):
    """Everything a refusal must leave alone."""
    return (
        await _document(vault, document_id),
        await vault.store.get_all_chunks(document_id),
        await vault.graph_store.get_processing_stage(document_id),
    )


async def _run(vault, operation, document_id):
    refusal = None
    try:
        await operation(document_id)
    except SAGEError as exc:
        refusal = exc
    doc = await await_pipeline_idle(vault.graph_store, document_id, service=vault.ingestion)
    return refusal, doc, (doc.pipeline_status, doc.pipeline_error)


async def _ledgers(pg_pool, document_id):
    async with pg_pool.connection() as conn:
        row = await (
            await conn.execute(
                "SELECT abstraction_state->'accounting', embedding_accounting "
                "FROM documents WHERE id = %s",
                (document_id,),
            )
        ).fetchone()
    return row


async def _forget_allowance(pg_pool, document_id):
    """Make the document one that was indexed before allowances were recorded."""
    async with pg_pool.connection() as conn:
        await conn.execute(
            "UPDATE documents SET embedding_accounting = NULL, abstraction_state = NULL, "
            "processing_coverage = NULL, processing_resume_stage = NULL WHERE id = %s",
            (document_id,),
        )


async def _spend_calls(pg_pool, document_id, calls=3):
    async with pg_pool.connection() as conn:
        await conn.execute(
            "UPDATE documents SET abstraction_state = "
            "jsonb_set(abstraction_state, '{accounting,calls}', to_jsonb(%s::int)) WHERE id = %s",
            (calls, document_id),
        )


def _force(vault, name="a.md", **fields):
    async def operation(_document_id):
        fields.setdefault("source_type", SourceType.MARKDOWN)
        await vault.ingestion.ingest(
            IngestRequest(source=name, force=True, **fields), wait_for_pipeline=False
        )

    return operation


def _assert_unavailable(refusal, document_id, allowance, reason):
    assert refusal is not None, "the call was admitted"
    assert (refusal.code, refusal.status_code) == ("processing_allowance_unavailable", 409)
    assert refusal.detail == {
        "document_id": document_id,
        "allowance": allowance,
        "reason": reason,
    }


async def _assert_refused_untouched(vault, operation, document_id):
    before = await _state(vault, document_id)
    calls, embedded = vault.abstraction.calls, len(vault.embedder.embedded)
    refusal, _, _ = await _run(vault, operation, document_id)
    assert await _state(vault, document_id) == before
    assert (vault.abstraction.calls, len(vault.embedder.embedded)) == (calls, embedded)
    assert document_id not in vault.ingestion._inflight
    return refusal


# --- Refused before any write ----------------------------------------------


async def test_asking_again_does_not_damage_a_healthy_document(vault):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    for _ in range(2):
        assert (await _run(vault, vault.ingestion.reabstract, document_id))[2] == COMPLETE
    refusal = await _assert_refused_untouched(vault, vault.ingestion.reabstract, document_id)
    _assert_unavailable(refusal, document_id, "abstract", "spent")


@pytest.mark.parametrize("field", ["input_tokens", "output_tokens"])
async def test_spent_tokens_refuse_as_spent_calls_do(vault, pg_pool, field):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    async with pg_pool.connection() as conn:
        await conn.execute(
            "UPDATE documents SET abstraction_state = jsonb_set(abstraction_state, "
            "ARRAY['accounting', %s], abstraction_state->'accounting'->'limits'->%s) "
            "WHERE id = %s",
            (
                field,
                {"input_tokens": "max_input", "output_tokens": "max_output"}[field],
                document_id,
            ),
        )
    refusal = await _assert_refused_untouched(vault, vault.ingestion.reabstract, document_id)
    _assert_unavailable(refusal, document_id, "abstract", "spent")


async def test_reabstract_under_other_limits_is_refused_as_changed(vault):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    vault.config.abstraction.max_generation_calls = 2
    refusal = await _assert_refused_untouched(vault, vault.ingestion.reabstract, document_id)
    _assert_unavailable(refusal, document_id, "abstract", "changed")


@pytest.mark.parametrize("forced", [False, True], ids=["recompute", "forced"])
async def test_an_adapter_upgrade_is_refused_before_any_write(vault, monkeypatch, forced):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    adapter = type(vault.ingestion.registered_adapters[SourceType.MARKDOWN])
    monkeypatch.setattr(adapter, "VERSION", "99.0.0")
    operation = _force(vault) if forced else vault.ingestion.recompute_pipeline
    refusal = await _assert_refused_untouched(vault, operation, document_id)
    _assert_unavailable(refusal, document_id, "embedding", "changed")


@pytest.mark.parametrize("abstracts", [True, False])
async def test_another_effective_configuration_is_refused(vault, abstracts):
    vault.config.abstraction.enabled = abstracts
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    vault.config.adapter_defaults = {"markdown": {"dialect": "pandoc"}}
    refusal = await _assert_refused_untouched(
        vault, vault.ingestion.recompute_pipeline, document_id
    )
    _assert_unavailable(refusal, document_id, "embedding", "changed")


@pytest.mark.parametrize("abstracts", [True, False])
async def test_other_retained_bytes_are_refused(vault, abstracts):
    """With and without abstraction, whose own identity already names the bytes."""
    vault.config.abstraction.enabled = abstracts
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    (vault.root / "sources" / "a.md").write_bytes(b"# Guide\n\nOther body.\n")
    refusal = await _assert_refused_untouched(
        vault, vault.ingestion.recompute_pipeline, document_id
    )
    _assert_unavailable(refusal, document_id, "embedding", "changed")


@pytest.mark.parametrize("change", ["facts", "limits"])
@pytest.mark.parametrize("forced", [False, True], ids=["recompute", "forced"])
async def test_a_change_only_abstracts_are_scoped_to_is_refused(vault, change, forced):
    """The passages would be the same, but the kept abstract would not describe this run."""
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    if change == "facts":
        vault.config.adapter_defaults = {"markdown": {"discovery_facts": {"max_rows": 5}}}
    else:
        vault.config.abstraction.max_generation_calls = 2
    operation = _force(vault) if forced else vault.ingestion.recompute_pipeline
    refusal = await _assert_refused_untouched(vault, operation, document_id)
    _assert_unavailable(refusal, document_id, "abstract", "changed")


async def test_a_forced_config_only_abstracts_are_scoped_to_is_refused(vault):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    refusal = await _assert_refused_untouched(
        vault, _force(vault, config={"discovery_facts": {"max_rows": 5}}), document_id
    )
    _assert_unavailable(refusal, document_id, "abstract", "changed")


@pytest.mark.parametrize("why", ["disabled", "no-text"])
async def test_no_abstract_scope_is_compared_when_none_would_be_generated(vault, why):
    text = b"" if why == "no-text" else TEXT
    document_id = await vault.ingest("a.md", text, SourceType.MARKDOWN)
    vault.config.abstraction.enabled = why != "disabled"
    vault.config.abstraction.max_generation_calls = 2
    refusal, _, (status, _) = await _run(vault, vault.ingestion.recompute_pipeline, document_id)
    assert (refusal, status) == (None, "abstraction_skipped")


async def test_a_forced_reingest_as_another_format_is_refused(vault):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    for dry_run in (False, True):
        refusal = await _assert_refused_untouched(
            vault,
            _force(vault, source_type=SourceType.STRUCTURED_DATA, dry_run=dry_run),
            document_id,
        )
        assert (refusal.code, refusal.status_code) == ("force_reingest_source_type_mismatch", 409)
        assert refusal.detail == {
            "document_id": document_id,
            "existing_source_type": "markdown",
            "source_type": "structured_data",
        }


async def test_reabstract_does_not_hide_unfinished_indexing(vault):
    async def unavailable():
        raise ConnectionError("embedder unavailable")

    vault.embedder.during_embed = unavailable
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    vault.embedder.during_embed = None
    assert (await _document(vault, document_id)).pipeline_status == "failed"
    refusal = await _assert_refused_untouched(vault, vault.ingestion.reabstract, document_id)
    assert (refusal.code, refusal.status_code) == ("reabstract_requires_recompute", 409)
    assert refusal.detail == {"document_id": document_id, "reason": "indexing_unfinished"}
    assert "recompute_pipeline" in refusal.message


@requires_docx
async def test_reabstract_without_recoverable_evidence_is_refused(vault, pg_pool, tmp_path):
    from docx import Document as WordDocument

    source = tmp_path / "a.docx"
    word = WordDocument()
    word.add_heading("Guide", 1)
    word.add_paragraph("Body.")
    word.save(source)
    document_id = await vault.ingest("a.docx", source.read_bytes(), SourceType.DOCX)
    await _forget_allowance(pg_pool, document_id)
    refusal = await _assert_refused_untouched(vault, vault.ingestion.reabstract, document_id)
    assert (refusal.code, refusal.status_code) == ("reabstract_requires_recompute", 409)
    assert refusal.detail == {"document_id": document_id, "reason": "evidence_unavailable"}
    assert "recompute_pipeline" in refusal.message
    assert (await _run(vault, vault.ingestion.recompute_pipeline, document_id))[2] == COMPLETE


async def test_reabstract_without_evidence_over_changed_bytes_is_refused(vault, pg_pool):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    await _forget_allowance(pg_pool, document_id)
    (vault.root / "sources" / "a.md").write_bytes(b"# Guide\n\nOther body.\n")
    refusal = await _assert_refused_untouched(vault, vault.ingestion.reabstract, document_id)
    assert refusal.detail == {"document_id": document_id, "reason": "evidence_unavailable"}


# --- A spent abstract allowance does not hold back the passages -------------


@pytest.mark.parametrize("forced", [False, True], ids=["recompute", "forced"])
@pytest.mark.parametrize("inline", [False, True], ids=["queued", "inline"])
async def test_a_spent_abstract_allowance_keeps_the_served_abstract(vault, pg_pool, forced, inline):
    if inline and not forced:
        pytest.skip("only an ingest runs its pipeline inline")
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    served = await _document(vault, document_id)
    await _spend_calls(pg_pool, document_id)
    vault.store.writes = vault.abstraction.calls = 0
    if inline:

        async def operation(_document_id):
            await vault.ingestion.ingest(
                IngestRequest(source="a.md", source_type=SourceType.MARKDOWN, force=True),
                wait_for_pipeline=True,
            )

    else:
        operation = _force(vault) if forced else vault.ingestion.recompute_pipeline

    refusal, doc, state = await _run(vault, operation, document_id)

    assert (refusal, state) == (None, COMPLETE)
    assert vault.store.writes == 1, "the passages were not rebuilt"
    assert vault.abstraction.calls == 0
    assert served.semantic_abstract
    assert doc.semantic_abstract == served.semantic_abstract
    coverage, before = doc.processing_coverage, served.processing_coverage
    assert coverage.projection.generation == coverage.attempt > before.attempt
    assert coverage.served_abstraction_generation == before.served_abstraction_generation
    assert KEPT in coverage.abstraction_evidence.limitations


async def test_an_abstract_of_another_scope_is_not_kept_as_complete(vault, monkeypatch):
    """The limits change after the call was admitted, so only the worker meets it."""
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    stages = vault.ingestion._execute_pipeline_stages

    async def changed(*args):
        vault.config.abstraction.max_generation_calls = 2
        return await stages(*args)

    monkeypatch.setattr(vault.ingestion, "_execute_pipeline_stages", changed)
    _, _, (status, error) = await _run(vault, vault.ingestion.recompute_pipeline, document_id)
    assert status == "failed"
    assert "allowance changed" in error


async def test_a_failure_to_keep_the_abstract_does_not_strand_the_document(
    vault, pg_pool, monkeypatch
):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    await _spend_calls(pg_pool, document_id)
    publish = type(vault.store).publish_processing

    async def lost(self, doc_id, attempt, dimensions, **kwargs):
        if KEPT in getattr(dimensions.get("abstraction_evidence"), "limitations", ()):
            raise ConnectionError("store unavailable")
        return await publish(self, doc_id, attempt, dimensions, **kwargs)

    monkeypatch.setattr(type(vault.store), "publish_processing", lost)
    _, _, (status, error) = await _run(vault, vault.ingestion.recompute_pipeline, document_id)
    assert status == "failed"
    assert "store unavailable" in error


async def test_another_jobs_provider_failure_is_not_reported_for_this_one(vault, pg_pool):
    """Two jobs can share a claim; each reports only what its own run met."""
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    await _spend_calls(pg_pool, document_id, calls=2)
    joined = []

    async def down(*_args, **_kwargs):
        await _force(vault)(document_id)
        joined.append(vault.ingestion._inflight[document_id].pending)
        raise ConnectionError("provider unavailable")

    vault.abstraction.generate_abstract = down
    await _force(vault)(document_id)
    doc = await await_pipeline_idle(vault.graph_store, document_id, service=vault.ingestion)
    assert joined == [2], "control: one failed call, and a second job on the same claim"
    assert (doc.pipeline_status, doc.pipeline_error) == COMPLETE
    assert KEPT in doc.processing_coverage.abstraction_evidence.limitations


async def test_a_regenerated_abstract_drops_the_kept_mark(vault, pg_pool):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    await _spend_calls(pg_pool, document_id)
    await _run(vault, vault.ingestion.recompute_pipeline, document_id)
    await _spend_calls(pg_pool, document_id, calls=1)
    _, doc, state = await _run(vault, vault.ingestion.recompute_pipeline, document_id)
    assert state == COMPLETE
    assert KEPT not in doc.processing_coverage.abstraction_evidence.limitations


async def test_with_no_abstract_to_keep_the_failure_names_the_way_out(vault, pg_pool):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    await _spend_calls(pg_pool, document_id)
    async with pg_pool.connection() as conn:
        await conn.execute(
            "UPDATE documents SET semantic_abstract = NULL WHERE id = %s", (document_id,)
        )
    refusal, doc, (status, error) = await _run(
        vault, vault.ingestion.recompute_pipeline, document_id
    )
    assert (refusal, status) == (None, "failed")
    assert "allowance" in error and "spent" in error and "reprocessing decision" in error
    assert doc.processing_coverage.projection.generation == doc.processing_coverage.attempt


@pytest.mark.parametrize("operation", ["recompute_pipeline", "reabstract"])
async def test_a_provider_failure_in_this_run_is_the_one_reported(vault, pg_pool, operation):
    """The last generation fails, so the retry meets a spent allowance."""
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    await _spend_calls(pg_pool, document_id, calls=2)
    calls = 0

    async def down(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise ConnectionError("provider unavailable")

    vault.abstraction.generate_abstract = down
    _, _, (status, error) = await _run(vault, getattr(vault.ingestion, operation), document_id)
    assert (status, calls) == ("failed", 1)
    assert "ConnectionError: provider unavailable" in error
    assert "allowance" not in error


async def test_a_changed_scope_met_after_admission_is_not_retried(vault, monkeypatch):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    publish, attempts = type(vault.store).publish_processing, 0

    async def raced(self, doc_id, attempt, dimensions, **kwargs):
        nonlocal attempts
        if kwargs.get("chunks") is not None:
            attempts += 1
            moved = dimensions["passage_embeddings"].identity.model_copy(
                update={"adapter": "another"}
            )
            dimensions = {
                **dimensions,
                "passage_embeddings": dimensions["passage_embeddings"].model_copy(
                    update={"identity": moved}
                ),
            }
        return await publish(self, doc_id, attempt, dimensions, **kwargs)

    monkeypatch.setattr(type(vault.store), "publish_processing", raced)
    _, _, (status, error) = await _run(vault, vault.ingestion.recompute_pipeline, document_id)
    assert (status, attempts) == ("failed", 1)
    assert "embedding" in error


# --- Every path describes the same processing as ingest does ----------------


async def test_the_identity_ingest_records_is_unchanged(vault, pg_pool, monkeypatch):
    """Allowances already recorded in deployed vaults were opened under these."""
    adapter = type(vault.ingestion.registered_adapters[SourceType.MARKDOWN])
    monkeypatch.setattr(adapter, "VERSION", "1.0.0")
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    abstract, embedding = await _ledgers(pg_pool, document_id)
    assert (abstract["identity"], embedding["identity"]) == (
        "sha256:29bec7d03507165490103b65386a9d9f1297e9b092a69031f2b5ba4392988fcb",
        "sha256:5a3c31bc8c49aa483398c7cb14cd87fe3b92e555c0823ba2e42a6838cf4fa5a6",
    )


@pytest.mark.parametrize(
    ("name", "content", "source_type"),
    [
        ("a.md", b"Lead.\n\n# Guide\n\nBody.\n", SourceType.MARKDOWN),
        ("a.json", b'{"title": "Guide", "rows": [1, 2, 3]}', SourceType.STRUCTURED_DATA),
    ],
)
@pytest.mark.parametrize("reabstract_first", [True, False], ids=["reabstract-first", "control"])
async def test_a_document_older_than_the_allowance_recomputes(
    vault, pg_pool, name, content, source_type, reabstract_first
):
    vault.config.adapter_defaults = {"markdown": {"dialect": "gfm"}}
    document_id = await vault.ingest(name, content, source_type)
    recorded, _ = await _ledgers(pg_pool, document_id)
    await _forget_allowance(pg_pool, document_id)
    if reabstract_first:
        assert (await _run(vault, vault.ingestion.reabstract, document_id))[2] == COMPLETE
        recovered, _ = await _ledgers(pg_pool, document_id)
        assert recovered["identity"] == recorded["identity"]
    assert (await _run(vault, vault.ingestion.recompute_pipeline, document_id))[2] == COMPLETE


async def test_an_accepted_forced_reingest_replaces_the_stored_config(vault, pg_pool):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    await _forget_allowance(pg_pool, document_id)
    refusal, doc, state = await _run(vault, _force(vault, config={"dialect": "gfm"}), document_id)
    assert (refusal, state) == (None, COMPLETE)
    assert doc.adapter_config == {"dialect": "gfm"}


@pytest.mark.parametrize("forced", [False, True], ids=["recompute", "forced"])
async def test_accepted_work_stamps_the_adapter_that_projected(vault, pg_pool, monkeypatch, forced):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    await _forget_allowance(pg_pool, document_id)
    adapter = type(vault.ingestion.registered_adapters[SourceType.MARKDOWN])
    monkeypatch.setattr(adapter, "VERSION", "99.0.0")
    operation = _force(vault) if forced else vault.ingestion.recompute_pipeline
    refusal, doc, state = await _run(vault, operation, document_id)
    assert (refusal, state, doc.adapter_version) == (None, COMPLETE, "99.0.0")


async def test_the_check_stores_nothing_before_the_work_is_queued(vault, pg_pool, monkeypatch):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    await _forget_allowance(pg_pool, document_id)
    store = vault.ingestion._content_store
    save, queued = store.save_abstraction_evidence, []

    async def observed(*args):
        queued.append(vault.ingestion._inflight[document_id].processing_attempt is not None)
        return await save(*args)

    monkeypatch.setattr(store, "save_abstraction_evidence", observed)
    await vault.ingestion._refuse_uncovered_reabstract(document_id)
    assert queued == []
    assert (await _run(vault, vault.ingestion.reabstract, document_id))[2] == COMPLETE
    assert queued == [True], "control: the work itself stores it"


async def test_a_migrated_document_recomputes(vault, pg_pool):
    vault.config.adapter_defaults = {"markdown": {"dialect": "gfm"}}
    shipped = dict(vault.ingestion._adapters)
    vault.ingestion._adapters[SourceType.MARKDOWN] = _observed(MarkdownAdapter, withhold=True)
    document_id = await vault.ingest("a.md", b"Lead.\n\n# Guide\n\nBody.\n", SourceType.MARKDOWN)
    await _forget_allowance(pg_pool, document_id)
    vault.ingestion._adapters = shipped
    vault.store.writes = 0
    await vault.migrate()
    assert vault.store.writes == 1, "control: the migration must have rewritten"

    refusal, _, state = await _run(vault, vault.ingestion.recompute_pipeline, document_id)
    assert (refusal, state) == (None, COMPLETE)


@pytest.mark.parametrize("evidence", [True, False], ids=["with-evidence", "without-evidence"])
async def test_a_document_reindexed_by_the_script_recomputes(vault, pg_pool, evidence):
    vault.config.adapter_defaults = {"markdown": {"dialect": "gfm"}}
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    if evidence:
        async with pg_pool.connection() as conn:
            await conn.execute(
                "UPDATE documents SET embedding_accounting = NULL, processing_coverage = NULL "
                "WHERE id = %s",
                (document_id,),
            )
    else:
        await _forget_allowance(pg_pool, document_id)
    vault.store.writes = 0
    await reindex_with_services(
        graph=vault.graph_store,
        store=vault.store,
        embedder=vault.embedder,
        configuration_for=vault.ingestion.passage_configuration,
        execute=True,
        batch_size=8,
    )
    assert vault.store.writes == 1, "control: the script must have rewritten it"
    refusal, _, state = await _run(vault, vault.ingestion.recompute_pipeline, document_id)
    assert (refusal, state) == (None, COMPLETE)


@pytest.mark.parametrize("evidence", [True, False], ids=["with-evidence", "without-evidence"])
async def test_a_document_divided_by_the_migration_recomputes(vault, pg_pool, evidence):
    vault.config.adapter_defaults = {"markdown": {"dialect": "gfm"}}
    body = b"# Guide\n\n" + b"A sentence of the guide. " * 60
    document_id = await vault.ingest("a.md", body, SourceType.MARKDOWN)
    if not evidence:
        await _forget_allowance(pg_pool, document_id)
    vault.embedder._max_input_tokens = 200
    vault.store.writes = 0
    await vault.migrate()
    assert vault.store.writes == 1, "control: the migration must have divided it"

    refusal, _, state = await _run(vault, vault.ingestion.recompute_pipeline, document_id)
    assert (refusal, state) == (None, COMPLETE)


@pytest.mark.parametrize("path", ["script", "migration"])
async def test_reindexed_passages_keep_the_configuration_they_were_made_under(vault, pg_pool, path):
    """The default changed after ingest, and the passages are still the earlier one's."""
    vault.config.adapter_defaults = {"markdown": {"dialect": "gfm"}}
    body = b"# Guide\n\n" + b"A sentence of the guide. " * 60
    document_id = await vault.ingest("a.md", body, SourceType.MARKDOWN)
    async with pg_pool.connection() as conn:
        await conn.execute(
            "UPDATE documents SET embedding_accounting = NULL, processing_coverage = NULL "
            "WHERE id = %s",
            (document_id,),
        )
    vault.config.adapter_defaults = {"markdown": {"dialect": "pandoc"}}
    vault.store.writes = 0
    if path == "migration":
        vault.embedder._max_input_tokens = 200
        await vault.migrate()
    else:
        await reindex_with_services(
            graph=vault.graph_store,
            store=vault.store,
            embedder=vault.embedder,
            configuration_for=vault.ingestion.passage_configuration,
            execute=True,
            batch_size=8,
        )
    assert vault.store.writes == 1, "control: the passages must have been rewritten"
    recompute = vault.ingestion.recompute_pipeline
    refusal = await _assert_refused_untouched(vault, recompute, document_id)
    _assert_unavailable(refusal, document_id, "embedding", "changed")
    vault.config.adapter_defaults = {"markdown": {"dialect": "gfm"}}
    refusal, _, state = await _run(vault, recompute, document_id)
    assert (refusal, state) == (None, COMPLETE)


# --- The read-only decision agrees with the reservation ---------------------


@pytest.mark.parametrize("backend", ["postgres", "stub"])
async def test_the_decision_is_the_reservation_without_the_debit(vault, graph_store, backend):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    package = await vault.store.read_abstraction_evidence(document_id)
    if backend == "stub":
        store = StubContentStore()
        store.bind_processing_store(graph_store)
        store._processing_delegate = None
    else:
        store = vault.store
    attempt = (await _document(vault, document_id)).processing_coverage.attempt
    identity = package.identity.processing_identity()
    limits = {"max_calls": 3, "max_input": 49152, "max_output": 4500}
    for _ in range(4):
        decided = await store.abstraction_admission(document_id, identity, 10, 10, **limits)
        assert decided == await store.abstraction_admission(
            document_id, identity, 10, 10, **limits
        ), "deciding must not spend"
        assert decided == await store.admit_abstraction(
            document_id, attempt, identity, 10, 10, **limits
        )
    assert decided == "limited"
    other = identity.model_copy(update={"adapter": "another"})
    assert await store.abstraction_admission(document_id, other, 10, 10, **limits) == (
        "scope_changed"
    )


# --- Both surfaces report the refusal the same way --------------------------


async def test_rest_and_mcp_return_the_same_refusal(minimal_config, graph_store, pg_pool, tmp_path):
    source = tmp_path / "a.md"
    source.write_bytes(TEXT)
    async with initialize_services_for_test(
        minimal_config,
        graph_store=graph_store,
        content_store=PostgresContentStore(pg_pool),
        embedding_provider=StubEmbeddingProvider(),
        abstraction_provider=StubAbstractionProvider(),
    ) as services:
        vault_id = minimal_config.vault.id
        document_id = (
            await services.ingestion_service.ingest(IngestRequest(source=str(source)))
        ).document.id
        await _spend_calls(pg_pool, document_id)
        _vaults[vault_id] = services
        app = create_app(config=minimal_config)
        app.state.vault_registry = {vault_id: services}
        path = f"/sage_vaults/{vault_id}/documents/{document_id}/reabstract"
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                rest = await client.post(path)
            reply = await build_partitioned_server("sage").call_tool(
                "recompute_abstract", {"vault_id": vault_id, "document_id": document_id}
            )
        finally:
            _vaults.pop(vault_id, None)
    mcp, body = json.loads(reply[0].text), rest.json()
    assert rest.status_code == 409
    assert body["code"] == mcp["error"] == "processing_allowance_unavailable"
    assert body["message"] == mcp["message"]
    detail = {"document_id": document_id, "allowance": "abstract", "reason": "spent"}
    assert body["detail"] == mcp["detail"] == detail

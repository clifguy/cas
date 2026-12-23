"""Continuing past a spent or changed processing allowance.

A caller that records why a document should be processed again opens one fresh
allowance for the same source bytes. Repeating a reason already given opens
nothing more, so a retry of the same request cannot spend twice.
"""

from __future__ import annotations

import json

import pytest
from httpx import ASGITransport, AsyncClient

from sage.adapters.content_store_postgres import PostgresContentStore
from sage.adapters.stubs import StubAbstractionProvider, StubContentStore, StubEmbeddingProvider
from sage.app import create_app
from sage.maintenance.reabstract_bulk import run_sweep
from sage.mcp_server import _vaults, build_partitioned_server
from sage.models.enums import SourceType
from sage.models.schemas import IngestRequest
from sage.services.selective_embedding import reindex_passages
from tests.sage.conftest import initialize_services_for_test
from tests.sage.test_processing_allowance import (
    COMPLETE,
    KEPT,
    TEXT,
    _assert_refused_untouched,
    _assert_unavailable,
    _document,
    _force,
    _forget_allowance,
    _ledgers,
    _run,
    _spend_calls,
)
from tests.sage.test_processing_allowance import shipped as _shipped
from tests.sage.test_processing_allowance import vault as _shared_vault

pytestmark = pytest.mark.asyncio

vault = _shared_vault
shipped = _shipped


def _because(operation, reason):
    async def call(document_id):
        await operation(document_id, reprocessing_decision=reason)

    return call


def _upgrade(vault, monkeypatch, version="99.0.0"):
    adapter = type(vault.ingestion.registered_adapters[SourceType.MARKDOWN])
    monkeypatch.setattr(adapter, "VERSION", version)


async def _embeddings_spent(pg_pool, document_id):
    """Mark the embedding ledger so that a replaced one can be told apart."""
    async with pg_pool.connection() as conn:
        await conn.execute(
            "UPDATE documents SET embedding_accounting = "
            "jsonb_set(embedding_accounting, '{tokens}', "
            "embedding_accounting->'max_tokens') WHERE id = %s",
            (document_id,),
        )


# --- One reason opens one allowance -----------------------------------------


@pytest.mark.parametrize("operation", ["reabstract", "recompute_pipeline"])
async def test_a_reason_opens_a_spent_abstract_allowance_once(vault, pg_pool, operation):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    method = getattr(vault.ingestion, operation)
    await _spend_calls(pg_pool, document_id)
    calls = vault.abstraction.calls

    refusal, _, state = await _run(vault, _because(method, "provider outage"), document_id)
    assert (refusal, state, vault.abstraction.calls) == (None, COMPLETE, calls + 1)
    abstract, _ = await _ledgers(pg_pool, document_id)
    assert abstract["calls"] == 1
    assert abstract["authorization"]["decision"] == "provider outage"
    assert abstract["authorization"]["previous_calls"] == 3
    assert abstract["authorization"]["at"]

    await _run(vault, _because(method, "provider outage"), document_id)
    assert (await _ledgers(pg_pool, document_id))[0]["calls"] == 2, "the reason opened another"

    await _spend_calls(pg_pool, document_id)
    calls = vault.abstraction.calls
    refusal, doc, _ = await _run(vault, _because(method, "provider outage"), document_id)
    assert vault.abstraction.calls == calls
    if operation == "reabstract":
        _assert_unavailable(refusal, document_id, "abstract", "spent")
    else:
        assert KEPT in doc.processing_coverage.abstraction_evidence.limitations

    refusal, _, state = await _run(vault, _because(method, "a second outage"), document_id)
    assert (refusal, state, vault.abstraction.calls) == (None, COMPLETE, calls + 1)

    # An earlier reason stays used after a later one.
    await _spend_calls(pg_pool, document_id)
    await _run(vault, _because(method, "provider outage"), document_id)
    assert vault.abstraction.calls == calls + 1


async def test_surrounding_space_does_not_make_another_reason(vault, pg_pool):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    await _run(vault, _because(vault.ingestion.reabstract, "outage"), document_id)
    await _spend_calls(pg_pool, document_id)
    refusal, _, _ = await _run(
        vault, _because(vault.ingestion.reabstract, " outage\n"), document_id
    )
    _assert_unavailable(refusal, document_id, "abstract", "spent")


async def test_an_adapter_upgrade_continues_with_a_reason(vault, pg_pool, monkeypatch):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    before = await _ledgers(pg_pool, document_id)
    await _spend_calls(pg_pool, document_id)
    _upgrade(vault, monkeypatch)
    recompute = vault.ingestion.recompute_pipeline
    refusal, doc, state = await _run(vault, _because(recompute, "adapter 99"), document_id)
    assert (refusal, state, doc.adapter_version) == (None, COMPLETE, "99.0.0")
    assert KEPT not in doc.processing_coverage.abstraction_evidence.limitations
    abstract, embedding = await _ledgers(pg_pool, document_id)
    assert embedding["authorization"]["previous_identity"] == before[1]["identity"]
    assert abstract["authorization"]["previous_identity"] == before[0]["identity"]
    assert embedding["identity"] != before[1]["identity"]

    # The scope it opened is the document's own now, and a further one is not.
    refusal, _, state = await _run(vault, recompute, document_id)
    assert (refusal, state) == (None, COMPLETE)
    _upgrade(vault, monkeypatch, "100.0.0")
    refusal = await _assert_refused_untouched(vault, _because(recompute, "adapter 99"), document_id)
    _assert_unavailable(refusal, document_id, "embedding", "changed")


async def test_changed_abstract_limits_continue_with_a_reason(vault):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    vault.config.abstraction.max_generation_calls = 2
    recompute = vault.ingestion.recompute_pipeline
    refusal = await _assert_refused_untouched(vault, recompute, document_id)
    _assert_unavailable(refusal, document_id, "abstract", "changed")
    assert "recompute_pipeline" in refusal.message
    refusal, _, state = await _run(vault, _because(recompute, "new limits"), document_id)
    assert (refusal, state) == (None, COMPLETE)
    refusal, _, state = await _run(vault, recompute, document_id)
    assert (refusal, state) == (None, COMPLETE)


async def test_reabstract_opens_only_the_abstract_allowance(vault, pg_pool, monkeypatch):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    await _embeddings_spent(pg_pool, document_id)
    _, embedding = await _ledgers(pg_pool, document_id)
    await _run(vault, _because(vault.ingestion.reabstract, "outage"), document_id)
    assert (await _ledgers(pg_pool, document_id))[1] == embedding

    _upgrade(vault, monkeypatch)
    refusal = await _assert_refused_untouched(
        vault, vault.ingestion.recompute_pipeline, document_id
    )
    _assert_unavailable(refusal, document_id, "embedding", "changed")


async def test_a_reason_is_given_once_for_the_document_not_for_each_operation(
    vault, pg_pool, monkeypatch
):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    await _run(vault, _because(vault.ingestion.reabstract, "outage"), document_id)
    await _spend_calls(pg_pool, document_id)
    await _embeddings_spent(pg_pool, document_id)
    ledgers = await _ledgers(pg_pool, document_id)
    recompute = vault.ingestion.recompute_pipeline
    _, doc, _ = await _run(vault, _because(recompute, "outage"), document_id)
    assert KEPT in doc.processing_coverage.abstraction_evidence.limitations
    assert await _ledgers(pg_pool, document_id) == ledgers, "one of the two was opened"

    _upgrade(vault, monkeypatch)
    refusal = await _assert_refused_untouched(vault, _because(recompute, "outage"), document_id)
    _assert_unavailable(refusal, document_id, "embedding", "changed")
    assert await _ledgers(pg_pool, document_id) == ledgers, "refused, yet something changed"
    refusal, _, state = await _run(vault, _because(recompute, "adapter 99"), document_id)
    assert (refusal, state) == (None, COMPLETE)


async def test_a_reason_is_not_used_up_when_a_fresh_allowance_would_not_do(vault, pg_pool):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    ledgers = await _ledgers(pg_pool, document_id)
    before = vault.config.abstraction.max_total_input_tokens
    vault.config.abstraction.max_total_input_tokens = 1
    call = _because(vault.ingestion.reabstract, "outage")
    refusal = await _assert_refused_untouched(vault, call, document_id)
    _assert_unavailable(refusal, document_id, "abstract", "spent")
    assert await _ledgers(pg_pool, document_id) == ledgers
    vault.config.abstraction.max_total_input_tokens = before
    await _spend_calls(pg_pool, document_id)
    refusal, _, state = await _run(vault, call, document_id)
    assert (refusal, state) == (None, COMPLETE)


async def test_a_document_older_than_the_allowance_accepts_a_reason(vault, pg_pool):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    await _forget_allowance(pg_pool, document_id)
    refusal, _, state = await _run(
        vault, _because(vault.ingestion.reabstract, "first record"), document_id
    )
    assert (refusal, state) == (None, COMPLETE)
    assert (await _ledgers(pg_pool, document_id))[0]["calls"] == 1


# --- What a reason does not cover -------------------------------------------


async def test_a_reason_does_not_accept_other_source_bytes(vault, pg_pool):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    ledgers = await _ledgers(pg_pool, document_id)
    (vault.root / "sources" / "a.md").write_bytes(b"# Guide\n\nOther body.\n")
    refusal = await _assert_refused_untouched(
        vault, _because(vault.ingestion.recompute_pipeline, "accept them"), document_id
    )
    _assert_unavailable(refusal, document_id, "embedding", "source_changed")
    assert "does not cover" in refusal.message
    assert await _ledgers(pg_pool, document_id) == ledgers


async def test_a_refusal_for_another_cause_opens_nothing(vault, pg_pool):
    async def unavailable():
        raise ConnectionError("embedder unavailable")

    vault.embedder.during_embed = unavailable
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    vault.embedder.during_embed = None
    ledgers = await _ledgers(pg_pool, document_id)
    refusal = await _assert_refused_untouched(
        vault, _because(vault.ingestion.reabstract, "outage"), document_id
    )
    assert refusal.code == "reabstract_requires_recompute"
    assert await _ledgers(pg_pool, document_id) == ledgers


async def test_the_refusal_names_the_way_to_continue(vault, pg_pool):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    await _spend_calls(pg_pool, document_id)
    refusal = await _assert_refused_untouched(vault, vault.ingestion.reabstract, document_id)
    assert "reprocessing_decision" in refusal.message


# --- A forced ingest under another config is itself the decision ------------


@pytest.mark.parametrize(
    "changed",
    [{"dialect": "gfm"}, {"discovery_facts": {"max_rows": 5}}],
    ids=["passages", "abstract-only"],
)
async def test_a_changed_config_continues_and_can_be_changed_back(vault, pg_pool, changed):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    for config in (changed, None, changed):
        await _spend_calls(pg_pool, document_id)
        refusal, doc, state = await _run(vault, _force(vault, config=config), document_id)
        assert (refusal, state, doc.adapter_config) == (None, COMPLETE, config)
        assert KEPT not in doc.processing_coverage.abstraction_evidence.limitations
        for ledger in await _ledgers(pg_pool, document_id):
            assert doc.source_content_hash in ledger["authorization"]["decision"]


async def test_the_same_config_opens_nothing(vault, pg_pool, monkeypatch):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    refusal, _, state = await _run(vault, _force(vault, config={"dialect": "gfm"}), document_id)
    assert (refusal, state) == (None, COMPLETE)
    await _spend_calls(pg_pool, document_id)
    _, doc, _ = await _run(vault, _force(vault, config={"dialect": "gfm"}), document_id)
    assert KEPT in doc.processing_coverage.abstraction_evidence.limitations
    _upgrade(vault, monkeypatch)
    refusal = await _assert_refused_untouched(
        vault, _force(vault, config={"dialect": "gfm"}), document_id
    )
    _assert_unavailable(refusal, document_id, "embedding", "changed")


@pytest.mark.parametrize("evidence", [True, False], ids=["with-evidence", "without-evidence"])
async def test_a_config_without_effect_is_no_decision_when_a_default_changed(
    vault, pg_pool, evidence
):
    """The vault's default changed, not the config the caller names."""
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    if not evidence:
        async with pg_pool.connection() as conn:
            await conn.execute(
                "UPDATE documents SET abstraction_state = NULL WHERE id = %s", (document_id,)
            )
    vault.config.adapter_defaults = {"markdown": {"dialect": "pandoc"}}
    ledgers = await _ledgers(pg_pool, document_id)
    refusal = await _assert_refused_untouched(
        vault, _force(vault, config={"discovery_facts": {}}), document_id
    )
    _assert_unavailable(refusal, document_id, "embedding", "changed")
    assert await _ledgers(pg_pool, document_id) == ledgers
    refusal, _, state = await _run(vault, _force(vault, config={"dialect": "gfm"}), document_id)
    assert (refusal, state) == (None, COMPLETE), "control: another effect does continue"


async def test_a_new_config_replaces_a_stored_one_that_no_longer_validates(vault):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    await vault.graph_store.update_document(document_id, {"adapter_config": {"dialect": "gone"}})
    refusal, doc, state = await _run(vault, _force(vault, config={"dialect": "gfm"}), document_id)
    assert (refusal, state, doc.adapter_config) == (None, COMPLETE, {"dialect": "gfm"})


async def test_a_config_with_the_same_effect_opens_nothing(vault, pg_pool):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    await _spend_calls(pg_pool, document_id)
    _, doc, _ = await _run(vault, _force(vault, config={"dialect": None}), document_id)
    assert KEPT in doc.processing_coverage.abstraction_evidence.limitations
    for ledger in await _ledgers(pg_pool, document_id):
        assert not ledger.get("authorization")


# --- Maintenance decisions name the allowances they cover --------------------


@pytest.mark.parametrize("work", ["reindex", "reproject"])
async def test_a_maintenance_decision_covers_what_its_work_replaces(vault, pg_pool, work):
    """Moving passages leaves the abstract alone; projecting again replaces its evidence."""
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    before, _ = await _ledgers(pg_pool, document_id)
    doc = await _document(vault, document_id)
    if work == "reindex":
        await reindex_passages(
            vault.store,
            vault.embedder,
            doc,
            await vault.store.get_all_chunks(document_id),
            configuration=await vault.ingestion.passage_configuration(doc),
            decision="operator",
        )
    else:
        projection = await vault.ingestion._reproject_from_source(document_id)
        await vault.ingestion._stage2_indexing(
            document_id, projection, reprocessing_decision="operator"
        )
    abstract, embedding = await _ledgers(pg_pool, document_id)
    assert embedding["authorization"]["decision"] == "operator"
    if work == "reindex":
        assert abstract == before
    else:
        assert abstract["authorization"]["decision"] == "operator"


# --- The bulk job gives its operator's reason --------------------------------


async def test_a_bulk_run_restores_every_document_after_an_outage(vault, pg_pool):
    names = ("a.md", "b.md", "c.md")
    ids = [
        await vault.ingest(name, f"# Guide {name}\n\nBody.\n".encode(), SourceType.MARKDOWN)
        for name in names
    ]
    healthy = vault.abstraction.generate_abstract

    async def down(*_args, **_kwargs):
        raise ConnectionError("provider unavailable")

    vault.abstraction.generate_abstract = down
    for document_id in ids:
        _, _, (status, _) = await _run(vault, vault.ingestion.reabstract, document_id)
        assert status == "failed"
        assert (await _ledgers(pg_pool, document_id))[0]["calls"] == 3
    vault.abstraction.generate_abstract = healthy

    async def sweep(reason):
        report = await run_sweep(
            graph_store=vault.graph_store,
            ingestion_service=vault.ingestion,
            vault_id="v",
            worklist=[await _document(vault, i) for i in ids],
            reason=reason,
            poll_interval=0.01,
        )
        return report.reabstracted_count, [e.outcome.value for e in report.entries]

    assert await sweep(None) == (0, ["dispatch_failed"] * 3)
    assert await sweep("outage over") == (3, ["success"] * 3)
    for document_id in ids:
        await _spend_calls(pg_pool, document_id)
    assert await sweep("outage over") == (0, ["dispatch_failed"] * 3)


# --- The stores agree, and open both allowances or neither ------------------


@pytest.mark.parametrize("backend", ["postgres", "stub"])
async def test_both_stores_open_the_same_allowances(vault, graph_store, backend):
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    package = await vault.store.read_abstraction_evidence(document_id)
    store = vault.store
    if backend == "stub":
        store = StubContentStore()
        store.bind_processing_store(graph_store)
        store._processing_delegate = None
    attempt = (await _document(vault, document_id)).processing_coverage.attempt
    identity = package.identity.processing_identity()
    other = identity.model_copy(update={"policy": "another-policy"})
    limits = {"max_calls": 3, "max_input": 49152, "max_output": 4500}

    async def admitted(scope):
        return (
            await store.abstraction_admission(document_id, scope, 10, 10, **limits),
            await store.embedding_scope_is_compatible(document_id, scope),
        )

    await store.authorize_reprocessing(document_id, attempt, "baseline")
    await store.admit_abstraction(document_id, attempt, identity, 10, 10, **limits)
    await store.admit_embedding(
        document_id, attempt, identity, "k", 1, max_inputs=4, max_tokens=100
    )
    assert await admitted(other) == ("scope_changed", False)
    assert await store.authorize_reprocessing(document_id, attempt, "baseline")
    assert await admitted(other) == ("scope_changed", False), "a repeat opened another"
    assert not await store.authorize_reprocessing(document_id, attempt + 1, "stale")
    assert await admitted(other) == ("scope_changed", False)
    assert await store.authorize_reprocessing(document_id, attempt, "embeddings", abstract=False)
    assert await admitted(other) == ("scope_changed", True)
    assert await store.authorize_reprocessing(document_id, None, "embeddings")
    assert await admitted(other) == ("scope_changed", True), "only the other one had recorded it"
    assert await store.authorize_reprocessing(document_id, None, "both")
    assert await admitted(other) == ("admitted", True)
    await store.admit_abstraction(document_id, attempt, identity, 10, 10, **limits)
    await store.admit_embedding(
        document_id, attempt, identity, "k", 1, max_inputs=4, max_tokens=100
    )
    assert await store.authorize_reprocessing(document_id, None, "baseline")
    assert await admitted(other) == ("scope_changed", False), "an earlier reason opened another"
    assert await store.authorize_reprocessing(document_id, None, "abstracts", embedding=False)
    assert await admitted(other) == ("admitted", False)
    for unusable in ("", "  ", "x" * 513):
        with pytest.raises(ValueError, match="reprocessing"):
            await store.authorize_reprocessing(document_id, attempt, unusable)
    # A reason only the embedding ledger recorded is still there once it is reserved.
    assert await store.authorize_reprocessing(document_id, None, "vectors", abstract=False)
    await store.admit_embedding(
        document_id, attempt, identity, "k", 1, max_inputs=4, max_tokens=100
    )
    assert await store.authorize_reprocessing(document_id, None, "vectors")
    assert (await admitted(other))[1] is False, "the reservation dropped the reason"
    assert not await store.authorize_reprocessing("deadbeef_gone", None, "absent")


async def test_an_opened_allowance_survives_a_failed_admission(vault, pg_pool, monkeypatch):
    """The document's write fails after the reason is recorded; a retry still continues."""
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    _upgrade(vault, monkeypatch)
    update = vault.ingestion._store.update_document

    async def lost(*_args, **_kwargs):
        raise ConnectionError("connection lost")

    monkeypatch.setattr(vault.ingestion._store, "update_document", lost)
    call = _because(vault.ingestion.recompute_pipeline, "adapter 99")
    before = await _document(vault, document_id)
    with pytest.raises(ConnectionError):
        await call(document_id)
    assert await _document(vault, document_id) == before
    assert document_id not in vault.ingestion._inflight
    monkeypatch.setattr(vault.ingestion._store, "update_document", update)
    refusal, _, state = await _run(vault, call, document_id)
    assert (refusal, state) == (None, COMPLETE)
    assert (await _ledgers(pg_pool, document_id))[0]["calls"] == 1


async def test_a_ledger_holding_only_a_decision_names_no_identity(vault, pg_pool):
    """Earlier releases read ``identity`` from every abstract ledger they find."""
    document_id = await vault.ingest("a.md", TEXT, SourceType.MARKDOWN)
    assert await vault.store.authorize_reprocessing(document_id, None, "operator")
    abstract, _ = await _ledgers(pg_pool, document_id)
    assert abstract["identity"] is None


# --- Both surfaces ----------------------------------------------------------


async def test_rest_and_mcp_take_the_same_reason(minimal_config, graph_store, pg_pool, tmp_path):
    source = tmp_path / "a.md"
    source.write_bytes(TEXT)
    async with initialize_services_for_test(
        minimal_config,
        graph_store=graph_store,
        content_store=PostgresContentStore(pg_pool),
        embedding_provider=StubEmbeddingProvider(),
        abstraction_provider=StubAbstractionProvider(),
    ) as services:
        vault_id, seen = minimal_config.vault.id, []
        document_id = (
            await services.ingestion_service.ingest(IngestRequest(source=str(source)))
        ).document.id
        for name in ("reabstract", "recompute_pipeline"):

            async def observe(document_id, *, reprocessing_decision=None, name=name):
                seen.append((name, document_id, reprocessing_decision))
                return {
                    "status": f"{name}_started",
                    "document_id": document_id,
                    "dispatched_at": "2026-01-01T00:00:00+00:00",
                }

            setattr(services.ingestion_service, name, observe)
        _vaults[vault_id] = services
        app = create_app(config=minimal_config)
        app.state.vault_registry = {vault_id: services}
        server = build_partitioned_server("sage")
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                for service, route, tool in (
                    ("reabstract", "reabstract", "recompute_abstract"),
                    ("recompute_pipeline", "recompute-pipeline", "recompute_pipeline"),
                ):
                    path = f"/sage_vaults/{vault_id}/documents/{document_id}/{route}"
                    target = {"vault_id": vault_id, "document_id": document_id}

                    async def both(body, arguments, path=path, tool=tool, target=target):
                        rest = await client.post(path, **body)
                        reply = await server.call_tool(tool, {**target, **arguments})
                        return rest, json.loads(reply[0].text)

                    seen.clear()
                    for body, arguments, expected in (
                        ({}, {}, None),
                        ({"json": {}}, {"reprocessing_decision": None}, None),
                        (
                            {"json": {"reprocessing_decision": " outage "}},
                            {"reprocessing_decision": " outage "},
                            "outage",
                        ),
                    ):
                        rest, mcp = await both(body, arguments)
                        assert rest.status_code == 200, rest.text
                        assert "error" not in mcp, mcp
                        assert seen == [(service, document_id, expected)] * 2
                        seen.clear()
                    for unusable in ("  ", "x" * 513, "a\x00b"):
                        value = {"reprocessing_decision": unusable}
                        rest, mcp = await both({"json": value}, value)
                        assert rest.status_code in (400, 422)
                        assert rest.json()["code"] == mcp["error"]
                        assert seen == []
        finally:
            _vaults.pop(vault_id, None)

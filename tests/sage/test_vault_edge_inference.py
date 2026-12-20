"""Vault-local inference and staging behavior (CAS-ADR-063)."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from psycopg import sql

from sage.adapters.interfaces import EdgeTypeNotDefined, EdgeTypeNotWritable
from sage.api.errors import SAGEError, VaultConfigValidationError
from sage.mcp_server import _vaults
from sage.models.edge_registry import EdgeTypeRegistry
from sage.models.schemas import Document, StagingEdge
from sage.services.batch_inference import InferenceItem, plan_batch_edges, resolve_and_execute
from sage.services.filename_parser import ParsedMetadata
from sage.services.identifier_mention_inference import infer_identifier_mentions_for_document
from sage.vault_management import plan_auxiliary_definitions
from tests.sage.test_auxiliary_type_config import declaration, set_entries
from tests.sage.test_auxiliary_type_config import provision_client as provision_client
from tests.sage.test_vault_config_postgres import VAULT
from tests.sage.test_vault_config_postgres import config as config
from tests.sage.test_vault_config_postgres import connection as connection

SOURCE = "11223344_workflow"
TARGET = "55667788_content"
PATTERN = {"regex": r"\bPV\d+\b", "target_tags": ["{id}"], "target_doc_type": "design_spec"}


def _assignment(name, tier, method=None, **settings):
    assignment = {"edge_type": name, "tier": tier}
    if method:
        assignment["inference_rules"] = [{"method": method, **settings}]
    return assignment


def _inference(*assignments):
    return {"tier_assignments": list(assignments)}


async def _seed():
    services = _vaults[VAULT]
    now = datetime.now(timezone.utc)
    for doc_id, doc_type in ((SOURCE, "checklist"), (TARGET, "design_spec")):
        await services.graph_store.insert_document(
            Document(
                id=doc_id,
                title=doc_id,
                doc_type=doc_type,
                lifecycle_status="active",
                tags=["PV06"],
                created_at=now,
                updated_at=now,
                source_type="markdown",
                source_path=f"{doc_id}.md",
                source_content_hash="sha256:" + "0" * 64,
                adapter_version="1.0.0",
                created_by="fixture",
                last_modified_by="fixture",
                version_label="v1" if doc_id == TARGET else None,
            )
        )
    return services


def _source_item():
    return InferenceItem(
        "checklist.md",
        False,
        ParsedMetadata(title="Checklist", doc_type="checklist", codes=["PV06"]),
    )


async def _plan(services, *assignments, scan=None):
    config = services.config.model_copy(update={"edge_inference": _inference(*assignments)})
    return await plan_batch_edges(
        scan_items=[_source_item()] if scan is None else scan,
        vault_services=SimpleNamespace(
            config=config,
            graph_store=services.graph_store,
            graph_ops_service=services.graph_ops_service,
        ),
    )


async def _execute(services, plan):
    return await resolve_and_execute(
        plan,
        {"checklist.md": SOURCE},
        services.graph_store,
        services.graph_ops_service,
        services.lifecycle_service,
        services.lock_manager,
    )


async def _mention(services, *assignments, source_id=SOURCE):
    return await infer_identifier_mentions_for_document(
        source_doc_id=source_id,
        body_text="See PV06",
        edge_inference_config=_inference(*assignments),
        graph_store=services.graph_store,
        graph_ops_service=services.graph_ops_service,
        resolution_states=frozenset({"active"}),
    )


async def _rows(services):
    store = services.graph_store
    return await store.get_edges_by_source(SOURCE), await store.list_staging_edges()


async def _candidate(services, name):
    candidate, created = await services.graph_store.insert_staging_edge(
        StagingEdge(
            id=str(uuid4()),
            source_id=SOURCE,
            target_id=TARGET,
            edge_type=name,
            inference_evidence="[filename_code_match] PV06",
            confidence_tier=2,
            created_at=datetime.now(timezone.utc),
        )
    )
    assert created
    return candidate


def _skip(result, name, reason):
    assert any(w.edge_type == name and w.reason == reason for w in result.warnings), result


async def test_version_chain_is_unchanged_by_a_supersedes_tier_assignment(provision_client):
    async with provision_client():
        services = await _seed()
        arrival = InferenceItem(
            "v2.md", False, ParsedMetadata(title=TARGET, doc_type="design_spec", version="v2")
        )
        before = await _plan(services, scan=[arrival])
        after = await _plan(services, _assignment("supersedes", 3, "version_chain"), scan=[arrival])
        assert after.edges == before.edges
        (edge,) = after.edges
        assert (edge.edge_type, edge.tier, edge.source_ref, edge.target_ref) == (
            "supersedes",
            1,
            "v2.md",
            TARGET,
        )


async def test_covers_rule_stages_covers_at_tier_two_where_covers_is_writable(provision_client):
    async with provision_client() as client:
        await set_entries(client, declaration("covers", "transitive_both"))
        services = await _seed()
        result = await _execute(services, await _plan(services))
        assert result.edges_staged == {"covers": 1}
        edges, candidates = await _rows(services)
        assert not edges
        assert [(x.edge_type, x.source_id, x.target_id, x.confidence_tier) for x in candidates] == [
            ("covers", SOURCE, TARGET, 2)
        ]


async def test_identifier_mention_writes_references_at_tier_one(provision_client):
    async with provision_client():
        services = await _seed()
        result = await _mention(
            services, _assignment("references", 1, "identifier_mention", patterns=[PATTERN])
        )
        assert result.edges_created == 1
        edges, candidates = await _rows(services)
        assert not candidates
        assert [
            (e.edge_type, e.source_valid_from_version, e.target_valid_from_version) for e in edges
        ] == [("references", SOURCE, TARGET)]


async def test_confirming_a_candidate_of_a_retired_type_is_refused_and_keeps_it(provision_client):
    async with provision_client() as client:
        await set_entries(client, declaration())
        services = await _seed()
        candidate = await _candidate(services, "custom")
        await set_entries(client, declaration(writable=False))
        services = _vaults[VAULT]
        with pytest.raises(SAGEError) as refusal:
            await services.staging_edges_service.confirm_staging_edge(candidate.id)
        assert refusal.value.code == "retired_edge_type"
        assert await _rows(services) == ([], [candidate])
        assert (await services.staging_edges_service.dismiss_staging_edge(candidate.id)).dismissed
        assert await _rows(services) == ([], [])


async def test_staged_supersedes_confirmation_leaves_chain_and_lifecycle_untouched(
    provision_client,
):
    async with provision_client():
        services = await _seed()
        candidate = await _candidate(services, "supersedes")
        store = services.graph_store
        before = await store.get_document(TARGET)
        with pytest.raises(SAGEError) as refusal:
            await services.staging_edges_service.confirm_staging_edge(candidate.id)
        assert refusal.value.code == "invalid_parameter"
        assert await _rows(services) == ([], [candidate])
        assert await store.get_document(TARGET) == before
        assert before.lifecycle_status == "active"
        assert await store.get_supersedes_lineage(SOURCE) == [SOURCE]


async def test_database_refusal_is_a_per_edge_warning_and_the_rest_proceeds(
    provision_client, connection
):
    async with provision_client() as client:
        await set_entries(client, declaration("covers"))
        services = await _seed()
        another = "11223344_another"
        document = await services.graph_store.get_document(TARGET)
        await services.graph_store.insert_document(
            document.model_copy(update={"id": another, "source_path": f"{another}.md"})
        )
        plan = await _plan(services)
        assert len(plan.edges) == 2
        # Make PostgreSQL refuse just one of the planned inserts, after planning.
        await connection.execute(
            sql.SQL("ALTER TABLE {} ADD CHECK (target_id <> {})").format(
                sql.Identifier(VAULT, "staging_edges"), sql.Literal(TARGET)
            )
        )
        result = await _execute(services, plan)
        assert result.edges_dropped == 1
        assert result.edges_staged == {"covers": 1}
        assert [(w.source, w.target, w.edge_type) for w in result.warnings] == [
            (SOURCE, TARGET, "covers")
        ]
        assert result.warnings[0].reason == "edge_creation_failed"
        assert [item.target_id for item in (await _rows(services))[1]] == [another]


@pytest.mark.parametrize("retired", [False, True], ids=["undefined", "retired"])
async def test_covers_rule_does_not_run_without_a_writable_covers_definition(
    provision_client, retired
):
    async with provision_client() as client:
        if retired:
            await set_entries(client, declaration("covers", writable=False))
        services = await _seed()
        plan = await _plan(services)
        result = await _execute(services, plan)
        assert not plan.edges
        assert not result.warnings
        assert await _rows(services) == ([], [])


async def test_configured_filename_rule_under_covers_replaces_the_built_in_rule(provision_client):
    async with provision_client() as client:
        await set_entries(
            client,
            declaration("covers"),
            edge_inference=_inference(_assignment("covers", 1, "filename_code_match")),
        )
        services = await _seed()
        result = await _execute(
            services, await _plan(services, *services.config.edge_inference["tier_assignments"])
        )
        assert result.edges_created == {"covers": 1}
        edges, candidates = await _rows(services)
        assert [edge.edge_type for edge in edges] == ["covers"]
        assert not candidates


@pytest.mark.parametrize("tier", [1, 2, 3])
@pytest.mark.parametrize("method", ["filename_code_match", "identifier_mention"])
async def test_configured_rule_emits_its_type_at_its_tier(provision_client, method, tier):
    async with provision_client() as client:
        await set_entries(client, declaration("covers"), declaration())
        services = await _seed()
        options = {"patterns": [PATTERN]} if method == "identifier_mention" else {}
        assignment = _assignment("custom", tier, method, **options)
        if method == "filename_code_match":
            await _execute(services, await _plan(services, assignment))
        else:
            await _mention(services, assignment)
        edges, candidates = await _rows(services)
        assert [(e.edge_type, e.target_id) for e in edges] == (
            [("custom", TARGET)] if tier == 1 else []
        )
        names = [(e.edge_type, e.target_id) for e in candidates if e.edge_type != "covers"]
        assert names == ([("custom", TARGET)] if tier == 2 else [])


@pytest.mark.parametrize(
    "policy", ["none", "transitive_source", "transitive_target", "transitive_both"]
)
async def test_tier_one_inferred_edge_carries_its_policy_and_endpoint_anchors(
    provision_client, policy
):
    async with provision_client() as client:
        await set_entries(client, declaration(policy=policy))
        services = await _seed()
        await _execute(
            services, await _plan(services, _assignment("custom", 1, "filename_code_match"))
        )
        edges, candidates = await _rows(services)
        (edge,) = edges
        assert not candidates
        assert edge.resolution_policy.value == policy
        assert edge.source_valid_from_version == (
            SOURCE if policy.endswith(("source", "both")) else None
        )
        assert edge.target_valid_from_version == (
            TARGET if policy.endswith(("target", "both")) else None
        )


async def test_rule_under_an_undefined_type_is_skipped_with_a_warning(provision_client, connection):
    async with provision_client() as client:
        await set_entries(client, declaration())
        services = await _seed()
        await connection.execute(
            sql.SQL("DELETE FROM {} WHERE name = 'custom'").format(
                sql.Identifier(VAULT, "edge_type_definitions")
            )
        )
        result = await _execute(
            services, await _plan(services, _assignment("custom", 1, "filename_code_match"))
        )
        _skip(result, "custom", "undeclared_edge_type")
        assert await _rows(services) == ([], [])


async def test_rule_under_a_retired_type_is_accepted_at_config_write_and_skipped_with_a_warning(
    provision_client,
):
    async with provision_client() as client:
        assignment = _assignment("custom", 2, "filename_code_match")
        await set_entries(client, declaration(writable=False))
        # A base-schema built-in name drives the config-write assertion before
        # the open-string rule schema is installed.
        await set_entries(
            client,
            declaration("covers", writable=False),
            declaration(writable=False),
            edge_inference=_inference(_assignment("covers", 2, "filename_code_match")),
        )
        services = await _seed()
        plan = await _plan(
            services, assignment, *services.config.edge_inference["tier_assignments"]
        )
        assert not plan.edges
        result = await _execute(services, plan)
        _skip(result, "custom", "retired_edge_type")
        _skip(result, "covers", "retired_edge_type")
        assert await _rows(services) == ([], [])


@pytest.mark.parametrize(
    ("name", "method", "reason"),
    [
        ("supersedes", "filename_code_match", "incompatible_inference_edge_type"),
        ("retracts", "filename_code_match", "incompatible_inference_edge_type"),
        ("merged_from", "filename_code_match", "incompatible_inference_edge_type"),
        ("sync_target", "filename_code_match", "incompatible_inference_edge_type"),
        ("references", "version_chain", "incompatible_inference_edge_type"),
    ],
)
async def test_rule_under_a_lineage_or_reserved_type_is_skipped_with_a_warning(
    provision_client, name, method, reason
):
    async with provision_client():
        services = await _seed()
        result = await _execute(services, await _plan(services, _assignment(name, 1, method)))
        _skip(result, name, reason)
        assert await _rows(services) == ([], [])


async def test_rule_with_unimplemented_selector_is_skipped_whole(provision_client):
    async with provision_client() as client:
        await set_entries(client, declaration("covers"))
        services = await _seed()
        assert (await _plan(services)).edges
        result = await _execute(
            services,
            await _plan(
                services,
                _assignment("covers", 2, "filename_code_match", pattern="will never match"),
            ),
        )
        _skip(result, "covers", "unsupported_inference_selector")
        edges, staged = await _rows(services)
        assert not edges
        assert [(e.edge_type, e.source_id, e.target_id, e.confidence_tier) for e in staged] == [
            ("covers", SOURCE, TARGET, 2)
        ]


async def test_identifier_mention_rule_follows_its_assignment_tier(provision_client):
    async with provision_client():
        services = await _seed()
        await _mention(
            services, _assignment("references", 2, "identifier_mention", patterns=[PATTERN])
        )
        edges, staged = await _rows(services)
        assert not edges
        assert [(e.edge_type, e.target_id) for e in staged] == [("references", TARGET)]


async def test_declaring_a_type_produces_no_edges(provision_client):
    async with provision_client() as client:
        await _seed()
        await set_entries(client, declaration())
        services = _vaults[VAULT]
        assert await _rows(services) == ([], [])


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("missing", "undeclared_edge_type"),
        ("retracts", "incompatible_inference_edge_type"),
        ("references", None),
    ],
)
async def test_config_validation_and_planner_agree_on_usable(minimal_config, name, reason):
    inference = _inference(_assignment(name, 1, "identifier_mention", patterns=[PATTERN]))
    config = minimal_config.model_copy(update={"edge_inference": inference})
    registry = EdgeTypeRegistry.default()
    if name == "missing":
        with pytest.raises(VaultConfigValidationError) as refusal:
            plan_auxiliary_definitions(config, registry.entries(), replace=False)
        assert "undefined edge type 'missing'" in refusal.value.detail["errors"][0]
    else:
        validated_registry, _, _ = plan_auxiliary_definitions(
            config, registry.entries(), replace=False
        )
        assert validated_registry.definition_for(name) is not None
    from sage.adapters.stubs import StubGraphStore
    from sage.services.graph_ops import GraphOpsService

    store = StubGraphStore()
    ops = GraphOpsService(store, config, registry)
    result = await infer_identifier_mentions_for_document(
        source_doc_id=SOURCE,
        body_text="No matches",
        edge_inference_config=inference,
        graph_store=store,
        graph_ops_service=ops,
        resolution_states=frozenset({"active"}),
    )
    if reason:
        _skip(result, name, reason)
    else:
        assert not result.warnings


async def test_replayed_ingest_adds_no_second_candidate_or_edge(provision_client):
    async with provision_client() as client:
        await set_entries(client, declaration("covers"))
        services = await _seed()
        plan = await _plan(services)
        assert (await _execute(services, plan)).edges_staged == {"covers": 1}
        assert (await _execute(services, plan)).edges_staged == {}
        assignment = _assignment("references", 1, "identifier_mention", patterns=[PATTERN])
        assert (await _mention(services, assignment)).edges_created == 1
        assert (await _mention(services, assignment)).edges_created == 0
        edges, candidates = await _rows(services)
        assert len(edges) == len(candidates) == 1


async def test_backfill_and_ingest_write_the_same_identifier_mention_edges(
    provision_client, monkeypatch
):
    from scripts.backfill_references_mentions import _process_document

    async with provision_client() as client:
        await set_entries(client, declaration(policy="transitive_target"))
        services = await _seed()
        assignment = _assignment("custom", 1, "identifier_mention", patterns=[PATTERN])
        mention_result = await _mention(services, assignment)

        async def chunks(_document_id):
            return [SimpleNamespace(content="See PV06", section_index=0, chunk_index=0)]

        monkeypatch.setattr(services.content_store, "get_all_chunks", chunks)
        assert mention_result.edges_created == 1
        (ingested,) = (await _rows(services))[0]
        await services.graph_store.delete_edge(ingested.id)
        assert (await _rows(services))[0] == []
        doc = await services.graph_store.get_document(SOURCE)
        await _process_document(
            services,
            doc,
            edge_inference_cfg=_inference(assignment),
            resolution_states=frozenset({"active"}),
            cache={},
            execute=True,
        )
        (backfilled,) = (await _rows(services))[0]
        assert backfilled.id != ingested.id
        assert backfilled.edge_type == "custom"
        assert backfilled.model_dump(exclude={"id", "created_at"}) == ingested.model_dump(
            exclude={"id", "created_at"}
        )


async def test_inference_follows_definitions_after_a_restart(provision_client, connection):
    from sage.mcp_init import build_vault_for_registry, close_vault_services

    async with provision_client() as client:
        await set_entries(client, declaration("covers"))
        services = await _seed()
        assignment = _assignment("covers", 2, "filename_code_match")
        assert (await _plan(services, assignment)).edges
        await connection.execute(
            sql.SQL("UPDATE {} SET writable=false WHERE name = 'covers'").format(
                sql.Identifier(VAULT, "edge_type_definitions")
            )
        )
        rebuilt = await build_vault_for_registry(_vaults, VAULT, services.config)
        try:
            plan = await _plan(rebuilt, assignment)
            assert not plan.edges
            result = await _execute(rebuilt, plan)
            _skip(result, "covers", "retired_edge_type")
            assert await _rows(rebuilt) == ([], [])
        finally:
            await close_vault_services(rebuilt)


@pytest.mark.parametrize("tier", [True, False, 1.0, 2.0, "2", 0, 4, None])
async def test_tier_must_be_the_integer_one_two_or_three(minimal_config, tier):
    from sage.adapters.stubs import StubGraphStore
    from sage.services.graph_ops import GraphOpsService

    store = StubGraphStore()
    store.query_documents = AsyncMock(return_value=([], 0))
    ops = GraphOpsService(store, minimal_config, EdgeTypeRegistry.default())
    services = SimpleNamespace(config=minimal_config, graph_store=store, graph_ops_service=ops)
    result = await _mention(
        services, _assignment("references", tier, "identifier_mention", patterns=[PATTERN])
    )
    _skip(result, "references", "invalid_inference_tier")
    store.query_documents.assert_not_awaited()
    await _mention(services, _assignment("references", 1, "identifier_mention", patterns=[PATTERN]))
    store.query_documents.assert_awaited_once()


async def test_conflicting_assignments_withhold_only_that_type(provision_client):
    async with provision_client() as client:
        await set_entries(client, declaration("covers"), declaration())
        services = await _seed()
        plan = await _plan(
            services,
            _assignment("covers", 1, "filename_code_match"),
            _assignment("covers", 2, "identifier_mention", patterns=[PATTERN]),
            _assignment("custom", 2, "filename_code_match"),
        )
        result = await _execute(services, plan)
        _skip(result, "covers", "conflicting_inference_tiers")
        assert result.edges_staged == {"custom": 1}
        edges, candidates = await _rows(services)
        assert not edges
        assert [e.edge_type for e in candidates] == ["custom"]


async def test_identifier_rules_share_a_regex_without_sharing_different_selectors(
    provision_client,
):
    async with provision_client() as client:
        assignment = _assignment("custom", 1, "identifier_mention", patterns=[PATTERN])
        await set_entries(
            client,
            declaration(),
            declaration("custom_staged"),
            edge_inference=_inference(assignment),
        )
        services = await _seed()
        other_target = "99887766_content"
        doc = await services.graph_store.get_document(TARGET)
        await services.graph_store.insert_document(
            doc.model_copy(
                update={
                    "id": other_target,
                    "source_path": f"{other_target}.md",
                    "tags": ["other:PV06"],
                }
            )
        )
        other_pattern = {**PATTERN, "target_tags": ["other:{id}"]}
        result = await _mention(
            services,
            *services.config.edge_inference["tier_assignments"],
            _assignment("custom_staged", 2, "identifier_mention", patterns=[other_pattern]),
            _assignment("references", 1, "identifier_mention", patterns=[PATTERN]),
        )
        assert (result.edges_created, result.edges_staged) == (2, 1)
        edges, candidates = await _rows(services)
        assert {(e.edge_type, e.target_id) for e in edges} == {
            ("custom", TARGET),
            ("references", TARGET),
        }
        assert [(e.edge_type, e.target_id) for e in candidates] == [("custom_staged", other_target)]


async def test_confirming_a_retired_candidate_with_an_existing_edge_keeps_it(
    provision_client,
):
    from sage.models.schemas import LinkRequest

    async with provision_client() as client:
        await set_entries(client, declaration())
        services = await _seed()
        await services.graph_ops_service._create_edge(
            LinkRequest(source_id=SOURCE, target_id=TARGET, edge_type="custom")
        )
        candidate = await _candidate(services, "custom")
        await set_entries(client, declaration(writable=False))
        services = _vaults[VAULT]
        with pytest.raises(SAGEError) as refusal:
            await services.staging_edges_service.confirm_staging_edge(candidate.id)
        assert refusal.value.code == "retired_edge_type"
        edges, candidates = await _rows(services)
        assert len(edges) == 1
        assert candidates == [candidate]


async def test_confirming_an_undeclared_custom_candidate_is_typed_and_keeps_it(
    provision_client,
):
    from sage.services.graph_ops import GraphOpsService
    from sage.services.staging_edges import StagingEdgesService

    async with provision_client() as client:
        old_registry = _vaults[VAULT].graph_ops_service._edge_type_registry
        await set_entries(client, declaration())
        services = await _seed()
        candidate = await _candidate(services, "custom")
        # A prior configuration can read a candidate written by a newer
        # service bundle sharing the vault database.
        stale_graph_ops = GraphOpsService(services.graph_store, services.config, old_registry)
        stale = StagingEdgesService(services.graph_store, services.config, stale_graph_ops)
        with pytest.raises(SAGEError) as refusal:
            await stale.confirm_staging_edge(candidate.id)
        assert refusal.value.code == "undeclared_edge_type"
        assert await _rows(services) == ([], [candidate])
        assert (await stale.dismiss_staging_edge(candidate.id)).dismissed


@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("tier", [1, 2])
@pytest.mark.parametrize("infer_edges", [False, True])
async def test_mention_rules_run_whatever_the_batch_switch_says(
    provision_client, tmp_path, transport, tier, infer_edges
):
    import json

    from tests.sage.test_auxiliary_type_config import call_tool
    from tests.sage.test_batch_ingest_endpoint import _md_part, _parse_sse_events

    async with provision_client() as client:
        await set_entries(
            client,
            declaration(),
            declaration("covers"),
            edge_inference=_inference(
                _assignment("depends_on", tier, "identifier_mention", patterns=[PATTERN]),
                _assignment("custom", 1, "filename_code_match"),
            ),
        )
        services = await _seed()
        body = b"# Imported note\n\nSee PV06."
        metadata = {
            "source_type": "markdown",
            "parsed_metadata": {"codes": ["PV06"], "doc_type": "note"},
        }
        if transport == "rest":
            response = await client.post(
                f"/sage_vaults/{VAULT}/documents:batch",
                files=[_md_part("imported.md", body)],
                data={"metadata": json.dumps({"infer_edges": infer_edges, "files": [metadata]})},
            )
            assert response.status_code == 200, response.text
            summary = _parse_sse_events(response.text)[-1]
        else:
            file = tmp_path / "imported.md"
            file.write_bytes(body)
            summary = await call_tool(
                "bulk_ingest_document",
                vault_id=VAULT,
                files=[{"file_path": str(file), **metadata}],
                infer_edges=infer_edges,
            )
        assert summary["error_count"] == 0, summary
        assert summary["edges_created"] == ({"custom": 1} if infer_edges else {})
        assert summary["edges_staged"] == ({"covers": 1} if infer_edges else {})
        store = services.graph_store
        edges = await store.get_edges_by_target(TARGET)
        candidates = await store.list_staging_edges()
        assert [(e.edge_type, e.target_id) for e in edges] == (
            [("depends_on", TARGET)] if tier == 1 else []
        )
        assert [(e.edge_type, e.target_id) for e in candidates if e.edge_type == "depends_on"] == (
            [("depends_on", TARGET)] if tier == 2 else []
        )
        batch_edges = await store.get_edges_by_source(SOURCE)
        assert [edge.edge_type for edge in batch_edges] == (["custom"] if infer_edges else [])
        assert [edge.edge_type for edge in candidates if edge.source_id == SOURCE] == (
            ["covers"] if infer_edges else []
        )


@pytest.mark.parametrize("tier", [1, 2])
async def test_reconcile_reports_only_new_writes(provision_client, monkeypatch, tier):
    from scripts import backfill_references_mentions as backfill

    async with provision_client():
        services = await _seed()
        doc = await services.graph_store.get_document(SOURCE)
        config = _inference(
            _assignment("references", tier, "identifier_mention", patterns=[PATTERN])
        )

        async def chunks(_document_id):
            return [SimpleNamespace(content="See PV06", section_index=0, chunk_index=0)]

        monkeypatch.setattr(services.content_store, "get_all_chunks", chunks)
        options = dict(
            edge_inference_cfg=config,
            resolution_states=frozenset({"active"}),
            cache={},
            reconcile=True,
        )
        preview = await backfill._process_document(services, doc, execute=False, **options)
        assert preview.targets_created == [TARGET]
        assert await _rows(services) == ([], [])
        with monkeypatch.context() as refusal:
            refusal.setattr(
                backfill, "write_identifier_mention", AsyncMock(side_effect=RuntimeError("refused"))
            )
            failed = await backfill._process_document(services, doc, execute=True, **options)
            assert failed.targets_created == []
            assert await _rows(services) == ([], [])
        written = await backfill._process_document(services, doc, execute=True, **options)
        assert written.targets_created == [TARGET]
        replayed = await backfill._process_document(services, doc, execute=True, **options)
        assert replayed.targets_created == []
        stored, staged = await _rows(services)
        assert (len(stored), len(staged)) == ((1, 0) if tier == 1 else (0, 1))


@pytest.fixture
def backfill_run(minimal_config, tmp_path, monkeypatch):
    from sage.models.enums import RationaleKind
    from sage.services.identifier_mention_inference import PlannedIdentifierMention
    from scripts import backfill_references_mentions as backfill

    doc = SimpleNamespace(id=SOURCE, title="Source", doc_type="note")
    stale = SimpleNamespace(
        id="old", target_id="X", rationale_kind=RationaleKind.REFERENCES_MENTION
    )
    graph = SimpleNamespace(
        query_documents=AsyncMock(return_value=([doc], 1)),
        close=AsyncMock(),
        delete_edge=AsyncMock(),
        get_edges_by_source=AsyncMock(return_value=[stale]),
    )
    services = SimpleNamespace(
        graph_store=graph,
        content_store=SimpleNamespace(get_all_chunks=AsyncMock(return_value=[])),
        graph_ops_service=SimpleNamespace(_edge_type_registry=None),
    )
    monkeypatch.setattr(backfill, "_load_vault_config", AsyncMock(return_value=minimal_config))
    monkeypatch.setattr(backfill, "initialize_services", AsyncMock(return_value=services))

    async def run(outcomes, *, execute=True, reconcile=False, targets=("A", "B")):
        plans = [
            PlannedIdentifierMention(SOURCE, target, target, "mention", "references", 1)
            for target in targets
        ]
        monkeypatch.setattr(
            backfill, "plan_identifier_mention_edges", AsyncMock(return_value=plans)
        )
        monkeypatch.setattr(
            backfill, "plan_reference_repair_targets", AsyncMock(return_value=plans)
        )
        writer = AsyncMock(side_effect=outcomes)
        monkeypatch.setattr(backfill, "write_identifier_mention", writer)
        audit = tmp_path / "audit.json"
        args = SimpleNamespace(
            vault=minimal_config.vault.id,
            doc_type=None,
            limit=None,
            execute=execute,
            reconcile=reconcile,
            audit=str(audit),
        )
        status = await backfill.run(args)
        graph.close.assert_awaited_once_with()
        report = json.loads(audit.read_text())
        return status, report["summary"], report["documents"][0], writer, graph

    return run


@pytest.mark.parametrize(
    ("error", "reason", "detail"),
    [
        (RuntimeError("refused"), "edge_creation_failed", "refused"),
        (
            EdgeTypeNotWritable("references"),
            "retired_edge_type",
            "Edge type 'references' is retired",
        ),
        (
            EdgeTypeNotDefined("references"),
            "undeclared_edge_type",
            "Vault does not define edge type 'references'",
        ),
    ],
)
async def test_backfill_counts_failed_writes_and_exits_nonzero(
    backfill_run, capsys, error, reason, detail
):
    status, summary, doc, writer, _ = await backfill_run([True, error])
    assert status == 1
    assert writer.await_count == 2
    assert summary["edges_planned_total"] == 2
    assert summary["edges_created_total"] == summary["edges_failed_total"] == 1
    assert doc["targets_created"] == ["A"]
    assert doc["targets_failed"] == [
        dict(target="B", edge_type="references", reason=reason, detail=detail)
    ]
    assert capsys.readouterr().err.splitlines() == [
        "[backfill] FAILED: 1 write(s) failed in 1 document(s)."
        " Re-run the same command to retry them."
    ]


async def test_backfill_reconcile_reports_a_failed_replacement(backfill_run):
    status, summary, doc, _, graph = await backfill_run(
        [True, RuntimeError("refused")], reconcile=True
    )
    assert status == 1
    graph.delete_edge.assert_awaited_once_with("old")
    assert doc["targets_deleted"] == ["X"]
    assert doc["targets_created"] == ["A"]
    assert doc["targets_failed"] == [
        dict(target="B", edge_type="references", reason="edge_creation_failed", detail="refused")
    ]
    assert (
        summary["edges_deleted_total"]
        == summary["edges_created_total"]
        == summary["edges_failed_total"]
        == 1
    )


@pytest.mark.parametrize(("execute", "created"), [(False, None), (True, True), (True, False)])
async def test_backfill_clean_and_dry_runs_exit_zero(backfill_run, capsys, execute, created):
    status, summary, doc, writer, _ = await backfill_run(
        [created, created] if execute else AssertionError("dry run wrote"), execute=execute
    )
    assert status == 0
    assert summary.get("edges_failed_total", 0) == 0
    assert "[backfill] FAILED" not in capsys.readouterr().err
    if execute:
        assert writer.await_count == 2
    else:
        writer.assert_not_awaited()
    if not created:
        assert doc["targets_created"] == []


@pytest.mark.parametrize("reconcile", [False, True])
async def test_backfill_continues_after_refusals(backfill_run, caplog, capsys, reconcile):
    targets = ("A", "B", "C")
    status, summary, doc, writer, _ = await backfill_run(
        [RuntimeError("first"), RuntimeError("second"), True],
        reconcile=reconcile,
        targets=targets,
    )
    assert status == 1
    assert [call.args[0].target_doc_id for call in writer.await_args_list] == list(targets)
    assert doc["targets_created"] == ["C"]
    assert [failure["target"] for failure in doc["targets_failed"]] == ["A", "B"]
    assert summary["edges_created_total"] == 1
    assert summary["edges_failed_total"] == 2
    assert "[backfill] FAILED: 2 write(s) failed in 1 document(s)." in capsys.readouterr().err
    assert [
        (record.levelname, record.getMessage())
        for record in caplog.records
        if record.name == "scripts.backfill_references_mentions"
    ] == [
        ("WARNING", f"Backfill skipped {SOURCE} -> A (references, edge_creation_failed): first"),
        ("WARNING", f"Backfill skipped {SOURCE} -> B (references, edge_creation_failed): second"),
    ]


async def test_backfill_uses_configured_stack_for_storage(monkeypatch, tmp_path, config):
    from sage import mcp_init
    from scripts import backfill_references_mentions as backfill

    class InterceptedStorage(Exception):
        pass

    class Provisioner:
        async def read_vault_config(self, vault_id):
            assert vault_id == VAULT
            return config, 1

        async def open_vault_storage(self, vault_id, *args, **kwargs):
            assert vault_id == VAULT
            raise InterceptedStorage

    selected = []

    def resolve(stack):
        pg = stack.postgres
        selected.append((pg.host, pg.port, pg.database))
        return Provisioner()

    stack_path = tmp_path / "stack.yaml"
    stack_path.write_text("postgres:\n  host: 127.0.0.1\n  port: 56879\n  database: scratch\n")
    monkeypatch.setenv("SAGE_CONFIG_PATH", str(stack_path))
    monkeypatch.setattr(mcp_init, "_stack_config", None)
    monkeypatch.setattr(mcp_init, "resolve_stack_storage_provisioner", resolve)
    with pytest.raises(InterceptedStorage):
        await backfill.run(SimpleNamespace(vault=VAULT))
    assert selected == [("127.0.0.1", 56879, "scratch")] * 2


async def test_skipped_covers_rule_leaves_the_builtin_rule_in_force(provision_client):
    async with provision_client() as client:
        await set_entries(client, declaration("covers"))
        services = await _seed()
        baseline = await _plan(services)
        assert [(e.edge_type, e.tier) for e in baseline.edges] == [("covers", 2)]
        for tier in (2, 1, 3, 5):
            assignment = _assignment(
                "covers", tier, "filename_code_match", source_segment="code", target_segment="code"
            )
            plan = await _plan(services, assignment)
            assert plan.edges == baseline.edges
            assert [w.reason for w in plan.warnings] == ["unsupported_inference_selector"]
            if tier == 1:
                assignment["inference_rules"].append({"method": "filename_code_match"})
                mixed = await _plan(services, assignment)
                assert [(e.edge_type, e.tier) for e in mixed.edges] == [("covers", 1)]
                assert [w.reason for w in mixed.warnings] == ["unsupported_inference_selector"]


async def test_configured_covers_rule_still_replaces_the_builtin(provision_client):
    async with provision_client() as client:
        await set_entries(client, declaration("covers"))
        services = await _seed()
        for tier in (1, 3, 5):
            plan = await _plan(services, _assignment("covers", tier, "filename_code_match"))
            assert [(e.edge_type, e.tier) for e in plan.edges] == (
                [("covers", 1)] if tier == 1 else []
            )
            assert [w.reason for w in plan.warnings] == (
                ["invalid_inference_tier"] if tier == 5 else []
            )


def _mention_rule(name="references", tier=2):
    return _assignment(name, tier, "identifier_mention", patterns=[PATTERN])


async def _confirm_mention(services, rule):
    assert (await _mention(services, rule)).edges_staged == 1
    edges, (candidate,) = await _rows(services)
    assert not edges
    assert (candidate.source_id, candidate.target_id, candidate.edge_type) == (
        SOURCE,
        TARGET,
        rule["edge_type"],
    )
    response = await services.staging_edges_service.confirm_staging_edge(candidate.id)
    return response.production_edge_id


async def _new_source_version(services):
    from sage.models.enums import EdgeType, ResolutionPolicy
    from sage.models.schemas import Edge

    store = services.graph_store
    doc = await store.get_document(SOURCE)
    newer = "44332211_workflow"
    await store.insert_document(doc.model_copy(update={"id": newer, "source_path": f"{newer}.md"}))
    await store.insert_edge(
        Edge(
            id=str(uuid4()),
            source_id=newer,
            target_id=SOURCE,
            edge_type=EdgeType.SUPERSEDES,
            resolution_policy=ResolutionPolicy.NONE,
            created_at=datetime.now(timezone.utc),
        )
    )
    predecessors = await store.get_edges_by_source(newer, EdgeType.SUPERSEDES)
    assert [edge.target_id for edge in predecessors] == [SOURCE]
    return newer


@pytest.mark.parametrize("name", ["references", "custom"])
async def test_confirmed_mention_candidate_is_not_staged_again(provision_client, name):
    async with provision_client() as client:
        await set_entries(client, declaration())
        services = await _seed()
        rule = _mention_rule(name)
        edge_id = await _confirm_mention(services, rule)
        result = await _mention(services, rule)
        assert result.edges_staged == 0
        assert result.edges_existing == 1
        assert result.edges_created == 0
        assert not result.warnings
        edges, candidates = await _rows(services)
        assert [edge.id for edge in edges] == [edge_id]
        assert not candidates


async def test_reindexing_step_does_not_restage_a_confirmed_candidate(
    provision_client, monkeypatch
):
    async with provision_client() as client:
        await set_entries(client, edge_inference=_inference(_mention_rule()))
        services = await _seed()
        chunks = [SimpleNamespace(content="See PV06", section_index=0, chunk_index=0)]
        monkeypatch.setattr(
            services.content_store, "get_all_chunks", AsyncMock(return_value=chunks)
        )
        infer = services.ingestion_service._infer_identifier_mention_edges
        await infer(SOURCE)
        _, (candidate,) = await _rows(services)
        response = await services.staging_edges_service.confirm_staging_edge(candidate.id)
        # Ingestion discards the result and tolerates inference failures.
        results = []

        async def observe(**kwargs):
            result = await infer_identifier_mentions_for_document(**kwargs)
            results.append(result)
            return result

        monkeypatch.setattr(
            "sage.services.ingestion.infer_identifier_mentions_for_document", observe
        )
        await infer(SOURCE)
        (result,) = results
        assert result.edges_existing == 1
        assert result.failures == 0
        assert not result.warnings
        edges, candidates = await _rows(services)
        assert [edge.id for edge in edges] == [response.production_edge_id]
        assert not candidates


async def test_mention_candidate_is_not_staged_beside_a_hand_made_edge(provision_client):
    from sage.models.schemas import LinkRequest

    async with provision_client() as client:
        await set_entries(client, declaration())
        services = await _seed()
        edge, created = await services.graph_ops_service._create_edge(
            LinkRequest(source_id=SOURCE, target_id=TARGET, edge_type="custom")
        )
        assert created and edge.rationale_kind == "manual"
        result = await _mention(services, _mention_rule("custom"))
        assert result.edges_staged == 0
        assert result.edges_existing == 1
        assert await _rows(services) == ([edge], [])


@pytest.mark.parametrize("different", ["type", "target", "source"])
async def test_only_the_same_source_target_and_type_suppress_a_candidate(
    provision_client, different
):
    async with provision_client() as client:
        await set_entries(client, declaration())
        services = await _seed()
        confirmed_id = await _confirm_mention(services, _mention_rule())
        source, target, name = SOURCE, TARGET, "references"
        pattern = PATTERN
        if different == "type":
            name = "custom"
        elif different == "target":
            target = "99887766_content"
            doc = await services.graph_store.get_document(TARGET)
            await services.graph_store.insert_document(
                doc.model_copy(
                    update={"id": target, "source_path": f"{target}.md", "tags": ["other:PV06"]}
                )
            )
            pattern = {**PATTERN, "target_tags": ["other:{id}"]}
        else:
            source = await _new_source_version(services)
        rule = _assignment(name, 2, "identifier_mention", patterns=[pattern])
        assert (await _mention(services, rule, source_id=source)).edges_staged == 1
        (confirmed,), (candidate,) = await _rows(services)
        assert confirmed.id == confirmed_id
        assert (confirmed.source_id, confirmed.target_id, confirmed.edge_type) == (
            SOURCE,
            TARGET,
            "references",
        )
        assert (candidate.source_id, candidate.target_id, candidate.edge_type) == (
            source,
            target,
            name,
        )


async def test_candidate_returns_after_its_edge_is_deleted(provision_client):
    async with provision_client():
        services = await _seed()
        rule = _mention_rule()
        edge_id = await _confirm_mention(services, rule)
        await services.graph_ops_service.unlink(edge_id)
        assert (await _mention(services, rule)).edges_staged == 1
        edges, (candidate,) = await _rows(services)
        assert not edges
        assert (candidate.source_id, candidate.target_id, candidate.edge_type) == (
            SOURCE,
            TARGET,
            "references",
        )


async def test_dismissed_mention_candidate_is_staged_again_on_reindex(provision_client):
    async with provision_client():
        services = await _seed()
        rule = _mention_rule()
        assert (await _mention(services, rule)).edges_staged == 1
        _, (first,) = await _rows(services)
        await services.staging_edges_service.dismiss_staging_edge(first.id)
        assert (await _mention(services, rule)).edges_staged == 1
        edges, (second,) = await _rows(services)
        assert not edges
        assert second.id != first.id


async def test_deleted_mention_edge_is_written_again_on_reindex(provision_client):
    async with provision_client():
        services = await _seed()
        rule = _mention_rule(tier=1)
        assert (await _mention(services, rule)).edges_created == 1
        (first,), _ = await _rows(services)
        await services.graph_ops_service.unlink(first.id)
        assert (await _mention(services, rule)).edges_created == 1
        (second,), _ = await _rows(services)
        assert second.id != first.id
        assert second.rationale_kind == "references_mention"


async def test_retracted_mention_edge_is_kept_and_stays_hidden_from_its_source(provision_client):
    from sage.models.enums import EdgeType, TraversalDirection
    from sage.models.schemas import LinkRequest, TraverseRequest

    async with provision_client():
        services = await _seed()
        rule = _mention_rule(tier=1)
        assert (await _mention(services, rule)).edges_created == 1
        (edge,), _ = await _rows(services)
        ops = services.graph_ops_service
        request = TraverseRequest(
            start_id=SOURCE,
            edge_type=EdgeType.REFERENCES,
            direction=TraversalDirection.OUTBOUND,
            depth=1,
        )
        assert (await ops.traverse(request)).nodes
        await ops._create_edge_strict(
            LinkRequest(
                source_id=SOURCE,
                target_id=None,
                edge_type=EdgeType.RETRACTS,
                retracted_edge_id=edge.id,
                source_valid_from_version=SOURCE,
            )
        )
        result = await _mention(services, rule)
        assert (result.edges_created, result.edges_existing) == (0, 1)
        assert edge in (await _rows(services))[0]
        assert (await ops.traverse(request)).nodes == []
        newer = await _new_source_version(services)
        assert (await _mention(services, rule, source_id=newer)).edges_created == 1
        edges = await services.graph_store.get_edges_by_source(newer)
        assert [e.target_id for e in edges if e.edge_type == "references"] == [TARGET]

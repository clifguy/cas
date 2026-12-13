"""Rehearse a config-only edge vocabulary migration on representative copies."""

import copy

import pytest


def _snapshot(deployment, vault_id):
    return {
        "deployment": deployment,
        "vault_id": vault_id,
        "coverage": dict.fromkeys(
            ("configuration", "stored", "historical", "staging", "callers", "row_readback"), True
        ),
        "config": {
            "lifecycle": {"states": [{"value": "archived", "is_terminal": True}]},
            "edge_inference": {"tier_assignments": []},
        },
        "edges": {},
        "staging": {},
        "edge_rows": [],
        "staging_rows": [],
        "callers": {},
    }


def test_preview_finds_zero_row_callers_and_blocks_reserved_assignments():
    from scripts.migrate_edge_vocabulary import apply_plan, preview

    snapshot = _snapshot("hosted", "health")
    snapshot["config"]["edge_inference"]["tier_assignments"] = [
        {
            "edge_type": "bundles_with",
            "tier": 2,
            "inference_rules": [{"method": "filename_co_location"}],
        },
        {"edge_type": "sync_target", "tier": 1, "inference_rules": [{"method": "re_ingestion"}]},
        {"edge_type": "authoritative_for", "tier": 3},
    ]
    snapshot["config"]["lifecycle"]["transitions"] = [
        {"action": "instantiate", "creates_edge": "instantiated_from"},
    ]
    snapshot["callers"] = {"covers": ["workflow batch inference"]}
    plan = preview(snapshot)
    findings = plan["inventory"]
    assert set(plan["required_declarations"]) == {"covers", "bundles_with", "instantiated_from"}
    assert findings["covers"]["stored"] == 0
    assert findings["covers"]["callers"] == ["workflow batch inference"]
    assert findings["bundles_with"]["inference_assignments"][0]["tier"] == 2
    assert findings["instantiated_from"]["lifecycle_transitions"][0]["action"] == "instantiate"
    assert set(plan["unresolved"]) == {"sync_target", "authoritative_for"}
    with pytest.raises(ValueError, match="unresolved"):
        apply_plan(snapshot, plan)


def test_apply_readback_and_rollback_preserve_every_stored_field():
    from scripts.migrate_edge_vocabulary import apply_plan, preview, verify_readback

    snapshot = _snapshot("local", "rehearsal")
    edge = {
        "id": "historical-id",
        "source_id": "workflow",
        "target_id": "content",
        "edge_type": "covers",
        "resolution_policy": "transitive_both",
        "source_valid_from_version": "workflow",
        "target_valid_from_version": "content",
        "valid_until_version": "later-workflow",
        "rationale": "curated",
        "rationale_kind": "manual",
        "created_by": "researcher",
        "created_at": "2026-12-12T15:30:00Z",
        "retracted_edge_id": None,
        "notes": None,
        "synced_from_version": None,
        "synced_from_content_hash": None,
        "created_by_name": "Researcher",
        "created_client": "test",
        "created_agent": {"name": "reviewer"},
        "source_lifecycle": "active",
        "target_lifecycle": "archived",
        "source_doc_type": "checklist",
        "target_doc_type": "content",
    }
    candidate = {
        "id": "staging-id",
        "source_id": "workflow",
        "target_id": "content",
        "edge_type": "bundles_with",
        "inference_evidence": "same stage",
        "confidence_tier": 2,
        "created_at": "2026-12-12T15:30:00Z",
    }
    snapshot["edge_rows"].append(edge)
    snapshot["staging_rows"].append(candidate)
    snapshot["edges"]["covers"] = {"stored": 1, "historical": 1}
    snapshot["staging"]["bundles_with"] = 1
    before = copy.deepcopy(snapshot)

    plan = preview(snapshot)
    assert plan["inventory"]["covers"]["historical"] == 1
    assert plan["inventory"]["bundles_with"]["staged"] == 1
    assert snapshot == before
    applied = apply_plan(snapshot, plan)
    assert snapshot == before
    assert applied["edge_rows"] == [edge]
    assert applied["staging_rows"] == [candidate]
    assert applied["config"] == snapshot["config"]
    assert apply_plan(applied, plan) == applied
    assert verify_readback(applied, plan)["rows_preserved"] is True
    assert apply_plan(applied, plan, rollback=True) == snapshot

    changed = copy.deepcopy(applied)
    changed["edge_rows"][0]["source_valid_from_version"] = "changed"
    with pytest.raises(ValueError, match="evidence changed"):
        verify_readback(changed, plan)
    with pytest.raises(ValueError, match="evidence changed"):
        apply_plan(changed, plan, rollback=True)


def test_conflicting_declaration_partial_coverage_and_no_op():
    from scripts.migrate_edge_vocabulary import apply_plan, preview

    snapshot = _snapshot("hosted", "no-auxiliary")
    assert apply_plan(snapshot, preview(snapshot)) == snapshot

    snapshot["callers"] = {"instantiated_from": ["template action"]}
    snapshot["declarations"] = [
        {
            "name": "instantiated_from",
            "origin": "auxiliary",
            "description": "Source to target",
            "resolution_policy": "none",
            "write_available": True,
        }
    ]
    conflict = preview(snapshot)
    assert conflict["conflicts"] == ["instantiated_from"]
    with pytest.raises(ValueError, match="conflict"):
        apply_plan(snapshot, conflict)

    del snapshot["declarations"]
    snapshot["coverage"]["row_readback"] = False
    incomplete = preview(snapshot)
    assert incomplete["missing_coverage"] == ["row_readback"]
    with pytest.raises(ValueError, match="coverage"):
        apply_plan(snapshot, incomplete)


@pytest.mark.asyncio
async def test_capture_reads_disposable_postgres_and_rehearses_promotion(
    graph_store, pg_dsn, pg_schema
):
    from datetime import datetime, timezone
    from uuid import uuid4

    from psycopg.conninfo import conninfo_to_dict

    from sage.models.enums import EdgeType, RationaleKind, ResolutionPolicy, SourceType
    from sage.models.schemas import Document, Edge, StagingEdge
    from scripts.migrate_edge_vocabulary import apply_plan, capture, preview, verify_readback

    snapshot = _snapshot("local", "postgres-copy")
    snapshot["legacy_filename_code_match"] = True
    snapshot["copy_binding"] = {
        "scope": "isolated_copy",
        "deployment": "local",
        "vault_id": "postgres-copy",
        "database": conninfo_to_dict(pg_dsn)["dbname"],
        "schema": pg_schema,
    }
    wrong_binding = copy.deepcopy(snapshot)
    wrong_binding["copy_binding"]["schema"] = "some_other_schema"
    with pytest.raises(ValueError, match="isolated copy binding"):
        capture(wrong_binding, dsn=pg_dsn, schema=pg_schema)
    source_id, target_id = "aabbccdd_workflow", "aabbccdd_content"
    now = datetime.now(timezone.utc)
    for doc_id, state in [(source_id, "active"), (target_id, "archived")]:
        await graph_store.insert_document(
            Document(
                id=doc_id,
                title=doc_id,
                source_type=SourceType.MARKDOWN,
                source_path=f"{doc_id}.md",
                lifecycle_status=state,
                source_content_hash="sha256:" + "0" * 64,
                adapter_version="1.0.0",
                created_by="tester",
                created_at=now,
                last_modified_by="tester",
                updated_at=now,
            )
        )
    edge = Edge(
        id=str(uuid4()),
        source_id=source_id,
        target_id=target_id,
        edge_type=EdgeType.COVERS,
        resolution_policy=ResolutionPolicy.TRANSITIVE_BOTH,
        source_valid_from_version=source_id,
        target_valid_from_version=target_id,
        rationale="curated",
        rationale_kind=RationaleKind.MANUAL,
        created_by="tester",
        created_at=now,
    )
    await graph_store.insert_edge(edge)
    staged = StagingEdge(
        id=str(uuid4()),
        source_id=source_id,
        target_id=target_id,
        edge_type=EdgeType.BUNDLES_WITH,
        inference_evidence="grouped",
        created_at=now,
    )
    await graph_store.insert_staging_edge(staged)

    baseline = capture(snapshot, dsn=pg_dsn, schema=pg_schema)
    assert baseline["edges"] == {"covers": {"stored": 1, "historical": 1}}
    assert baseline["staging"] == {"bundles_with": 1}
    (row,) = baseline["edge_rows"]
    assert (row["id"], row["target_valid_from_version"], row["rationale_kind"]) == (
        edge.id,
        target_id,
        "manual",
    )
    plan = preview(baseline)
    applied = apply_plan(baseline, plan)
    assert applied["config"]["edge_inference"]["tier_assignments"] == [
        {"edge_type": "covers", "tier": 2, "inference_rules": [{"method": "filename_code_match"}]},
    ]
    readback = capture(applied, dsn=pg_dsn, schema=pg_schema)
    assert readback == applied
    assert verify_readback(readback, plan)["graph_sha256"] == plan["graph_sha256"]
    assert apply_plan(readback, plan, rollback=True) == baseline
    del readback["edge_rows"][0]["created_agent"]
    with pytest.raises(ValueError, match="missing created_agent"):
        preview(readback)
    assert await graph_store.get_edge(edge.id) == edge
    assert await graph_store.get_staging_edge(staged.id) == staged

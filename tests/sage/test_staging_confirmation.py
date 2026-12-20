"""Staging confirmation uses the ordinary edge write (CAS-ADR-063)."""

from datetime import datetime, timezone
from uuid import uuid4

import pytest

from sage.adapters.interfaces import EdgeTypeNotWritable
from sage.api.errors import InvalidParameterError
from sage.auth import AuthenticatedPrincipal
from sage.models.enums import EdgeType, RationaleKind, ResolutionPolicy
from sage.models.schemas import Document, LinkRequest, StagingEdge
from sage.request_identity import request_header_agent, request_principal
from tests.sage.conftest import define_optional_edge_types

_SOURCE = "11223344_source"
_TARGET = "55667788_target"
_EVIDENCE = "[filename_code_match] CT04 matched in the source text"


@pytest.fixture
async def services(app_with_one_vault, minimal_config):
    services = app_with_one_vault.state.vault_registry[minimal_config.vault.id]
    services.graph_ops_service._edge_type_registry = await define_optional_edge_types(
        services.graph_store
    )
    now = datetime.now(timezone.utc)
    for doc_id, lifecycle in ((_SOURCE, "active"), (_TARGET, "completed")):
        await services.graph_store.insert_document(
            Document(
                id=doc_id,
                title=doc_id,
                doc_type="note",
                lifecycle_status=lifecycle,
                created_at=now,
                updated_at=now,
                source_type="markdown",
                source_path=f"{doc_id}.md",
                source_content_hash="sha256:" + "0" * 64,
                adapter_version="1.0.0",
                created_by="fixture",
                last_modified_by="fixture",
            )
        )
    return services


async def _stage(store, edge_type: EdgeType) -> StagingEdge:
    saved, _ = await store.insert_staging_edge(
        StagingEdge(
            id=str(uuid4()),
            source_id=_SOURCE,
            target_id=_TARGET,
            edge_type=edge_type,
            inference_evidence=_EVIDENCE,
            confidence_tier=2,
            created_at=datetime.now(timezone.utc),
        )
    )
    return saved


async def _lifecycles(store) -> tuple[str, str]:
    source = await store.get_document(_SOURCE)
    target = await store.get_document(_TARGET)
    return source.lifecycle_status, target.lifecycle_status


@pytest.mark.parametrize(
    ("edge_type", "policy", "target_anchor"),
    [
        (EdgeType.COVERS, ResolutionPolicy.TRANSITIVE_BOTH, _TARGET),
        (EdgeType.DERIVED_FROM, ResolutionPolicy.TRANSITIVE_SOURCE, None),
    ],
)
async def test_confirmed_candidate_carries_policy_and_endpoint_anchors(
    services, edge_type, policy, target_anchor
):
    store = services.graph_store
    candidate = await _stage(store, edge_type)
    response = await services.staging_edges_service.confirm_staging_edge(candidate.id)

    edge = await store.get_edge(response.production_edge_id)
    assert edge.resolution_policy == policy
    assert (edge.source_valid_from_version, edge.target_valid_from_version) == (
        _SOURCE,
        target_anchor,
    )


async def test_staged_supersedes_is_refused_and_kept(services):
    store = services.graph_store
    original = await _lifecycles(store)
    candidate = await _stage(store, EdgeType.SUPERSEDES)
    with pytest.raises(InvalidParameterError) as caught:
        await services.staging_edges_service.confirm_staging_edge(candidate.id)
    assert caught.value.status_code == 422
    assert caught.value.detail == {
        "parameter": "edge_id",
        "value": candidate.id,
        "constraint": "a staged supersedes candidate cannot be confirmed",
        "hint": "Dismiss the candidate and supersede the document with update_lifecycles.",
    }
    assert await store.get_staging_edge(candidate.id) == candidate
    assert await store.get_edges_by_source(_SOURCE) == []
    assert await _lifecycles(store) == original


async def test_refused_staged_supersedes_is_refused_again_on_replay_and_can_be_dismissed(services):
    store = services.graph_store
    candidate = await _stage(store, EdgeType.SUPERSEDES)
    service = services.staging_edges_service
    for _ in range(2):
        with pytest.raises(InvalidParameterError) as caught:
            await service.update_staging_edge(candidate.id, "confirm")
        assert "update_lifecycles" in caught.value.detail["hint"]
    assert (await service.update_staging_edge(candidate.id, "dismiss")).dismissed
    assert await store.get_staging_edge(candidate.id) is None
    assert not await store.get_edges_by_source(_SOURCE)


async def test_staged_merged_from_and_retracts_are_still_refused_with_their_own_hint(services):
    for kind in (EdgeType.MERGED_FROM, EdgeType.RETRACTS):
        candidate = await _stage(services.graph_store, kind)
        with pytest.raises(InvalidParameterError) as refusal:
            await services.staging_edges_service.update_staging_edge(candidate.id, "confirm")
        assert (
            refusal.value.detail["hint"]
            == "Dismiss the candidate and create the edge with create_edges."
        )
        assert (await services.staging_edges_service.dismiss_staging_edge(candidate.id)).dismissed


async def test_confirm_keeps_an_existing_production_edge(services):
    store = services.graph_store
    existing, created = await services.graph_ops_service._create_edge(
        LinkRequest(
            source_id=_SOURCE,
            target_id=_TARGET,
            edge_type=EdgeType.COVERS,
            source_valid_from_version=_SOURCE,
            target_valid_from_version=_TARGET,
            rationale="Curated rationale",
            notes="Curated notes",
        )
    )
    assert created
    candidate = await _stage(store, EdgeType.COVERS)
    response = await services.staging_edges_service.confirm_staging_edge(candidate.id)

    assert response.confirmed
    assert response.staging_edge_id == candidate.id
    assert response.production_edge_id == existing.id
    (stored,) = await store.get_edges_by_source(_SOURCE)
    assert stored == existing
    assert await store.get_staging_edge(candidate.id) is None


async def test_confirm_keeps_evidence_notes_and_confirming_agent(services):
    store = services.graph_store
    candidate = await _stage(store, EdgeType.COVERS)
    with (
        request_principal.set(AuthenticatedPrincipal(subject="confirming-writer")),
        request_header_agent.set("header-agent"),
    ):
        response = await services.staging_edges_service.confirm_staging_edge(
            candidate.id, agent="confirming-agent"
        )

    edge = await store.get_edge(response.production_edge_id)
    assert edge.rationale == _EVIDENCE
    assert edge.rationale_kind == RationaleKind.FILENAME_CODE_MATCH
    assert edge.notes == f"Confirmed from staging edge {candidate.id}"
    assert edge.created_by == "confirming-writer"
    assert edge.created_agent is not None
    assert edge.created_agent.name == "confirming-agent"


@pytest.mark.parametrize("edge_type", [EdgeType.MERGED_FROM, EdgeType.RETRACTS])
async def test_staged_merged_from_and_retracts_are_refused_and_kept(services, edge_type):
    store = services.graph_store
    original_lifecycles = await _lifecycles(store)
    candidate = await _stage(store, edge_type)

    with pytest.raises(InvalidParameterError) as caught:
        await services.staging_edges_service.confirm_staging_edge(candidate.id)
    assert caught.value.code == "invalid_parameter"
    assert caught.value.detail == {
        "parameter": "edge_id",
        "value": candidate.id,
        "constraint": f"a staged {edge_type.value} candidate cannot be confirmed",
        "hint": "Dismiss the candidate and create the edge with create_edges.",
    }
    assert await store.get_staging_edge(candidate.id) == candidate
    assert await store.get_edges_by_source(_SOURCE) == []
    assert await _lifecycles(store) == original_lifecycles


async def test_staged_reserved_type_is_refused_and_kept(services):
    store = services.graph_store
    with pytest.raises(EdgeTypeNotWritable) as caught:
        await _stage(store, EdgeType.AUTHORITATIVE_FOR)
    assert caught.value.edge_type == "authoritative_for"
    assert await store.list_staging_edges() == []
    assert await store.get_edges_by_source(_SOURCE) == []


async def test_matching_production_supersedes_cannot_consume_candidate(services):
    from tests.sage.test_retracts import _seed_supersedes_chain

    store = services.graph_store
    await _seed_supersedes_chain(store, [_TARGET, _SOURCE])
    existing = await store.find_edge_by_natural_key(_SOURCE, _TARGET, "supersedes")
    assert existing
    candidate = await _stage(store, EdgeType.SUPERSEDES)
    with pytest.raises(InvalidParameterError) as err:
        await services.staging_edges_service.confirm_staging_edge(candidate.id)
    assert err.value.status_code == 422
    assert "update_lifecycles" in err.value.detail["hint"]
    assert await store.get_staging_edge(candidate.id) == candidate
    assert await store.get_edge(existing.id) == existing

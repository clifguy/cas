"""Vault-specific names, resolution, validation and history."""

import pytest
from pydantic import ValidationError

from sage.config import VaultConfig
from sage.models.schemas import BulkLinkRequest, LinkRequest, TraverseRequest
from sage.services.graph_ops import GraphOpsService
from tests.sage.test_graph_ops import _id, _make_doc


def declaration(policy="none", **changes):
    return {
        "edge_type": "bills_for",
        "description": "Source bills for the target purchase.",
        "resolution_policy": policy,
        **changes,
    }


def configured(config, *entries):
    return VaultConfig.model_validate(
        {**config.model_dump(), "edge_type_registry": {"entries": list(entries)}}
    )


@pytest.mark.parametrize(
    "entries",
    [
        [declaration(), declaration()],
        [declaration(edge_type="references")],
        [declaration(edge_type="sync_target")],
        [declaration(edge_type="bad name")],
        [declaration(description="  ")],
        [declaration("TBD")],
    ],
)
def test_invalid_declaration(minimal_config, entries):
    with pytest.raises(ValidationError, match="edge_type_registry"):
        configured(minimal_config, *entries)


def test_discovery(minimal_config):
    service = GraphOpsService(None, configured(minimal_config, declaration(writable=False)))
    entries = {item["edge_type"]: item for item in service.edge_types().model_dump()["entries"]}
    assert entries["bills_for"] == dict(declaration(writable=False), origin="auxiliary")
    assert entries["references"]["origin"] == "standard"
    assert not entries["authoritative_for"]["writable"]
    assert "bills_for" not in {
        item["edge_type"]
        for item in GraphOpsService(None, minimal_config).edge_types().model_dump()["entries"]
    }


@pytest.mark.parametrize(
    "policy", ["none", "transitive_source", "transitive_target", "transitive_both"]
)
async def test_policy_history(graph_store, minimal_config, policy):
    a, b, c = map(_id, ["invoice", "purchase", "revised"])
    for doc in (a, b, c):
        await graph_store.insert_document(_make_doc(doc))
    service = GraphOpsService(graph_store, configured(minimal_config, declaration(policy)))
    item = dict(
        source_id=a,
        target_id=b,
        edge_type="bills_for",
        source_valid_from_version=a if policy in ("transitive_source", "transitive_both") else None,
        target_valid_from_version=b if policy in ("transitive_target", "transitive_both") else None,
    )
    batch = BulkLinkRequest(items=[dict(item, edge_type="unknown"), item, item])
    result = await service.create_edges(batch)
    assert [r.status for r in result.results] == ["error", "success", "success"]
    assert [r.created for r in result.results[1:]] == [True, False]
    edge = await graph_store.get_edge(result.results[1].edge.id)
    assert edge.resolution_policy == policy
    await service._create_edge(LinkRequest(source_id=c, target_id=a, edge_type="supersedes"))
    restart = GraphOpsService(
        graph_store, configured(minimal_config, declaration("none", writable=False))
    )
    assert (await restart.create_edges(batch)).success_count == 0
    for name in ("bills_for", None):
        for start in (a, c):
            found = await restart.traverse(
                TraverseRequest(start_id=start, direction="outbound", edge_type=name, depth=1)
            )
            assert (b in {node.document.id for node in found.nodes}) == (
                start == a or policy in ("transitive_source", "transitive_both")
            )


async def test_protect_stored_relationship(graph_store, minimal_config):
    from sage.api.errors import VaultConfigValidationError
    from sage.models.schemas import UpdateVaultConfigRequest
    from sage.services.vault_config import VaultConfigService

    config = configured(minimal_config, declaration())
    a, b = _id("a"), _id("b")
    for doc in (a, b):
        await graph_store.insert_document(_make_doc(doc))
    graph = GraphOpsService(graph_store, config)
    await graph._create_edge(LinkRequest(source_id=a, target_id=b, edge_type="bills_for"))
    service = VaultConfigService(graph_store, None, config, object())
    with pytest.raises(VaultConfigValidationError) as exc:
        await service.update_config(
            config.vault.id,
            UpdateVaultConfigRequest(edge_type_registry={"entries": []}, dry_run=True),
            force=True,
        )
    assert "bills_for" in str(exc.value.detail)


@pytest.mark.parametrize("section", ["lifecycle", "edge_inference"])
def test_config_references(minimal_config, section):
    data = minimal_config.model_dump()
    if section == "lifecycle":
        data[section]["transitions"][0]["creates_edge"] = "missing_relationship"
    else:
        data[section]["tier_assignments"] = [{"edge_type": "missing_relationship", "tier": 2}]
    with pytest.raises(ValidationError, match="missing_relationship"):
        VaultConfig.model_validate(data)


async def test_legacy_warning_and_local_definition(graph_store, minimal_config):
    a, b = _id("a"), _id("b")
    for doc in (a, b):
        await graph_store.insert_document(_make_doc(doc))
    batch = BulkLinkRequest(
        items=[
            dict(
                source_id=a,
                target_id=b,
                edge_type="covers",
                source_valid_from_version=a,
                target_valid_from_version=b,
            )
        ]
    )
    legacy = await GraphOpsService(graph_store, minimal_config).create_edges(batch)
    assert legacy.success_count == 1
    assert "covers" in legacy.warnings[0] and "2027-01-31" in legacy.warnings[0]
    local = configured(minimal_config, declaration("transitive_both", edge_type="covers"))
    retry = await GraphOpsService(graph_store, local).create_edges(batch)
    assert retry.results[0].created is False and not retry.warnings


async def test_auxiliary_retraction(graph_store, minimal_config):
    a, b = _id("a"), _id("b")
    for doc in (a, b):
        await graph_store.insert_document(_make_doc(doc))
    graph = GraphOpsService(graph_store, configured(minimal_config, declaration()))
    edge, _ = await graph._create_edge(LinkRequest(source_id=a, target_id=b, edge_type="bills_for"))
    request = TraverseRequest(start_id=a, edge_type="bills_for", direction="outbound")
    assert [n.document.id for n in (await graph.traverse(request)).nodes] == [b]
    await graph._create_edge(
        LinkRequest(
            source_id=a,
            edge_type="retracts",
            source_valid_from_version=a,
            retracted_edge_id=edge.id,
        )
    )
    assert (await graph.traverse(request)).nodes == []


async def test_frozen_first_hop_cannot_leak_descendants(graph_store, minimal_config):
    a, b, c, d = map(_id, ["a", "b", "c", "d"])
    for doc in (a, b, c, d):
        await graph_store.insert_document(_make_doc(doc))
    graph = GraphOpsService(graph_store, configured(minimal_config, declaration()))
    await graph._create_edge(LinkRequest(source_id=a, target_id=b, edge_type="bills_for"))
    await graph._create_edge(LinkRequest(source_id=c, target_id=a, edge_type="supersedes"))
    newer = GraphOpsService(
        graph_store, configured(minimal_config, declaration("transitive_source"))
    )
    await newer._create_edge(
        LinkRequest(source_id=b, target_id=d, edge_type="bills_for", source_valid_from_version=b)
    )
    for start, expected in [(a, {b, d}), (c, set())]:
        result = await newer.traverse(
            TraverseRequest(start_id=start, edge_type="bills_for", direction="outbound", depth=2)
        )
        assert {node.document.id for node in result.nodes} == expected


async def test_protect_staging(graph_store, minimal_config):
    from datetime import datetime, timezone
    from uuid import uuid4

    from sage.api.errors import VaultConfigValidationError
    from sage.models.schemas import StagingEdge
    from sage.vault_management import protect_edge_definitions

    a, b = _id("a"), _id("b")
    for doc in (a, b):
        await graph_store.insert_document(_make_doc(doc))
    config = configured(minimal_config, declaration())
    await protect_edge_definitions(config, minimal_config, graph_store)
    await graph_store.insert_staging_edge(
        StagingEdge(
            id=str(uuid4()),
            source_id=a,
            target_id=b,
            edge_type="bills_for",
            inference_evidence="review",
            created_at=datetime.now(timezone.utc),
        )
    )
    with pytest.raises(VaultConfigValidationError) as exc:
        await protect_edge_definitions(config, minimal_config, graph_store)
    assert "bills_for" in str(exc.value.detail)


async def test_reopen_stored_policy(graph_store, pg_dsn, pg_schema, minimal_config):
    """A second pool and rebuilt services must see old and new policies independently."""
    from sage.storage.postgres.graph_store import PostgresGraphStore
    from sage.storage.postgres.pool import pool_from_conninfo

    a, b, c = map(_id, ["source", "first", "later"])
    for doc in (a, b, c):
        await graph_store.insert_document(_make_doc(doc))
    old = GraphOpsService(graph_store, configured(minimal_config, declaration("transitive_source")))
    edge, _ = await old._create_edge(
        LinkRequest(source_id=a, target_id=b, edge_type="bills_for", source_valid_from_version=a)
    )
    await graph_store.close()
    async with pool_from_conninfo(pg_dsn, search_path=f"{pg_schema},public") as pool:
        reopened = PostgresGraphStore(pool)
        await reopened.initialize()
        current = GraphOpsService(reopened, configured(minimal_config, declaration()))
        second, _ = await current._create_edge(
            LinkRequest(source_id=a, target_id=c, edge_type="bills_for")
        )
        hits, count = await reopened.query_edges(
            filters={"edge_type": "bills_for"}, limit=10, offset=0
        )
        assert count == 2
        assert {hit.edge.id: hit.edge.resolution_policy for hit in hits} == {
            edge.id: "transitive_source",
            second.id: "none",
        }
        await reopened.close()


def test_vaults_do_not_share_names(minimal_config):
    def view(name, policy):
        config = configured(minimal_config, declaration(policy))
        config.vault.id = name
        return GraphOpsService(None, config)

    left = view("one", "transitive_source")
    right = view("two", "transitive_target")

    def policy_for(service):
        return next(
            e for e in service.edge_types().entries if e.edge_type == "bills_for"
        ).resolution_policy

    assert policy_for(left) == "transitive_source"
    assert policy_for(right) == "transitive_target"


def test_non_string_relationship_filter():
    from sage.api.errors import validation_error_envelope
    from sage.models.schemas import DiscoverRequest

    with pytest.raises(ValidationError) as exc:
        DiscoverRequest(mode="catalog", target="edges", filters={"edge_type": 42})
    error = validation_error_envelope(exc.value)
    assert error.code == "invalid_filter_shape"
    assert error.detail["expected_type"] == "str"

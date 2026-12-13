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
    assert entries["covers"]["origin"] == entries["sync_target"]["origin"] == "legacy"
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

    await graph_store.insert_document(_make_doc(_id("target_v2")))
    await service._create_edge(
        LinkRequest(source_id=_id("target_v2"), target_id=b, edge_type="supersedes")
    )
    for name in ("bills_for", None):
        for direction in ("inbound", "both"):
            found = await restart.traverse(
                TraverseRequest(
                    start_id=_id("target_v2"), direction=direction, edge_type=name, depth=1
                )
            )
            assert (a in {n.document.id for n in found.nodes}) == (
                policy in ("transitive_target", "transitive_both")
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


async def test_retracted_path_with_alternate_route(graph_store, minimal_config):
    graph = GraphOpsService(graph_store, configured(minimal_config, declaration()))
    a, b, c, d, e = map(_id, "abcde")
    for doc in (a, b, c, d, e):
        await graph_store.insert_document(_make_doc(doc))

    async def create(source, target):
        edge, _ = await graph._create_edge(
            LinkRequest(source_id=source, target_id=target, edge_type="bills_for")
        )
        return edge

    first = await create(a, b)
    await create(b, c)
    await create(c, e)
    request = TraverseRequest(start_id=a, edge_type="bills_for", depth=3, direction="outbound")

    async def reached():
        return {n.document.id for n in (await graph.traverse(request)).nodes}

    assert await reached() == {b, c, e}
    await graph._create_edge(
        LinkRequest(
            source_id=a,
            source_valid_from_version=a,
            retracted_edge_id=first.id,
            edge_type="retracts",
        )
    )
    assert await reached() == set()
    counterpart = await graph.traverse(
        TraverseRequest(start_id=b, edge_type="bills_for", direction="inbound")
    )
    assert [n.document.id for n in counterpart.nodes] == [a]
    await create(a, d)
    await create(d, c)
    assert await reached() == {d, c, e}


async def test_legacy_adoption_preserves_unstamped_edges(graph_store, minimal_config):
    from datetime import datetime, timezone
    from uuid import uuid4

    from sage.models.schemas import StagingEdge
    from sage.services.staging_edges import StagingEdgesService

    a, b, c = map(_id, "abc")
    for doc in (a, b, c):
        await graph_store.insert_document(_make_doc(doc))
    staged = StagingEdge(
        source_id=a,
        target_id=b,
        edge_type="covers",
        id=str(uuid4()),
        created_at=datetime.now(timezone.utc),
        inference_evidence="review",
    )
    await graph_store.insert_staging_edge(staged)
    await StagingEdgesService(graph_store, minimal_config).confirm_staging_edge(staged.id)
    old = GraphOpsService(graph_store, minimal_config)
    await old._create_edge(LinkRequest(source_id=c, target_id=a, edge_type="supersedes"))
    adopted = GraphOpsService(
        graph_store, configured(minimal_config, declaration("transitive_both", edge_type="covers"))
    )
    for graph in (old, adopted):
        for source in (a, c):
            found = await graph.traverse(
                TraverseRequest(start_id=source, edge_type="covers", direction="outbound")
            )
            assert [(n.document.id, n.edge.resolution_policy) for n in found.nodes] == [(b, None)]


@pytest.mark.parametrize("name", ["sync_target", "authoritative_for"])
async def test_reserved_notice(graph_store, minimal_config, name):
    graph = GraphOpsService(graph_store, minimal_config)
    a, b = map(_id, "ab")
    for doc in (a, b):
        await graph_store.insert_document(_make_doc(doc))
    result = await graph.create_edges(
        BulkLinkRequest(items=[dict(source_id=a, target_id=b, edge_type=name)])
    )
    assert result.error_count == 1
    assert result.warnings and name in result.warnings[0] and "2027-01-31" in result.warnings[0]
    assert "Declare" not in result.warnings[0]


def test_existing_lifecycle_warning(minimal_vault_config_dict, tmp_path, caplog):
    import yaml

    from sage.config import load_vault_config

    raw = minimal_vault_config_dict
    transition = next(t for t in raw["lifecycle"]["transitions"] if t["action"] == "complete")
    transition["creates_edge"] = "references"
    path = tmp_path / "existing.yaml"
    path.write_text(yaml.safe_dump(raw))
    loaded = load_vault_config(path)
    assert any(t.creates_edge == "references" for t in loaded.lifecycle.transitions)
    assert "references" in caplog.text and "creates_edge" in caplog.text
    with pytest.raises(ValidationError, match="references"):
        VaultConfig.model_validate(raw)


async def test_reload_excludes_staging_and_releases_on_failure(
    graph_store, minimal_config, monkeypatch, tmp_path
):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from uuid import uuid4

    import yaml

    from sage import mcp_init
    from sage.adapters.interfaces import EdgeDefinitionBusy
    from sage.api.errors import VaultConfigValidationError
    from sage.models.schemas import StagingEdge
    from sage.services.vault_registry import VaultRegistryService

    old = configured(minimal_config, declaration())
    path = tmp_path / "vault_config.yaml"
    path.write_text(yaml.safe_dump(minimal_config.model_dump(mode="json")))
    services = SimpleNamespace(
        config=old, graph_store=graph_store, config_path=path, from_declaration=True
    )
    registry = VaultRegistryService({old.vault.id: services}, initialize_services=None)
    a, b = map(_id, "ab")
    for doc in (a, b):
        await graph_store.insert_document(_make_doc(doc))
    candidate = StagingEdge(
        id=str(uuid4()),
        source_id=a,
        target_id=b,
        edge_type="bills_for",
        created_at=datetime.now(timezone.utc),
        inference_evidence="review",
    )

    async def fail_swap(*args, **kwargs):
        with pytest.raises(EdgeDefinitionBusy):
            await graph_store.insert_staging_edge(candidate)
        raise RuntimeError("failed swap")

    monkeypatch.setattr(mcp_init, "reload_vault_in_registry", fail_swap)
    with pytest.raises(RuntimeError, match="failed swap"):
        await registry.reload_vault(old.vault.id)
    await graph_store.insert_staging_edge(candidate)
    with pytest.raises(VaultConfigValidationError):
        await registry.reload_vault(old.vault.id)


@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize("retired", [False, True])
async def test_cold_start_missing_declaration(
    graph_store, pg_dsn, pg_schema, minimal_config, tmp_path, staged, retired
):
    from datetime import datetime, timezone
    from uuid import uuid4

    import yaml

    from sage.adapters.stubs import StubContentStore
    from sage.api.errors import VaultConfigValidationError
    from sage.config import load_vault_config
    from sage.models.schemas import StagingEdge
    from sage.storage.postgres.graph_store import PostgresGraphStore
    from sage.storage.postgres.pool import pool_from_conninfo
    from tests.sage.conftest import initialize_services_for_test

    a, b = map(_id, "ab")
    for doc in (a, b):
        await graph_store.insert_document(_make_doc(doc))
    config = configured(minimal_config, declaration())
    if staged:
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
    else:
        await GraphOpsService(graph_store, config)._create_edge(
            LinkRequest(source_id=a, target_id=b, edge_type="bills_for")
        )
    await graph_store.close()
    path = tmp_path / "vault_config.yaml"
    path.write_text(yaml.safe_dump(minimal_config.model_dump(mode="json")))
    async with pool_from_conninfo(pg_dsn, search_path=f"{pg_schema},public") as pool:
        reopened = PostgresGraphStore(pool)
        await reopened.initialize()
        with pytest.raises(VaultConfigValidationError) as exc:
            async with initialize_services_for_test(
                load_vault_config(path), graph_store=reopened, content_store=StubContentStore()
            ):
                pytest.fail("startup accepted a missing relationship declaration")
        assert "bills_for" in str(exc.value.detail)
        restored = configured(minimal_config, declaration(writable=not retired))
        path.write_text(yaml.safe_dump(restored.model_dump(mode="json")))
        async with initialize_services_for_test(
            load_vault_config(path), graph_store=reopened, content_store=StubContentStore()
        ) as services:
            if staged:
                assert (await reopened.list_staging_edges())[0].edge_type == "bills_for"
            else:
                found = await services.graph_ops_service.traverse(
                    TraverseRequest(start_id=a, edge_type="bills_for")
                )
                assert [n.document.id for n in found.nodes] == [b]


@pytest.mark.parametrize("name", ["covers", "bundles_with", "instantiated_from"])
@pytest.mark.parametrize(
    "policy", ["none", "transitive_source", "transitive_target", "transitive_both"]
)
@pytest.mark.parametrize("operation", ["walk", "retraction", "retry"])
async def test_optional_fallback_preserves_stored_policy(
    graph_store, pg_dsn, pg_schema, minimal_config, tmp_path, name, policy, operation
):
    import yaml

    from sage.adapters.stubs import StubContentStore
    from sage.config import load_vault_config
    from sage.storage.postgres.graph_store import PostgresGraphStore
    from sage.storage.postgres.pool import pool_from_conninfo
    from tests.sage.conftest import initialize_services_for_test

    a, b, c, d = map(_id, "abcd")
    for doc in (a, b, c, d):
        await graph_store.insert_document(_make_doc(doc))
    graph = GraphOpsService(
        graph_store, configured(minimal_config, declaration(policy, edge_type=name))
    )
    item = dict(source_id=a, target_id=b, edge_type=name)
    source = policy in ("transitive_source", "transitive_both")
    target = policy in ("transitive_target", "transitive_both")
    if source:
        item["source_valid_from_version"] = a
    if target:
        item["target_valid_from_version"] = b
    edge, _ = await graph._create_edge(LinkRequest(**item))
    for successor, predecessor in ((c, a), (d, b)):
        await graph._create_edge(
            LinkRequest(source_id=successor, target_id=predecessor, edge_type="supersedes")
        )
    if operation == "retraction":
        await graph._create_edge(
            LinkRequest(
                source_id=a,
                edge_type="retracts",
                source_valid_from_version=a,
                retracted_edge_id=edge.id,
            )
        )
    await graph_store.close()
    path = tmp_path / "vault_config.yaml"
    path.write_text(yaml.safe_dump(minimal_config.model_dump(mode="json")))
    async with pool_from_conninfo(pg_dsn, search_path=f"{pg_schema},public") as pool:
        reopened = PostgresGraphStore(pool)
        await reopened.initialize()
        async with initialize_services_for_test(
            load_vault_config(path), graph_store=reopened, content_store=StubContentStore()
        ) as services:
            reader = services.graph_ops_service
            if operation == "retry":
                result = await reader.create_edges(
                    BulkLinkRequest(items=[item, dict(source_id=c, target_id=b, edge_type=name)])
                )
                assert result.success_count == 1
                assert result.results[0].created is False
                assert result.results[0].edge.id == edge.id
                assert result.results[1].error is not None
                return
            direct = await reader.traverse(
                TraverseRequest(start_id=a, edge_type=name, direction="outbound", depth=1)
            )
            if operation == "retraction":
                assert direct.nodes == []
                return
            assert [node.document.id for node in direct.nodes] == [b]
            for edge_filter in (name, None):
                for start, direction, expected in ((c, "outbound", source), (d, "inbound", target)):
                    inherited = await reader.traverse(
                        TraverseRequest(
                            start_id=start, direction=direction, edge_type=edge_filter, depth=1
                        )
                    )
                    assert any(node.edge.id == edge.id for node in inherited.nodes) == expected


async def test_chain_refuses_undeclared_name(graph_store, minimal_config):
    from sage.api.errors import InvalidParameterError
    from sage.models.schemas import ChainRequest

    a = _id("a")
    await graph_store.insert_document(_make_doc(a))
    request = ChainRequest(document_id=a, edge_type="bills_for")
    with pytest.raises(InvalidParameterError):
        await GraphOpsService(graph_store, minimal_config).chain(request)
    declared = GraphOpsService(graph_store, configured(minimal_config, declaration()))
    assert (await declared.chain(request)).total_length == 1


async def test_policy_replay_requires_the_same_request(graph_store, minimal_config):
    from sage.api.errors import EdgeAnchorPolicyViolationError

    a, b, c = map(_id, "abc")
    for doc in (a, b, c):
        await graph_store.insert_document(_make_doc(doc))
    before = GraphOpsService(graph_store, configured(minimal_config, declaration()))
    await before._create_edge(LinkRequest(source_id=c, target_id=a, edge_type="supersedes"))
    before = GraphOpsService(
        graph_store, configured(minimal_config, declaration("transitive_source"))
    )
    item = dict(source_id=c, target_id=b, edge_type="bills_for", source_valid_from_version=c)
    edge, created = await before._create_edge(LinkRequest(**item))
    assert created
    after = GraphOpsService(
        graph_store, configured(minimal_config, declaration("transitive_target"))
    )
    replay, created = await after._create_edge(LinkRequest(**item))
    assert replay.id == edge.id and not created
    # A different anchor is a different request, though the old policy allows it.
    with pytest.raises(EdgeAnchorPolicyViolationError):
        await after._create_edge(LinkRequest(**dict(item, source_valid_from_version=a)))
    with pytest.raises(EdgeAnchorPolicyViolationError):
        await after._create_edge_strict(LinkRequest(**item))

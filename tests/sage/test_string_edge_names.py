"""Runtime edge names and live vocabulary discovery (CAS-ADR-063)."""

from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient

from sage import mcp_server
from sage.adapters.interfaces import GraphStore
from sage.adapters.stubs import (
    StubAbstractionProvider,
    StubContentStore,
    StubEmbeddingProvider,
    StubGraphStore,
)
from sage.api.dependencies import get_graph_ops_service
from sage.app import create_app
from sage.models.edge_registry import EdgeTypeRegistry
from sage.models.enums import EdgeType
from sage.models.schemas import Edge, StagingEdge
from sage.services.graph_ops import GraphOpsService
from sage.services.maintenance import MaintenanceService
from tests.sage.conftest import (
    define_optional_edge_types,
    initialize_services_for_test,
    stored_test_edge,
)
from tests.sage.test_edge_type_discovery import _example, _read_vocabulary
from tests.sage.test_graph_ops import _eid, _id, _make_doc

_AUXILIARY_NAME = "implements_requirement"
_DESCRIPTION = "The source implements a requirement from the target."


@pytest.fixture
async def discovery_client(app_with_one_vault):
    async with AsyncClient(
        transport=ASGITransport(app=app_with_one_vault), base_url="http://test"
    ) as client:
        yield client


async def _add_auxiliary(store, *, writable=True):
    async with store._pool.connection() as conn:
        await conn.execute(
            "INSERT INTO edge_type_definitions "
            "(name, origin, resolution_policy, writable, description) "
            "VALUES (%s, 'auxiliary', 'transitive_both', %s, %s)",
            (_AUXILIARY_NAME, writable, _DESCRIPTION),
        )


def _seed_entries():
    return [entry for entry in _example()["entries"] if entry["origin"] != "auxiliary"]


@pytest.fixture
async def edge_pair(app_with_one_vault, minimal_config):
    """Ensure deterministic insertion order for a three-document chain."""
    services = app_with_one_vault.state.vault_registry[minimal_config.vault.id]
    source, middle, target = map(
        _id, ("string_name_source", "string_name_middle", "string_name_target")
    )
    for doc_id in (source, middle, target):
        await services.graph_store.insert_document(_make_doc(doc_id))
    now = datetime.now(timezone.utc)
    first = stored_test_edge(
        id=_eid("string_name_first"),
        source_id=source,
        target_id=middle,
        edge_type=EdgeType.REFERENCES,
        created_at=now,
    )
    second = stored_test_edge(
        id=_eid("string_name_second"),
        source_id=middle,
        target_id=target,
        edge_type=EdgeType.REFERENCES,
        created_at=now + timedelta(seconds=1),
    )
    for edge in (first, second):
        await services.graph_store.insert_edge(edge)
    return services, first, second


async def _add_nonmatching_edge(store: GraphStore, first: Edge, second: Edge) -> Edge:
    target = _id("string_name_other_target")
    await store.insert_document(_make_doc(target))
    edge = stored_test_edge(
        id=_eid("string_name_other"),
        source_id=first.source_id,
        target_id=target,
        edge_type=EdgeType.DEPENDS_ON,
        created_at=second.created_at + timedelta(seconds=1),
    )
    await store.insert_edge(edge)
    return edge


async def test_read_walk_and_search_results_unchanged_for_built_in_names(
    edge_pair,
    minimal_config,
):
    services, first, second = edge_pair
    vault_id = minimal_config.vault.id
    assert await services.graph_store.get_edge(first.id) == first
    other = await _add_nonmatching_edge(services.graph_store, first, second)

    unfiltered_walk = await mcp_server.traverse(vault_id=vault_id, start_id=first.source_id)
    assert any(
        node["document"]["id"] == other.target_id
        and node["edge"]["id"] == other.id
        and node["edge_counts"] == {"depends_on": 1}
        for node in unfiltered_walk["nodes"]
    )
    walk = await mcp_server.traverse(
        vault_id=vault_id, start_id=first.source_id, edge_type="references"
    )
    assert [
        (node["document"]["id"], node["edge"]["id"], node["depth"]) for node in walk["nodes"]
    ] == [
        (first.target_id, first.id, 1),
        (second.target_id, second.id, 2),
    ]
    assert [node["edge_counts"] for node in walk["nodes"]] == [{"references": 1}] * 2

    chain = await mcp_server.chain(
        vault_id=vault_id, document_id=first.target_id, edge_type="references"
    )
    assert [(entry["id"], entry["position"]) for entry in chain["chain"]] == [
        (second.target_id, 0),
        (first.target_id, 1),
        (first.source_id, 2),
    ]

    unfiltered_search = await mcp_server.search(vault_id=vault_id, target="edges")
    assert [(hit["edge_id"], hit["edge_type"]) for hit in unfiltered_search["results"]] == [
        (other.id, "depends_on"),
        (second.id, "references"),
        (first.id, "references"),
    ]
    search = await mcp_server.search(
        vault_id=vault_id, target="edges", filters={"edge_type": "references"}
    )
    assert search["total_available"] == 2
    assert [(hit["edge_id"], hit["edge_type"]) for hit in search["results"]] == [
        (second.id, "references"),
        (first.id, "references"),
    ]


@pytest.mark.parametrize(
    "reader", ["get", "search", "traverse", "filtered_traverse", "chain", "staging", "drift"]
)
async def test_reader_returns_an_edge_whose_name_is_outside_the_built_in_set(
    edge_pair,
    minimal_config,
    reader,
):
    services, first, second = edge_pair
    vault_id = minimal_config.vault.id
    store = services.graph_store
    other = await _add_nonmatching_edge(store, first, second)
    await _add_auxiliary(store)
    services.graph_ops_service._edge_type_registry = EdgeTypeRegistry.from_definitions(
        await store.list_edge_type_definitions()
    )
    await store.insert_staging_edge(
        StagingEdge(
            id=first.id,
            source_id=first.source_id,
            target_id=first.target_id,
            edge_type=EdgeType.REFERENCES,
            inference_evidence="Test evidence",
            created_at=first.created_at,
        )
    )
    async with store._pool.connection() as conn:
        await conn.execute(
            "UPDATE edges SET edge_type = %s WHERE id IN (%s, %s)",
            (_AUXILIARY_NAME, first.id, second.id),
        )
        await conn.execute(
            "UPDATE staging_edges SET edge_type = %s WHERE id = %s",
            (_AUXILIARY_NAME, first.id),
        )

    if reader == "get":
        edge = await store.get_edge(first.id)
        assert (edge.id, edge.edge_type) == (first.id, _AUXILIARY_NAME)
    elif reader == "search":
        search = await mcp_server.search(vault_id=vault_id, target="edges")
        assert [(hit["edge_id"], hit["edge_type"]) for hit in search["results"]] == [
            (other.id, "depends_on"),
            (second.id, _AUXILIARY_NAME),
            (first.id, _AUXILIARY_NAME),
        ]
        filtered = await mcp_server.search(
            vault_id=vault_id,
            target="edges",
            filters={"edge_type": _AUXILIARY_NAME},
        )
        assert filtered["total_available"] == 2
        assert [(hit["edge_id"], hit["edge_type"]) for hit in filtered["results"]] == [
            (second.id, _AUXILIARY_NAME),
            (first.id, _AUXILIARY_NAME),
        ]
    elif reader in ("traverse", "filtered_traverse"):
        params = {"edge_type": _AUXILIARY_NAME} if reader == "filtered_traverse" else {}
        walk = await mcp_server.traverse(vault_id=vault_id, start_id=first.source_id, **params)
        hits = [
            (node["document"]["id"], node["edge"]["edge_type"], node["edge_counts"])
            for node in walk["nodes"]
        ]
        expected = [
            (first.target_id, _AUXILIARY_NAME, {_AUXILIARY_NAME: 1}),
            (second.target_id, _AUXILIARY_NAME, {_AUXILIARY_NAME: 1}),
        ]
        if reader == "traverse":
            assert (other.target_id, "depends_on", {"depends_on": 1}) in hits
            hits = [hit for hit in hits if hit[0] != other.target_id]
        assert hits == expected
    elif reader == "chain":
        chain = await mcp_server.chain(
            vault_id=vault_id,
            document_id=first.source_id,
            edge_type=_AUXILIARY_NAME,
        )
        assert [entry["id"] for entry in chain["chain"]] == [
            second.target_id,
            first.target_id,
            first.source_id,
        ]
    elif reader == "staging":
        staging = await mcp_server.list_staging_edges(vault_id=vault_id)
        assert [(item["id"], item["edge_type"]) for item in staging["items"]] == [
            (first.id, _AUXILIARY_NAME)
        ]
    else:
        maintenance = MaintenanceService(vault_id, store, minimal_config, None, StubContentStore())
        raw_edge = next(
            edge
            for edge in await store.list_provenance_edges([_AUXILIARY_NAME])
            if edge["id"] == first.id
        )
        drift = await maintenance._classify_edge_for_drift(raw_edge)
        assert (drift.edge_id, drift.edge_type) == (first.id, _AUXILIARY_NAME)


async def test_every_description_in_discovery_is_not_blank(
    discovery_client, edge_pair, minimal_config
):
    services, _, _ = edge_pair
    vault_id = minimal_config.vault.id
    initial_entries = (await _read_vocabulary(discovery_client, vault_id))["entries"]
    assert initial_entries and all(entry["description"].strip() for entry in initial_entries)

    await _add_auxiliary(services.graph_store)
    entries = (await _read_vocabulary(discovery_client, vault_id))["entries"]
    descriptions = {entry["edge_type"]: entry["description"] for entry in entries}
    assert _AUXILIARY_NAME in descriptions
    assert all(description.strip() for description in descriptions.values())


async def test_discovery_of_a_vault_defining_the_three_optional_names_equals_the_example(
    discovery_client,
    edge_pair,
    minimal_config,
):
    services, _, _ = edge_pair
    store = services.graph_store
    vault_id = minimal_config.vault.id
    await define_optional_edge_types(store)
    vocabulary = await _read_vocabulary(discovery_client, vault_id)
    assert vocabulary["entries"] == _example()["entries"]

    new_description = "The source covers the requirements of the target."
    async with store._pool.connection() as conn:
        await conn.execute(
            "UPDATE edge_type_definitions SET description = %s WHERE name = 'covers'",
            (new_description,),
        )
    refreshed = await _read_vocabulary(discovery_client, vault_id)
    expected = _example()["entries"]
    next(entry for entry in expected if entry["edge_type"] == "covers")["description"] = (
        new_description
    )
    assert refreshed["entries"] == expected
    assert await mcp_server.list_edge_types(vault_id=vault_id) == refreshed


async def test_discovery_of_a_vault_with_no_auxiliary_definitions_returns_the_eight_built_in_entries(  # noqa: E501
    discovery_client,
    minimal_config,
):
    assert (await _read_vocabulary(discovery_client, minimal_config.vault.id))[
        "entries"
    ] == _seed_entries()


async def test_two_vaults_report_different_vocabularies(
    app_with_one_vault,
    discovery_client,
    minimal_config,
    tmp_path,
):
    vault_id = minimal_config.vault.id
    second_id = "test_edge_vocabulary_second"
    identity = minimal_config.vault.model_copy(
        update={
            "id": second_id,
            "brain_root": str(tmp_path / "second_brain"),
        }
    )
    config = minimal_config.model_copy(update={"vault": identity})
    registry = app_with_one_vault.state.vault_registry
    async with initialize_services_for_test(
        config,
        content_store=StubContentStore(),
        embedding_provider=StubEmbeddingProvider(),
        abstraction_provider=StubAbstractionProvider(),
    ) as secondary:
        await _add_auxiliary(secondary.graph_store)
        registry[second_id] = secondary
        try:
            first = (await _read_vocabulary(discovery_client, vault_id))["entries"]
            second = (await _read_vocabulary(discovery_client, second_id))["entries"]
        finally:
            del registry[second_id]
    assert second == [
        *first[:-2],
        {
            "edge_type": _AUXILIARY_NAME,
            "origin": "auxiliary",
            "resolution_policy": "transitive_both",
            "writable": True,
            "description": _DESCRIPTION,
        },
        *first[-2:],
    ]
    assert first == _seed_entries()


async def test_discovery_lists_a_not_writable_row_with_writable_false(
    discovery_client,
    edge_pair,
    minimal_config,
):
    services, _, _ = edge_pair
    await _add_auxiliary(services.graph_store, writable=False)
    vocabulary = await _read_vocabulary(discovery_client, minimal_config.vault.id)
    matching = [row for row in vocabulary["entries"] if row["edge_type"] == _AUXILIARY_NAME]
    assert [row["writable"] for row in matching] == [False]


@pytest.mark.parametrize("read", ["traverse", "chain", "search"])
async def test_undeclared_name_is_refused_on_traverse_chain_and_search_filter(
    edge_pair,
    minimal_config,
    read,
):
    _, first, _ = edge_pair
    name = _AUXILIARY_NAME
    vault_id = minimal_config.vault.id
    if read == "traverse":
        response = await mcp_server.traverse(
            vault_id=vault_id, start_id=first.source_id, edge_type=name
        )
    elif read == "chain":
        response = await mcp_server.chain(
            vault_id=vault_id, document_id=first.source_id, edge_type=name
        )
    else:
        response = await mcp_server.search(
            vault_id=vault_id, target="edges", filters={"edge_type": name}
        )
    assert (response["error"], response["detail"]) == (
        "undeclared_edge_type",
        {"edge_type": name},
    )


@pytest.mark.parametrize("bad_type", [42, ["references"]])
@pytest.mark.parametrize("operation", ["edges", "traverse", "chain"])
async def test_non_string_edge_type_is_refused_at_the_boundary(minimal_config, operation, bad_type):
    source, target = _id("boundary_source"), _id("boundary_target")
    body = {
        "edges": {"items": [{"edge_type": bad_type, "source_id": source, "target_id": target}]},
        "traverse": {"edge_type": bad_type, "start_id": source},
        "chain": {"edge_type": bad_type, "document_id": source},
    }[operation]
    app = create_app(config=minimal_config)
    app.state.vault_registry = {minimal_config.vault.id: None}
    app.dependency_overrides[get_graph_ops_service] = lambda: GraphOpsService(
        StubGraphStore(), minimal_config
    )
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        response = await client.post(
            f"/sage_vaults/{minimal_config.vault.id}/{operation}", json=body
        )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "invalid_parameter"

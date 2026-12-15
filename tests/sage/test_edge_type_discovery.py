"""The effective built-in edge vocabulary published by CAS-ADR-063."""

import json
from pathlib import Path

import pytest
import yaml
from httpx import ASGITransport, AsyncClient

from sage import mcp_server
from sage.models.enums import ResolutionPolicy
from sage.services._dry_run import DRY_RUN_SENTINEL_EDGE_ID
from tests.sage.conftest import define_optional_edge_types
from tests.sage.test_lifecycle import _id, _make_doc
from tests.sage.test_wire_shape_conformance import _validator_for

_SAGE_CONTRACT = Path(__file__).resolve().parents[2] / "docs" / "fs" / "sage"
_EXAMPLE = _SAGE_CONTRACT / "examples" / "edge_vocabulary.example.json"
_CORE_OPENAPI = _SAGE_CONTRACT / "sage_core_api.openapi.yaml"

_STANDARD = {"depends_on", "derived_from", "merged_from", "references", "retracts", "supersedes"}
_AUXILIARY = {"bundles_with", "covers", "instantiated_from"}
_RESERVED = {"authoritative_for", "sync_target"}


@pytest.fixture
async def discovery_client(app_with_one_vault):
    transport = ASGITransport(app=app_with_one_vault)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def _read_vocabulary(client, vault_id):
    response = await client.get(f"/sage_vaults/{vault_id}/edge-types")
    assert response.status_code == 200, response.text
    return response.json()


def _example():
    return json.loads(_EXAMPLE.read_text(encoding="utf-8"))


async def test_create_edges_accepts_writable_builtin_names_and_refuses_reserved(
    app_with_one_vault, minimal_config
):
    vault_id = minimal_config.vault.id
    services = app_with_one_vault.state.vault_registry[vault_id]
    source, target, seed_target = map(
        _id, ["discovery_source", "discovery_target", "discovery_seed"]
    )
    for document_id in (source, target, seed_target):
        await services.graph_store.insert_document(_make_doc(document_id))

    services.graph_ops_service._edge_type_registry = await define_optional_edge_types(
        services.graph_store
    )

    seed = await mcp_server.create_edges(
        vault_id=vault_id,
        items=[
            {
                "edge_type": "references",
                "source_id": source,
                "target_id": seed_target,
                "source_valid_from_version": source,
                "target_valid_from_version": seed_target,
            }
        ],
        response_mode="full",
    )
    assert seed["success_count"] == 1, seed
    retracted_edge_id = seed["results"][0]["edge"]["id"]

    both_anchors = {"bundles_with", "covers", "depends_on", "instantiated_from", "references"}
    items = []
    for name in sorted(_STANDARD | _AUXILIARY | _RESERVED):
        item = {"edge_type": name, "source_id": source, "target_id": target}
        if name in both_anchors:
            item.update(source_valid_from_version=source, target_valid_from_version=target)
        elif name == "derived_from":
            item["source_valid_from_version"] = source
        elif name == "retracts":
            item.pop("target_id")
            item.update(
                source_valid_from_version=source,
                retracted_edge_id=retracted_edge_id,
            )
        items.append(item)

    result = await mcp_server.create_edges(
        vault_id=vault_id, items=items, dry_run=True, response_mode="full"
    )
    assert result["dry_run"] is True
    assert result["total"] == 11
    by_name = {entry["edge_type"]: entry for entry in result["results"]}
    assert set(by_name) == _STANDARD | _AUXILIARY | _RESERVED
    for name in sorted(_STANDARD | _AUXILIARY):
        entry = by_name[name]
        assert entry["status"] == "success", entry
        assert entry["created"] is True, entry
        assert entry["edge"]["id"] == DRY_RUN_SENTINEL_EDGE_ID, entry
    for name in sorted(_RESERVED):
        entry = by_name[name]
        assert entry["status"] == "error", entry
        assert entry["error"]["error"] == "tbd_policy_edge", entry


async def test_list_edge_types_equals_the_shared_example(
    discovery_client, app_with_one_vault, minimal_config
):
    store = app_with_one_vault.state.vault_registry[minimal_config.vault.id].graph_store
    await define_optional_edge_types(store)
    body = await _read_vocabulary(discovery_client, minimal_config.vault.id)
    assert body["entries"] == _example()["entries"]


async def test_list_edge_types_tool_equals_the_route(
    app_with_one_vault, discovery_client, minimal_config, tool_payload
):
    vault_id = minimal_config.vault.id
    server = app_with_one_vault.state.mcp_mounts["/mcp"]
    tool_result = tool_payload(await server.call_tool("list_edge_types", {"vault_id": vault_id}))
    assert tool_result == await _read_vocabulary(discovery_client, vault_id)


def test_shared_example_validates_against_the_published_component():
    example = _example()
    spec = yaml.safe_load(_CORE_OPENAPI.read_text(encoding="utf-8"))
    _validator_for(spec, "EdgeVocabulary").validate(example)


async def test_shared_example_matches_the_builtin_registry(graph_store):
    entries = _example()["entries"]
    seeded = await graph_store.list_edge_type_definitions()
    example_seeds = [entry for entry in entries if entry["origin"] != "auxiliary"]
    assert {row.edge_type for row in seeded} == _STANDARD | _RESERVED
    assert sorted(
        (row.model_dump(mode="json") for row in seeded), key=lambda row: row["edge_type"]
    ) == sorted(example_seeds, key=lambda row: row["edge_type"])

    optional = [entry for entry in entries if entry["origin"] == "auxiliary"]
    assert len(optional) == len(_AUXILIARY)
    assert {row["edge_type"] for row in optional} == _AUXILIARY
    for entry in optional:
        assert entry["resolution_policy"] == ResolutionPolicy.TRANSITIVE_BOTH
        assert entry["writable"] is True


def test_edge_vocabulary_descriptions_are_never_blank():
    for entry in _example()["entries"]:
        assert entry["description"].strip(), entry


async def test_list_edge_types_read_meta_carries_the_config_fingerprint(
    app_with_one_vault, discovery_client, minimal_config
):
    vault_id = minimal_config.vault.id
    body = await _read_vocabulary(discovery_client, vault_id)
    live_config = app_with_one_vault.state.vault_registry[vault_id].config
    assert body["read_meta"]["vault_config_fingerprint"] == live_config.fingerprint()


async def test_list_edge_types_refusals(discovery_client, minimal_config):
    vault_id = minimal_config.vault.id
    cases = [
        ("/sage_vaults/unknown_vault/edge-types", 404, "vault_not_found"),
        ("/sage_vaults/bad%20vault/edge-types", 400, "invalid_vault_id"),
        (f"/sage_vaults/{vault_id}/edge-types?unexpected=1", 400, "unknown_parameter"),
    ]
    for path, status, code in cases:
        response = await discovery_client.get(path)
        assert response.status_code == status, (path, response.text)
        assert response.json()["code"] == code, (path, response.text)

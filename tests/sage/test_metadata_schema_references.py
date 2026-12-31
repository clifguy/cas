"""References in a doc_type's ``metadata_schema`` resolve within that schema.

Covers TEST-SAGE-BH-211 and TEST-SAGE-BH-212. A schema may refer to itself, to
the resources it bundles and to the published JSON Schema dialects. Nothing
else is looked up: a configuration carrying such a reference is refused, and a
stored one that still carries it refuses the payload instead of retrieving.
"""

from __future__ import annotations

import io
import json
from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient

from sage.app import _initialize_services, create_app
from sage.config import VaultConfig
from sage.services.vault_registry import VaultRegistryService
from sage.vault_management import bound_vault_root
from tests.helpers.pipeline_wait import drain_vaults

_OUTSIDE = "https://schemas.example/other.json"


@pytest.fixture
def retrieved(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every retrieval the validator makes; each is answered with a schema.

    Answering keeps a missing guard visible as a retrieval that succeeded,
    rather than as a network error that also ends in a refusal.
    """
    seen: list[str] = []

    def answer(request, *args, **kwargs):
        seen.append(request.full_url)
        return io.BytesIO(json.dumps({"type": "string"}).encode())

    monkeypatch.setattr("urllib.request.urlopen", answer)
    return seen


def _doc_types(schema: dict) -> dict:
    return {"doc_types": [{"value": "note", "label": "Note", "metadata_schema": schema}]}


def _property(schema: dict, **root: object) -> dict:
    return {"type": "object", "properties": {"f": schema}, **root}


@pytest.fixture
async def client(
    minimal_vault_config_dict, declare_vault, tmp_vault_dir, request
) -> AsyncIterator[AsyncClient]:
    """The composed application; a parameter is the schema its vault was stored with."""
    if hasattr(request, "param"):
        minimal_vault_config_dict["document_types"] = _doc_types(request.param)
    config = VaultConfig.model_validate(minimal_vault_config_dict)
    app = create_app(config=config)
    generation = await declare_vault(config.model_dump(mode="json"))
    await _initialize_services(app, config, from_declaration=True)
    app.state.vault_registry[config.vault.id].config_generation = generation
    (tmp_vault_dir / "sources" / "n.md").write_text("# N\n\nBody.")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http
    try:
        await drain_vaults(app.state.vault_registry)
    finally:
        for services in app.state.vault_registry.values():
            services.close_timing()
            await services.close_storage()


_REFUSED = {
    "absolute": (_property({"$ref": _OUTSIDE}), _OUTSIDE),
    "relative": (_property({"$ref": "other.json#/a"}), "other.json#/a"),
    "against-the-schema-id": (
        _property({"$ref": "other.json"}, **{"$id": "https://schemas.example/root.json"}),
        "other.json",
    ),
    "dynamic": (_property({"$dynamicRef": _OUTSIDE}), _OUTSIDE),
    "in-a-definition": (
        _property({"$ref": "#/$defs/a"}, **{"$defs": {"a": {"items": {"$ref": _OUTSIDE}}}}),
        _OUTSIDE,
    ),
    "behind-an-unknown-keyword": (
        _property({"$ref": "#/shared/a"}, shared={"a": {"$ref": _OUTSIDE}}),
        _OUTSIDE,
    ),
    "names-nothing": (_property({"$ref": "#/$defs/missing"}), "#/$defs/missing"),
    "malformed-pointer": (_property({"$ref": "#/allOf/x"}, allOf=[{}]), "#/allOf/x"),
}

_ACCEPTED = {
    "pointer": _property({"$ref": "#/$defs/a"}, **{"$defs": {"a": {"type": "string"}}}),
    "anchor": _property({"$ref": "#a"}, **{"$defs": {"x": {"$anchor": "a", "type": "string"}}}),
    "bundled": _property(
        {"$ref": "https://schemas.example/b.json"},
        **{"$defs": {"b": {"$id": "https://schemas.example/b.json", "type": "string"}}},
    ),
    "relative-to-a-bundled-id": _property(
        {"type": "string"},
        **{
            "$defs": {
                "b": {
                    "$id": "https://schemas.example/d/b.json",
                    "items": {"$ref": "c.json"},
                    "$defs": {"c": {"$id": "c.json", "type": "string"}},
                }
            }
        },
    ),
    "dialect": _property({"$ref": "https://json-schema.org/draft/2020-12/schema"}),
    "recursive": _property({"$ref": "#"}),
    "property-of-that-name": {"type": "object", "properties": {"$ref": {"type": "string"}}},
    "data": _property({"const": {"$ref": _OUTSIDE}}),
}


@pytest.mark.parametrize(("schema", "named"), _REFUSED.values(), ids=_REFUSED)
async def test_update_refuses_a_reference_it_does_not_resolve(client, retrieved, schema, named):
    """The refusal names the doc_type and the reference, and changes nothing."""
    before = (await client.get("/sage_vaults/test_vault/config")).json()

    response = await client.put(
        "/sage_vaults/test_vault/config", json={"document_types": _doc_types(schema)}
    )

    assert response.status_code == 400, response.text
    assert response.json()["code"] == "vault_config_validation_error"
    [error] = response.json()["detail"]["errors"]
    assert "'note'" in error
    assert repr(named) in error
    assert retrieved == []
    assert (await client.get("/sage_vaults/test_vault/config")).json() == before


@pytest.mark.parametrize("schema", _ACCEPTED.values(), ids=_ACCEPTED)
async def test_update_accepts_a_reference_within_the_schema(client, retrieved, schema):
    response = await client.put(
        "/sage_vaults/test_vault/config", json={"document_types": _doc_types(schema)}
    )

    assert response.status_code == 200, response.text
    assert retrieved == []


async def test_create_refuses_a_reference_it_does_not_resolve(client, retrieved):
    config = VaultRegistryService.get_default_config("refs", "Refs", "testuser")
    root = bound_vault_root() / "refs"
    config["vault"] |= {"storage_root": str(root / "sources"), "brain_root": str(root / "brain")}
    config["document_types"]["doc_types"][0]["metadata_schema"] = _property({"$ref": _OUTSIDE})

    response = await client.post("/sage_vaults", json={"config": config})

    assert response.status_code == 400, response.text
    assert response.json()["code"] == "vault_config_validation_error"
    assert _OUTSIDE in response.json()["detail"]["errors"][0]
    assert retrieved == []
    assert not root.exists()


@pytest.mark.parametrize("client", [_property({"$ref": _OUTSIDE})], indirect=True)
async def test_a_stored_reference_is_not_retrieved(client, retrieved):
    """The vault still serves; the payload that needs the reference is refused."""
    ingest = "/sage_vaults/test_vault/documents"
    source = {"source": "n.md", "source_type": "markdown", "metadata": {"doc_type": "note"}}

    refused = await client.post(ingest, json={**source, "tier3_metadata": {"f": "x"}})
    stored = await client.post(ingest, json=source)
    assert stored.status_code in (200, 201), stored.text
    document = stored.json()["document"]["id"]
    patched = await client.post(
        "/sage_vaults/test_vault/metadata",
        json={"items": [{"document_id": document, "tier3_metadata": {"set": {"f": "x"}}}]},
    )

    assert refused.status_code == 400, refused.text
    body = refused.json()
    assert body["code"] == "tier3_schema_violation"
    assert _OUTSIDE in body["detail"]["message"]
    [item] = patched.json()["results"]
    assert item["status"] == "error"
    assert "tier3_schema_violation" in json.dumps(item)
    assert _OUTSIDE in json.dumps(item)
    assert retrieved == []

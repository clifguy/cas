"""A ``metadata_schema`` that cannot be applied refuses what needs it.

Covers TEST-SAGE-BH-211 to TEST-SAGE-BH-213. A schema may refer to itself, to
the resources it bundles and to the published JSON Schema dialects; nothing
else is looked up. A payload or filter that needs a reference to anything
else, or a part of the schema that is not valid, gets a typed refusal.
"""

from __future__ import annotations

import io
import json
from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient

from sage.api.errors import InvalidFilterShapeError
from sage.app import _initialize_services, create_app
from sage.config import VaultConfig
from sage.services._tier3_query import normalize_tier3_filter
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


_INGEST = "/sage_vaults/test_vault/documents"
_SOURCE = {"source": "n.md", "source_type": "markdown", "metadata": {"doc_type": "note"}}
_STRING_ARRAY = "https://json-schema.org/draft/2020-12/meta/validation#/$defs/stringArray"


def _shared(target: object) -> dict:
    """A schema whose property ``f`` is ``target``, kept where nothing checks it."""
    return _property({"$ref": "#/shared/a"}, shared={"a": target})


async def _filter(client: AsyncClient, operand: object):
    return await client.post(
        "/sage_vaults/test_vault/discover",
        json={"mode": "catalog", "filters": {"tier3_metadata": {"f": operand}}},
    )


#: Each schema a vault can be stored with, and what the refusal says of it.
_UNUSABLE = {
    "outside": (_property({"$ref": _OUTSIDE}), repr(_OUTSIDE)),
    "outside-relative": (_property({"$ref": "other.json#/a"}), repr("other.json#/a")),
    "outside-dynamic": (_property({"$dynamicRef": _OUTSIDE}), repr(_OUTSIDE)),
    "missing-pointer": (_property({"$ref": "#/$defs/missing"}), repr("#/$defs/missing")),
    "missing-anchor": (_property({"$ref": "#nope"}), repr("#nope")),
    "missing-in-a-bundled-schema": (
        _property(
            {"$ref": "https://schemas.example/b.json#/$defs/a"},
            **{"$defs": {"a": {}, "b": {"$id": "https://schemas.example/b.json"}}},
        ),
        repr("https://schemas.example/b.json#/$defs/a"),
    ),
    "missing-anchor-in-a-bundled-schema": (
        _property(
            {"$ref": "https://schemas.example/b.json#a"},
            **{"$defs": {"a": {"$anchor": "a"}, "b": {"$id": "https://schemas.example/b.json"}}},
        ),
        repr("https://schemas.example/b.json#a"),
    ),
    "malformed-pointer": (_property({"$ref": "#/allOf/x"}, allOf=[{}]), "ValueError"),
    "through-a-boolean": (
        _property({"$ref": "#/$defs/a/items"}, **{"$defs": {"a": True}}),
        "TypeError",
    ),
    "unknown-type": (_shared({"type": "text"}), "UnknownType"),
    "bad-pattern": (_shared({"pattern": "("}), "PatternError"),
    "oversized-pattern": (_shared({"pattern": "a{99999999999999999999}"}), "OverflowError"),
    "not-a-schema": (_shared("text"), "AttributeError"),
    "to-itself": (_property({"$ref": "#/properties/f"}), "RecursionError"),
}


@pytest.mark.parametrize(
    ("client", "named"), _UNUSABLE.values(), ids=_UNUSABLE, indirect=["client"]
)
async def test_a_schema_that_cannot_be_applied_refuses_the_payload(client, retrieved, named):
    """The vault serves; ingest, dry run and update are each refused, typed."""
    payload = {"tier3_metadata": {"f": "x"}}

    refused = await client.post(_INGEST, json={**_SOURCE, **payload})
    rehearsed = await client.post(_INGEST, json={**_SOURCE, **payload, "dry_run": True})
    stored = await client.post(_INGEST, json=_SOURCE)
    assert stored.status_code in (200, 201), stored.text
    patched = await client.post(
        "/sage_vaults/test_vault/metadata",
        json={
            "items": [
                {
                    "document_id": stored.json()["document"]["id"],
                    "tier3_metadata": {"set": {"f": "x"}},
                }
            ]
        },
    )

    for response in (refused, rehearsed):
        assert response.status_code == 400, response.text
        assert response.json()["code"] == "tier3_schema_violation"
        assert named in response.json()["detail"]["message"]
        assert "instance" not in response.json()["detail"]
    assert patched.status_code == 200, patched.text
    [item] = patched.json()["results"]
    assert item["status"] == "error"
    assert "tier3_schema_violation" in json.dumps(item)
    assert named in json.dumps(item)
    assert retrieved == []


async def test_a_configuration_with_an_outside_reference_is_saved_unread(client, retrieved):
    """Saving neither looks the reference up nor refuses it."""
    response = await client.put(
        "/sage_vaults/test_vault/config",
        json={"document_types": _doc_types(_property({"$ref": _OUTSIDE}))},
    )

    assert response.status_code == 200, response.text
    assert retrieved == []


_USABLE = {
    "pointer": _property({"$ref": "#/$defs/a"}, **{"$defs": {"a": {"type": "array"}}}),
    "anchor": _property({"$ref": "#a"}, **{"$defs": {"x": {"$anchor": "a", "type": "array"}}}),
    "bundled": _property(
        {"$ref": "https://schemas.example/b.json"},
        **{"$defs": {"b": {"$id": "https://schemas.example/b.json", "type": "array"}}},
    ),
    "bundled-under-an-older-dialect": _property(
        {"$ref": "https://schemas.example/b.json"},
        **{
            "$schema": "http://json-schema.org/draft-07/schema#",
            "$defs": {"b": {"$id": "https://schemas.example/b.json", "type": "array"}},
        },
    ),
    "dialect": _property({"$ref": _STRING_ARRAY}),
}


@pytest.mark.parametrize("client", _USABLE.values(), ids=_USABLE, indirect=True)
async def test_a_reference_within_reach_is_followed(client, retrieved):
    """The referred declaration decides: a list is accepted and a string refused."""
    refused = await client.post(_INGEST, json={**_SOURCE, "tier3_metadata": {"f": "x"}})
    accepted = await client.post(_INGEST, json={**_SOURCE, "tier3_metadata": {"f": ["x"]}})

    assert refused.status_code == 400, refused.text
    assert "is not of type 'array'" in refused.json()["detail"]["message"]
    assert accepted.status_code in (200, 201), accepted.text
    assert (await _filter(client, {"contains": "x"})).status_code == 200
    assert retrieved == []


@pytest.mark.parametrize(
    "client",
    [_property({"$ref": "#"}), _shared({"type": "text"})],
    ids=["sound-schema", "unsound-schema"],
    indirect=True,
)
async def test_a_payload_nested_too_deeply_is_refused(client):
    """The refusal leaves out the value, which is too deep to send back."""
    deep: dict = {}
    for _ in range(400):
        deep = {"f": deep}

    refused = await client.post(_INGEST, json={**_SOURCE, "tier3_metadata": deep})
    stored = (await client.post(_INGEST, json=_SOURCE)).json()["document"]["id"]
    patched = await client.post(
        "/sage_vaults/test_vault/metadata",
        json={"items": [{"document_id": stored, "tier3_metadata": {"set": deep}}]},
    )

    assert refused.status_code == 400, refused.text
    assert refused.json()["code"] == "tier3_schema_violation"
    assert "instance" not in refused.json()["detail"]
    [item] = patched.json()["results"]
    assert "tier3_schema_violation" in json.dumps(item)
    assert "instance" not in json.dumps(item)


_UNREADABLE = {
    "outside": _property({"$ref": _OUTSIDE}),
    "malformed-pointer": _property({"$ref": "#/allOf/x"}, allOf=[{}]),
    "malformed-type": _shared({"type": [{}]}),
    "malformed-format": _shared({"type": "string", "format": ["date"]}),
    "malformed-enum": _shared({"type": "array", "items": {"enum": 5}}),
    "malformed-union": _shared({"type": "array", "items": {"anyOf": 7}}),
    "malformed-item-types": _shared({"type": "array", "items": {"type": ["string", 5]}}),
    "element-of-unknown-type": _shared({"type": "array", "items": {"type": "text"}}),
    "element-reference": _property({"type": "array", "items": {"$ref": "#/allOf/x"}}, allOf=[{}]),
}


@pytest.mark.parametrize("client", _UNREADABLE.values(), ids=_UNREADABLE, indirect=True)
@pytest.mark.parametrize("operand", [{"contains": 1}, {"gt": "2026-01-01"}], ids=["list", "range"])
async def test_a_declaration_that_cannot_be_read_takes_no_operators(client, retrieved, operand):
    response = await _filter(client, operand)

    assert response.status_code == 400, response.text
    assert response.json()["code"] == "invalid_filter_shape"
    assert (await _filter(client, "x")).status_code == 200
    assert retrieved == []


async def test_a_declaration_that_cannot_be_read_leaves_other_doc_types_alone(
    minimal_vault_config_dict,
):
    """Every doc_type is read when none is named, so one must not fail the rest."""
    unreadable = _property(
        {"$ref": "#/shared/a"},
        **{"$id": "https://schemas.example/root.json", "shared": {"a": {"$id": "http://[bad"}}},
    )
    minimal_vault_config_dict["document_types"] = {
        "doc_types": [
            {"value": "note", "label": "Note", "metadata_schema": unreadable},
            {
                "value": "memo",
                "label": "Memo",
                "metadata_schema": {
                    "type": "object",
                    "properties": {"g": {"type": "array", "items": {"type": "string"}}},
                },
            },
        ]
    }
    config = VaultConfig.model_validate(minimal_vault_config_dict)

    [predicate] = normalize_tier3_filter(config, {"g": {"contains": "x"}}, None)["g"]

    assert predicate.doc_types == ("memo",)
    with pytest.raises(InvalidFilterShapeError):
        normalize_tier3_filter(config, {"f": {"contains": "x"}}, None)

"""Text the database cannot hold, or a reply cannot carry, in a write call.

Postgres stores neither a NUL character nor an unpaired surrogate, and a reply
that quotes an unpaired surrogate cannot be encoded. Text that would be stored
is refused before any item is applied. Text that is only compared and quoted
back costs its own item, and the reply is sent.
"""

import json

import pytest
from pydantic import TypeAdapter, ValidationError

from sage import mcp_server
from sage.api.errors import _TYPED_ALIAS_CODES, validation_error_envelope
from sage.models import schemas
from sage.models.schemas import Document
from tests.sage.test_batch_ingest_endpoint import _client, batch_app  # noqa: F401
from tests.sage.test_lifecycle_doc_type_scoping import _doc

BAD = {"nul": "a\x00b", "surrogate": "a\ud800b"}
SURFACES = ["rest", "mcp"]

STORED = {
    "title": lambda bad: ({"title": bad}, "title"),
    "version_label": lambda bad: ({"version_label": bad}, "version_label"),
    "project": lambda bad: ({"project": bad}, "project"),
    "authority_scope": lambda bad: ({"authority_scope": bad}, "authority_scope"),
    "tag": lambda bad: ({"tags": {"add": [bad]}}, "tags.add.0"),
    "typed_value": lambda bad: ({"tier3_metadata": {"set": {"k": [bad]}}}, "tier3_metadata.set"),
    "typed_key": lambda bad: ({"tier3_metadata": {"set": {bad: 1}}}, "tier3_metadata.set"),
}

QUOTED = {
    "action": ("lifecycles", lambda bad: {"action": bad}, "invalid_action"),
    "doc_type": ("metadata", lambda bad: {"doc_type": bad}, "invalid_doc_type"),
    "expected_version": ("metadata", lambda bad: {"expected_version": bad}, "stale_read"),
    "removed_tag": ("metadata", lambda bad: {"tags": {"remove": [bad]}}, "tags_remove_conflict"),
    "unset_key": (
        "metadata",
        lambda bad: {"tier3_metadata": {"unset": [bad]}},
        "tier3_unset_conflict",
    ),
}

TOOLS = {"lifecycles": "update_lifecycles", "metadata": "update_metadata", "edges": "create_edges"}


@pytest.fixture
def minimal_vault_config_dict(minimal_vault_config_dict):
    """The shared vault, with typed metadata that any key satisfies on ``note``."""
    note = minimal_vault_config_dict["document_types"]["doc_types"][0]
    note["metadata_schema"] = {"type": "object", "additionalProperties": True}
    return minimal_vault_config_dict


@pytest.fixture
async def vault(batch_app):  # noqa: F811
    app, vault_id, _config = batch_app
    store = mcp_server._vaults[vault_id].graph_store
    docs: list[Document] = [_doc(name, "note") for name in ("good", "bad")]
    for doc in docs:
        await store.insert_document(doc)
    return app, vault_id, store, docs[0].id, docs[1].id


async def _tool(name, arguments):
    """Call an MCP tool; the reply must encode, as the transport encodes it."""
    raw = await mcp_server.mcp.call_tool(name, arguments)
    text = (raw[0] if isinstance(raw, tuple) else raw)[0].text
    text.encode("utf-8")
    return json.loads(text)


async def _call(surface, app, vault_id, path, items):
    """The reply body of a bulk call, with REST's refusal code under ``error``."""
    if surface == "mcp":
        return await _tool(TOOLS[path], {"vault_id": vault_id, "items": items})
    async with _client(app) as client:
        response = await client.post(
            f"/sage_vaults/{vault_id}/{path}",
            content=json.dumps({"items": items}),
            headers={"content-type": "application/json"},
        )
    body = response.json()
    return body | {"error": body["code"]} if "code" in body else body


def _assert_refused(body, location):
    assert body.get("error") == "invalid_parameter", body
    assert body["detail"]["parameter"].endswith(location), body


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("text", BAD.values(), ids=BAD)
@pytest.mark.parametrize("field", STORED)
async def test_stored_metadata_is_refused_before_any_item_is_applied(vault, surface, text, field):
    app, vault_id, store, good, bad = vault
    patch, location = STORED[field](text)
    items = [{"document_id": good, "title": "New"}, {"document_id": bad, **patch}]
    _assert_refused(await _call(surface, app, vault_id, "metadata", items), location)
    assert (await store.get_document(good)).title != "New"


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("number", [float("nan"), float("inf")], ids=["nan", "infinity"])
async def test_a_non_finite_number_is_refused_the_same_way(vault, surface, number):
    app, vault_id, store, good, bad = vault
    patch = {"tier3_metadata": {"set": {"k": number}}}
    items = [{"document_id": good, "title": "New"}, {"document_id": bad, **patch}]
    _assert_refused(await _call(surface, app, vault_id, "metadata", items), "tier3_metadata.set")
    assert (await store.get_document(good)).title != "New"


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("text", BAD.values(), ids=BAD)
async def test_a_relocation_address_is_refused_the_same_way(vault, surface, text):
    app, vault_id, store, good, bad = vault
    pointer = {
        "vault_id": "elsewhere",
        "document_id": good,
        "server_address": text,
        "source_content_hash": (await store.get_document(bad)).source_content_hash,
        "relocated_at": "2026-01-01T00:00:00Z",
    }
    items = [
        {"document_id": good, "action": "complete"},
        {"document_id": bad, "action": "relocate", "relocated_to": pointer},
    ]
    _assert_refused(await _call(surface, app, vault_id, "lifecycles", items), "server_address")
    assert (await store.get_document(good)).lifecycle_status == "active"


def _links(good, bad, **extra):
    link = {
        "source_id": good,
        "target_id": bad,
        "edge_type": "references",
        "source_valid_from_version": good,
        "target_valid_from_version": bad,
    }
    other = {
        "source_id": bad,
        "target_id": good,
        "edge_type": "references",
        "source_valid_from_version": bad,
        "target_valid_from_version": good,
    }
    return [link, other | extra]


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("text", BAD.values(), ids=BAD)
@pytest.mark.parametrize("field", ["notes", "rationale"])
async def test_link_text_is_refused_before_any_edge_is_written(vault, surface, text, field):
    app, vault_id, store, good, bad = vault
    body = await _call(surface, app, vault_id, "edges", _links(good, bad, **{field: text}))
    _assert_refused(body, field)
    assert await store.find_edge_by_natural_key(good, bad, "references") is None


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("text", BAD.values(), ids=BAD)
@pytest.mark.parametrize("field", QUOTED)
async def test_quoted_text_costs_only_its_own_item(vault, surface, text, field):
    app, vault_id, store, good, bad = vault
    path, patch, code = QUOTED[field]
    ok = {"action": "complete"} if path == "lifecycles" else {"title": "New"}
    items = [{"document_id": bad, **patch(text)}, {"document_id": good, **ok}]
    body = await _call(surface, app, vault_id, path, items)
    assert [item["status"] for item in body["results"]] == ["error", "success"], body
    assert body["results"][0]["error"]["error"] == code
    applied = await store.get_document(good)
    assert (applied.lifecycle_status == "completed") or (applied.title == "New")


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("text", BAD.values(), ids=BAD)
async def test_an_unknown_edge_type_costs_only_its_own_item(vault, surface, text):
    app, vault_id, store, good, bad = vault
    items = _links(good, bad, edge_type=text)[::-1]
    body = await _call(surface, app, vault_id, "edges", items)
    assert [item["status"] for item in body["results"]] == ["error", "success"], body
    assert body["results"][0]["error"]["error"] == "undeclared_edge_type"
    assert await store.find_edge_by_natural_key(good, bad, "references")


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize(
    ("path", "patch", "code"),
    [
        ("metadata", {"document_date": BAD["surrogate"]}, "invalid_document_date"),
        ("metadata", {"document_id": BAD["surrogate"]}, "invalid_document_id"),
        ("lifecycles", {"successor_id": BAD["surrogate"]}, "invalid_document_id"),
        ("edges", {"synced_from_content_hash": BAD["surrogate"]}, "invalid_sha256"),
    ],
    ids=["date", "id", "successor", "hash"],
)
async def test_a_malformed_value_is_refused_with_its_own_code(vault, surface, path, patch, code):
    """An unpaired surrogate must not stop the refusal from being rendered."""
    app, vault_id, _store, good, bad = vault
    if path == "edges":
        items = _links(good, bad, **patch)
    else:
        items = [{"document_id": bad, **({"action": "supersede"} if path == "lifecycles" else {})}]
        items[0] |= patch
    body = await _call(surface, app, vault_id, path, items)
    assert body.get("error") == code, body


@pytest.mark.parametrize("alias", ["DocumentIdStr", "EdgeIdStr", "Sha256Str", "VaultIdStr"])
def test_every_shaped_value_can_be_refused(alias):
    with pytest.raises(ValidationError) as refused:
        TypeAdapter(getattr(schemas, alias)).validate_python(BAD["surrogate"])
    error = validation_error_envelope(refused.value)
    assert error.code in _TYPED_ALIAS_CODES
    assert r"a\ud800b" in error.detail.values()
    json.dumps(error.detail | {"message": error.message}, ensure_ascii=False).encode("utf-8")


async def _ingest(vault_id, tmp_path, **arguments):
    source = tmp_path / "a.md"
    source.write_text("# a\n\nbody")
    return await _tool(
        "ingest_document", {"vault_id": vault_id, "source": str(source), **arguments}
    )


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("text", BAD.values(), ids=BAD)
@pytest.mark.parametrize("field", ["metadata", "tier3_metadata", "created_by"])
async def test_ingest_refuses_text_it_would_store(vault, tmp_path, text, field, dry_run):
    _app, vault_id, store, _good, _bad = vault
    value = text if field == "created_by" else {"title": text}
    body = await _ingest(vault_id, tmp_path, dry_run=dry_run, **{field: value})
    _assert_refused(body, field)
    assert await store.get_total_document_count() == 2


async def test_rest_ingest_refuses_text_it_would_store(vault):
    app, vault_id, store, _good, _bad = vault
    async with _client(app) as client:
        response = await client.post(
            f"/sage_vaults/{vault_id}/documents",
            content=json.dumps({"source": "a.md", "metadata": {"title": BAD["surrogate"]}}),
            headers={"content-type": "application/json"},
        )
    assert (response.status_code, response.json()["code"]) == (422, "invalid_parameter")
    assert await store.get_total_document_count() == 2


async def test_ingest_quotes_a_stale_head_version_back(vault, tmp_path):
    _app, vault_id, _store, good, _bad = vault
    body = await _ingest(
        vault_id, tmp_path, predecessor_id=good, expected_head_version=BAD["surrogate"]
    )
    assert body["error"] == "stale_chain_head", body


@pytest.mark.parametrize("text", BAD.values(), ids=BAD)
@pytest.mark.parametrize("field", ["title", "doc_type", "tier3_metadata"])
async def test_a_batch_file_with_such_text_costs_only_itself(vault, tmp_path, field, text):
    _app, vault_id, store, _good, _bad = vault
    files = []
    for name in ("one", "two", "three"):
        path = tmp_path / f"{name}.md"
        path.write_text(f"# {name}\n\nbody")
        files.append({"file_path": str(path), "parsed_metadata": {"title": name}})
    if field == "tier3_metadata":
        files[1][field] = {"note": [text]}
    else:
        files[1]["parsed_metadata"][field] = text
    body = await _tool("bulk_ingest_document", {"vault_id": vault_id, "files": files})
    assert [entry["file_index"] for entry in body["errors"]] == [1], body
    assert await store.get_total_document_count() == 4


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("field", ["project", "doc_type"])
@pytest.mark.parametrize("text", BAD.values(), ids=BAD)
async def test_bad_version_group_isolated_before_inference(vault, tmp_path, surface, field, text):
    from tests.sage.test_batch_ingest_endpoint import _md_part, _parse_sse_events

    app, vault_id, store, *_ = vault
    files = []
    uploads = []
    for index in (1, 2, 3):
        path = tmp_path / f"report{index}.md"
        path.write_text(f"# Report\n\nRevision {index}")
        parsed = {"title": "Report", "version": f"v{index}", "doc_type": "note"}
        if index == 2:
            parsed[field] = text
        files.append({"source_type": "markdown", "parsed_metadata": parsed})
        uploads.append(_md_part(path.name, path.read_bytes()))
    args = {"infer_edges": True, "files": files}
    if surface == "mcp":
        for index, entry in enumerate(files, 1):
            entry["file_path"] = str(tmp_path / f"report{index}.md")
        body = await _tool("bulk_ingest_document", {"vault_id": vault_id, **args})
    else:
        async with _client(app) as client:
            response = await client.post(
                f"/sage_vaults/{vault_id}/documents:batch",
                files=uploads,
                data={"metadata": json.dumps(args)},
            )
        if text == BAD["surrogate"]:
            # The multipart JSON parser rejects the envelope before a batch exists.
            assert response.status_code == 400
            assert response.json()["code"] == "invalid_batch_metadata"
            assert await store.get_total_document_count() == 2
            return
        assert response.status_code == 200, response.text
        body = _parse_sse_events(response.text)[-1]
        assert body["event_type"] == "summary"
    assert [entry["file_index"] for entry in body["errors"]] == [1], body
    assert body["edges_created"].get("supersedes") == 1
    assert await store.get_total_document_count() == 4

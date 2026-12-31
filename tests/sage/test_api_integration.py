"""API integration tests via FastAPI TestClient.

Verifies the HTTP layer: routing, status codes, error response format,
and end-to-end request/response contract.
"""

import errno
import stat
import tempfile
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from sage.adapters.stubs import (
    StubAbstractionProvider,
    StubContentStore,
    StubEmbeddingProvider,
)
from sage.app import _initialize_services, create_app
from sage.config import SageCoreConfig, VaultConfig
from sage.models.schemas import IngestResponse
from sage.models.wire import to_wire
from tests.helpers.pipeline_wait import TERMINAL_PIPELINE_STATES, drain_vaults


@pytest.fixture
async def app(minimal_vault_config_dict, tmp_vault_dir):
    """Create a FastAPI app with test config, manually initializing services."""
    config = VaultConfig.model_validate(minimal_vault_config_dict)
    app = create_app(config=config)

    # Manually initialize services (lifespan not triggered by ASGITransport)
    await _initialize_services(
        app,
        config,
        content_store=StubContentStore(),
        embedding_provider=StubEmbeddingProvider(),
        abstraction_provider=StubAbstractionProvider(),
    )

    # Create a test source file
    sources = tmp_vault_dir / "sources"
    test_dir = sources / "test"
    test_dir.mkdir(parents=True, exist_ok=True)
    (test_dir / "sample.md").write_text("# Sample Document\n\nSample content.")

    yield app
    try:
        await drain_vaults(app.state.vault_registry)
    finally:
        for services in app.state.vault_registry.values():
            services.close_timing()
            await services.close_storage()


@pytest.fixture
async def client(app):
    """Async HTTP client for the SAGE API."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


# ---------------------------------------------------------------------------
# Ingestion
# ---------------------------------------------------------------------------


async def test_ingest_201(client):
    resp = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    assert resp.status_code == 201
    body = resp.json()
    assert "document" in body
    # Created means stored: indexing and abstraction are still to come.
    assert body["pipeline_status"] not in TERMINAL_PIPELINE_STATES
    assert body["document"]["pipeline_status"] == body["pipeline_status"]
    assert body["document"]["source_path"] == "test/sample.md"
    # The route builds its own response to choose between 201 and 200, so it
    # renders the body itself and owes it the per-field null rule: a fresh
    # document was never relocated, and that optional null is omitted.
    assert "relocated_from" not in body["document"]
    from copy import deepcopy

    # Reconstitute the model input before comparing the served projection.
    restored = deepcopy(body)
    coverage = restored["document"]["processing_coverage"]
    for holder in coverage.values():
        if isinstance(holder, dict) and holder.get("identity"):
            assert "configuration" not in holder["identity"]
            holder["identity"]["configuration"] = coverage["configurations"][
                holder["configuration_ref"]
            ]
    assert body == to_wire(IngestResponse.model_validate(restored))


async def test_ingest_duplicate_409(client):
    # First ingest
    resp1 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    assert resp1.status_code == 201

    # Duplicate ingest
    resp2 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    assert resp2.status_code == 409
    body = resp2.json()
    assert body["code"] == "duplicate_content"


async def test_ingest_unregistered_source_type_400(client):
    """A SourceType member with no adapter implementation is rejected with
    the documented 400 `adapter_not_found`.

    Adapter resolution runs against the process-wide registry built by
    build_source_adapter_registry, so the reachable failure is "SAGE has
    no adapter for this source type" -- not "the vault did not enable it".
    Vault configuration declares no adapters at all (CAS-ADR-046).
    """
    resp = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "email"},
    )
    assert resp.status_code == 400, (
        "source_type with no registered adapter must raise the documented "
        f"400, got {resp.status_code}: {resp.text}"
    )
    assert resp.json()["code"] == "adapter_not_found"


# ---------------------------------------------------------------------------
# Get document
# ---------------------------------------------------------------------------


async def test_get_document_200(client):
    # Ingest first
    resp = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    doc_id = resp.json()["document"]["id"]

    resp2 = await client.get(f"/sage_vaults/test_vault/documents/{doc_id}")
    assert resp2.status_code == 200
    assert resp2.json()["id"] == doc_id


async def test_get_document_404(client):
    resp = await client.get("/sage_vaults/test_vault/documents/deadbeef_nonexistent")
    assert resp.status_code == 404
    assert resp.json()["code"] == "document_not_found"


async def test_get_document_malformed_id_returns_invalid_document_id_400(client):
    """A malformed document_id on the FastAPI read path returns the structured
    invalid_document_id (400) envelope, not FastAPI's native 422 nor the 404
    not-found discriminator. The vault is registered, so binding reaches the
    document_id path-parameter validator; that rejection is translated into
    the typed SAGE 400 by translate_validation_error -- the HTTP-surface
    counterpart of the MCP boundary fix. Distinguishable from the native 422
    ``{"detail": [...]}`` array by both the status code and the ``code`` field.
    """
    resp = await client.get("/sage_vaults/test_vault/documents/not-a-doc-id")
    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["code"] == "invalid_document_id", body
    assert body["detail"]["document_id"] == "not-a-doc-id", body


# ---------------------------------------------------------------------------
# Typed-alias structured-error family on the FastAPI transport.
#
# The generic RequestValidationError handler routes every translate-recognized
# alias rejection to its structured 400 (status_code=sage_err.status_code), so a
# malformed value on any alias-bearing endpoint returns 400 + code + detail
# rather than FastAPI's native 422. The detail key is the alias name.
# ---------------------------------------------------------------------------


async def test_malformed_vault_id_returns_invalid_vault_id_400(client):
    """A malformed vault_id path segment returns the structured invalid_vault_id
    (400) from binding validation, not FastAPI's native 422."""
    resp = await client.get("/sage_vaults/NOT-A-VAULT/documents/deadbeef_a")
    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["code"] == "invalid_vault_id", body
    assert body["detail"]["vault_id"] == "NOT-A-VAULT", body


async def test_malformed_edge_id_returns_invalid_edge_id_400(client):
    """A malformed edge_id path segment on DELETE /edges/{edge_id} returns the
    structured invalid_edge_id (400)."""
    resp = await client.delete("/sage_vaults/test_vault/edges/not-a-uuid")
    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["code"] == "invalid_edge_id", body
    assert body["detail"]["edge_id"] == "not-a-uuid", body


async def test_malformed_document_id_returns_invalid_document_id_400(client):
    """A malformed document_id path segment on GET /preconditions/{document_id}
    returns the structured invalid_document_id (400)."""
    resp = await client.get("/sage_vaults/test_vault/preconditions/not-a-fn")
    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["code"] == "invalid_document_id", body
    assert body["detail"]["document_id"] == "not-a-fn", body


async def test_malformed_edge_id_on_staging_confirm_returns_invalid_edge_id_400(client):
    """The staging-edge routes refuse a malformed edge_id the same way.

    The delete-edge case above covers one router; this covers the other, and
    the two together are what the published 400 on the staging routes claims.
    A declaration asserted only against the router's own text would hold even
    if the route had stopped running the validator.
    """
    resp = await client.post("/sage_vaults/test_vault/staging-edges/not-a-uuid/confirm")
    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["code"] == "invalid_edge_id", body
    assert body["detail"]["edge_id"] == "not-a-uuid", body


async def test_malformed_document_id_on_projection_returns_invalid_document_id_400(client):
    """The utilities read routes refuse a malformed document_id the same way.

    The read paths under `/documents/{document_id}/` had no boundary control
    of their own; the two covered above sit in other routers, and a route that
    bound its path parameter as a bare string would pass both of them.
    """
    resp = await client.get("/sage_vaults/test_vault/documents/not-a-doc-id/projection")
    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["code"] == "invalid_document_id", body
    assert body["detail"]["document_id"] == "not-a-doc-id", body


async def test_malformed_document_date_returns_invalid_document_date_400(client):
    """A malformed document_date in the metadata-patch body returns the
    structured invalid_document_date (400)."""
    resp = await client.post(
        "/sage_vaults/test_vault/metadata",
        json={"items": [{"document_id": "deadbeef_a", "document_date": "2026-13-99"}]},
    )
    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["code"] == "invalid_document_date", body
    assert body["detail"]["document_date"] == "2026-13-99", body


async def test_malformed_sha256_returns_invalid_sha256_400(client):
    """A malformed synced_from_content_hash in the create-edges body returns the
    structured invalid_sha256 (400)."""
    resp = await client.post(
        "/sage_vaults/test_vault/edges",
        json={
            "items": [
                {
                    "source_id": "deadbeef_a",
                    "target_id": "deadbeef_b",
                    "edge_type": "supersedes",
                    "synced_from_content_hash": "deadbeef",
                }
            ]
        },
    )
    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["code"] == "invalid_sha256", body
    assert body["detail"]["sha256"] == "deadbeef", body


async def test_malformed_document_ids_filter_returns_invalid_document_id_400(client):
    """A malformed entry in the discover body's document_ids filter returns the
    structured invalid_document_id (400) on the HTTP surface.

    The MCP surface returns the same envelope under a different key -- ``error``
    there, ``code`` here -- so a single-transport test would leave the other
    unestablished. The status also pins that the typed-alias family translates
    the body-binding rejection into a SAGE 400 rather than FastAPI's native 422.
    """
    resp = await client.post(
        "/sage_vaults/test_vault/discover",
        json={"mode": "catalog", "filters": {"document_ids": ["not-a-doc-id"]}},
    )
    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["code"] == "invalid_document_id", body
    assert body["detail"]["document_id"] == "not-a-doc-id", body


# ---------------------------------------------------------------------------
# Lifecycle transition
# ---------------------------------------------------------------------------


async def test_lifecycle_transition_200(client):
    """POST /lifecycles with one item (CAS-ADR-029 v4 plural-noun)."""
    # Ingest
    resp = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    doc_id = resp.json()["document"]["id"]

    # Archive via the consolidated plural-noun endpoint.
    resp2 = await client.post(
        "/sage_vaults/test_vault/lifecycles",
        json={"items": [{"document_id": doc_id, "action": "archive"}]},
    )
    assert resp2.status_code == 200
    body = resp2.json()
    assert body["success_count"] == 1 and body["error_count"] == 0
    per = body["results"][0]
    assert per["status"] == "success"
    assert per["document"]["lifecycle_status"] == "archived"


async def test_lifecycle_409_invalid_transition(client):
    """A per-item invalid transition surfaces in the response envelope,
    not as a batch-level HTTP 409 (CAS-ADR-029 v4 not-atomic batch).
    """
    # Ingest
    resp = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    doc_id = resp.json()["document"]["id"]

    # Try reactivate on active doc (invalid). Endpoint returns 200 with
    # a per-item error envelope (the batch is not atomic).
    resp2 = await client.post(
        "/sage_vaults/test_vault/lifecycles",
        json={"items": [{"document_id": doc_id, "action": "reactivate"}]},
    )
    assert resp2.status_code == 200
    body = resp2.json()
    assert body["success_count"] == 0 and body["error_count"] == 1
    per = body["results"][0]
    assert per["status"] == "error"
    err = per["error"]
    assert err["error"] == "invalid_lifecycle_transition"
    assert "valid_actions" in err["detail"]


# ---------------------------------------------------------------------------
# Vault scoping
# ---------------------------------------------------------------------------


async def test_wrong_vault_404(client):
    resp = await client.get("/sage_vaults/wrong_vault/documents/anything")
    assert resp.status_code == 404
    assert resp.json()["code"] == "vault_not_found"


# ---------------------------------------------------------------------------
# Graph operations (Slice 2)
# ---------------------------------------------------------------------------


async def test_link_201(app, client):
    """POST /edges with one item returns 200 + per-item success envelope
    (CAS-ADR-029 v4 plural-noun convention).
    """
    resp1 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    assert resp1.status_code == 201
    doc_id_a = resp1.json()["document"]["id"]

    # Create a second source file for a distinct document

    storage_root = Path(app.state.config.vault.storage_root).expanduser()
    (storage_root / "test" / "sample2.md").write_text("# Second Document\n\nDifferent content.")

    resp2 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample2.md", "source_type": "markdown"},
    )
    assert resp2.status_code == 201
    doc_id_b = resp2.json()["document"]["id"]

    resp3 = await client.post(
        "/sage_vaults/test_vault/edges",
        json={
            "items": [
                {
                    "source_id": doc_id_a,
                    "target_id": doc_id_b,
                    "edge_type": "references",
                    "source_valid_from_version": doc_id_a,
                    "target_valid_from_version": doc_id_b,
                    "rationale": "test link",
                },
            ],
        },
    )
    assert resp3.status_code == 200
    body = resp3.json()
    assert body["success_count"] == 1 and body["error_count"] == 0
    per = body["results"][0]
    assert per["status"] == "success"
    assert per["created"] is True
    edge = per["edge"]
    assert edge["source_id"] == doc_id_a
    assert edge["target_id"] == doc_id_b
    assert edge["edge_type"] == "references"
    assert "id" in edge


async def test_link_self_referential_400(client):
    """A per-item self-referential edge surfaces in the response
    envelope, not as a batch-level 400.
    """
    resp1 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    doc_id = resp1.json()["document"]["id"]

    resp2 = await client.post(
        "/sage_vaults/test_vault/edges",
        json={
            "items": [
                {
                    "source_id": doc_id,
                    "target_id": doc_id,
                    "edge_type": "references",
                },
            ],
        },
    )
    assert resp2.status_code == 200
    body = resp2.json()
    assert body["success_count"] == 0 and body["error_count"] == 1
    per = body["results"][0]
    assert per["status"] == "error"
    assert per["error"]["error"] == "self_referential_edge"


async def test_check_preconditions_200(client):
    """GET /preconditions/{id} returns precondition result."""
    resp1 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    doc_id = resp1.json()["document"]["id"]

    resp2 = await client.get(f"/sage_vaults/test_vault/preconditions/{doc_id}")
    assert resp2.status_code == 200
    body = resp2.json()
    assert body["document_id"] == doc_id
    assert "function_id" not in body, f"retired key still on the wire: {body!r}"
    assert body["satisfied"] is True  # No dependencies = vacuously satisfied
    assert body["checks"] == []


async def test_check_preconditions_row_names_the_target_200(client, tmp_vault_dir):
    """Each row carries the target's title and doc_type over HTTP."""
    (tmp_vault_dir / "sources" / "test" / "second.md").write_text("# Second\n\nMore content.")
    docs = []
    for source in ("test/sample.md", "test/second.md"):
        resp = await client.post(
            "/sage_vaults/test_vault/documents",
            json={"source": source, "source_type": "markdown"},
        )
        assert resp.status_code == 201, resp.text
        docs.append(resp.json()["document"])
    doc, dep = docs
    linked = await client.post(
        "/sage_vaults/test_vault/edges",
        json={
            "items": [
                {
                    "source_id": doc["id"],
                    "target_id": dep["id"],
                    "edge_type": "depends_on",
                    "source_valid_from_version": doc["id"],
                    "target_valid_from_version": dep["id"],
                }
            ]
        },
    )
    assert linked.json()["success_count"] == 1, linked.text

    resp = await client.get(f"/sage_vaults/test_vault/preconditions/{doc['id']}")
    assert resp.status_code == 200, resp.text
    (check,) = resp.json()["checks"]
    assert check["target_id"] == dep["id"]
    assert check["title"] == dep["title"]
    assert check["title"] != doc["title"]
    assert check["doc_type"] == dep["doc_type"]


async def test_check_preconditions_row_names_the_chain_head_200(client, tmp_vault_dir):
    """A superseded target is reported with its chain head over HTTP."""
    sources = tmp_vault_dir / "sources" / "test"
    (sources / "second.md").write_text("# Second\n\nMore content.")
    (sources / "third.md").write_text("# Third\n\nNewer content.")
    docs = []
    for source in ("test/sample.md", "test/second.md", "test/third.md"):
        resp = await client.post(
            "/sage_vaults/test_vault/documents",
            json={"source": source, "source_type": "markdown"},
        )
        assert resp.status_code == 201, resp.text
        docs.append(resp.json()["document"])
    doc, dep, head = docs
    linked = await client.post(
        "/sage_vaults/test_vault/edges",
        json={
            "items": [
                {
                    "source_id": doc["id"],
                    "target_id": dep["id"],
                    "edge_type": "depends_on",
                    "source_valid_from_version": doc["id"],
                    "target_valid_from_version": dep["id"],
                },
                {"source_id": head["id"], "target_id": dep["id"], "edge_type": "supersedes"},
            ]
        },
    )
    assert linked.json()["success_count"] == 2, linked.text

    resp = await client.get(f"/sage_vaults/test_vault/preconditions/{doc['id']}")
    assert resp.status_code == 200, resp.text
    (check,) = resp.json()["checks"]
    assert check["target_id"] == dep["id"]
    assert check["head_id"] == head["id"]
    assert check["title"] == head["title"]


async def test_traverse_200(client):
    """POST /traverse returns traversal result."""
    resp1 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    doc_id = resp1.json()["document"]["id"]

    resp2 = await client.post(
        "/sage_vaults/test_vault/traverse",
        json={"start_id": doc_id},
    )
    assert resp2.status_code == 200
    body = resp2.json()
    assert body["start_id"] == doc_id
    assert isinstance(body["nodes"], list)
    assert body["truncated"] is False


async def test_traverse_depth_ceiling_is_fifty(client):
    """POST /traverse accepts depth 50 and refuses 51 with 422."""
    resp = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    doc_id = resp.json()["document"]["id"]

    ok = await client.post(
        "/sage_vaults/test_vault/traverse", json={"start_id": doc_id, "depth": 50}
    )
    assert ok.status_code == 200
    refused = await client.post(
        "/sage_vaults/test_vault/traverse", json={"start_id": doc_id, "depth": 51}
    )
    assert refused.status_code == 422


async def test_chain_defaults_edge_type_to_supersedes_200(app, client):
    """POST /chain without ``edge_type`` walks supersedes; an explicit
    ``edge_type`` overrides. The two walks from A reach different documents."""
    storage_root = Path(app.state.config.vault.storage_root).expanduser()
    (storage_root / "test" / "sample2.md").write_text("# Second\n\nDifferent content.")
    (storage_root / "test" / "sample3.md").write_text("# Third\n\nOther content.")

    async def _ingest(source: str, **extra: str) -> str:
        resp = await client.post(
            "/sage_vaults/test_vault/documents",
            json={"source": source, "source_type": "markdown", **extra},
        )
        assert resp.status_code == 201, resp.text
        return resp.json()["document"]["id"]

    a = await _ingest("test/sample.md")
    b = await _ingest("test/sample2.md", predecessor_id=a)
    c = await _ingest("test/sample3.md")
    resp = await client.post(
        "/sage_vaults/test_vault/edges",
        json={
            "items": [
                {
                    "source_id": a,
                    "target_id": c,
                    "edge_type": "references",
                    "source_valid_from_version": a,
                    "target_valid_from_version": c,
                },
            ],
        },
    )
    assert resp.json()["success_count"] == 1, resp.text

    default = await client.post("/sage_vaults/test_vault/chain", json={"document_id": a})
    assert default.status_code == 200, default.text
    assert {e["id"] for e in default.json()["chain"]} == {a, b}

    override = await client.post(
        "/sage_vaults/test_vault/chain", json={"document_id": a, "edge_type": "references"}
    )
    assert override.status_code == 200, override.text
    assert {e["id"] for e in override.json()["chain"]} == {a, c}


# ---------------------------------------------------------------------------
# Retrieval (Slice 3)
# ---------------------------------------------------------------------------


async def test_discover_semantic_200(client):
    """POST /discover with semantic mode returns 200."""
    # Ingest a document first
    resp1 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    assert resp1.status_code == 201

    resp2 = await client.post(
        "/sage_vaults/test_vault/discover",
        json={"mode": "semantic", "query": "sample content"},
    )
    assert resp2.status_code == 200
    body = resp2.json()
    assert body["mode"] == "semantic"
    assert isinstance(body["results"], list)


async def test_discover_deterministic_200(app, client):
    """POST /discover with deterministic mode returns matching chunks."""
    resp1 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    assert resp1.status_code == 201
    doc_id = resp1.json()["document"]["id"]
    await drain_vaults(app.state.vault_registry)

    resp2 = await client.post(
        "/sage_vaults/test_vault/discover",
        json={
            "mode": "deterministic",
            "document_id": doc_id,
            "heading_path": "Sample Document",
        },
    )
    assert resp2.status_code == 200
    body = resp2.json()
    assert body["mode"] == "deterministic"
    assert len(body["results"]) > 0


async def test_discover_semantic_missing_query_422(client):
    """POST /discover semantic mode without query returns validation error."""
    resp = await client.post(
        "/sage_vaults/test_vault/discover",
        json={"mode": "semantic"},
    )
    # Missing query for semantic mode = 400
    assert resp.status_code == 400


async def test_discover_catalog_limit_zero_http(client, tmp_vault_dir):
    """POST /discover with mode=catalog, limit=0 returns the count, no rows.

    The HTTP path re-validates the request body against DiscoverRequest and
    the response through FastAPI's response_model, so a floor left at 1 on
    either would refuse or reject this call while the MCP path worked.
    """
    (tmp_vault_dir / "sources" / "test" / "second.md").write_text("# Second\n\nMore content.")
    for source in ("test/sample.md", "test/second.md"):
        resp = await client.post(
            "/sage_vaults/test_vault/documents",
            json={"source": source, "source_type": "markdown"},
        )
        assert resp.status_code == 201, resp.text

    rows = await client.post(
        "/sage_vaults/test_vault/discover",
        json={"mode": "catalog", "limit": 100},
    )
    assert rows.status_code == 200, rows.text
    expected = rows.json()["total_available"]
    assert expected == len(rows.json()["results"])
    assert expected >= 2

    resp = await client.post(
        "/sage_vaults/test_vault/discover",
        json={"mode": "catalog", "limit": 0},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["results"] == []
    assert body["total_available"] == expected


async def test_discover_facets_200(client):
    """POST /discover with target=facets returns facet rows over HTTP.

    The HTTP path re-validates DiscoverResponse through FastAPI's
    response_model serialization, which the MCP path bypasses -- a
    facet row type missing from the response union would 500 here
    while the MCP surface still worked.
    """
    resp1 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    assert resp1.status_code == 201

    resp2 = await client.post(
        "/sage_vaults/test_vault/discover",
        json={"mode": "catalog", "target": "facets"},
    )
    assert resp2.status_code == 200
    body = resp2.json()
    assert body["mode"] == "catalog"
    assert body["target"] == "facets"
    assert body["total_available"] >= 1
    fields = [row["field"] for row in body["results"]]
    assert fields == [
        "doc_type",
        "lifecycle_status",
        "source_type",
        "pipeline_status",
        "tags",
    ]
    # total_distinct is required on every row: a response_model that
    # dropped or mis-declared it would fail re-serialization above, and
    # this pins its presence explicitly.
    assert all("total_distinct" in row for row in body["results"])

    resp3 = await client.post(
        "/sage_vaults/test_vault/discover",
        json={
            "mode": "catalog",
            "target": "facets",
            "facet_fields": ["tags"],
            "facet_value_limit": 1,
        },
    )
    assert resp3.status_code == 200
    rows = resp3.json()["results"]
    assert [row["field"] for row in rows] == ["tags"]
    assert len(rows[0]["values"]) <= 1
    by_field = {row["field"]: row["values"] for row in body["results"]}
    assert by_field["source_type"].get("markdown", 0) >= 1


# ---------------------------------------------------------------------------
# Retrieval: discover — ADR-028 error envelope on parameter validation
# ---------------------------------------------------------------------------


async def test_discover_invalid_mode_http(client):
    """POST /discover with unknown mode returns 400 + ADR-028 envelope, not FastAPI 422."""
    resp = await client.post(
        "/sage_vaults/test_vault/discover",
        json={"mode": "bogus"},
    )
    assert resp.status_code == 400
    body = resp.json()
    assert body["code"] == "invalid_mode"
    assert body["detail"]["mode"] == "bogus"
    assert set(body["detail"]["valid_modes"]) == {
        "semantic",
        "keyword",
        "catalog",
        "deterministic",
    }


async def test_discover_unknown_filter_key_http(client):
    """POST /discover with unknown filter key returns 400 + unknown_filter_key envelope."""
    resp = await client.post(
        "/sage_vaults/test_vault/discover",
        json={"mode": "catalog", "filters": {"tickett_id": "T-0001"}},
    )
    assert resp.status_code == 400
    body = resp.json()
    assert body["code"] == "unknown_filter_key"
    assert body["detail"]["key"] == "tickett_id"


async def test_discover_invalid_filter_shape_http(client):
    """POST /discover with wrong-typed filter value returns 400 + invalid_filter_shape envelope."""
    resp = await client.post(
        "/sage_vaults/test_vault/discover",
        json={"mode": "catalog", "filters": {"tags": 42}},
    )
    assert resp.status_code == 400
    body = resp.json()
    assert body["code"] == "invalid_filter_shape"
    assert body["detail"]["field"] == "tags"


async def test_discover_semantic_missing_query_http_unchanged(client):
    """Regression guard: existing missing_query envelope path preserved (still 400)."""
    resp = await client.post(
        "/sage_vaults/test_vault/discover",
        json={"mode": "semantic"},
    )
    assert resp.status_code == 400
    body = resp.json()
    assert body["code"] == "missing_query"


# ---------------------------------------------------------------------------
# Utilities (Slice 4)
# ---------------------------------------------------------------------------


async def test_export_projection_200(app, client):
    """POST /documents/{id}/export writes projection and returns 200."""
    # Ingest a document
    resp1 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    assert resp1.status_code == 201
    doc_id = resp1.json()["document"]["id"]
    await drain_vaults(app.state.vault_registry)

    resp2 = await client.post(
        f"/sage_vaults/test_vault/documents/{doc_id}/export",
        json={"output_path": "exports/test_export.md"},
    )
    assert resp2.status_code == 200
    body = resp2.json()
    assert body["document_id"] == doc_id
    assert "exports/test_export.md" in body["output_path"]


async def test_export_projection_path_traversal_400(client):
    """POST /documents/{id}/export with ../ path returns 400."""
    # Ingest first
    resp1 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    doc_id = resp1.json()["document"]["id"]

    resp2 = await client.post(
        f"/sage_vaults/test_vault/documents/{doc_id}/export",
        json={"output_path": "../../etc/passwd"},
    )
    assert resp2.status_code == 400
    assert resp2.json()["code"] == "path_traversal_denied"


async def test_read_projection_200(app, client):
    """GET /documents/{id}/projection returns full text and metadata."""
    resp1 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    assert resp1.status_code == 201
    doc_id = resp1.json()["document"]["id"]
    await drain_vaults(app.state.vault_registry)

    resp2 = await client.get(
        f"/sage_vaults/test_vault/documents/{doc_id}/projection",
    )
    assert resp2.status_code == 200
    body = resp2.json()
    assert body["document_id"] == doc_id
    assert "projection_text" in body
    assert len(body["projection_text"]) > 0
    assert "title" in body


async def test_read_projection_404(client):
    """GET /documents/{id}/projection with nonexistent id returns 404."""
    resp = await client.get(
        "/sage_vaults/test_vault/documents/deadbeef_nonexistent/projection",
    )
    assert resp.status_code == 404
    assert resp.json()["code"] == "document_not_found"


# ---------------------------------------------------------------------------
# Open-with-local-app
# ---------------------------------------------------------------------------


@pytest.fixture
def opened_copies(tmp_path, monkeypatch):
    """The directory copies made for the desktop application land in.

    The system temporary directory is pointed here for the test, so a copy is
    never left in the real one and there is one place to look for leftovers.
    """
    directory = tmp_path / "opened"
    directory.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    return directory


async def test_open_document_200(client, monkeypatch, tmp_vault_dir, opened_copies):
    """POST /documents/{id}/open invokes the OS opener and returns 200."""
    calls = []

    def fake_popen(args, *a, **kw):
        calls.append(args)

        class _Dummy:
            pass

        return _Dummy()

    monkeypatch.setattr("subprocess.Popen", fake_popen)
    monkeypatch.setattr("sys.platform", "darwin")

    resp1 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    doc_id = resp1.json()["document"]["id"]

    resp2 = await client.post(
        f"/sage_vaults/test_vault/documents/{doc_id}/open",
    )
    assert resp2.status_code == 200
    body = resp2.json()
    assert body["opened"] is True
    assert Path(body["path"]).name == "sample.md"

    # Subprocess got invoked with the macOS `open` command and a file of the
    # retained source's name.
    assert len(calls) == 1
    invoked = calls[0]
    assert invoked[0] == "open"
    assert Path(invoked[1]).name == "sample.md"


async def test_open_document_uses_xdg_open_on_linux(client, monkeypatch, opened_copies):
    """On Linux, the endpoint invokes xdg-open."""
    calls = []

    def fake_popen(args, *a, **kw):
        calls.append(args)

        class _Dummy:
            pass

        return _Dummy()

    monkeypatch.setattr("subprocess.Popen", fake_popen)
    monkeypatch.setattr("sys.platform", "linux")

    resp1 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    doc_id = resp1.json()["document"]["id"]

    resp2 = await client.post(
        f"/sage_vaults/test_vault/documents/{doc_id}/open",
    )
    assert resp2.status_code == 200
    assert calls[0][0] == "xdg-open"


async def test_open_document_404_unknown_id(client):
    """Unknown document id returns 404 with document_not_found."""
    resp = await client.post(
        "/sage_vaults/test_vault/documents/deadbeef_nonexistent/open",
    )
    assert resp.status_code == 404
    assert resp.json()["code"] == "document_not_found"


def _recording_popen(monkeypatch) -> list:
    calls = []

    def fake_popen(args, *a, **kw):
        calls.append(args)
        return object()

    monkeypatch.setattr("subprocess.Popen", fake_popen)
    monkeypatch.setattr("sys.platform", "darwin")
    return calls


async def _ingest_markdown_named(client, tmp_vault_dir, name: str) -> str:
    """Ingest a Markdown body stored under *name*, whatever its extension.

    An explicit ``source_type`` outranks the file extension at ingest, so a
    stored source can carry an extension no adapter claims.
    """
    (tmp_vault_dir / "sources" / "test" / name).write_text("# Title\n\nBody text.\n")
    resp = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": f"test/{name}", "source_type": "markdown"},
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["document"]["id"]


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("run.command", id="shell-command"),
        pytest.param("tool.sh", id="shell-script"),
        pytest.param("Launcher.app", id="app-bundle"),
        pytest.param("README", id="no-extension"),
    ],
)
async def test_open_document_refuses_extension_outside_adapter_allowlist(
    client, monkeypatch, tmp_vault_dir, name
):
    """A stored source whose extension no source adapter reads is refused with
    400 `open_extension_not_allowed`, and the host opener is never invoked.

    The host opener runs whatever the OS associates with the file, so only the
    document formats SAGE itself ingests may be handed to it.
    """
    calls = _recording_popen(monkeypatch)
    doc_id = await _ingest_markdown_named(client, tmp_vault_dir, name)

    resp = await client.post(f"/sage_vaults/test_vault/documents/{doc_id}/open")

    assert resp.status_code == 400
    assert resp.json()["code"] == "open_extension_not_allowed"
    assert calls == []


async def test_open_document_extension_match_ignores_case(
    client, monkeypatch, tmp_vault_dir, opened_copies
):
    """An allowlisted extension in another case opens. Control for the refusal."""
    calls = _recording_popen(monkeypatch)
    doc_id = await _ingest_markdown_named(client, tmp_vault_dir, "NOTES.MD")

    resp = await client.post(f"/sage_vaults/test_vault/documents/{doc_id}/open")

    assert resp.status_code == 200
    assert len(calls) == 1 and calls[0][1].endswith("NOTES.MD")


class _FakePngAdapter:
    """Registry stand-in that claims ``.png``; only its extensions are read."""

    EXTENSIONS = (".png",)


@pytest.fixture
def png_registered_as(monkeypatch):
    """Register a ``.png``-reading adapter under the given source type.

    The registry-derived extension set is cached, so it is cleared on the way
    in and out.
    """
    from sage.models.enums import SourceType
    from sage.source_adapters import registry

    original = registry.build_source_adapter_registry

    def _clear() -> None:
        registry.openable_source_extensions.cache_clear()

    def _register(source_type: SourceType) -> None:
        monkeypatch.setattr(
            registry,
            "build_source_adapter_registry",
            lambda: {**original(), source_type: _FakePngAdapter()},
        )
        _clear()

    yield _register
    monkeypatch.setattr(registry, "build_source_adapter_registry", original)
    _clear()


@pytest.mark.parametrize("media_type", ["image", "audio", "video"])
async def test_open_document_refuses_a_media_extension_even_when_registered(
    client, monkeypatch, tmp_vault_dir, png_registered_as, media_type
):
    """A media adapter's extension does not join the OS-open allow-list.

    Registering a format for ingest is not a decision to hand recordings to the
    host's default viewer; the allow-list stays the non-media formats.
    """
    from sage.models.enums import SourceType

    png_registered_as(SourceType(media_type))
    calls = _recording_popen(monkeypatch)
    doc_id = await _ingest_markdown_named(client, tmp_vault_dir, "shot.png")

    resp = await client.post(f"/sage_vaults/test_vault/documents/{doc_id}/open")

    assert resp.status_code == 400
    body = resp.json()
    assert body["code"] == "open_extension_not_allowed"
    assert "non-media" in body["message"]
    assert calls == []


async def test_open_document_allows_the_same_extension_under_a_non_media_type(
    client, monkeypatch, tmp_vault_dir, png_registered_as, opened_copies
):
    """Control: the refusal above is about media, not about ``.png`` itself."""
    from sage.models.enums import SourceType

    png_registered_as(SourceType.EMAIL)
    calls = _recording_popen(monkeypatch)
    doc_id = await _ingest_markdown_named(client, tmp_vault_dir, "shot.png")

    resp = await client.post(f"/sage_vaults/test_vault/documents/{doc_id}/open")

    assert resp.status_code == 200
    assert len(calls) == 1 and calls[0][1].endswith("shot.png")


async def test_open_document_missing_file_404(client, tmp_vault_dir):
    """If the source file is missing on disk, return content_file_missing (404)."""
    resp1 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    doc_id = resp1.json()["document"]["id"]

    # Remove the file from disk after ingestion.
    (tmp_vault_dir / "sources" / "test" / "sample.md").unlink()

    resp2 = await client.post(
        f"/sage_vaults/test_vault/documents/{doc_id}/open",
    )
    assert resp2.status_code == 404
    assert resp2.json()["code"] == "content_file_missing"


async def _ingest_sample(client) -> dict:
    resp = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["document"]


async def test_saving_in_the_opened_application_leaves_the_retained_file(
    client, monkeypatch, tmp_vault_dir, opened_copies
):
    """An application that overwrites the file it was given changes no source."""

    def editor(args, *a, **kw):
        target = Path(args[1])
        target.chmod(0o644)
        target.write_text("saved by the application")

    monkeypatch.setattr("subprocess.Popen", editor)
    monkeypatch.setattr("sys.platform", "darwin")
    document = await _ingest_sample(client)
    retained = tmp_vault_dir / "sources" / document["source_path"]
    before = retained.read_bytes()

    opened = await client.post(f"/sage_vaults/test_vault/documents/{document['id']}/open")

    assert opened.status_code == 200
    assert Path(opened.json()["path"]).name == retained.name
    assert retained.read_bytes() == before


async def test_open_hands_the_application_a_read_only_copy(
    client, monkeypatch, tmp_vault_dir, opened_copies
):
    """The opener gets a mode-0444 copy, outside the vault, under the same name."""
    calls = _recording_popen(monkeypatch)
    document = await _ingest_sample(client)
    sources = tmp_vault_dir / "sources"
    retained = sources / document["source_path"]

    resp = await client.post(f"/sage_vaults/test_vault/documents/{document['id']}/open")

    assert resp.status_code == 200
    copy = Path(calls[0][1])
    assert not copy.resolve().is_relative_to(sources.resolve())
    assert copy.is_relative_to(opened_copies)
    assert copy.name == retained.name
    assert copy.read_bytes() == retained.read_bytes()
    assert stat.S_IMODE(copy.stat().st_mode) == 0o444


async def test_open_reports_the_path_it_dispatched(
    client, monkeypatch, tmp_vault_dir, opened_copies
):
    """The response names the file the opener was given, not the retained one."""
    calls = _recording_popen(monkeypatch)
    document = await _ingest_sample(client)
    retained = tmp_vault_dir / "sources" / document["source_path"]

    resp = await client.post(f"/sage_vaults/test_vault/documents/{document['id']}/open")

    path = resp.json()["path"]
    assert path == calls[0][1]
    assert Path(path).resolve() != retained.resolve()


@pytest.mark.parametrize(
    ("refusal", "status", "code"),
    [
        pytest.param("cloud", 501, "local_open_only", id="cloud-profile"),
        pytest.param("unknown", 404, "document_not_found", id="unknown-id"),
        pytest.param("missing", 404, "content_file_missing", id="missing-file"),
        pytest.param("extension", 400, "open_extension_not_allowed", id="extension"),
    ],
)
async def test_open_refusals_leave_no_copy(
    client, monkeypatch, tmp_vault_dir, opened_copies, refusal, status, code
):
    """A refused open creates neither a file nor a directory."""
    calls = _recording_popen(monkeypatch)
    if refusal == "extension":
        doc_id = await _ingest_markdown_named(client, tmp_vault_dir, "tool.sh")
    else:
        document = await _ingest_sample(client)
        doc_id = document["id"]
    if refusal == "cloud":
        monkeypatch.setattr(
            "sage.mcp_init.get_stack_config", lambda: SageCoreConfig(profile="cloud")
        )
    elif refusal == "unknown":
        doc_id = "deadbeef_nonexistent"
    elif refusal == "missing":
        (tmp_vault_dir / "sources" / document["source_path"]).unlink()

    resp = await client.post(f"/sage_vaults/test_vault/documents/{doc_id}/open")

    assert resp.status_code == status
    assert resp.json()["code"] == code
    assert calls == []
    assert list(opened_copies.iterdir()) == []


async def _open_reporting_server_errors(app, document_id: str):
    """Open a document through a transport that returns a 500 instead of raising it."""
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as raw:
        return await raw.post(f"/sage_vaults/test_vault/documents/{document_id}/open")


async def test_open_removes_its_directory_when_the_copy_fails(
    app, client, monkeypatch, opened_copies
):
    """A copy that cannot be made leaves nothing behind and starts no application."""
    calls = _recording_popen(monkeypatch)
    document = await _ingest_sample(client)

    def full_disk(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr("shutil.copyfile", full_disk)

    resp = await _open_reporting_server_errors(app, document["id"])

    assert resp.status_code == 500
    assert calls == []
    assert list(opened_copies.iterdir()) == []


async def test_open_reports_a_source_that_vanished_as_missing(
    app, client, monkeypatch, opened_copies
):
    """A retained file that goes away before the copy is a missing file."""
    calls = _recording_popen(monkeypatch)
    document = await _ingest_sample(client)

    def vanished(*args, **kwargs):
        raise FileNotFoundError(errno.ENOENT, "No such file or directory")

    monkeypatch.setattr("shutil.copyfile", vanished)

    resp = await _open_reporting_server_errors(app, document["id"])

    assert resp.status_code == 404
    assert resp.json()["code"] == "content_file_missing"
    assert calls == []
    assert list(opened_copies.iterdir()) == []


async def test_open_does_not_blame_the_vault_for_a_missing_temporary_directory(
    app, client, monkeypatch, opened_copies
):
    """A missing temporary directory is the server's fault, not a missing source."""
    calls = _recording_popen(monkeypatch)
    document = await _ingest_sample(client)

    def no_temporary_directory(*args, **kwargs):
        raise FileNotFoundError(errno.ENOENT, "No such file or directory")

    monkeypatch.setattr("tempfile.mkdtemp", no_temporary_directory)

    resp = await _open_reporting_server_errors(app, document["id"])

    assert resp.status_code == 500
    assert calls == []


@pytest.mark.parametrize("platform", ["linux", "freebsd14"])
async def test_open_hands_xdg_open_the_copy(
    client, monkeypatch, tmp_vault_dir, opened_copies, platform
):
    """Linux, and any platform with no opener of its own, launch the copy too."""
    calls = _recording_popen(monkeypatch)
    document = await _ingest_sample(client)
    monkeypatch.setattr("sys.platform", platform)

    resp = await client.post(f"/sage_vaults/test_vault/documents/{document['id']}/open")

    assert resp.status_code == 200
    assert calls[0][0] == "xdg-open"
    assert Path(calls[0][1]).is_relative_to(opened_copies)


async def test_open_on_windows_hands_startfile_the_copy(
    client, monkeypatch, tmp_vault_dir, opened_copies
):
    """The Windows launch branch is given the copy as well."""
    calls = []
    document = await _ingest_sample(client)
    sources = tmp_vault_dir / "sources"
    monkeypatch.setattr("os.startfile", calls.append, raising=False)
    monkeypatch.setattr("sys.platform", "win32")

    resp = await client.post(f"/sage_vaults/test_vault/documents/{document['id']}/open")

    assert resp.status_code == 200
    assert len(calls) == 1
    assert not Path(calls[0]).resolve().is_relative_to(sources.resolve())
    assert Path(calls[0]).name == "sample.md"


async def test_open_document_gated_under_cloud_profile(client, monkeypatch):
    """Under the cloud profile POST /documents/{id}/open refuses with 501
    `local_open_only` and never shells out to the host OS opener.

    The core acceptance criterion: SAGE is headless under the cloud profile, so the
    opener must not attempt a host-side open. A real, openable document is ingested
    first (under the default local profile) so the anti-coincidental break is
    meaningful -- without the gate this document WOULD dispatch to `subprocess.Popen`.
    """
    calls = []

    def fake_popen(args, *a, **kw):
        calls.append(args)

        class _Dummy:
            pass

        return _Dummy()

    monkeypatch.setattr("subprocess.Popen", fake_popen)
    monkeypatch.setattr("sys.platform", "darwin")

    # Ingest under the default (local) profile so retention and the openable
    # source file both exist.
    resp1 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    doc_id = resp1.json()["document"]["id"]

    # Flip the stack to the cloud profile: the OS opener must now be gated off.
    monkeypatch.setattr("sage.mcp_init.get_stack_config", lambda: SageCoreConfig(profile="cloud"))

    resp2 = await client.post(f"/sage_vaults/test_vault/documents/{doc_id}/open")
    assert resp2.status_code == 501
    assert resp2.json()["code"] == "local_open_only"
    # The strong assertion: no host-side open was even attempted.
    assert calls == []


# ---------------------------------------------------------------------------
# Cloud-resident document open -- browser delivery via a download URL
# ---------------------------------------------------------------------------


class _FakeDownloadStore:
    """Minimal vault-source store that can mint a download URL.

    Satisfies the ``SupportsSourceDownloadUrl`` capability probe (it carries a
    ``download_url`` method) and reports the source present, standing in for the
    document-store binding without a live SharePoint tenant.
    """

    def source_exists(self, vault_id, storage_root, source_path):
        return True

    def download_url(self, vault_id, storage_root, source_path):
        return "https://sp.example/dl?tempauth=abc123"


async def test_get_download_url_200_document_store_binding(client, monkeypatch):
    """A vault-source binding that supports download URLs returns 200 with the URL.

    Happy path: the cloud open loop resolves to a short-lived URL the browser
    fetches directly from the store. Ingest happens under the real (filesystem)
    store; the capable binding is swapped in only for the download-url call.
    """
    resp1 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    doc_id = resp1.json()["document"]["id"]

    monkeypatch.setattr(
        "sage.mcp_init.resolve_stack_vault_source_store",
        lambda cfg: _FakeDownloadStore(),
    )

    resp2 = await client.get(f"/sage_vaults/test_vault/documents/{doc_id}/download-url")
    assert resp2.status_code == 200
    assert resp2.json()["download_url"] == "https://sp.example/dl?tempauth=abc123"


async def test_get_download_url_501_filesystem_binding(client):
    """The filesystem binding cannot mint a download URL: 501 `download_url_unavailable`.

    Capability gate: the default (filesystem) binding lacks the
    ``SupportsSourceDownloadUrl`` capability, so the request must fail cleanly with
    a structured 501 rather than a 500.
    """
    resp1 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    doc_id = resp1.json()["document"]["id"]

    resp2 = await client.get(f"/sage_vaults/test_vault/documents/{doc_id}/download-url")
    assert resp2.status_code == 501
    assert resp2.json()["code"] == "download_url_unavailable"


async def test_get_download_url_404_unknown_id(client):
    """An unknown document id returns 404 `document_not_found` before the capability
    probe."""
    resp = await client.get(
        "/sage_vaults/test_vault/documents/deadbeef_nonexistent/download-url",
    )
    assert resp.status_code == 404
    assert resp.json()["code"] == "document_not_found"


# ---------------------------------------------------------------------------
# Streaming content delivery -- GET /documents/{id}/content
# ---------------------------------------------------------------------------


async def test_get_content_200_streams_with_headers(client):
    """The content route delivers the exact source bytes with a derived
    Content-Type and an attachment Content-Disposition.

    Anti-coincidental: the header assertions are load-bearing -- a route that
    hardcoded octet-stream or omitted the disposition would fail even though
    the bytes round-trip.
    """
    resp1 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    doc_id = resp1.json()["document"]["id"]

    resp2 = await client.get(f"/sage_vaults/test_vault/documents/{doc_id}/content")
    assert resp2.status_code == 200
    assert resp2.content == b"# Sample Document\n\nSample content."
    assert resp2.headers["content-type"].startswith("text/markdown")
    assert resp2.headers["content-disposition"] == 'attachment; filename="sample.md"'


async def test_get_content_forbids_sniffing_and_sandboxes_the_bytes(client):
    """TEST-SAGE-BH-194: the raw content route tells the browser not to sniff
    the media type and to treat the bytes as a sandboxed document, alongside
    the derived type and attachment disposition.
    """
    resp1 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    doc_id = resp1.json()["document"]["id"]

    resp2 = await client.get(f"/sage_vaults/test_vault/documents/{doc_id}/content")
    assert resp2.status_code == 200
    assert resp2.content == b"# Sample Document\n\nSample content."
    assert resp2.headers["x-content-type-options"] == "nosniff"
    assert resp2.headers["content-security-policy"] == "sandbox"
    assert resp2.headers["content-disposition"] == 'attachment; filename="sample.md"'
    assert resp2.headers["content-length"] == str(len(resp2.content))


async def test_get_content_404_unknown_id(client):
    """An unknown document id resolves to the structured 404 before any stream
    opens (the error is a JSON envelope, not a truncated byte stream)."""
    resp = await client.get(
        "/sage_vaults/test_vault/documents/deadbeef_nonexistent/content",
    )
    assert resp.status_code == 404
    assert resp.json()["code"] == "document_not_found"


async def test_get_content_404_source_missing(client, tmp_vault_dir):
    """A document whose retained source file is gone resolves to the structured
    404 `content_file_missing` before any stream opens."""
    resp1 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    doc_id = resp1.json()["document"]["id"]
    (tmp_vault_dir / "sources" / "test" / "sample.md").unlink()

    resp2 = await client.get(f"/sage_vaults/test_vault/documents/{doc_id}/content")
    assert resp2.status_code == 404
    assert resp2.json()["code"] == "content_file_missing"


async def test_get_content_exceeding_inline_cap_still_delivers(client, tmp_vault_dir, monkeypatch):
    """A source above the inline cap is refused by the base64-inline path (413)
    yet fully delivered by the streaming content route (200).

    The 413 leg proves the file genuinely exceeds the old path's ceiling --
    without it, the 200 leg would prove nothing about bounded-memory delivery.
    """
    monkeypatch.setenv("SAGE_MAX_INLINE_CONTENT_BYTES", "256")
    body = "x" * 4096
    (tmp_vault_dir / "sources" / "test" / "big.md").write_text(body)

    resp1 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/big.md", "source_type": "markdown"},
    )
    doc_id = resp1.json()["document"]["id"]

    inline = await client.get(
        f"/sage_vaults/test_vault/documents/{doc_id}", params={"include_content": "true"}
    )
    assert inline.status_code == 413
    assert inline.json()["code"] == "content_too_large"

    streamed = await client.get(f"/sage_vaults/test_vault/documents/{doc_id}/content")
    assert streamed.status_code == 200
    assert streamed.content == body.encode()


async def test_eval_retrieval_not_configured_400(client):
    """POST /eval-retrieval without assertions config returns 400."""
    resp = await client.post("/sage_vaults/test_vault/eval-retrieval")
    assert resp.status_code == 400
    assert resp.json()["code"] == "assertions_not_configured"


async def test_refresh_views_200(client):
    """POST /refresh-views returns 200 with views_generated count."""
    # Ingest a document so there's something to generate views for
    resp1 = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    assert resp1.status_code == 201

    resp2 = await client.post("/sage_vaults/test_vault/refresh-views")
    assert resp2.status_code == 200
    body = resp2.json()
    assert body["vault_id"] == "test_vault"
    assert isinstance(body["views_generated"], int)
    assert body["views_generated"] >= 1  # at least by_lifecycle/active


# ---------------------------------------------------------------------------
# Edge_id path-parameter validation on routes that take edge_id
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "method,path",
    [
        ("DELETE", "/sage_vaults/test_vault/edges/{edge_id}"),
        ("POST", "/sage_vaults/test_vault/staging-edges/{edge_id}/confirm"),
        ("POST", "/sage_vaults/test_vault/staging-edges/{edge_id}/dismiss"),
    ],
    ids=["unlink", "confirm_staging_edge", "dismiss_staging_edge"],
)
@pytest.mark.parametrize(
    "bad_input",
    ["not-a-uuid", "12345", "deadbeef-dead-beef"],
    ids=["random_text", "digits", "truncated_uuid"],
)
async def test_edge_id_route_rejects_non_uuid_400(client, method, path, bad_input):
    """Non-UUID edge_id path params surface as the structured invalid_edge_id
    (400): the typed-alias family translates the binding rejection into a typed
    SAGE 400 instead of FastAPI's native 422."""
    resp = await client.request(method, path.format(edge_id=bad_input))
    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["code"] == "invalid_edge_id", body
    assert body["detail"]["edge_id"] == bad_input, body


async def test_traverse_statement_timeout_answers_503(app, client, monkeypatch):
    """A database statement cancelled mid-traverse answers 503
    ``statement_timeout`` in the error envelope."""
    from sage.services.graph_ops import GraphOpsService
    from tests.helpers.statement_timeout import TimedOutStatement

    async def cancelled(self, request):
        raise TimedOutStatement()

    resp = await client.post(
        "/sage_vaults/test_vault/documents",
        json={"source": "test/sample.md", "source_type": "markdown"},
    )
    doc_id = resp.json()["document"]["id"]
    monkeypatch.setattr(GraphOpsService, "traverse", cancelled)
    # The server answers and then re-raises for its own error log; do not let
    # the test transport surface that re-raise as the response.
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as raw:
        timed_out = await raw.post("/sage_vaults/test_vault/traverse", json={"start_id": doc_id})
    assert timed_out.status_code == 503
    assert timed_out.json()["code"] == "statement_timeout"

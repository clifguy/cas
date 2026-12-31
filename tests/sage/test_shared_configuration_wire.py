"""Coverage configurations travel by reference on every response surface."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from sage.app import create_app
from sage.mcp_server import build_partitioned_server
from sage.models.coverage import CoverageDimension, ProcessingCoverage
from sage.services import deprecations
from sage.services.deprecations import COVERAGE_OPERATIONS, coverage_warnings
from tests.sage.test_processing_coverage import _chunks, _doc, _evidence
from tests.sage.test_validation_envelope_parity import vault_services as _shared_services

vault_services = _shared_services

VAULT = "test_vault"
COVERED = _doc(1).id
LEGACY = _doc(2).id
UNCONFIGURED = _doc(3).id

SAMPLES = tuple(
    deprecations.Deprecation(
        operation=operation,
        form=deprecations.DeprecatedForm.RESPONSE_FIELD,
        field="ProcessingIdentity.tokenization",
        replacement="another field",
        earliest_adaptation=dt.date(2027, 1, 15),
    )
    for operation in COVERAGE_OPERATIONS
)
SAMPLE_WARNING = SAMPLES[0].warning()


@pytest.fixture(autouse=True, params=[(), SAMPLES], ids=["no_deprecation", "sample_deprecation"])
def registered(request, monkeypatch) -> tuple[deprecations.Deprecation, ...]:
    """Run each case with an empty registry and with an identity field deprecated.

    The registered sample shows that every surface still delivers a response-field
    warning exactly when its response carries an identity.
    """
    deprecations.validate_registry(request.param)
    monkeypatch.setattr(deprecations, "DEPRECATIONS", request.param)
    return request.param


def _decode(result) -> dict:
    return json.loads(result[0].text)


def _warnings(body: object) -> Iterator[str]:
    """Every string listed under a ``warnings`` key anywhere in ``body``."""
    if isinstance(body, dict):
        for key, value in body.items():
            if key == "warnings" and isinstance(value, list):
                yield from (w for w in value if isinstance(w, str))
            else:
                yield from _warnings(value)
    elif isinstance(body, list):
        for item in body:
            yield from _warnings(item)


def _check_shared(body: dict, expected: bool) -> None:
    from sage.models.coverage import DIMENSIONS, canonical_configuration_hash

    owed = [SAMPLE_WARNING] if expected and deprecations.DEPRECATIONS else []
    assert [w for w in _warnings(body) if w.startswith("Deprecated:")] == owed

    def configurations(value):
        if isinstance(value, dict):
            if "processing_coverage" in value:
                coverage = value["processing_coverage"]
                for key in (*DIMENSIONS, "abstraction_quality"):
                    holder = coverage.get(key, {})
                    if holder.get("identity"):
                        assert "configuration" not in holder["identity"]
                        ref = holder["configuration_ref"]
                        assert canonical_configuration_hash(coverage["configurations"][ref]) == ref
                        yield ref
            for child in value.values():
                yield from configurations(child)
        elif isinstance(value, list):
            for child in value:
                yield from configurations(child)

    assert bool(list(configurations(body))) is expected


async def _seed(services) -> None:
    await services.graph_store.insert_document(_doc(1))
    attempt = await services.content_store.begin_processing_attempt(COVERED)
    assert await services.content_store.publish_processing(
        COVERED, attempt, _evidence(), chunks=_chunks("old")
    )
    await services.graph_store.insert_document(_doc(2))
    # Published and projected, with no identity on any dimension.
    await services.graph_store.insert_document(_doc(3))
    attempt = await services.content_store.begin_processing_attempt(UNCONFIGURED)
    chunks = _chunks("old")
    for chunk in chunks:
        chunk.document_id = UNCONFIGURED
    assert await services.content_store.publish_processing(
        UNCONFIGURED,
        attempt,
        {name: CoverageDimension() for name in _evidence()},
        chunks=chunks,
    )


async def _both(services, tool: str, args: dict, rest) -> tuple[dict, dict]:
    server = build_partitioned_server("sage")
    mcp = _decode(await server.call_tool(tool, {"vault_id": VAULT, **args}))
    app = create_app(config=services.config)
    app.state.vault_registry = {VAULT: services}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await rest(client)
    assert response.status_code == 200, response.text
    return response.json(), mcp


def _document_reads(doc_id: str, tmp_path) -> dict:
    base = f"/sage_vaults/{VAULT}/documents/{doc_id}"
    return {
        "get_document": (
            {"document_id": doc_id},
            lambda c: c.get(base),
        ),
        "read_projection": (
            {"document_id": doc_id},
            lambda c: c.get(f"{base}/projection"),
        ),
        "read_section": (
            {"document_id": doc_id, "heading_path": "Section"},
            lambda c: c.get(f"{base}/section/Section"),
        ),
        "list_headings": (
            {"document_id": doc_id},
            lambda c: c.get(f"{base}/headings"),
        ),
    }


@pytest.mark.parametrize(
    "operation", ["get_document", "read_projection", "read_section", "list_headings"]
)
async def test_document_reads_serve_configurations_by_reference(
    vault_services, operation, tmp_path
):
    await _seed(vault_services)

    args, rest = _document_reads(COVERED, tmp_path)[operation]
    for body in await _both(vault_services, operation, args, rest):
        _check_shared(body, True)
        if operation == "get_document":
            from sage.models.wire import to_wire

            stored = await vault_services.graph_store.get_document(COVERED)
            assert body["processing_coverage"] == to_wire(stored.processing_coverage)
        assert body["processing_coverage"]["configurations"], operation

    args, rest = _document_reads(UNCONFIGURED, tmp_path)[operation]
    for body in await _both(vault_services, operation, args, rest):
        assert "processing_coverage" in body, operation
        _check_shared(body, False)


async def test_a_projection_written_to_disk_uses_shared_configurations(
    vault_services,
):
    """The write-to-path delivery of read_projection (an MCP-only arm) uses references too."""
    await _seed(vault_services)
    root = Path(vault_services.config.vault.storage_root).expanduser().resolve()
    server = build_partitioned_server("sage")
    for doc_id, expected in ((COVERED, True), (UNCONFIGURED, False)):
        target = root / f"projection-{doc_id}.md"
        body = _decode(
            await server.call_tool(
                "read_projection",
                {"vault_id": VAULT, "document_id": doc_id, "write_to_path": str(target)},
            )
        )
        assert body.get("written_to"), body
        assert target.exists(), doc_id
        _check_shared(body, expected)


async def test_export_projection_shares_configurations(vault_services, tmp_path):
    await _seed(vault_services)
    for name, doc_id, expected in (
        ("covered", COVERED, True),
        ("unconfigured", UNCONFIGURED, False),
    ):
        root = Path(vault_services.config.vault.storage_root).expanduser().resolve()
        outputs = [root / f"{name}-mcp.md", root / f"{name}-rest.md"]
        server = build_partitioned_server("sage_maint")
        result = await server.call_tool(
            "export_projection",
            {"vault_id": VAULT, "document_id": doc_id, "output_path": str(outputs[0])},
        )
        bodies = [_decode(result)]
        app = create_app(config=vault_services.config)
        app.state.vault_registry = {VAULT: vault_services}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/sage_vaults/{VAULT}/documents/{doc_id}/export",
                json={"output_path": str(outputs[1])},
            )
        assert response.status_code == 200, response.text
        bodies.append(response.json())
        for body in bodies:
            _check_shared(body, expected)


async def test_search_and_pending_pages_share_configurations(vault_services):
    await _seed(vault_services)
    search = await _both(
        vault_services,
        "search",
        {"mode": "catalog", "response_mode": "full"},
        lambda c: c.post(
            f"/sage_vaults/{VAULT}/discover", json={"mode": "catalog", "response_mode": "full"}
        ),
    )
    pending = await _both(
        vault_services,
        "list_pending_metadata",
        {"response_mode": "full"},
        lambda c: c.get(f"/sage_vaults/{VAULT}/pending-metadata", params={"response_mode": "full"}),
    )
    for body in (*search, *pending):
        _check_shared(body, True)


async def test_search_and_pending_pages_without_identities_do_not_warn(vault_services):
    await vault_services.graph_store.insert_document(_doc(2))
    search = await _both(
        vault_services,
        "search",
        {"mode": "catalog", "response_mode": "full"},
        lambda c: c.post(
            f"/sage_vaults/{VAULT}/discover", json={"mode": "catalog", "response_mode": "full"}
        ),
    )
    pending = await _both(
        vault_services,
        "list_pending_metadata",
        {"response_mode": "full"},
        lambda c: c.get(f"/sage_vaults/{VAULT}/pending-metadata", params={"response_mode": "full"}),
    )
    assert all(body["results"] for body in search)
    assert all(body["items"] for body in pending)
    for body in (*search, *pending):
        _check_shared(body, False)


async def test_traverse_shares_node_configurations(vault_services):
    await _seed(vault_services)
    server = build_partitioned_server("sage")
    for source, target in ((LEGACY, COVERED), (COVERED, LEGACY)):
        created = _decode(
            await server.call_tool(
                "create_edges",
                {
                    "vault_id": VAULT,
                    "items": [
                        {
                            "edge_type": "references",
                            "source_id": source,
                            "target_id": target,
                            "source_valid_from_version": source,
                            "target_valid_from_version": target,
                        }
                    ],
                },
            )
        )
        assert created["success_count"] == 1, created

    for start, expected in ((LEGACY, True), (COVERED, False)):
        request = {
            "start_id": start,
            "edge_type": "references",
            "direction": "outbound",
            "depth": 1,
        }
        for body in await _both(
            vault_services,
            "traverse",
            request,
            lambda c, request=request: c.post(f"/sage_vaults/{VAULT}/traverse", json=request),
        ):
            assert body["nodes"], start
            _check_shared(body, expected)


async def test_metadata_and_lifecycle_writes_share_configurations_per_item(vault_services):
    await _seed(vault_services)
    for doc_id, expected in ((COVERED, True), (LEGACY, False)):
        metadata = {"items": [{"document_id": doc_id, "title": "Patched"}]}
        for body in await _both(
            vault_services,
            "update_metadata",
            metadata,
            lambda c, metadata=metadata: c.post(f"/sage_vaults/{VAULT}/metadata", json=metadata),
        ):
            assert body["results"][0]["status"] == "success", body
            _check_shared(body["results"][0], expected)

        lifecycle = {
            "items": [{"document_id": doc_id, "action": "archive"}],
            "dry_run": True,
        }
        for body in await _both(
            vault_services,
            "update_lifecycles",
            lifecycle,
            lambda c, lifecycle=lifecycle: c.post(
                f"/sage_vaults/{VAULT}/lifecycles", json=lifecycle
            ),
        ):
            assert body["results"][0]["status"] == "success", body
            _check_shared(body["results"][0], expected)


async def test_ingest_shares_source_retention_configuration(vault_services, tmp_path):
    root = Path(vault_services.config.vault.storage_root).expanduser()
    source = root / "fresh.md"
    source.write_text("# Fresh\n\nBody text.\n")
    server = build_partitioned_server("sage")
    body = _decode(
        await server.call_tool(
            "ingest_document",
            {"vault_id": VAULT, "source": "fresh.md", "metadata": {"doc_type": "note"}},
        )
    )
    assert body["processing_coverage"]["source_retention"]["scope"] == "complete", body
    _check_shared(body, True)


@pytest.mark.parametrize("operation", COVERAGE_OPERATIONS)
async def test_every_coverage_operation_warns_only_for_a_registered_identity_field(
    vault_services, operation, registered
):
    await _seed(vault_services)
    covered = (await vault_services.graph_store.get_document(COVERED)).processing_coverage
    owed = [SAMPLE_WARNING] if registered else []
    assert coverage_warnings(operation, covered) == owed
    assert coverage_warnings(operation, ProcessingCoverage()) == []
    assert coverage_warnings(operation, [{"x": covered}]) == owed


async def test_download_url_uses_shared_configurations(vault_services, monkeypatch):
    import sage.mcp_init

    class _UrlStore:
        def source_exists(self, vault_id, storage_root, source_path) -> bool:
            return True

        def download_url(self, vault_id, storage_root, source_path) -> str:
            return "https://example.invalid/source"

    monkeypatch.setattr(sage.mcp_init, "resolve_stack_vault_source_store", lambda _: _UrlStore())
    await _seed(vault_services)
    app = create_app(config=vault_services.config)
    app.state.vault_registry = {VAULT: vault_services}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for doc_id, expected in ((COVERED, True), (LEGACY, False)):
            response = await client.get(f"/sage_vaults/{VAULT}/documents/{doc_id}/download-url")
            assert response.status_code == 200, response.text
            _check_shared(response.json(), expected)


async def test_download_recipes_share_configurations(vault_services):
    import sage.mcp_init

    await _seed(vault_services)
    root = Path(vault_services.config.vault.storage_root).expanduser()
    (root / "recipe.md").write_text("# Recipe\n\nBody text.\n")
    server = build_partitioned_server("sage")
    ingested = _decode(
        await server.call_tool(
            "ingest_document",
            {"vault_id": VAULT, "source": "recipe.md", "metadata": {"doc_type": "note"}},
        )
    )
    from sage.config import SageCoreConfig
    from sage.services.transfer import reset_transfer_store

    saved = sage.mcp_init._stack_config
    sage.mcp_init.set_stack_config(
        SageCoreConfig(
            profile="cloud", transfer={"public_base_url": "https://sage.example.invalid"}
        )
    )
    reset_transfer_store()
    # Control for the source recipe: a stored document whose coverage carries
    # no identity, with its source present under the storage root.
    (root / "control.md").write_text("# Control\n\nBody text.\n")
    control = _doc(4).model_copy(update={"source_path": "control.md"})
    await vault_services.graph_store.insert_document(control)
    try:
        target = "/caller/elsewhere/out.md"
        for tool, doc_id, expected in (
            ("get_document", ingested["id"], True),
            ("get_document", control.id, False),
            ("read_projection", COVERED, True),
            ("read_projection", UNCONFIGURED, False),
        ):
            body = _decode(
                await server.call_tool(
                    tool,
                    {"vault_id": VAULT, "document_id": doc_id, "write_to_path": target},
                )
            )
            assert body.get("status") == "download_required", (tool, doc_id, body)
            _check_shared(body, expected)
    finally:
        sage.mcp_init.set_stack_config(saved)
        reset_transfer_store()

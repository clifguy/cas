"""MCP counterparts of the default-config, retrieval-health, export and view operations.

CAS-ADR-052 realizes each caller capability beneath both request surfaces.
These tests hold four maintenance tools to that rule against the REST
operations they mirror:

- ``get_default_vault_config`` -- ``GET /sage_vaults/default-config``
- ``verify_vault_retrieval`` -- ``POST /sage_vaults/{vault_id}/eval-retrieval``
- ``export_projection`` -- ``POST /sage_vaults/{vault_id}/documents/{document_id}/export``
- ``recompute_views`` -- ``POST /sage_vaults/{vault_id}/refresh-views``

Each tool has a success case and its principal refusal, and a paired-arm case
drives the tool and the route against one app, whose mounts share the process
vault registry, and requires equivalent results for the same input. Where the
two arms could agree by reimplementing the same logic, a spy on the service
entry point requires that both arms reach it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from mcp.server.fastmcp.exceptions import ToolError

from sage import mcp_server
from sage.adapters.stubs import StubContentStore
from sage.config import VaultConfig
from sage.mcp_init import SAGEServices
from sage.models.enums import SourceType
from sage.models.schemas import IngestRequest
from sage.services.utilities import UtilitiesService
from sage.services.vault_registry import VaultRegistryService
from tests.helpers.pipeline_wait import await_pipeline_idle, drain_vaults

_MISSING_DOCUMENT_ID = "00000000_no_such_document"
_HIT_ID = "aaaaaaaa_retrieval_hit"
_MISS_ID = "bbbbbbbb_retrieval_miss"


async def _serve(config_dict: dict, tmp_vault_dir: Path) -> AsyncIterator[tuple[FastAPI, str]]:
    config_path = tmp_vault_dir / "vault_config.yaml"
    config_path.write_text(yaml.safe_dump(config_dict, sort_keys=False))
    config = VaultConfig.model_validate(config_dict)

    from sage.app import _initialize_services, create_app

    app = create_app(config=config)
    registry = mcp_server._vaults
    before = set(registry)
    await _initialize_services(
        app,
        config,
        config_path=config_path,
        from_declaration=True,
        content_store_factory=lambda _brain: StubContentStore(),
    )
    try:
        yield app, config.vault.id
    finally:
        try:
            await drain_vaults(registry, set(registry) - before)
        finally:
            for vault_id in set(registry) - before:
                services = registry.pop(vault_id)
                services.close_timing()
                await services.close_storage()


@pytest.fixture
async def yaml_app(
    minimal_vault_config_dict: dict, tmp_vault_dir: Path
) -> AsyncIterator[tuple[FastAPI, str]]:
    """An app serving one vault with no retrieval-health configuration."""
    async for served in _serve(minimal_vault_config_dict, tmp_vault_dir):
        yield served


@pytest.fixture
async def retrieval_app(
    minimal_vault_config_dict: dict, tmp_vault_dir: Path
) -> AsyncIterator[tuple[FastAPI, str]]:
    """An app whose vault declares a two-assertion retrieval-health file."""
    (tmp_vault_dir / "sources" / "retrieval_assertions.yaml").write_text(
        yaml.safe_dump(
            {
                "assertions": [
                    {"query": "found query", "expected_document_id": _HIT_ID, "top_k": 5},
                    {"query": "missed query", "expected_document_id": _MISS_ID, "top_k": 5},
                ]
            }
        )
    )
    config_dict = {
        **minimal_vault_config_dict,
        "retrieval_health": {"assertions_file": "retrieval_assertions.yaml"},
    }
    async for served in _serve(config_dict, tmp_vault_dir):
        yield served


@pytest.fixture
def fixed_ranking(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every retrieval-health query ranks exactly the hit document, so one assertion misses."""

    async def ranked(self: UtilitiesService, query: str, limit: int) -> list[str]:
        return [_HIT_ID]

    monkeypatch.setattr(UtilitiesService, "_eval_ranked_document_ids", ranked)


def _spy(monkeypatch: pytest.MonkeyPatch, name: str) -> list[tuple[Any, ...]]:
    """Count calls reaching ``UtilitiesService.<name>`` while delegating to it."""
    calls: list[tuple[Any, ...]] = []
    original = getattr(UtilitiesService, name)

    async def spy(self: UtilitiesService, *args: Any) -> Any:
        calls.append(args)
        return await original(self, *args)

    monkeypatch.setattr(UtilitiesService, name, spy)
    return calls


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _ingest(
    services: SAGEServices, tmp_vault_dir: Path, name: str, *, body: str | None = None
) -> str:
    source = tmp_vault_dir / "sources" / "samples" / f"{name}.md"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(f"# {name}\n\n{body if body is not None else f'Body content for {name}.'}")
    result = await services.ingestion_service.ingest(
        IngestRequest(source=f"samples/{name}.md", source_type=SourceType.MARKDOWN)
    )
    doc_id = result.document.id
    await await_pipeline_idle(services.graph_store, doc_id, service=services.ingestion_service)
    return doc_id


_EXPORT_BODY = "Repeated evidence.\n\nRepeated evidence.\n\nFinal evidence."


async def _publish_export_inspection(services, tmp_vault_dir, doc_id, name):
    from sage.adapters.content_store_postgres import PostgresContentStore
    from sage.models.wire import to_wire
    from sage.services.discovery_inspection import InspectionAttempt, publish_inspection
    from sage.services.discovery_selection import SelectionConfig, select_discovery

    doc = await services.graph_store.get_document(doc_id)
    adapter = services.ingestion_service._adapters[SourceType.MARKDOWN]
    source = tmp_vault_dir / "sources" / "samples" / f"{name}.md"
    projection = await adapter.project(source)
    package = select_discovery(
        adapter.discover_facts(source, projection),
        source_hash=doc.source_content_hash,
        adapter_version=f"{type(adapter).__name__}:{projection.adapter_version}",
        tokenizer=lambda text: len(text.encode()),
        tokenizer_identity="utf8-byte-tokens:1",
        config=SelectionConfig(max_values=3, max_association_runs=1),
    )
    store = PostgresContentStore(services.graph_store._pool)
    generation = await store.begin_processing_attempt(doc_id)
    assert generation > 1
    attempt = InspectionAttempt(
        doc_id, generation, package.identity.processing_identity().model_dump_json()
    )
    assert await publish_inspection(store, attempt, package)
    coverage, _, _ = await store.read_processing_artifacts(doc_id)
    expected = to_wire(coverage)
    assert expected["inspection"]["generation"] == generation
    summary = expected["inspection"]["selection_summary"]
    assert summary["outcome"] == "limited"
    assert summary["associations_complete"] is False
    assert summary["established_occurrences"] == 2
    assert len(package.selected[0].associations) == 1
    return expected


async def _projection_text(app: FastAPI, vault_id: str, doc_id: str) -> str:
    async with _client(app) as client:
        resp = await client.get(f"/sage_vaults/{vault_id}/documents/{doc_id}/projection")
    assert resp.status_code == 200, resp.text
    return resp.json()["projection_text"]


# ---------------------------------------------------------------------------
# get_default_vault_config
# ---------------------------------------------------------------------------


async def test_default_vault_config_tool_serves_the_scaffold(
    yaml_app, tool_payload: Callable[[object], dict]
):
    """DC-1: the scaffold precedes the vault and creates nothing."""
    app, _ = yaml_app
    maint = app.state.mcp_mounts["/mcp_maint"]

    via_tool = tool_payload(
        await maint.call_tool("get_default_vault_config", {"vault_id": "brand_new"})
    )

    assert via_tool == VaultRegistryService.get_default_config("brand_new")
    assert via_tool["vault"]["name"] == ""
    assert via_tool["vault"]["owner"] == ""
    assert via_tool["vault"]["storage_root"].endswith("brand_new/sources")
    assert "brand_new" not in app.state.vault_registry


async def test_default_vault_config_tool_and_route_agree(
    yaml_app, tool_payload: Callable[[object], dict]
):
    """DC-2: both surfaces serve the same scaffold for the same id."""
    app, _ = yaml_app
    maint = app.state.mcp_mounts["/mcp_maint"]

    via_tool = tool_payload(
        await maint.call_tool("get_default_vault_config", {"vault_id": "brand_new"})
    )
    async with _client(app) as client:
        resp = await client.get("/sage_vaults/default-config", params={"vault_id": "brand_new"})

    assert resp.status_code == 200, resp.text
    assert via_tool == resp.json()


async def test_default_vault_config_refuses_a_malformed_id_on_both_surfaces(
    yaml_app, tool_payload: Callable[[object], dict]
):
    """DC-3: a malformed vault id is the same typed refusal on both arms."""
    app, _ = yaml_app
    maint = app.state.mcp_mounts["/mcp_maint"]

    via_tool = tool_payload(
        await maint.call_tool("get_default_vault_config", {"vault_id": "Bad Id!"})
    )
    async with _client(app) as client:
        resp = await client.get("/sage_vaults/default-config", params={"vault_id": "Bad Id!"})

    assert resp.status_code == 400, resp.text
    assert via_tool["error"] == resp.json()["code"] == "invalid_vault_id"


# ---------------------------------------------------------------------------
# verify_vault_retrieval
# ---------------------------------------------------------------------------


def test_retrieval_health_operation_is_named_as_its_tool(yaml_app):
    """VR-1: the live and committed contracts both carry the verify_* name."""
    app, _ = yaml_app
    path = "/sage_vaults/{vault_id}/eval-retrieval"

    live = app.openapi()
    assert live["paths"][path]["post"]["operationId"] == "verify_vault_retrieval"

    committed_path = (
        Path(__file__).resolve().parents[2] / "docs" / "fs" / "sage" / "sage_core_api.openapi.yaml"
    )
    committed = yaml.safe_load(committed_path.read_text())
    assert committed["paths"][path]["post"]["operationId"] == "verify_vault_retrieval"

    for spec in (live, committed):
        operation_ids = {
            op.get("operationId")
            for item in spec["paths"].values()
            for op in item.values()
            if isinstance(op, dict)
        }
        assert "eval_retrieval" not in operation_ids


async def test_verify_vault_retrieval_tool_reports_each_verdict(
    retrieval_app, fixed_ranking, tool_payload: Callable[[object], dict]
):
    """VR-2: one assertion found and one missed yields a failing, itemized report."""
    app, vault_id = retrieval_app
    maint = app.state.mcp_mounts["/mcp_maint"]

    report = tool_payload(await maint.call_tool("verify_vault_retrieval", {"vault_id": vault_id}))

    assert report["vault_id"] == vault_id
    assert report["passed"] is False
    assert report["assertion_count"] == 2
    assert report["failure_count"] == 1
    assert [f["query"] for f in report["failures"]] == ["missed query"]
    assert report["failures"][0]["expected_document_id"] == _MISS_ID


async def test_verify_vault_retrieval_tool_and_route_agree(
    retrieval_app, fixed_ranking, monkeypatch, tool_payload: Callable[[object], dict]
):
    """VR-3: both arms reach the one service entry point and report alike.

    The reports are compared as bodies. A report with a missed assertion
    carries an optional field whose value is null, ``actual_rank``, which both
    surfaces omit under the one per-field null rule.
    """
    app, vault_id = retrieval_app
    calls = _spy(monkeypatch, "eval_retrieval")
    maint = app.state.mcp_mounts["/mcp_maint"]

    via_tool = tool_payload(await maint.call_tool("verify_vault_retrieval", {"vault_id": vault_id}))
    assert len(calls) == 1
    async with _client(app) as client:
        resp = await client.post(f"/sage_vaults/{vault_id}/eval-retrieval")

    assert resp.status_code == 200, resp.text
    assert len(calls) == 2
    via_route = resp.json()
    assert via_route["failure_count"] == 1
    assert via_tool == via_route


async def test_verify_vault_retrieval_refuses_an_unconfigured_vault_on_both_surfaces(
    yaml_app, tool_payload: Callable[[object], dict]
):
    """VR-4: a vault with no assertions file is the same typed refusal on both arms."""
    app, vault_id = yaml_app
    maint = app.state.mcp_mounts["/mcp_maint"]

    via_tool = tool_payload(await maint.call_tool("verify_vault_retrieval", {"vault_id": vault_id}))
    async with _client(app) as client:
        resp = await client.post(f"/sage_vaults/{vault_id}/eval-retrieval")

    assert resp.status_code == 400, resp.text
    assert via_tool["error"] == resp.json()["code"] == "assertions_not_configured"


@pytest.fixture
async def document_store_retrieval_app(
    minimal_vault_config_dict: dict, tmp_vault_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[FastAPI, str, Any]]:
    """An app on the document-store binding whose vault names an assertions file.

    Nothing is written to the local tree: the file, when a test seeds one,
    lives only in the faked store, as it does under the cloud profile.
    """
    from tests.helpers.vault_source_selection import select_vault_source_binding

    fake = select_vault_source_binding(monkeypatch, "document_store")
    config_dict = {
        **minimal_vault_config_dict,
        "retrieval_health": {"assertions_file": "retrieval_assertions.yaml"},
    }
    async for app, vault_id in _serve(config_dict, tmp_vault_dir):
        yield app, vault_id, fake


async def test_verify_vault_retrieval_reads_a_document_store_file_on_both_surfaces(
    document_store_retrieval_app, fixed_ranking, tool_payload: Callable[[object], dict]
):
    """VR-5: a file held only in the document store yields one verdict on both arms."""
    app, vault_id, fake = document_store_retrieval_app
    fake.sources["retrieval_assertions.yaml"] = yaml.safe_dump(
        {"assertions": [{"query": "found query", "expected_document_id": _HIT_ID}]}
    ).encode()
    maint = app.state.mcp_mounts["/mcp_maint"]

    via_tool = tool_payload(await maint.call_tool("verify_vault_retrieval", {"vault_id": vault_id}))
    async with _client(app) as client:
        resp = await client.post(f"/sage_vaults/{vault_id}/eval-retrieval")

    assert resp.status_code == 200, resp.text
    assert via_tool["passed"] is True
    assert via_tool["assertion_count"] == 1
    assert via_tool == resp.json()


async def test_verify_vault_retrieval_missing_store_file_is_the_same_refusal_on_both_surfaces(
    document_store_retrieval_app, tool_payload: Callable[[object], dict]
):
    """VR-6: an assertions file absent from the store is one typed 404 on both arms."""
    app, vault_id, _ = document_store_retrieval_app
    maint = app.state.mcp_mounts["/mcp_maint"]

    via_tool = tool_payload(await maint.call_tool("verify_vault_retrieval", {"vault_id": vault_id}))
    async with _client(app) as client:
        resp = await client.post(f"/sage_vaults/{vault_id}/eval-retrieval")

    assert resp.status_code == 404, resp.text
    assert via_tool["error"] == resp.json()["code"] == "assertions_file_not_found"


# ---------------------------------------------------------------------------
# export_projection
# ---------------------------------------------------------------------------


async def test_export_projection_tool_writes_under_the_storage_root(
    yaml_app, tmp_vault_dir, tool_payload: Callable[[object], dict]
):
    """EX-1: the projection lands at the storage-root-relative path, parents created."""
    app, vault_id = yaml_app
    services = app.state.vault_registry[vault_id]
    doc_id = await _ingest(services, tmp_vault_dir, "ex_one", body=_EXPORT_BODY)
    coverage = await _publish_export_inspection(services, tmp_vault_dir, doc_id, "ex_one")
    maint = app.state.mcp_mounts["/mcp_maint"]
    target = tmp_vault_dir / "sources" / "exports" / "a" / "doc.md"
    assert not target.parent.exists()

    via_tool = tool_payload(
        await maint.call_tool(
            "export_projection",
            {"vault_id": vault_id, "document_id": doc_id, "output_path": "exports/a/doc.md"},
        )
    )

    (deprecation,) = via_tool.pop("warnings")
    assert deprecation.startswith("Deprecated: the ProcessingIdentity.configuration")
    assert via_tool == {
        "processing_coverage": coverage,
        "document_id": doc_id,
        "output_path": str(target),
    }
    assert target.read_text(encoding="utf-8") == await _projection_text(app, vault_id, doc_id)


async def test_export_projection_tool_and_route_agree(
    yaml_app, tmp_vault_dir, monkeypatch, tool_payload: Callable[[object], dict]
):
    """EX-2: both arms reach the one service entry point and write the same bytes."""
    app, vault_id = yaml_app
    doc_id = await _ingest(app.state.vault_registry[vault_id], tmp_vault_dir, "ex_pair")
    calls = _spy(monkeypatch, "export_projection")
    maint = app.state.mcp_mounts["/mcp_maint"]
    root = tmp_vault_dir / "sources"

    via_tool = tool_payload(
        await maint.call_tool(
            "export_projection",
            {"vault_id": vault_id, "document_id": doc_id, "output_path": "exports/tool.md"},
        )
    )
    assert calls == [(doc_id, "exports/tool.md")]
    async with _client(app) as client:
        resp = await client.post(
            f"/sage_vaults/{vault_id}/documents/{doc_id}/export",
            json={"output_path": "exports/route.md"},
        )

    assert resp.status_code == 200, resp.text
    assert calls == [(doc_id, "exports/tool.md"), (doc_id, "exports/route.md")]
    via_route = resp.json()
    assert via_tool == {**via_route, "output_path": str(root / "exports" / "tool.md")}
    assert (root / "exports" / "tool.md").read_bytes() == (
        root / "exports" / "route.md"
    ).read_bytes()


async def test_export_projection_tool_overwrites_an_existing_file(
    yaml_app, tmp_vault_dir, tool_payload: Callable[[object], dict]
):
    """EX-3: an occupied target is replaced, as the REST operation replaces it."""
    app, vault_id = yaml_app
    services = app.state.vault_registry[vault_id]
    doc_id = await _ingest(services, tmp_vault_dir, "ex_over", body=_EXPORT_BODY)
    coverage = await _publish_export_inspection(services, tmp_vault_dir, doc_id, "ex_over")
    target = tmp_vault_dir / "sources" / "exports" / "x.md"
    target.parent.mkdir(parents=True)
    target.write_text("stale", encoding="utf-8")
    maint = app.state.mcp_mounts["/mcp_maint"]
    projection_text = await _projection_text(app, vault_id, doc_id)
    assert target.read_text(encoding="utf-8") == "stale" != projection_text

    via_tool = tool_payload(
        await maint.call_tool(
            "export_projection",
            {"vault_id": vault_id, "document_id": doc_id, "output_path": "exports/x.md"},
        )
    )

    (deprecation,) = via_tool.pop("warnings")
    assert deprecation.startswith("Deprecated: the ProcessingIdentity.configuration")
    assert via_tool == {
        "processing_coverage": coverage,
        "document_id": doc_id,
        "output_path": str(target),
    }
    assert target.read_text(encoding="utf-8") == projection_text


@pytest.mark.parametrize("document", ["real", "missing"])
async def test_export_projection_refuses_an_escaping_path_on_both_surfaces(
    yaml_app, tmp_vault_dir, document: str, tool_payload: Callable[[object], dict]
):
    """EX-4: a path resolving outside the storage root is refused alike, nothing written.

    The argument is settled before the read, so a missing document still
    answers ``path_traversal_denied`` rather than ``document_not_found``.
    """
    app, vault_id = yaml_app
    doc_id = (
        await _ingest(app.state.vault_registry[vault_id], tmp_vault_dir, "ex_escape")
        if document == "real"
        else _MISSING_DOCUMENT_ID
    )
    maint = app.state.mcp_mounts["/mcp_maint"]
    escaped = tmp_vault_dir / "escape.md"

    via_tool = tool_payload(
        await maint.call_tool(
            "export_projection",
            {"vault_id": vault_id, "document_id": doc_id, "output_path": "../escape.md"},
        )
    )
    async with _client(app) as client:
        resp = await client.post(
            f"/sage_vaults/{vault_id}/documents/{doc_id}/export",
            json={"output_path": "../escape.md"},
        )

    assert resp.status_code == 400, resp.text
    via_route = resp.json()
    assert via_tool["error"] == via_route["code"] == "path_traversal_denied"
    assert via_tool["detail"] == via_route["detail"]
    assert not escaped.exists()


@pytest.mark.parametrize("document", ["real", "missing"])
@pytest.mark.parametrize(
    ("output_path", "code"),
    [
        (".", "path_traversal_denied"),
        ("exports", "output_path_invalid"),
        ("notes.md/doc.md", "output_path_invalid"),
    ],
    ids=["storage-root", "existing-directory", "file-ancestor"],
)
async def test_export_projection_refuses_a_non_file_target_on_both_surfaces(
    yaml_app,
    tmp_vault_dir,
    document: str,
    output_path: str,
    code: str,
    tool_payload: Callable[[object], dict],
):
    """EX-7: a target that is not a file location is refused alike, before the read.

    A missing document still answers the path refusal rather than
    ``document_not_found``, so the target is settled before the projection is read.
    """
    app, vault_id = yaml_app
    doc_id = (
        await _ingest(app.state.vault_registry[vault_id], tmp_vault_dir, "ex_directory")
        if document == "real"
        else _MISSING_DOCUMENT_ID
    )
    root = tmp_vault_dir / "sources"
    (root / "exports").mkdir(exist_ok=True)
    (root / "notes.md").write_text("notes", encoding="utf-8")
    before = {
        str(path.relative_to(root)): (path.is_dir(), path.stat().st_size, path.stat().st_mtime_ns)
        for path in root.rglob("*")
    }
    maint = app.state.mcp_mounts["/mcp_maint"]

    via_tool = tool_payload(
        await maint.call_tool(
            "export_projection",
            {"vault_id": vault_id, "document_id": doc_id, "output_path": output_path},
        )
    )
    async with _client(app) as client:
        resp = await client.post(
            f"/sage_vaults/{vault_id}/documents/{doc_id}/export",
            json={"output_path": output_path},
        )

    assert resp.status_code == 400, resp.text
    via_route = resp.json()
    assert via_tool["error"] == via_route["code"] == code
    assert via_tool["detail"] == via_route["detail"]
    assert via_route["detail"]["output_path"] == output_path
    after = {
        str(path.relative_to(root)): (path.is_dir(), path.stat().st_size, path.stat().st_mtime_ns)
        for path in root.rglob("*")
    }
    assert after == before


@pytest.mark.parametrize("document", ["real", "missing"])
async def test_export_projection_refused_under_the_cloud_profile_before_any_read(
    yaml_app, tmp_vault_dir, monkeypatch, document: str, tool_payload: Callable[[object], dict]
):
    """EX-5: without a caller-visible filesystem both arms refuse, before the read.

    The missing-document arm separates a refusal made before the read from
    one made after it, which would answer ``document_not_found`` instead.
    """
    app, vault_id = yaml_app
    doc_id = (
        await _ingest(app.state.vault_registry[vault_id], tmp_vault_dir, "ex_cloud")
        if document == "real"
        else _MISSING_DOCUMENT_ID
    )
    monkeypatch.setattr("sage.mcp_init.caller_local_filesystem_reachable", lambda: False)
    maint = app.state.mcp_mounts["/mcp_maint"]
    exports = tmp_vault_dir / "sources" / "exports"

    via_tool = tool_payload(
        await maint.call_tool(
            "export_projection",
            {"vault_id": vault_id, "document_id": doc_id, "output_path": "exports/cloud.md"},
        )
    )
    async with _client(app) as client:
        resp = await client.post(
            f"/sage_vaults/{vault_id}/documents/{doc_id}/export",
            json={"output_path": "exports/cloud.md"},
        )

    assert resp.status_code == 501, resp.text
    via_route = resp.json()
    assert via_tool["error"] == via_route["code"] == "caller_filesystem_unavailable"
    assert via_tool["detail"] == via_route["detail"]
    assert via_route["detail"]["operation"] == "export_projection"
    assert not exports.exists()


async def test_export_projection_lives_on_the_maintenance_surface_only(yaml_app):
    """EX-6: export is a maintenance tool, and the ordinary read stays read-only."""
    app, _ = yaml_app
    ordinary = app.state.mcp_mounts["/mcp"]

    with pytest.raises(ToolError, match=r"'export_projection' is registered on the 'sage_maint'"):
        await ordinary.call_tool("export_projection", {})

    tools = {tool.name: tool for tool in await ordinary.list_tools()}
    assert "output_path" not in tools["read_projection"].inputSchema["properties"]


# ---------------------------------------------------------------------------
# recompute_views
# ---------------------------------------------------------------------------


async def test_recompute_views_answers_alike_on_both_surfaces_under_the_local_profile(
    yaml_app, tmp_vault_dir, tool_payload: Callable[[object], dict]
):
    """RV-1: with a caller-visible filesystem both arms regenerate the views."""
    app, vault_id = yaml_app
    await _ingest(app.state.vault_registry[vault_id], tmp_vault_dir, "rv_local")
    maint = app.state.mcp_mounts["/mcp_maint"]
    views = tmp_vault_dir / "sources" / "views"

    via_tool = tool_payload(await maint.call_tool("recompute_views", {"vault_id": vault_id}))
    async with _client(app) as client:
        resp = await client.post(f"/sage_vaults/{vault_id}/refresh-views")

    assert resp.status_code == 200, resp.text
    assert via_tool == resp.json() == {"vault_id": vault_id, "views_generated": 2}
    assert (views / "by_lifecycle" / "active" / "rv_local.md").is_symlink()


async def test_recompute_views_refused_under_the_cloud_profile_before_the_wipe(
    yaml_app, tmp_vault_dir, monkeypatch, tool_payload: Callable[[object], dict]
):
    """RV-2: without a caller-visible filesystem both arms refuse, before the wipe.

    A sentinel under an existing ``views/`` separates a refusal made before the
    wipe from one made after it, which would still answer 501 but leave the
    views gone; the absent ``by_lifecycle/`` rules out a refusal after the
    rebuild.
    """
    import jsonschema

    from sage.models.error_contract import tool_error_schema

    app, vault_id = yaml_app
    await _ingest(app.state.vault_registry[vault_id], tmp_vault_dir, "rv_cloud")
    views = tmp_vault_dir / "sources" / "views"
    sentinel = views / "by_doc_type" / "sentinel" / "keep.txt"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_text("kept", encoding="utf-8")
    monkeypatch.setattr("sage.mcp_init.caller_local_filesystem_reachable", lambda: False)
    maint = app.state.mcp_mounts["/mcp_maint"]

    via_tool = tool_payload(await maint.call_tool("recompute_views", {"vault_id": vault_id}))
    async with _client(app) as client:
        resp = await client.post(f"/sage_vaults/{vault_id}/refresh-views")

    assert resp.status_code == 501, resp.text
    via_route = resp.json()
    assert via_tool["error"] == via_route["code"] == "caller_filesystem_unavailable"
    assert via_tool["detail"] == via_route["detail"]
    assert via_route["detail"]["operation"] == "recompute_views"
    assert via_route["message"].startswith(
        "recompute_views requires a filesystem shared between the caller and the SAGE server"
    )
    jsonschema.validate(via_tool, tool_error_schema("", "recompute_views"))
    assert sentinel.read_text(encoding="utf-8") == "kept"
    assert not (views / "by_lifecycle").exists()


@pytest.mark.parametrize("kind", ["source", "projection"])
async def test_download_recipes_preserve_established_selection_coverage(
    yaml_app, tmp_vault_dir, tmp_path, monkeypatch, tool_payload, kind
):
    """Both byte-delivery recipes preserve the actual fenced inspection generation."""
    import hashlib

    from sage.services import transfer

    app, vault_id = yaml_app
    services = app.state.vault_registry[vault_id]
    name = f"recipe_{kind}"
    doc_id = await _ingest(services, tmp_vault_dir, name, body=_EXPORT_BODY)
    expected = await _publish_export_inspection(services, tmp_vault_dir, doc_id, name)
    staging = tmp_path / "transfers"
    staging.mkdir()
    monkeypatch.setattr(transfer, "_transfer_store", transfer.TransferStore(staging_root=staging))
    monkeypatch.setattr(transfer, "_transfer_coordinates", lambda: ("http://test", 900, 3))
    monkeypatch.setattr("sage.mcp_init.caller_local_filesystem_reachable", lambda: False)
    tool_name = "get_document" if kind == "source" else "read_projection"
    recipe = tool_payload(
        await app.state.mcp_mounts["/mcp"].call_tool(
            tool_name,
            {
                "vault_id": vault_id,
                "document_id": doc_id,
                "write_to_path": str(tmp_path / "received.md"),
            },
        )
    )
    assert recipe["status"] == "download_required", recipe
    assert recipe["processing_coverage"] == expected
    expected_bytes = (
        (tmp_vault_dir / "sources" / "samples" / f"{name}.md").read_bytes()
        if kind == "source"
        else (await _projection_text(app, vault_id, doc_id)).encode()
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            f"/download/{recipe['transfer_id']}", headers={"X-Download-Token": recipe["token"]}
        )
    assert response.status_code == 200, response.text
    assert response.content == expected_bytes
    assert recipe["content_size"] == len(expected_bytes)
    assert recipe["content_hash"] == "sha256:" + hashlib.sha256(expected_bytes).hexdigest()


# ---------------------------------------------------------------------------
# bulk_ingest_document_upload
# ---------------------------------------------------------------------------


def _operation_ids(spec: dict) -> set[str]:
    return {
        op.get("operationId")
        for item in spec["paths"].values()
        for op in item.values()
        if isinstance(op, dict)
    }


def _handler_name(app: FastAPI, path: str, method: str) -> str:
    """The name of the function serving ``method path``, which the route class
    takes as the operation's default identity."""
    from fastapi.routing import APIRoute

    (route,) = [
        r
        for r in app.routes
        if isinstance(r, APIRoute) and r.path == path and method.upper() in r.methods
    ]
    return route.name


def _committed_core_spec() -> dict:
    path = (
        Path(__file__).resolve().parents[2] / "docs" / "fs" / "sage" / "sage_core_api.openapi.yaml"
    )
    return yaml.safe_load(path.read_text())


def test_multipart_bulk_ingest_operation_is_named_as_a_form_of_its_tool(yaml_app):
    """BU-1: the multipart upload carries the bulk_ingest_document_upload name."""
    app, _ = yaml_app
    path = "/sage_vaults/{vault_id}/documents:batch"

    live = app.openapi()
    committed = _committed_core_spec()
    for spec in (live, committed):
        assert spec["paths"][path]["post"]["operationId"] == "bulk_ingest_document_upload"
        assert "batch_ingest_documents" not in _operation_ids(spec)
    # The served operationId is overlaid from the committed spec, so the
    # handler's own name is held separately.
    assert _handler_name(app, path, "post") == "bulk_ingest_document_upload"


# ---------------------------------------------------------------------------
# update_staging_edge
# ---------------------------------------------------------------------------

_STAGING_PATH = "/sage_vaults/{vault_id}/staging-edges/{edge_id}"


async def _stage(services: SAGEServices, tmp_vault_dir: Path, stem: str, edge_id: str) -> str:
    """Two documents and a staging edge between them; returns the staging id."""
    from datetime import datetime, timezone

    from sage.models.schemas import StagingEdge

    source = await _ingest(services, tmp_vault_dir, f"{stem}_a")
    target = await _ingest(services, tmp_vault_dir, f"{stem}_b")
    staged, _ = await services.graph_store.insert_staging_edge(
        StagingEdge(
            id=edge_id,
            source_id=source,
            target_id=target,
            edge_type="references",
            inference_evidence="test",
            confidence_tier=2,
            created_at=datetime.now(timezone.utc),
        )
    )
    return staged.id


def _spy_staging(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """Count calls reaching ``StagingEdgesService.update_staging_edge``."""
    from sage.services.staging_edges import StagingEdgesService

    calls: list[tuple[Any, ...]] = []
    original = getattr(StagingEdgesService, "update_staging_edge", None)

    async def spy(self: StagingEdgesService, *args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        assert original is not None
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(StagingEdgesService, "update_staging_edge", spy, raising=False)
    return calls


async def _rest_update(app: FastAPI, vault_id: str, edge_id: str, body: dict):
    async with _client(app) as client:
        return await client.post(f"/sage_vaults/{vault_id}/staging-edges/{edge_id}", json=body)


async def test_update_staging_edge_confirm_agrees_on_both_surfaces(
    yaml_app, tmp_vault_dir, monkeypatch, tool_payload: Callable[[object], dict]
):
    """SE-1: confirm through the route and the tool reaches one entry point and agrees."""
    app, vault_id = yaml_app
    services = app.state.vault_registry[vault_id]
    via_rest_id = await _stage(
        services, tmp_vault_dir, "se1r", "61111111-1111-4111-8111-111111111111"
    )
    via_tool_id = await _stage(
        services, tmp_vault_dir, "se1t", "71111111-1111-4111-8111-111111111111"
    )
    calls = _spy_staging(monkeypatch)

    resp = await _rest_update(
        app, vault_id, via_rest_id, {"action": "confirm", "agent": "nightly-sync"}
    )
    via_tool = tool_payload(
        await app.state.mcp_mounts["/mcp"].call_tool(
            "update_staging_edge",
            {"vault_id": vault_id, "edge_id": via_tool_id, "action": "confirm",
             "agent": "nightly-sync"},
        )
    )  # fmt: skip

    assert resp.status_code == 200, resp.text
    via_route = resp.json()
    assert len(calls) == 2
    assert via_route["confirmed"] is True and via_tool["confirmed"] is True
    assert set(via_route) == set(via_tool)
    for payload, staged in ((via_route, via_rest_id), (via_tool, via_tool_id)):
        assert payload["staging_edge_id"] == staged
        assert await services.graph_store.get_edge(payload["production_edge_id"]) is not None
    # The route records the asserted agent; an in-process tool call runs outside
    # any request, so it attributes no one (agent attribution over MCP is
    # covered with the request middleware in place elsewhere).
    edge = await services.graph_store.get_edge(via_route["production_edge_id"])
    assert edge.created_agent is not None
    assert edge.created_agent.name == "nightly-sync"


async def test_update_staging_edge_dismiss_agrees_on_both_surfaces(
    yaml_app, tmp_vault_dir, monkeypatch, tool_payload: Callable[[object], dict]
):
    """SE-2: dismiss through either surface deletes the edge and creates none."""
    app, vault_id = yaml_app
    services = app.state.vault_registry[vault_id]
    via_rest_id = await _stage(
        services, tmp_vault_dir, "se2r", "81111111-1111-4111-8111-111111111111"
    )
    via_tool_id = await _stage(
        services, tmp_vault_dir, "se2t", "91111111-1111-4111-8111-111111111111"
    )
    calls = _spy_staging(monkeypatch)

    resp = await _rest_update(app, vault_id, via_rest_id, {"action": "dismiss"})
    via_tool = tool_payload(
        await app.state.mcp_mounts["/mcp"].call_tool(
            "update_staging_edge",
            {"vault_id": vault_id, "edge_id": via_tool_id, "action": "dismiss"},
        )
    )

    assert resp.status_code == 200, resp.text
    assert len(calls) == 2
    assert resp.json() == {"dismissed": True, "staging_edge_id": via_rest_id}
    assert via_tool == {"dismissed": True, "staging_edge_id": via_tool_id}
    assert await services.graph_store.list_staging_edges() == []
    assert (await services.graph_store.get_edge_counts_by_type()).get("references", 0) == 0


async def test_update_staging_edge_refuses_an_unknown_action_on_both_surfaces(
    yaml_app, tmp_vault_dir, tool_payload: Callable[[object], dict]
):
    """SE-3: an unknown action is the same typed refusal, naming the vocabulary."""
    app, vault_id = yaml_app
    services = app.state.vault_registry[vault_id]
    staged = await _stage(services, tmp_vault_dir, "se3", "a1111111-1111-4111-8111-111111111111")

    resp = await _rest_update(app, vault_id, staged, {"action": "approve"})
    via_tool = tool_payload(
        await app.state.mcp_mounts["/mcp"].call_tool(
            "update_staging_edge",
            {"vault_id": vault_id, "edge_id": staged, "action": "approve"},
        )
    )

    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["code"] == via_tool["error"] == "invalid_action"
    assert body["detail"]["known_actions"] == ["confirm", "dismiss"]
    assert via_tool["detail"]["known_actions"] == ["confirm", "dismiss"]


async def test_update_staging_edge_refuses_an_unknown_edge_on_both_surfaces(
    yaml_app, tool_payload: Callable[[object], dict]
):
    """SE-4: an edge that was never staged is staging_edge_not_found on both arms."""
    app, vault_id = yaml_app
    missing = "b1111111-1111-4111-8111-111111111111"

    resp = await _rest_update(app, vault_id, missing, {"action": "dismiss"})
    via_tool = tool_payload(
        await app.state.mcp_mounts["/mcp"].call_tool(
            "update_staging_edge",
            {"vault_id": vault_id, "edge_id": missing, "action": "dismiss"},
        )
    )

    assert resp.status_code == 404, resp.text
    assert resp.json()["code"] == via_tool["error"] == "staging_edge_not_found"


async def test_update_staging_edge_checks_the_vault_before_the_action_on_both_surfaces(
    yaml_app, tool_payload: Callable[[object], dict]
):
    """SE-6: an unknown vault outranks an unknown action, on either surface."""
    app, _ = yaml_app
    edge = "c1111111-1111-4111-8111-111111111111"
    body = {"action": "approve"}

    resp = await _rest_update(app, "no_such_vault", edge, body)
    via_tool = tool_payload(
        await app.state.mcp_mounts["/mcp"].call_tool(
            "update_staging_edge", {"vault_id": "no_such_vault", "edge_id": edge, **body}
        )
    )

    assert resp.status_code == 404, resp.text
    assert resp.json()["code"] == via_tool["error"] == "vault_not_found"


async def test_update_staging_edge_checks_the_agent_before_the_action_on_both_surfaces(
    yaml_app, tool_payload: Callable[[object], dict]
):
    """SE-7: a malformed agent outranks an unknown action, on either surface."""
    app, vault_id = yaml_app
    edge = "d1111111-1111-4111-8111-111111111111"
    body = {"action": "approve", "agent": "Not An Agent"}

    resp = await _rest_update(app, vault_id, edge, body)
    via_tool = tool_payload(
        await app.state.mcp_mounts["/mcp"].call_tool(
            "update_staging_edge", {"vault_id": vault_id, "edge_id": edge, **body}
        )
    )

    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == via_tool["error"] == "invalid_parameter"


def test_discrete_staging_operations_are_deprecated_in_favour_of_update(yaml_app):
    """SE-5: confirm and dismiss are marked deprecated; the update operation is not."""
    app, _ = yaml_app
    assert _handler_name(app, _STAGING_PATH, "post") == "update_staging_edge"
    for spec in (app.openapi(), _committed_core_spec()):
        assert spec["paths"][_STAGING_PATH]["post"]["operationId"] == "update_staging_edge"
        assert not spec["paths"][_STAGING_PATH]["post"].get("deprecated", False)
        for verb in ("confirm", "dismiss"):
            operation = spec["paths"][f"{_STAGING_PATH}/{verb}"]["post"]
            assert operation["operationId"] == f"{verb}_staging_edge"
            assert operation.get("deprecated") is True, verb

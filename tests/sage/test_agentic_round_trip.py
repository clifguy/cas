"""Agentic round-trip tests: TEST-SAGE-BH-116 through TEST-SAGE-BH-124.

Covers the read-modify-reingest pattern: agents fetch original file bytes
via `get_document(include_content=true)`, edit the file locally, then
re-ingest as a new version via `ingest(predecessor_id=...)`.
"""

import asyncio
import base64
import hashlib
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml
from httpx import ASGITransport, AsyncClient

from sage.adapters.interfaces import AbstractionProvider
from sage.adapters.stubs import (
    StubAbstractionProvider,
    StubContentStore,
    StubEmbeddingProvider,
)
from sage.api.errors import (
    BinaryContentRefusedError,
    DocumentNotFoundError,
    IdenticalContentSupersedeError,
    SupersedeTargetNotActiveError,
    WritePathExistsError,
    WritePathInvalidError,
)
from sage.app import _initialize_services, create_app
from sage.config import VaultConfig
from sage.models.enums import PipelineStatus, SourceType
from sage.models.enums import SourceType as _SourceType  # alias for fixture
from sage.models.schemas import (
    Document,
    DocumentWithContent,
    IngestRequest,
    SetLifecycleRequest,
)
from sage.services.documents import DocumentsService
from sage.services.ingestion import IngestionService
from sage.source_adapters.markdown_adapter import MarkdownAdapter
from tests.helpers.pipeline_wait import await_pipeline_idle, drain_vaults


def _id(name: str) -> str:
    """Translate a short test name to a shape-conformant document ID.

    The ID validator in sage/models/schemas.py requires the pattern
    ^[0-9a-f]{8}_[a-z0-9_]+$. Test fixtures use short readable names
    like "a1" or "doc_a"; this helper wraps them so the values still
    construct valid IngestRequest / SetLifecycleRequest instances.
    Deterministic — the same name always yields the same id.
    """
    return f"{hashlib.sha256(name.encode()).hexdigest()[:8]}_{name}"


# ---------------------------------------------------------------------------
# Slow stub for BH-130
# ---------------------------------------------------------------------------

#: The slow provider's delay, and the line both BH-130 arms are measured
#: against: a call that waits for abstraction takes at least this long, and one
#: that does not returns within half of it.
_BH130_DELAY_S = 1.0


class _SlowStubAbstractionProvider(AbstractionProvider):
    """Abstraction provider that sleeps for `delay_s` before returning.

    Used to force a measurable gap between `wait_for_pipeline=True` and
    `wait_for_pipeline=False` call durations without involving a real LLM.
    """

    def __init__(self, delay_s: float = _BH130_DELAY_S) -> None:
        self._delay_s = delay_s

    async def generate_abstract(self, text: str, max_tokens: int, doc_type: str | None) -> str:
        await asyncio.sleep(self._delay_s)
        return f"Slow stub abstract ({self._delay_s}s delay)"


# ---------------------------------------------------------------------------
# Polling helper
# ---------------------------------------------------------------------------


async def await_pipeline_terminal(graph_store, service, doc_id: str, timeout_s: float = 30.0):
    """Wait until the document is settled and unclaimed. Returns the Document.

    Thin adapter over the shared wait, keeping this module's deadline-shaped
    signature. A stuck or never-started background pipeline still fails the
    test loudly, naming the last status observed.
    """
    return await await_pipeline_idle(
        graph_store,
        doc_id,
        service=service,
        attempts=max(1, int(timeout_s / 0.05)),
        delay=0.05,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _seed_file(tmp_vault_dir: Path, relative: str, content: str) -> Path:
    full = tmp_vault_dir / "sources" / relative
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(content)
    return full


# ---------------------------------------------------------------------------
# API fixtures (HTTP layer tests for include_content)
# ---------------------------------------------------------------------------


@pytest.fixture
async def app(minimal_vault_config_dict, tmp_vault_dir):
    config = VaultConfig.model_validate(minimal_vault_config_dict)
    app = create_app(config=config)
    await _initialize_services(
        app,
        config,
        content_store=StubContentStore(),
        embedding_provider=StubEmbeddingProvider(),
        abstraction_provider=StubAbstractionProvider(),
    )
    yield app
    try:
        await drain_vaults(app.state.vault_registry)
    finally:
        for services in app.state.vault_registry.values():
            services.close_timing()
            await services.close_storage()


@pytest.fixture
async def client(app):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def _ingest_via_api(client, source: str, body_extra: dict | None = None) -> dict:
    payload = {"source": source, "source_type": "markdown"}
    if body_extra:
        payload.update(body_extra)
    resp = await client.post("/sage_vaults/test_vault/documents", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()["document"]


# ---------------------------------------------------------------------------
# TEST-SAGE-BH-116: get_document without include_content omits file content
# ---------------------------------------------------------------------------


async def test_bh_116_get_document_without_include_content_omits_content(client, tmp_vault_dir):
    _seed_file(tmp_vault_dir, "bh116.md", "# Hello\n\nBody.")
    doc = await _ingest_via_api(client, "bh116.md")

    resp = await client.get(f"/sage_vaults/test_vault/documents/{doc['id']}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["id"] == doc["id"]
    assert body.get("content") is None
    assert body.get("content_size") is None
    # Self-describing markers (CAS-ADR-039): a metadata-only read succeeded
    # but carries no content body.
    assert body["read_meta"]["success"] is True
    assert body["read_meta"]["body_present"] is False
    assert "body_length" not in body["read_meta"]

    # And explicit false matches the default.
    resp2 = await client.get(
        f"/sage_vaults/test_vault/documents/{doc['id']}",
        params={"include_content": "false"},
    )
    assert resp2.status_code == 200
    body2 = resp2.json()
    assert body2.get("content") is None
    assert body2.get("content_size") is None


# ---------------------------------------------------------------------------
# TEST-SAGE-BH-117: include_content returns base64 bytes and size
# ---------------------------------------------------------------------------


async def test_bh_117_get_document_with_include_content(client, tmp_vault_dir):
    original = "# BH-117\n\nExact byte sequence for round-trip verification.\n"
    _seed_file(tmp_vault_dir, "bh117.md", original)
    doc = await _ingest_via_api(client, "bh117.md")

    resp = await client.get(
        f"/sage_vaults/test_vault/documents/{doc['id']}",
        params={"include_content": "true"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["id"] == doc["id"]
    assert isinstance(body["content"], str)
    decoded = base64.b64decode(body["content"])
    assert decoded == original.encode("utf-8")
    assert body["content_size"] == len(original.encode("utf-8"))
    # Self-describing markers (CAS-ADR-039): inline content is present and its
    # length is reported, distinguishing a populated read from a thin one.
    assert body["read_meta"]["success"] is True
    assert body["read_meta"]["body_present"] is True
    assert body["read_meta"]["body_length"] == len(original.encode("utf-8"))


# ---------------------------------------------------------------------------
# TEST-SAGE-BH-118: include_content rejects files above size ceiling
# ---------------------------------------------------------------------------


async def test_bh_118_include_content_rejects_oversize(client, tmp_vault_dir, monkeypatch):
    # Seed a file of ~2 KB and set the ceiling to 512 bytes.
    large_body = "# BH-118\n\n" + ("X" * 2000)
    _seed_file(tmp_vault_dir, "bh118.md", large_body)
    doc = await _ingest_via_api(client, "bh118.md")

    monkeypatch.setenv("SAGE_MAX_INLINE_CONTENT_BYTES", "512")

    resp = await client.get(
        f"/sage_vaults/test_vault/documents/{doc['id']}",
        params={"include_content": "true"},
    )
    assert resp.status_code == 413
    body = resp.json()
    assert body["code"] == "content_too_large"
    detail = body["detail"]
    assert detail["document_id"] == doc["id"]
    assert detail["max_bytes"] == 512
    assert detail["size_bytes"] > 512

    # Metadata-only response still works.
    resp2 = await client.get(f"/sage_vaults/test_vault/documents/{doc['id']}")
    assert resp2.status_code == 200


# ---------------------------------------------------------------------------
# TEST-SAGE-BH-119: include_content returns 404 when vault file missing
# ---------------------------------------------------------------------------


async def test_bh_119_include_content_missing_file_404(client, tmp_vault_dir):
    _seed_file(tmp_vault_dir, "bh119.md", "# BH-119\n\nBody.")
    doc = await _ingest_via_api(client, "bh119.md")

    # Remove the vault-local file out-of-band.
    vault_file = tmp_vault_dir / "sources" / doc["source_path"]
    assert vault_file.exists()
    vault_file.unlink()

    resp = await client.get(
        f"/sage_vaults/test_vault/documents/{doc['id']}",
        params={"include_content": "true"},
    )
    assert resp.status_code == 404
    body = resp.json()
    assert body["code"] == "content_file_missing"
    assert body["detail"]["document_id"] == doc["id"]
    assert body["detail"]["source_path"] == doc["source_path"]

    # Metadata-only response still succeeds (the record is intact).
    resp2 = await client.get(f"/sage_vaults/test_vault/documents/{doc['id']}")
    assert resp2.status_code == 200


# ---------------------------------------------------------------------------
# TEST-SAGE-BH-125: write_to_path writes file and returns metadata only
# ---------------------------------------------------------------------------


async def test_bh_125_write_to_path_happy_path(client, tmp_vault_dir, tmp_path):
    body = "# BH-125\n\nExact byte sequence for on-disk delivery.\n"
    _seed_file(tmp_vault_dir, "bh125.md", body)
    doc = await _ingest_via_api(client, "bh125.md")

    workspace = tmp_path / "agent_workspace"
    workspace.mkdir()
    target = workspace / "bh125_copy.md"
    assert not target.exists()

    resp = await client.get(
        f"/sage_vaults/test_vault/documents/{doc['id']}",
        params={"write_to_path": str(target)},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["id"] == doc["id"]
    assert payload["written_to"] == str(target)
    assert payload["content_size"] == len(body.encode("utf-8"))
    assert payload["content_hash"] == "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()
    # No inline content in write_to_path mode.
    assert payload.get("content") is None
    # Self-describing markers (CAS-ADR-039): bytes were delivered to disk, not
    # inline, so no body is present and body_length is null for write-to-path.
    assert payload["read_meta"]["success"] is True
    assert payload["read_meta"]["body_present"] is False
    assert "body_length" not in payload["read_meta"]

    # File landed correctly.
    assert target.exists()
    assert target.read_bytes() == body.encode("utf-8")


async def test_bh_125b_write_to_path_without_caller_filesystem_returns_a_recipe(
    client, tmp_vault_dir, tmp_path, monkeypatch
):
    """Where the server cannot reach the caller's filesystem, the route returns a recipe.

    The operation answers with a download recipe rather than a document in that
    case, and the route must declare and serve both. A route declaring the
    document alone fails response validation on the recipe, which is a server
    error on exactly the profile the recipe exists for.

    Anti-coincidental-pass: the body is validated against the operation's own
    published 200 response, so a route that returned the recipe while the spec
    still declared the document alone fails as surely as one that errored.
    """
    import jsonschema
    import yaml

    from tests.sage.test_wire_shape_conformance import (
        SAGE_CORE_SPEC_PATH,
        _absolute_refs,
        _registry_for,
    )

    body = "# BH-125b\n\nDelivered by recipe.\n"
    _seed_file(tmp_vault_dir, "bh125b.md", body)
    doc = await _ingest_via_api(client, "bh125b.md")
    from sage import mcp_init
    from sage.config import StackTransferConfig
    from sage.services.transfer import reset_transfer_store

    stack = mcp_init.get_stack_config()
    monkeypatch.setattr(
        mcp_init,
        "_stack_config",
        stack.model_copy(
            update={"transfer": StackTransferConfig(public_base_url="https://sage.example.org")}
        ),
    )
    monkeypatch.setattr("sage.mcp_init.caller_local_filesystem_reachable", lambda: False)
    reset_transfer_store()
    target = tmp_path / "caller" / "bh125b_copy.md"

    resp = await client.get(
        f"/sage_vaults/test_vault/documents/{doc['id']}",
        params={"write_to_path": str(target)},
    )

    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["status"] == "download_required"
    assert payload["content_hash"] == "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()
    assert not target.exists(), "the server must not write a path it cannot see"

    spec = yaml.safe_load(SAGE_CORE_SPEC_PATH.read_text())
    operation = spec["paths"]["/sage_vaults/{vault_id}/documents/{document_id}"]["get"]
    schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
    jsonschema.Draft202012Validator(_absolute_refs(schema), registry=_registry_for(spec)).validate(
        payload
    )
    reset_transfer_store()


# ---------------------------------------------------------------------------
# TEST-SAGE-BH-126: write_to_path refuses existing target
# ---------------------------------------------------------------------------


async def test_bh_126_write_to_path_refuses_existing_target(client, tmp_vault_dir, tmp_path):
    _seed_file(tmp_vault_dir, "bh126.md", "# BH-126\n\nBody.")
    doc = await _ingest_via_api(client, "bh126.md")

    target = tmp_path / "existing.md"
    target.write_text("pre-existing content; must not be overwritten")
    pre_bytes = target.read_bytes()

    resp = await client.get(
        f"/sage_vaults/test_vault/documents/{doc['id']}",
        params={"write_to_path": str(target)},
    )
    assert resp.status_code == 409
    body = resp.json()
    assert body["code"] == "write_path_exists"
    assert body["detail"]["write_to_path"] == str(target)

    # Existing file is unchanged.
    assert target.read_bytes() == pre_bytes


# ---------------------------------------------------------------------------
# TEST-SAGE-BH-127: write_to_path requires existing writable parent
# ---------------------------------------------------------------------------


async def test_bh_127_write_to_path_missing_parent(client, tmp_vault_dir, tmp_path):
    _seed_file(tmp_vault_dir, "bh127a.md", "# BH-127\n\nBody.")
    doc = await _ingest_via_api(client, "bh127a.md")

    # Case 1: missing parent directory.
    missing_target = tmp_path / "does_not_exist" / "out.md"
    resp = await client.get(
        f"/sage_vaults/test_vault/documents/{doc['id']}",
        params={"write_to_path": str(missing_target)},
    )
    assert resp.status_code == 400
    body = resp.json()
    assert body["code"] == "write_path_invalid"
    assert "parent directory does not exist" in body["detail"]["reason"]
    assert not missing_target.exists()


async def test_bh_127_write_to_path_unwritable_parent(client, tmp_vault_dir, tmp_path):
    _seed_file(tmp_vault_dir, "bh127b.md", "# BH-127\n\nBody.")
    doc = await _ingest_via_api(client, "bh127b.md")

    readonly = tmp_path / "readonly"
    readonly.mkdir()
    try:
        readonly.chmod(0o555)  # r-x, no write
        target = readonly / "out.md"

        resp = await client.get(
            f"/sage_vaults/test_vault/documents/{doc['id']}",
            params={"write_to_path": str(target)},
        )
        assert resp.status_code == 400
        body = resp.json()
        assert body["code"] == "write_path_invalid"
        assert "not writable" in body["detail"]["reason"]
        assert not target.exists()
    finally:
        # Restore write so pytest can clean up the tmp dir.
        readonly.chmod(0o755)


# ---------------------------------------------------------------------------
# TEST-SAGE-BH-128: rejects both include_content and write_to_path
# ---------------------------------------------------------------------------


async def test_bh_128_mutual_exclusion(client, tmp_vault_dir, tmp_path):
    _seed_file(tmp_vault_dir, "bh128.md", "# BH-128\n\nBody.")
    doc = await _ingest_via_api(client, "bh128.md")

    target = tmp_path / "bh128_out.md"
    resp = await client.get(
        f"/sage_vaults/test_vault/documents/{doc['id']}",
        params={"include_content": "true", "write_to_path": str(target)},
    )
    assert resp.status_code == 400
    body = resp.json()
    assert body["code"] == "content_delivery_conflict"
    # No file written on the conflict.
    assert not target.exists()


# ---------------------------------------------------------------------------
# TEST-SAGE-BH-129: supersede commits before pipeline completes
# ---------------------------------------------------------------------------


async def test_bh_129_supersede_atomic_with_ingest_response(
    tmp_vault_dir, graph_store, ingestion_service, lifecycle_service
):
    _seed_file(tmp_vault_dir, "bh129_v1.md", "# V1\n\nOriginal content.")
    _seed_file(tmp_vault_dir, "bh129_v2.md", "# V2\n\nRevised content.")

    v1 = await ingestion_service.ingest(
        IngestRequest(source="bh129_v1.md", source_type=_SourceType.MARKDOWN)
    )

    v2 = await ingestion_service.ingest(
        IngestRequest(
            source="bh129_v2.md",
            source_type=_SourceType.MARKDOWN,
            predecessor_id=v1.document.id,
        ),
        wait_for_pipeline=False,
    )

    # Immediately after ingest returns, with no polling, the version
    # chain must be complete regardless of pipeline state.
    predecessor = await graph_store.get_document(v1.document.id)
    assert predecessor.lifecycle_status == "archived"

    edges = await graph_store.get_edges_by_source(v2.document.id)
    supersedes_edges = [
        e for e in edges if e.edge_type == "supersedes" and e.target_id == v1.document.id
    ]
    assert len(supersedes_edges) == 1

    # New document is active even while background pipeline is pending.
    new_doc_now = await graph_store.get_document(v2.document.id)
    assert new_doc_now.lifecycle_status == "active"

    # Allow background pipeline to complete, then verify terminal state.
    terminal = await await_pipeline_terminal(graph_store, ingestion_service, v2.document.id)
    assert terminal.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE

    # Supersedes edge and archival are unchanged by pipeline completion.
    edges_after = await graph_store.get_edges_by_source(v2.document.id)
    supersedes_after = [
        e for e in edges_after if e.edge_type == "supersedes" and e.target_id == v1.document.id
    ]
    assert [e.id for e in supersedes_after] == [e.id for e in supersedes_edges]
    predecessor_after = await graph_store.get_document(v1.document.id)
    assert predecessor_after.lifecycle_status == "archived"


# ---------------------------------------------------------------------------
# TEST-SAGE-BH-130: wait_for_pipeline decides whether ingest() waits
# ---------------------------------------------------------------------------


@pytest.fixture
def slow_ingestion_service(
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    minimal_config,
    lifecycle_service,
):
    """IngestionService wired to a deliberately slow abstraction provider.

    Used to prove wait_for_pipeline=False is not blocked by abstraction.
    """
    return IngestionService(
        graph_store=graph_store,
        lock_manager=lock_manager,
        content_store=stub_content_store,
        embedding_provider=stub_embedding_provider,
        abstraction_provider=_SlowStubAbstractionProvider(),
        config=minimal_config,
        source_adapters={_SourceType.MARKDOWN: MarkdownAdapter()},
        lifecycle_service=lifecycle_service,
    )


async def test_bh_130_fire_and_forget_returns_fast(
    tmp_vault_dir, graph_store, slow_ingestion_service
):
    _seed_file(tmp_vault_dir, "bh130_fast.md", "# Fast path\n\nBody.")

    start = time.monotonic()
    result = await slow_ingestion_service.ingest(
        IngestRequest(source="bh130_fast.md", source_type=_SourceType.MARKDOWN),
        wait_for_pipeline=False,
    )
    elapsed = time.monotonic() - start

    # Returns well inside the abstraction delay, and the status read there shows
    # abstraction unfinished. Within the delay a completed status could only have
    # come from waiting for it, which is what the timing bound keeps true.
    assert elapsed < _BH130_DELAY_S / 2, f"fire-and-forget ingest took {elapsed:.2f}s"
    assert result.document.pipeline_status != PipelineStatus.ABSTRACTION_COMPLETE
    # Background task will finish the pipeline eventually.
    terminal = await await_pipeline_terminal(
        graph_store, slow_ingestion_service, result.document.id, timeout_s=10.0
    )
    assert terminal.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE


async def test_bh_130_sync_path_waits_for_pipeline(
    tmp_vault_dir, graph_store, slow_ingestion_service
):
    _seed_file(tmp_vault_dir, "bh130_sync.md", "# Sync path\n\nBody.")

    start = time.monotonic()
    result = await slow_ingestion_service.ingest(
        IngestRequest(source="bh130_sync.md", source_type=_SourceType.MARKDOWN),
        wait_for_pipeline=True,
    )
    elapsed = time.monotonic() - start

    # wait_for_pipeline=True must block until abstraction completes.
    assert elapsed >= _BH130_DELAY_S, f"sync ingest returned too fast: {elapsed:.2f}s"
    assert result.document.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE


# ---------------------------------------------------------------------------
# TEST-SAGE-BH-120: ingest with predecessor_id links new version
# ---------------------------------------------------------------------------


async def test_bh_120_predecessor_id_happy_path(
    tmp_vault_dir, graph_store, ingestion_service, lifecycle_service
):
    _seed_file(tmp_vault_dir, "bh120_v1.md", "# Version 1\n\nOriginal content.")
    _seed_file(tmp_vault_dir, "bh120_v2.md", "# Version 2\n\nRevised content.")

    v1 = await ingestion_service.ingest(
        IngestRequest(source="bh120_v1.md", source_type=SourceType.MARKDOWN)
    )
    v2 = await ingestion_service.ingest(
        IngestRequest(
            source="bh120_v2.md",
            source_type=SourceType.MARKDOWN,
            predecessor_id=v1.document.id,
        )
    )

    assert v2.is_new is True
    assert v2.document.lifecycle_status == "active"

    predecessor = await graph_store.get_document(v1.document.id)
    assert predecessor.lifecycle_status == "archived"

    # Verify the supersedes edge exists: new -> old.
    edges = await graph_store.get_edges_by_source(v2.document.id)
    supersedes_edges = [
        e for e in edges if e.edge_type == "supersedes" and e.target_id == v1.document.id
    ]
    assert len(supersedes_edges) == 1


# ---------------------------------------------------------------------------
# TEST-SAGE-BH-121: ingest with nonexistent predecessor returns 404
# ---------------------------------------------------------------------------


async def test_bh_121_supersedes_nonexistent_predecessor(
    tmp_vault_dir, graph_store, ingestion_service
):
    _seed_file(tmp_vault_dir, "bh121.md", "# BH-121\n\nBody.")

    with pytest.raises(DocumentNotFoundError) as exc_info:
        await ingestion_service.ingest(
            IngestRequest(
                source="bh121.md",
                source_type=SourceType.MARKDOWN,
                predecessor_id=_id("nonexistent_id"),
            )
        )
    assert exc_info.value.status_code == 404

    # No document record created.
    all_docs = await graph_store.list_all_documents()
    assert all_docs == []


# ---------------------------------------------------------------------------
# TEST-SAGE-BH-122: ingest with non-active predecessor returns 409
# ---------------------------------------------------------------------------


async def test_bh_122_supersedes_non_active_predecessor(
    tmp_vault_dir, graph_store, ingestion_service, lifecycle_service
):
    _seed_file(tmp_vault_dir, "bh122_v1.md", "# V1\n\nOriginal.")
    _seed_file(tmp_vault_dir, "bh122_v2.md", "# V2\n\nRevised.")

    v1 = await ingestion_service.ingest(
        IngestRequest(source="bh122_v1.md", source_type=SourceType.MARKDOWN)
    )
    # Archive the predecessor directly (simulating a non-active target).
    await lifecycle_service._set_lifecycle(v1.document.id, SetLifecycleRequest(action="archive"))

    with pytest.raises(SupersedeTargetNotActiveError) as exc_info:
        await ingestion_service.ingest(
            IngestRequest(
                source="bh122_v2.md",
                source_type=SourceType.MARKDOWN,
                predecessor_id=v1.document.id,
            )
        )
    err = exc_info.value
    assert err.status_code == 409
    assert err.detail["predecessor_id"] == v1.document.id
    assert err.detail["current_state"] == "archived"
    assert err.detail["required_state"] == "active"

    # Only the predecessor exists; no new document record.
    all_docs = await graph_store.list_all_documents()
    assert len(all_docs) == 1
    assert all_docs[0].id == v1.document.id

    # No supersedes edge was created.
    edges = await graph_store.get_edges_by_source(v1.document.id)
    assert [e for e in edges if e.edge_type == "supersedes"] == []


# ---------------------------------------------------------------------------
# TEST-SAGE-BH-123: ingest with identical content returns 409
# ---------------------------------------------------------------------------


async def test_bh_123_supersedes_identical_content(tmp_vault_dir, graph_store, ingestion_service):
    body = "# Identical\n\nSame bytes in both versions.\n"
    _seed_file(tmp_vault_dir, "bh123_a.md", body)
    _seed_file(tmp_vault_dir, "bh123_b.md", body)

    v1 = await ingestion_service.ingest(
        IngestRequest(source="bh123_a.md", source_type=SourceType.MARKDOWN)
    )

    with pytest.raises(IdenticalContentSupersedeError) as exc_info:
        await ingestion_service.ingest(
            IngestRequest(
                source="bh123_b.md",
                source_type=SourceType.MARKDOWN,
                predecessor_id=v1.document.id,
            )
        )
    err = exc_info.value
    assert err.status_code == 409
    assert err.code == "identical_content_supersede"
    assert err.detail["predecessor_id"] == v1.document.id

    # Predecessor is unchanged.
    predecessor = await graph_store.get_document(v1.document.id)
    assert predecessor.lifecycle_status == "active"

    # No new document or edge.
    all_docs = await graph_store.list_all_documents()
    assert len(all_docs) == 1
    edges = await graph_store.get_edges_by_source(v1.document.id)
    assert [e for e in edges if e.edge_type == "supersedes"] == []


# ---------------------------------------------------------------------------
# TEST-SAGE-BH-124: predecessor validation runs before projection
# ---------------------------------------------------------------------------


async def test_bh_124_validation_before_projection(
    tmp_vault_dir, graph_store, ingestion_service, lifecycle_service
):
    # Case 1: bogus predecessor ID -> 404, no document created.
    _seed_file(tmp_vault_dir, "bh124_case1.md", "# BH-124 case 1\n\nBody.")
    with pytest.raises(DocumentNotFoundError):
        await ingestion_service.ingest(
            IngestRequest(
                source="bh124_case1.md",
                source_type=SourceType.MARKDOWN,
                predecessor_id=_id("bogus_predecessor"),
            )
        )
    assert await graph_store.list_all_documents() == []

    # Case 2: archived predecessor -> 409, no new document created.
    _seed_file(tmp_vault_dir, "bh124_pred.md", "# Predecessor\n\nOriginal.")
    _seed_file(tmp_vault_dir, "bh124_case2.md", "# BH-124 case 2\n\nBody.")
    pred = await ingestion_service.ingest(
        IngestRequest(source="bh124_pred.md", source_type=SourceType.MARKDOWN)
    )
    await lifecycle_service._set_lifecycle(pred.document.id, SetLifecycleRequest(action="archive"))

    with pytest.raises(SupersedeTargetNotActiveError):
        await ingestion_service.ingest(
            IngestRequest(
                source="bh124_case2.md",
                source_type=SourceType.MARKDOWN,
                predecessor_id=pred.document.id,
            )
        )
    all_docs = await graph_store.list_all_documents()
    assert [d.id for d in all_docs] == [pred.document.id]


# ---------------------------------------------------------------------------
# get_document body-form marker + binary-container refusal (CAS-ADR-039)
# ---------------------------------------------------------------------------


async def _persist_document(
    graph_store,
    *,
    doc_id: str,
    source_type: SourceType,
    source_path: str,
) -> Document:
    """Persist a minimal Document record directly into the graph store."""
    now = datetime.now(timezone.utc)
    doc = Document(
        id=doc_id,
        title=doc_id,
        source_type=source_type,
        source_path=source_path,
        lifecycle_status="active",
        source_content_hash=f"sha256:{hashlib.sha256(doc_id.encode()).hexdigest()}",
        adapter_version="1.0",
        created_by="test",
        created_at=now,
        last_modified_by="test",
        updated_at=now,
    )
    await graph_store.insert_document(doc)
    return doc


async def test_text_document_stamps_body_form_text_and_delivers(
    tmp_vault_dir, graph_store, minimal_config
):
    """A text-source read delivers content AND declares body_form='text'.

    Regression guard: extracted-text callers keep their bytes and now
    receive a positive form signal rather than inferring it.
    """
    service = DocumentsService(graph_store, minimal_config)
    original = "# T-0253\n\nScannable text body.\n"
    _seed_file(tmp_vault_dir, "t0253_text.md", original)
    doc = await _persist_document(
        graph_store,
        doc_id=_id("t0253_text"),
        source_type=SourceType.MARKDOWN,
        source_path="t0253_text.md",
    )

    response = await service.get_document_with_content(
        doc.id, include_content=True, write_to_path=None
    )

    assert response.body_form == "text"
    assert response.content is not None
    assert base64.b64decode(response.content).decode() == original
    assert response.read_meta.body_present is True
    assert response.read_meta.body_length == len(original.encode())


async def test_binary_container_include_content_is_refused(
    tmp_vault_dir, graph_store, minimal_config
):
    """include_content against a binary-container source is refused.

    The core hazard: raw .docx/.pdf bytes handed back and scanned as text
    return a confident false negative. The refusal fires before any file
    I/O (no source file is seeded) and points the caller to read_projection.
    """
    service = DocumentsService(graph_store, minimal_config)
    doc = await _persist_document(
        graph_store,
        doc_id=_id("t0253_docx"),
        source_type=SourceType.DOCX,
        source_path="t0253.docx",
    )

    with pytest.raises(BinaryContentRefusedError) as exc_info:
        await service.get_document_with_content(doc.id, include_content=True, write_to_path=None)

    err = exc_info.value
    assert err.code == "binary_content_refused"
    assert err.status_code == 400
    assert err.detail["document_id"] == doc.id
    assert err.detail["source_type"] == "docx"
    # The caller is positively directed to the extracted-text read.
    assert err.detail["use_instead"] == "read_projection"
    assert "read_projection" in err.message


async def test_get_content_binary_container_not_refused(tmp_vault_dir, graph_store, minimal_config):
    """The streaming content delivery serves a binary-container source raw.

    The CAS-ADR-039 refusal exists to stop a caller text-scanning container
    bytes inlined into JSON; raw delivery with a correct media type is the
    sanctioned byte channel, matching the download-url path, which performs no
    source-type check. Guards against the refusal being "helpfully" extended
    to this route.
    """
    service = DocumentsService(graph_store, minimal_config)
    _seed_file(tmp_vault_dir, "raw.pdf", "%PDF-1.4 fake body")
    doc = await _persist_document(
        graph_store,
        doc_id=_id("content_raw_pdf"),
        source_type=SourceType.PDF,
        source_path="raw.pdf",
    )

    delivery = await service.get_document_content(doc.id)

    with delivery.source as source:
        assert b"".join(source) == b"%PDF-1.4 fake body"
    assert delivery.media_type == "application/pdf"
    assert delivery.filename == "raw.pdf"


async def test_binary_container_without_content_stamps_body_form_binary(
    tmp_vault_dir, graph_store, minimal_config
):
    """A metadata-only read of a binary-container source succeeds and
    declares body_form='binary'.

    Boundary: the refusal is scoped to include_content. A default read of a
    binary source must NOT raise and must self-describe its form so a caller
    can branch to read_projection without a probing round-trip.
    """
    service = DocumentsService(graph_store, minimal_config)
    doc = await _persist_document(
        graph_store,
        doc_id=_id("t0253_pdf"),
        source_type=SourceType.PDF,
        source_path="t0253.pdf",
    )

    response = await service.get_document_with_content(
        doc.id, include_content=False, write_to_path=None
    )

    assert response.body_form == "binary"
    assert response.content is None
    assert response.read_meta.success is True
    assert response.read_meta.body_present is False


# ---------------------------------------------------------------------------
# The content encoding is stated wherever body_form could be misread
#
# `content` is base64 for every source, and it is only ever delivered for a
# `text` source, so `body_form: text` sitting beside it reads as a promise of
# plain text. Each description that meets that reading states the encoding.
# The claim is matched within one sentence: a term appearing in an unrelated
# clause (the binary refusal, say) is not the statement being pinned.
# ---------------------------------------------------------------------------

_SAGE_CORE_SPEC_PATH = (
    Path(__file__).resolve().parents[2] / "docs" / "fs" / "sage" / "sage_core_api.openapi.yaml"
)


def _sentences_with(text: str, *terms: str) -> list[str]:
    """The sentences of ``text`` that contain every one of ``terms``, ignoring case."""
    sentences = re.split(r"(?<=[.;])\s+", " ".join(text.split()))
    return [s for s in sentences if all(term.lower() in s.lower() for term in terms)]


def test_body_form_description_says_content_is_base64() -> None:
    description = DocumentWithContent.model_fields["body_form"].description
    assert _sentences_with(description, "`content`", "base64"), description


def test_content_description_says_base64_whatever_body_form() -> None:
    description = DocumentWithContent.model_fields["content"].description
    assert _sentences_with(description, "base64", "`body_form`"), description


def test_mcp_include_content_description_says_base64_whatever_body_form() -> None:
    """Read from the servers' own tool listing, not the committed catalog copy."""
    from scripts.dump_mcp_catalog import build_catalog

    (tool,) = [t for t in build_catalog()["surfaces"]["sage"] if t["name"] == "get_document"]
    description = tool["inputSchema"]["properties"]["include_content"]["description"]
    assert _sentences_with(description, "base64", "`body_form`"), description


def test_rest_include_content_description_says_base64_whatever_body_form() -> None:
    """The REST parameter has no code-side copy, so no parity gate holds it."""
    spec = yaml.safe_load(_SAGE_CORE_SPEC_PATH.read_text(encoding="utf-8"))
    operation = spec["paths"]["/sage_vaults/{vault_id}/documents/{document_id}"]["get"]
    (parameter,) = [p for p in operation["parameters"] if p.get("name") == "include_content"]
    description = parameter["description"]
    assert _sentences_with(description, "base64", "`body_form`"), description


# ---------------------------------------------------------------------------
# The write path is settled before the document is read
#
# A malformed write_to_path is an argument error. Resolved after the fetch, the
# same argument gets a different answer depending on whether the document
# happens to exist -- a boundary error that depends on timing rather than on
# what was passed. Each test opens with a positive control proving the document
# really is absent (or the target really is occupied), so a green result cannot
# come from the call failing earlier for some unrelated reason.
# ---------------------------------------------------------------------------


async def test_write_path_relative_is_refused_before_the_document_fetch(
    tmp_vault_dir, graph_store, minimal_config
):
    """A relative path outranks a document that does not exist."""
    service = DocumentsService(graph_store, minimal_config)
    absent = _id("absent_for_relative")

    # Positive control: this id really does not resolve, so the assertion
    # below is about precedence rather than about the id happening to exist.
    with pytest.raises(DocumentNotFoundError):
        await service.get_document_with_content(absent, include_content=False, write_to_path=None)

    with pytest.raises(WritePathInvalidError) as exc_info:
        await service.get_document_with_content(
            absent, include_content=False, write_to_path="relative.md"
        )

    assert exc_info.value.code == "write_path_invalid"
    assert "must be absolute" in exc_info.value.detail["reason"]


async def test_write_path_absent_parent_is_refused_before_the_document_fetch(
    tmp_vault_dir, graph_store, minimal_config, tmp_path
):
    """A parent this process cannot write to outranks an absent document."""
    service = DocumentsService(graph_store, minimal_config)
    absent = _id("absent_for_parent")
    target = tmp_path / "absent_dir" / "out.md"

    with pytest.raises(DocumentNotFoundError):
        await service.get_document_with_content(absent, include_content=False, write_to_path=None)

    with pytest.raises(WritePathInvalidError) as exc_info:
        await service.get_document_with_content(
            absent, include_content=False, write_to_path=str(target)
        )

    assert "parent directory does not exist" in exc_info.value.detail["reason"]


async def test_write_path_existing_target_is_refused_before_the_document_fetch(
    tmp_vault_dir, graph_store, minimal_config, tmp_path
):
    """An occupied target outranks an absent document, and survives the refusal."""
    service = DocumentsService(graph_store, minimal_config)
    absent = _id("absent_for_occupied")
    occupied = tmp_path / "occupied.md"
    occupied.write_text("pre-existing")

    with pytest.raises(DocumentNotFoundError):
        await service.get_document_with_content(absent, include_content=False, write_to_path=None)

    with pytest.raises(WritePathExistsError):
        await service.get_document_with_content(
            absent, include_content=False, write_to_path=str(occupied)
        )

    assert occupied.read_text() == "pre-existing"


async def test_write_path_local_arm_refuses_a_foreign_absolute_spelling(
    tmp_vault_dir, graph_store, minimal_config
):
    """Co-located, this process is the writer, so its own semantics govern.

    The asymmetry that keeps the two halves of the shared predicate apart. On
    the arm where the caller's environment writes, a drive-letter or UNC
    spelling is absolute and is accepted; here it is a relative name, and
    accepting it would write a file literally called ``C:\\Users\\...`` into
    whatever directory this process happens to be running in. A fix that
    reached for the either-flavour predicate uniformly reds exactly here.
    """
    service = DocumentsService(graph_store, minimal_config)
    original = "# Foreign\n\nBody.\n"
    _seed_file(tmp_vault_dir, "foreign_spelling.md", original)
    doc = await _persist_document(
        graph_store,
        doc_id=_id("foreign_spelling"),
        source_type=SourceType.MARKDOWN,
        source_path="foreign_spelling.md",
    )

    # Positive control: the document resolves and delivers, so the refusal
    # below is the path's doing and not a missing document.
    delivered = await service.get_document_with_content(
        doc.id, include_content=True, write_to_path=None
    )
    assert base64.b64decode(delivered.content).decode() == original

    with pytest.raises(WritePathInvalidError) as exc_info:
        await service.get_document_with_content(
            doc.id, include_content=False, write_to_path=r"C:\Users\somebody\out.md"
        )

    assert "must be absolute" in exc_info.value.detail["reason"]


async def test_write_path_refuses_a_target_that_appears_during_the_delivery(
    tmp_vault_dir, graph_store, minimal_config, tmp_path, monkeypatch
):
    """A target created after the check and before the write is not overwritten.

    The pre-check is a fast refusal, not the enforcement: the store reads that
    produce the bytes sit between it and the write. The interleaving is forced
    rather than raced, by having the existence probe create the target on its
    way past.

    Two assertions, and the second is the one with teeth. A plain ``"wb"``
    truncates the interloper and reds on content; an exclusive create whose
    failure is swallowed by a blanket cleanup handler deletes a file this
    delivery never made, and reds on the same line.
    """
    service = DocumentsService(graph_store, minimal_config)
    _seed_file(tmp_vault_dir, "racy.md", "# Racy\n\nBody.\n")
    doc = await _persist_document(
        graph_store,
        doc_id=_id("racy"),
        source_type=SourceType.MARKDOWN,
        source_path="racy.md",
    )
    target = tmp_path / "appears.md"
    interloper = "written by somebody else"

    # The window is between the caller's check and the exclusive open, and the
    # store's existence probe is the one call that lands inside it. Wrapping
    # the resolver rather than the store class reaches the concrete binding the
    # service actually resolves, whichever backend is active.
    from sage import mcp_init as mcp_init_module

    real_resolver = mcp_init_module.resolve_stack_vault_source_store

    def _resolver_that_plants_the_target(*args, **kwargs):
        store = real_resolver(*args, **kwargs)
        real_exists = store.source_exists

        def _create_then_probe(*a, **k):
            target.write_text(interloper)
            return real_exists(*a, **k)

        store.source_exists = _create_then_probe
        return store

    monkeypatch.setattr(
        mcp_init_module, "resolve_stack_vault_source_store", _resolver_that_plants_the_target
    )

    with pytest.raises(WritePathExistsError) as caught:
        await service.get_document_with_content(
            doc.id, include_content=False, write_to_path=str(target)
        )

    assert caught.value.code == "write_path_exists"
    assert caught.value.status_code == 409
    assert caught.value.message == f"Target path already exists: {target}"
    assert target.read_text() == interloper


async def test_document_parent_removed_during_delivery_returns_typed_envelope(
    client: Any, tmp_vault_dir: Any, tmp_path: Any, monkeypatch: Any
) -> None:
    from sage import mcp_init

    _seed_file(tmp_vault_dir, "vanishing.md", "# Source\n\nRetained bytes.")
    doc = await _ingest_via_api(client, "vanishing.md")
    parent = tmp_path / "output"
    parent.mkdir()
    target = parent / "out.md"
    real_resolver = mcp_init.resolve_stack_vault_source_store
    probes = []

    def resolve(*args: Any, **kwargs: Any) -> Any:
        store = real_resolver(*args, **kwargs)
        real_exists = store.source_exists

        def exists(*a: Any, **k: Any) -> Any:
            result = real_exists(*a, **k)
            assert result
            parent.rmdir()
            probes.append(True)
            return result

        store.source_exists = exists
        return store

    monkeypatch.setattr(mcp_init, "resolve_stack_vault_source_store", resolve)
    response = await client.get(
        f"/sage_vaults/test_vault/documents/{doc['id']}",
        params={"write_to_path": str(target)},
    )
    assert probes == [True]
    assert response.status_code == 400
    body = response.json()
    assert body["code"] == "write_path_invalid"
    assert body["detail"]["write_to_path"] == str(target)
    assert "No such file or directory" in body["detail"]["reason"]
    assert not parent.exists()


@pytest.mark.parametrize("error_type", [PermissionError, IsADirectoryError, OSError])
async def test_document_exclusive_open_oserror_is_typed(
    tmp_vault_dir: Any,
    graph_store: Any,
    minimal_config: Any,
    tmp_path: Any,
    monkeypatch: Any,
    error_type: Any,
) -> None:
    service = DocumentsService(graph_store, minimal_config)
    _seed_file(tmp_vault_dir, "open_failure.md", "# Source\n\nRetained bytes.")
    doc = await _persist_document(
        graph_store,
        doc_id=_id("open_failure"),
        source_type=SourceType.MARKDOWN,
        source_path="open_failure.md",
    )
    target = tmp_path / "out.md"
    real_open = Path.open
    attempts = []

    def failing_open(path: Any, mode: Any = "r", *args: Any, **kwargs: Any) -> Any:
        if path == target:
            attempts.append(mode)
            raise error_type("exclusive open refused")
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", failing_open)
    with pytest.raises(WritePathInvalidError) as caught:
        await service.get_document_with_content(
            doc.id, include_content=False, write_to_path=str(target)
        )
    assert attempts == ["xb"]
    assert caught.value.code == "write_path_invalid"
    assert caught.value.status_code == 400
    assert caught.value.detail == {"write_to_path": str(target), "reason": "exclusive open refused"}
    assert not target.exists()


async def test_document_write_oserror_is_not_an_open_error_and_cleans_partial(
    tmp_vault_dir: Any, graph_store: Any, minimal_config: Any, tmp_path: Any, monkeypatch: Any
) -> None:
    service = DocumentsService(graph_store, minimal_config)
    _seed_file(tmp_vault_dir, "write_failure.md", "# Source\n\nRetained bytes.")
    doc = await _persist_document(
        graph_store,
        doc_id=_id("write_failure"),
        source_type=SourceType.MARKDOWN,
        source_path="write_failure.md",
    )
    target = tmp_path / "out.md"
    real_open = Path.open
    failure = OSError("disk write failed")
    writes = []

    class FailingWriter:
        def __enter__(self) -> Any:
            self.file = real_open(target, "xb")
            return self

        def __exit__(self, *args: Any) -> Any:
            self.file.close()

        def write(self, data: Any) -> Any:
            self.file.write(data[:1])
            self.file.flush()
            writes.append(target.read_bytes())
            raise failure

    def open_target(path: Any, mode: Any = "r", *args: Any, **kwargs: Any) -> Any:
        if path == target and mode == "xb":
            return FailingWriter()
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_target)
    with pytest.raises(OSError) as caught:
        await service.get_document_with_content(
            doc.id, include_content=False, write_to_path=str(target)
        )
    assert caught.value is failure
    assert writes == [b"#"]
    assert not target.exists()

"""A maintenance command neither damages work in progress nor stops half done."""

import contextlib
import os
import resource
import signal
import stat
from pathlib import Path

import pytest
import yaml

from sage.adapters.interfaces import Chunk, DocumentSurface
from sage.adapters.stubs import StubContentStore
from sage.api.errors import SAGEError
from sage.models.coverage import CoverageDimension
from sage.models.enums import SourceType
from sage.models.schemas import IngestRequest, SetLifecycleRequest
from sage.services.lifecycle import LifecycleService
from sage.services.maintenance import MaintenanceService
from sage.storage.locks import DocumentLockManager
from tests.helpers.writer_schedules import Seam, outcome
from tests.sage.test_running_abstract_protection import _Record
from tests.sage.test_text_before_first_heading_migration import (
    vault,  # noqa: F401
)

ORIGINAL = b"Larkspur lead.\n\n# Guide\n\nLarkspur body.\n"
DRIFTED = b"Foxglove lead.\n\n# Guide\n\nFoxglove body.\n"


def _maintenance(vault):  # noqa: F811
    return MaintenanceService(
        vault_id=vault.config.vault.id,
        graph_store=vault.graph_store,
        config=vault.config,
        registry_service=None,
        content_store=vault.store,
        ingestion_service=vault.ingestion,
        vault_dir=vault.root,
    )


async def _ingest(vault, tmp_path, body=ORIGINAL, **kwargs):  # noqa: F811
    source = tmp_path / "delivered" / "a.md"
    source.parent.mkdir(exist_ok=True)
    source.write_bytes(body)
    request = IngestRequest(source=str(source), source_type=SourceType.MARKDOWN)
    result = await vault.ingestion.ingest(request, **kwargs)
    retained = Path(vault.config.vault.storage_root).expanduser() / result.document.source_path
    return source, retained, result.document.id


async def test_restore_waits_for_a_migration(vault, tmp_path, monkeypatch):  # noqa: F811
    source, retained, document_id = await _ingest(vault, tmp_path)
    vault.ship_adapters()
    retained.write_bytes(DRIFTED)
    seam = Seam(monkeypatch, vault.ingestion, "_reproject_retained_source", after=True)
    async with seam.holding(vault.migrate()):
        refused = await outcome(_maintenance(vault).restore_vault_source_file(str(source)))
    assert isinstance(refused, SAGEError) and refused.code == "vault_migration_in_flight"
    assert (await _maintenance(vault).restore_vault_source_file(str(source))).status == "restored"
    await vault.migrate()
    assert await vault.store.get_heading_paths(document_id) == ["", "Guide"]


async def test_a_migration_started_while_the_target_is_resolved_refuses_the_restore(
    vault,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """Rival: checking before the last await that precedes the write."""
    source, retained, _ = await _ingest(vault, tmp_path)
    retained.write_bytes(DRIFTED)
    maintenance = _maintenance(vault)
    seam = Seam(monkeypatch, maintenance, "_resolve_restore_target", after=True)
    async with seam.holding(maintenance.restore_vault_source_file(str(source))) as restore:
        migration = contextlib.ExitStack()
        migration.enter_context(vault.ingestion.exclude_pipeline_work())
    with migration:
        refused = await outcome(restore)
    assert isinstance(refused, SAGEError) and refused.code == "vault_migration_in_flight"
    assert retained.read_bytes() == DRIFTED


@pytest.mark.parametrize("operation", ["restore", "first_ingest"])
async def test_a_write_cut_short_changes_no_retained_file(vault, tmp_path, operation):  # noqa: F811
    source, retained, _ = await _ingest(vault, tmp_path, ORIGINAL * 9000)
    imports = retained.parent
    if operation == "restore":
        retained.write_bytes(DRIFTED)
        call = _maintenance(vault).restore_vault_source_file(str(source))
    else:
        other = source.with_name("b.md")
        other.write_bytes(ORIGINAL * 9001)
        call = vault.ingestion.ingest(
            IngestRequest(source=str(other), source_type=SourceType.MARKDOWN)
        )
    before = {p.name: p.read_bytes() for p in imports.iterdir()}
    limit = resource.getrlimit(resource.RLIMIT_FSIZE)
    handler = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (100_000, limit[1]))
    try:
        failed = await outcome(call)
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, limit)
        signal.signal(signal.SIGXFSZ, handler)
    assert isinstance(failed, Exception), "control: the write must have been cut short"
    assert {p.name: p.read_bytes() for p in imports.iterdir()} == before


async def test_archiving_during_indexing_reaches_the_search_row(vault, tmp_path, monkeypatch):  # noqa: F811
    ingestion, store = vault.ingestion, vault.graph_store
    ingestion._config.abstraction.enabled = False
    seam = Seam(
        monkeypatch,
        vault.embedder,
        "embed",
        when=lambda texts, *args, **kwargs: not any("Larkspur" in text for text in texts),
    )
    async with seam.holding(_ingest(vault, tmp_path)):
        [doc] = await store.list_all_documents()
        await ingestion._lifecycle_service._set_lifecycle(
            doc.id, SetLifecycleRequest(action="archive")
        )
    async with vault.store._pool.connection() as conn:
        rows = await (
            await conn.execute(
                "SELECT lifecycle_status FROM document_surface WHERE document_id = %s", (doc.id,)
            )
        ).fetchall()
    assert rows == [("archived",)]


@pytest.mark.parametrize("backend", ["postgres", "stub"])
async def test_a_publish_writes_the_stored_filter_columns(vault, tmp_path, backend):  # noqa: F811
    _, _, document_id = await _ingest(vault, tmp_path)
    stored = {"doc_type": "note", "lifecycle_status": "archived", "project": "New"}
    store, records = vault.store, vault.graph_store
    if backend == "stub":
        records = _Record(await vault.graph_store.get_document(document_id))
        store = StubContentStore()
        store.bind_processing_store(records)
    attempt = await store.begin_processing_attempt(document_id)
    await records.update_document(document_id, stored, advance_processing_attempt=False)
    old = {"doc_type": "old", "lifecycle_status": "active", "project": "Old"}
    unknown = CoverageDimension(limitations=["producer_evidence_unavailable"])
    assert await store.publish_processing(
        document_id,
        attempt,
        dict.fromkeys(("projection", "keyword_indexing", "passage_embeddings"), unknown),
        chunks=[
            Chunk(document_id=document_id, heading_path="H", content=t, chunk_index=i, **old)
            for i, t in enumerate(("one", "two"))
        ],
        surface=DocumentSurface(document_id=document_id, matchable="t", orienting="", **old),
    )
    if backend == "stub":
        surface = store.stored_document_surface(document_id)
        written = [surface, *await store.get_all_chunks(document_id)]
        rows = [(w.doc_type, w.lifecycle_status, w.project) for w in written]
    else:
        async with store._pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT doc_type, lifecycle_status, project FROM document_surface "
                    "WHERE document_id = %(id)s UNION ALL "
                    "SELECT doc_type, lifecycle_status, project FROM chunks "
                    "WHERE document_id = %(id)s",
                    {"id": document_id},
                )
            ).fetchall()
    assert rows == [tuple(stored.values())] * 3


async def test_an_archive_from_another_process_survives_the_abstract_publish(
    vault,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    other = LifecycleService(
        graph_store=vault.graph_store,
        lock_manager=DocumentLockManager(),
        content_store=vault.store,
        config=vault.config,
    )
    seam = Seam(
        monkeypatch,
        vault.store,
        "publish_processing",
        when=lambda *args, **kwargs: kwargs.get("semantic_abstract") is not None,
    )
    async with seam.holding(_ingest(vault, tmp_path)):
        [doc] = await vault.graph_store.list_all_documents()
        await other._set_lifecycle(doc.id, SetLifecycleRequest(action="archive"))
    async with vault.store._pool.connection() as conn:
        rows = await (
            await conn.execute(
                "SELECT lifecycle_status FROM document_surface WHERE document_id = %s", (doc.id,)
            )
        ).fetchall()
    assert rows == [("archived",)]


@pytest.mark.skipif(not hasattr(os, "chflags"), reason="files carry no lock flag here")
async def test_a_locked_file_is_ingested(vault, tmp_path):  # noqa: F811
    """A Finder-locked file's flag is copied with it, and would stop the move into place."""
    source = tmp_path / "delivered" / "a.md"
    source.parent.mkdir(exist_ok=True)
    source.write_bytes(ORIGINAL)
    imports = Path(vault.config.vault.storage_root).expanduser() / "imports"
    os.chflags(source, stat.UF_IMMUTABLE)
    try:
        await vault.ingestion.ingest(
            IngestRequest(source=str(source), source_type=SourceType.MARKDOWN)
        )
    finally:
        flags = {path.name: path.lstat().st_flags for path in imports.glob("*")}
        # A file left locked would keep the temporary directory from being removed.
        for path in (source, *imports.glob("*")):
            os.chflags(path, 0)
    assert {path.name: path.read_bytes() for path in imports.glob("*")} == {"a.md": ORIGINAL}
    assert not flags["a.md"] & stat.UF_IMMUTABLE


def test_the_restore_refusal_is_published():
    from sage import mcp_server
    from sage.api.routers.maintenance import router

    code = "vault_migration_in_flight"
    root = Path(__file__).parents[2] / "docs/fs"
    specs = [
        yaml.safe_load((root / name).read_text())
        for name in ("sage/sage_core_api.openapi.yaml", "cas_app_api.openapi.yaml")
    ]
    [route] = [r for r in router.routes if r.path.endswith("/restore-source-file")]
    operation = specs[0]["paths"]["/sage_vaults/{vault_id}/maintenance/restore-source-file"]["post"]
    places = {
        "tool": mcp_server.restore_vault_source_file.__doc__,
        "route": route.responses[409]["description"],
        "operation": operation["responses"]["409"]["description"],
    }

    def lists(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "x-mcp-tool-errors":
                    yield value["restore_vault_source_file"]
                else:
                    yield from lists(value)
        elif isinstance(node, list):
            for value in node:
                yield from lists(value)

    for i, spec in enumerate(specs):
        [places[f"list {i}"]] = lists(spec)
    assert [name for name, text in places.items() if code not in text] == []

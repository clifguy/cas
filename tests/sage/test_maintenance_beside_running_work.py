"""A maintenance command neither damages work in progress nor stops half done."""

import asyncio
import contextlib
import os
import resource
import signal
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import sage.maintenance.delete_vault_cloud as cloud
import sage.maintenance.reabstract_bulk as bulk
from sage.adapters.content_store_postgres import PostgresContentStore
from sage.adapters.interfaces import Chunk, DocumentSurface
from sage.adapters.stubs import StubContentStore
from sage.api.errors import SAGEError
from sage.maintenance.purge_document import purge_document
from sage.models.coverage import CoverageDimension
from sage.models.enums import SourceType
from sage.models.schemas import IngestRequest, SetLifecycleRequest
from sage.services.ingestion import IngestionService
from sage.services.lifecycle import LifecycleService
from sage.services.maintenance import MaintenanceService
from sage.storage.locks import DocumentLockManager
from scripts.reproject_active_documents import reproject_vault_with_services
from tests.helpers.pipeline_wait import await_pipeline_idle, drain_abstraction_queue
from tests.helpers.writer_schedules import Seam, outcome
from tests.sage.maintenance.conftest import StubAuditSink
from tests.sage.maintenance.test_delete_vault_cloud import (
    _clear_env,
    _FakeProvisioner,
    _FakeSourceStore,
    _patch_resolvers,
)
from tests.sage.test_postgres_purge_ports import _did, _doc
from tests.sage.test_running_abstract_protection import _Record
from tests.sage.test_text_before_first_heading_migration import (
    _CountingAbstraction,
    _RecordingEmbedder,
    vault,  # noqa: F401
)

ORIGINAL = b"Larkspur lead.\n\n# Guide\n\nLarkspur body.\n"
DRIFTED = b"Foxglove lead.\n\n# Guide\n\nFoxglove body.\n"


def _second_process(vault):  # noqa: F811
    """An ingestion service with its own claims and locks, on the same stores."""
    first = vault.ingestion
    return IngestionService(
        graph_store=vault.graph_store,
        lock_manager=DocumentLockManager(),
        content_store=vault.store,
        embedding_provider=_RecordingEmbedder(),
        abstraction_provider=_CountingAbstraction(),
        config=first._config,
        source_adapters=first._adapters,
        lifecycle_service=first._lifecycle_service,
    )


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


async def _embedding_in_progress(vault, tmp_path):  # noqa: F811
    entered, release = asyncio.Event(), asyncio.Event()

    async def held():
        entered.set()
        await release.wait()

    vault.embedder.during_embed = held
    _, _, document_id = await _ingest(vault, tmp_path, wait_for_pipeline=False)
    await asyncio.wait_for(entered.wait(), 10)
    return document_id, release


async def _settled(vault, document_id):  # noqa: F811
    await drain_abstraction_queue(vault.ingestion)
    await await_pipeline_idle(vault.graph_store, document_id, service=vault.ingestion)
    doc = await vault.graph_store.get_document(document_id)
    chunks = await vault.store.get_all_chunks(document_id)
    async with vault.store._pool.connection() as conn:
        row = await (
            await conn.execute(
                "SELECT count(embedding) FROM chunks WHERE document_id = %s", (document_id,)
            )
        ).fetchone()
    return doc.pipeline_status, row[0] == len(chunks)


async def test_bulk_reabstract_leaves_a_document_being_indexed(vault, tmp_path):  # noqa: F811
    document_id, release = await _embedding_in_progress(vault, tmp_path)
    job = _second_process(vault)
    code = await bulk.reabstract_bulk(
        graph_store=vault.graph_store,
        ingestion_service=job,
        vault_id="t",
        statuses=frozenset({"indexing_in_progress", "projection_complete"}),
        limit=None,
        reason="r",
        apply=True,
    )
    release.set()
    settled = await _settled(vault, document_id)
    await job.stop_worker()
    assert (code, settled) == (1, ("abstraction_complete", True))


async def test_bulk_reabstract_leaves_a_running_abstract(vault, tmp_path):  # noqa: F811
    entered, release = asyncio.Event(), asyncio.Event()
    generate = vault.abstraction.generate_abstract

    async def held(*args, **kwargs):
        entered.set()
        await release.wait()
        return await generate(*args, **kwargs)

    vault.abstraction.generate_abstract = held
    _, _, document_id = await _ingest(vault, tmp_path, wait_for_pipeline=False)
    await asyncio.wait_for(entered.wait(), 10)
    before = (await vault.graph_store.get_document(document_id)).processing_coverage.attempt
    job = _second_process(vault)
    code = await bulk.reabstract_bulk(
        graph_store=vault.graph_store,
        ingestion_service=job,
        vault_id="t",
        statuses=frozenset({"abstraction_in_progress"}),
        limit=None,
        reason="r",
        apply=True,
    )
    release.set()
    settled = await _settled(vault, document_id)
    after = (await vault.graph_store.get_document(document_id)).processing_coverage.attempt
    await job.stop_worker()
    assert (code, settled, after) == (1, ("abstraction_complete", True), before)


async def test_bulk_reabstract_stops_waiting(vault, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(bulk, "_WAIT_TIMEOUT_SECONDS", 0.2)
    _, _, document_id = await _ingest(vault, tmp_path)

    async def never_settles(_document_id, *, reprocessing_decision=None):
        await vault.graph_store.update_document(
            document_id, {"pipeline_status": "abstraction_in_progress"}
        )

    job = bulk.reabstract_bulk(
        graph_store=vault.graph_store,
        ingestion_service=SimpleNamespace(
            reabstract=never_settles, is_processing=lambda _document_id: False
        ),
        vault_id="t",
        statuses=frozenset({"abstraction_complete"}),
        limit=None,
        reason="r",
        apply=True,
    )
    # The outer bound only keeps a job that never stops from hanging the test.
    assert await asyncio.wait_for(job, 20) == 1


def _script_run(vault, service):  # noqa: F811
    services = SimpleNamespace(
        graph_store=vault.graph_store,
        ingestion_service=service,
        content_store=vault.store,
        config=vault.config,
    )
    return reproject_vault_with_services(
        "t", services, execute=True, allow_hash_drift=False, source_types=frozenset({"markdown"})
    )


async def test_reproject_leaves_a_document_being_indexed(vault, tmp_path, capfd):  # noqa: F811
    document_id, release = await _embedding_in_progress(vault, tmp_path)
    script = _second_process(vault)
    done, skipped, failed = await _script_run(vault, script)
    release.set()
    settled = await _settled(vault, document_id)
    await script.stop_worker()
    assert (done, skipped, failed) == (0, 0, 1)
    assert "still being processed: indexing_in_progress" in capfd.readouterr().err
    assert settled == ("abstraction_complete", True)


async def test_reproject_keeps_the_status_reached_meanwhile(vault, tmp_path, monkeypatch):  # noqa: F811
    _, _, document_id = await _ingest(vault, tmp_path)
    store = vault.graph_store
    await store.update_document(document_id, {"pipeline_status": "failed", "pipeline_error": "x"})
    script = _second_process(vault)
    seam = Seam(monkeypatch, store, "list_all_documents", after=True)
    async with seam.holding(_script_run(vault, script)):
        await store.update_document(
            document_id, {"pipeline_status": "abstraction_complete", "pipeline_error": None}
        )
    await script.stop_worker()
    assert (await store.get_document(document_id)).pipeline_status == "abstraction_complete"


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


@pytest.mark.parametrize("store_that_fails", ["graph", "content"])
async def test_an_interrupted_purge_is_finished_by_running_it_again(
    postgres_graph_store, monkeypatch, store_that_fails
):
    graph, content = postgres_graph_store, PostgresContentStore(postgres_graph_store._pool)
    document_id = _did("secret")
    await graph.insert_document(_doc("secret"))
    await content.index_chunks(
        document_id,
        [
            Chunk(
                document_id=document_id,
                chunk_index=0,
                heading_path="H",
                content="confidential zebra text",
                embedding=[0.1] * 768,
            )
        ],
    )

    def purge():
        return purge_document(
            graph_store=graph,
            content_store=content,
            audit_sink=StubAuditSink(),
            document_id=document_id,
            reason="r",
            apply=True,
            input_fn=lambda _prompt: document_id,
        )

    async def lost(_document_id):
        raise OSError("connection lost")

    with monkeypatch.context() as patch:
        patch.setattr(graph if store_that_fails == "graph" else content, "remove_document", lost)
        assert await purge() == 4
    assert await purge() == 0
    assert await content.get_all_chunks(document_id) == []
    assert await graph.get_document(document_id) is None


async def test_passages_published_between_the_removals_do_not_stay(
    postgres_graph_store, monkeypatch
):
    """A running server may still publish while a purge removes a document."""
    graph, content = postgres_graph_store, PostgresContentStore(postgres_graph_store._pool)
    document_id = _did("secret")
    await graph.insert_document(_doc("secret"))
    unknown = CoverageDimension(limitations=["producer_evidence_unavailable"])
    removed = []

    async def publish():
        """As a server would; refused once the document's row is gone."""
        with contextlib.suppress(Exception):
            attempt = await content.begin_processing_attempt(document_id)
            await content.publish_processing(
                document_id,
                attempt,
                dict.fromkeys(("projection", "keyword_indexing", "passage_embeddings"), unknown),
                chunks=[
                    Chunk(document_id=document_id, heading_path="H", content="zebra", chunk_index=0)
                ],
                surface=DocumentSurface(document_id=document_id, matchable="t", orienting=""),
            )

    def followed_by_a_publication(store):
        remove = store.remove_document

        async def removing(document_id):
            await remove(document_id)
            removed.append(store)
            if len(removed) <= 2:
                await publish()

        monkeypatch.setattr(store, "remove_document", removing)

    followed_by_a_publication(graph)
    followed_by_a_publication(content)
    code = await purge_document(
        graph_store=graph,
        content_store=content,
        audit_sink=StubAuditSink(),
        document_id=document_id,
        reason="r",
        apply=True,
        input_fn=lambda _prompt: document_id,
    )
    async with content._pool.connection() as conn:
        left = await (
            await conn.execute(
                "SELECT (SELECT count(*) FROM chunks WHERE document_id = %(id)s),"
                " (SELECT count(*) FROM document_surface WHERE document_id = %(id)s)",
                {"id": document_id},
            )
        ).fetchone()
    assert (code, left) == (0, (0, 0))


@pytest.mark.parametrize("snapshot", ["true", "false"])
def test_a_cloud_deletion_archives_its_audit_record_and_receipt(monkeypatch, capsys, snapshot):
    _clear_env(monkeypatch)
    provisioner = _FakeProvisioner()
    _patch_resolvers(monkeypatch, source_store=_FakeSourceStore(), provisioner=provisioner)
    archived = {}

    class Client:
        def list_sources(self, _vault_id):
            return []

        def write_archive(self, path, _data):
            archived[path.rsplit("/", 1)[-1]] = list(provisioner.dropped)

        def close(self):
            pass

    async def password():
        return "t"

    monkeypatch.setattr(
        "sage.vault_source_document_store.build_sharepoint_graph_client", lambda *a, **k: Client()
    )
    monkeypatch.setattr(cloud, "_cloud_dump_password", password)
    monkeypatch.setattr(cloud, "_build_dump_runner", lambda _password: lambda _argv: None)
    for name, value in {
        "VAULT_ID": "cas_smoke",
        "CONFIRM": "cas_smoke",
        "APPLY": "1",
        "SNAPSHOT": snapshot,
        "REASON": "why",
    }.items():
        monkeypatch.setenv(f"SAGE_DELETE_{name}", value)
    assert cloud.main() == 0
    assert archived["deletion_audit.jsonl"] == [], "archived before anything is destroyed"
    assert archived["receipt.json"] == ["cas_smoke"]
    [done] = [line for line in capsys.readouterr().out.splitlines() if "delete complete" in line]
    assert "_teardown_archives/" in done, "the archived receipt, not the job's own copy"

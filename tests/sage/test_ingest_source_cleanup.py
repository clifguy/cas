"""Failure after retention, and read-only discovery of interrupted writes."""

import asyncio
import dataclasses
import json
import os
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from psycopg import OperationalError

from sage import mcp_server
from sage.api.errors import VaultSourceStoreUnavailableError
from sage.app import create_app
from sage.models.enums import SourceType
from sage.services import ingestion
from sage.vault_source_binding import DocumentStoreVaultSourceStore, FilesystemVaultSourceStore
from tests.helpers.writer_schedules import LIMIT, Seam, assert_refused, blocked_on, outcome
from tests.sage.test_adapters import _make_encrypted_pdf
from tests.sage.test_mcp_profile_invariance import _write_office_file
from tests.sage.test_stored_path_claims import A, B, C
from tests.sage.test_stored_path_claims import case as case
from tests.sage.test_stored_path_claims import mpi_vault as mpi_vault


@pytest.fixture
def minimal_vault_config_dict(minimal_vault_config_dict):
    note = minimal_vault_config_dict["document_types"]["doc_types"][0]
    note["metadata_schema"] = {
        "type": "object",
        "properties": {"ref": {"type": "string"}},
        "additionalProperties": False,
    }
    note["unique_keys"] = ["ref"]
    return minimal_vault_config_dict


async def test_encrypted_pdf(case):
    path = _make_encrypted_pdf(case.inbox / "locked.pdf")
    refused = await outcome(case.ingest_file(path, SourceType.PDF))
    assert_refused(refused, "source_unreadable", 400, source_path=str(path), source_type="pdf")
    assert "PDF is encrypted" in refused.message
    assert case.files() == {}
    assert path.exists()


async def test_batch_keeps_only_successes(case):
    good = case.deliver("good.md", A)
    bad = _make_encrypted_pdf(case.inbox / "locked.pdf")
    report = await mcp_server.bulk_ingest_document(
        case.maintenance._vault_id,
        [
            {"file_path": str(good), "source_type": "markdown"},
            {"file_path": str(bad), "source_type": "pdf"},
        ],
    )
    if isinstance(report, str):
        report = json.loads(report)
    assert report["error_count"] == 1
    assert report["documents_created"]["new"] == 1
    assert case.files() == {"imports/good.md": A}


async def test_unique_ref_and_corrected_retry(case):
    fields = dict(metadata={"doc_type": "note"}, tier3_metadata={"ref": "one"})
    first = await case.ingest("first.md", A, **fields)
    refused = await outcome(case.ingest("second.md", B, **fields))
    assert_refused(refused, "tier3_unique_constraint_violation", 409, existing_document_id=first.id)
    assert case.files() == {first.source_path: A}
    retry = await case.ingest("second.md", C)
    assert retry.source_path == "imports/second.md"


async def test_extracted_metadata(case, monkeypatch):
    project = ingestion._run_inspected_projection

    async def inject(*args, **kwargs):
        result = await project(*args, **kwargs)
        result.metadata["adapter_tier3_metadata"] = {"unknown": 1}
        return result

    monkeypatch.setattr(ingestion, "_run_inspected_projection", inject)
    refused = await outcome(case.ingest("bad.md", A, metadata={"doc_type": "note"}))
    assert_refused(refused, "tier3_schema_violation", 400)
    assert case.files() == {}


@pytest.mark.parametrize("supersede", [False, True])
async def test_overtaken_during_projection(case, monkeypatch, supersede):
    fields = {}
    expected = {}
    if supersede:
        old = await case.ingest("old.md", C)
        fields = {"predecessor_id": old.id}
        expected[old.source_path] = C
    seam = Seam(monkeypatch, ingestion, "_run_inspected_projection")
    async with seam.holding(case.ingest("loser.md", A, **fields)) as losing:
        assert case.files()["imports/loser.md"] == A
        winner = await case.ingest("winner.md", B if supersede else A, **fields)
    refused = await outcome(losing)
    assert_refused(
        refused, "supersede_target_not_active" if supersede else "duplicate_content", 409
    )
    expected[winner.source_path] = B if supersede else A
    assert case.files() == expected


@pytest.mark.parametrize("failure", ["unexpected", "cancel", "lost", "unknown", "committed"])
async def test_insert_outcomes(case, monkeypatch, failure):
    insert = case.store.insert_document
    error = RuntimeError("unexpected") if failure == "unexpected" else ConnectionError("lost")

    async def fail(*args, **kwargs):
        if failure == "committed":
            await insert(*args, **kwargs)
        if failure == "unknown":

            async def unavailable(*args, **kwargs):
                raise ConnectionError("no confirmation")

            monkeypatch.setattr(case.store, "_locked_path_holders", unavailable)
        raise error

    if failure == "cancel":
        seam = Seam(monkeypatch, case.store, "insert_document")
        async with seam.holding(case.ingest("x.md", A)) as task:
            assert case.files() == {"imports/x.md": A}
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        monkeypatch.setattr(case.store, "insert_document", fail)
        with pytest.raises(type(error)) as caught:
            await case.ingest("x.md", A)
        assert caught.value is error
    assert case.files() == ({"imports/x.md": A} if failure in {"committed", "unknown"} else {})
    assert bool(await case.documents()) == (failure == "committed")


async def test_cancel_during_retention(case, monkeypatch):
    binding = (
        DocumentStoreVaultSourceStore if case.handle.fake_client else FilesystemVaultSourceStore
    )
    retain = binding.retain_source
    done, release = threading.Event(), threading.Event()

    def hold(*args, **kwargs):
        result = retain(*args, **kwargs)
        done.set()
        assert release.wait(LIMIT)
        return result

    monkeypatch.setattr(binding, "retain_source", hold)
    task = asyncio.create_task(case.ingest("x.md", A))
    try:
        assert await asyncio.to_thread(done.wait, LIMIT)
        task.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert case.files() == {}


async def test_caller_file_and_reused_copy_survive(case):
    path = _make_encrypted_pdf(case.inbox / "locked.pdf")
    body = path.read_bytes()
    if case.handle.fake_client:
        case.handle.fake_client.upload_source(
            case.maintenance._vault_id, "imports/locked.pdf", path
        )
    else:
        (case.root / "imports").mkdir(exist_ok=True)
        case.overwrite("imports/locked.pdf", body)
    for source in (path, "imports/locked.pdf"):
        refused = await outcome(case.ingest_file(source, SourceType.PDF))
        assert_refused(refused, "source_unreadable", 400)
        assert case.files() == {"imports/locked.pdf": body}


async def test_same_office_bytes_retry_under_plain_name(case, tmp_path, monkeypatch):
    path = _write_office_file(tmp_path, "office.docx", "Office")
    with monkeypatch.context() as patch:

        async def fail(*args, **kwargs):
            raise RuntimeError("after storing")

        patch.setattr(case.store, "insert_document", fail)
        with pytest.raises(RuntimeError, match="after storing"):
            await case.ingest_file(path, SourceType.DOCX)
    assert case.files() == {}
    retry = await case.ingest_file(path, SourceType.DOCX)
    assert retry.source_path == "imports/office.docx"
    assert list(case.files()) == [retry.source_path]
    if case.handle.fake_client:
        assert case.handle.fake_client.stamped_uploads == 2


@pytest.mark.parametrize("surface", ["rest", "mcp"])
async def test_interrupted_write_report(case, mpi_vault, surface):
    services, config, _ = mpi_vault
    kept = await case.ingest("kept.md", A)
    await case.store.update_document(
        kept.id, {"source_path": "./imports//kept.md"}, advance_version=False
    )
    if not case.handle.fake_client:
        (case.root / "nested").mkdir()
    case.overwrite("nested/left.pdf", B)
    if case.handle.fake_client:
        modified = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
    else:
        file = case.root / "nested/left.pdf"
        os.utime(file, (1_700_000_000, 1_700_000_000))
        modified = datetime.fromtimestamp(file.stat().st_mtime, timezone.utc)
    case.overwrite("vault_config.yaml", C)
    before = case.files()
    assert before["vault_config.yaml"] == C
    services.maintenance_service = case.maintenance
    if surface == "rest":
        app = create_app(config=config)
        app.state.vault_registry = {config.vault.id: services}
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                f"/sage_vaults/{config.vault.id}/maintenance/verify-source-files",
                json={"include_unreferenced": True},
            )
        assert response.status_code == 200, response.text
        report = response.json()
    else:
        report = await mcp_server.verify_vault_source_files(
            vault_id=config.vault.id, include_unreferenced=True
        )
        if isinstance(report, str):
            report = json.loads(report)
    [left] = report["unreferenced_files"]
    assert (left["path"], left["size"]) == ("nested/left.pdf", len(B))
    assert datetime.fromisoformat(left["modified_at"]) == modified
    assert report["total_documents_checked"] == 1
    assert case.files() == before


async def test_reuse_while_failure_enters_cleanup(case, monkeypatch):
    """The second ingest reuses the file while the first is about to clean up."""
    seam = Seam(monkeypatch, case.store, "remove_unheld_source")
    first = Seam(monkeypatch, ingestion, "_run_inspected_projection")
    task = asyncio.create_task(case.ingest("x.md", A))
    try:
        async with asyncio.timeout(LIMIT):
            await first.reached.wait()
            task.cancel()
            await seam.reached.wait()
            path = case.root / "imports/x.md"
            original = (
                case.handle.fake_client.source_uploads
                if case.handle.fake_client
                else path.stat().st_ino
            )
            winner = await case.ingest("x.md", A)
            assert winner.source_path == "imports/x.md"
            assert original == (
                case.handle.fake_client.source_uploads
                if case.handle.fake_client
                else path.stat().st_ino
            )
            seam.release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
    finally:
        seam.release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert case.files() == {winner.source_path: A}


async def test_reuse_before_cleanup(case, monkeypatch):
    """A second ingest has reused the copy but has yet to register it."""
    first = Seam(monkeypatch, ingestion, "_run_inspected_projection")
    sessions = []
    session = case.store._retention_session

    @asynccontextmanager
    async def capture():
        async with session() as conn:
            sessions.append(conn.info.backend_pid)
            yield conn

    monkeypatch.setattr(case.store, "_retention_session", capture)
    async with first.holding(case.ingest("x.md", A)) as task:
        second = Seam(monkeypatch, case.store, "insert_document")
        async with second.holding(case.ingest("x.md", A)) as winner:
            task.cancel()
            await blocked_on(case.store, sessions[1], task)
    with pytest.raises(asyncio.CancelledError):
        await task
    document = await winner
    assert case.files() == {document.source_path: A}


async def test_cleanup_blocks_reuse(case, monkeypatch):
    """With the removal lock already held, a new ingest must wait before reuse."""
    seam = Seam(monkeypatch, case.store, "_locked_path_holders")
    first = Seam(monkeypatch, ingestion, "_run_inspected_projection")
    task = asyncio.create_task(case.ingest("x.md", A))
    try:
        async with asyncio.timeout(LIMIT):
            await first.reached.wait()
            task.cancel()
            await seam.reached.wait()
            second = asyncio.create_task(case.ingest("x.md", A))
            await blocked_on(case.store, seam.backend_pid, second)
            seam.release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            winner = await second
    finally:
        seam.release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert case.files() == {winner.source_path: A}


async def test_lost_reservation_cannot_register_a_missing_file(case, monkeypatch):
    session = case.store._retention_session
    sessions = []

    @asynccontextmanager
    async def capture():
        async with session() as conn:
            sessions.append(conn)
            yield conn

    monkeypatch.setattr(case.store, "_retention_session", capture)
    first = Seam(monkeypatch, ingestion, "_run_inspected_projection")
    async with first.holding(case.ingest("x.md", A)) as task:
        second = Seam(monkeypatch, case.store, "insert_document")
        async with second.holding(case.ingest("x.md", A)) as loser:
            await sessions[1].close()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert case.files() == {}
    with pytest.raises(OperationalError):
        await loser
    assert await case.documents() == {}


async def test_removal_failure_keeps_error(case, caplog, monkeypatch):
    path = _make_encrypted_pdf(case.inbox / "locked.pdf")
    binding = (
        DocumentStoreVaultSourceStore if case.handle.fake_client else FilesystemVaultSourceStore
    )

    def fail(*args, **kwargs):
        if case.handle.fake_client:
            from sage.vault_source_document_store import SourceStoreRefusalError

            raise SourceStoreRefusalError(
                "precondition failed",
                operation="recycle source",
                target="imports/locked.pdf",
                status=412,
                removal_refused=True,
            )
        raise OSError("cannot remove")

    monkeypatch.setattr(binding, "remove_created_source", fail, raising=False)
    refused = await outcome(case.ingest_file(path, SourceType.PDF))
    assert_refused(refused, "source_unreadable", 400)
    assert "imports/locked.pdf" in caplog.text
    assert case.maintenance._vault_id in caplog.text
    assert case.files() == {"imports/locked.pdf": path.read_bytes()}
    retry = await case.ingest("locked.pdf", A)
    assert retry.source_path != "imports/locked.pdf"


async def test_audit_scope_and_failed_listing(case, monkeypatch):
    doc = await case.ingest("kept.md", A)
    binding = (
        DocumentStoreVaultSourceStore if case.handle.fake_client else FilesystemVaultSourceStore
    )

    def fail(*args, **kwargs):
        raise OSError("listing incomplete")

    monkeypatch.setattr(binding, "list_source_files", fail, raising=False)
    report = await case.maintenance.verify_vault_source_files(
        document_ids=[doc.id], include_unreferenced=True
    )
    assert report.unreferenced_files is None
    with pytest.raises(VaultSourceStoreUnavailableError):
        await case.maintenance.verify_vault_source_files(include_unreferenced=True)


async def test_interruption_after_retention(case):
    """The process died between the binding's successful write and registration."""
    store = case.maintenance._vault_source_store()
    source = case.deliver("interrupted.md", A)
    path = store.retain_source(case.maintenance._vault_id, case.root, source)
    report = await case.maintenance.verify_vault_source_files(include_unreferenced=True)
    [left] = report.unreferenced_files
    assert (left.path, left.size) == (path, len(A))
    assert case.files() == {path: A}


async def test_audit_matches_store_spellings(case):
    doc = await case.ingest("mixed.md", A)
    alias = "imports/MIXED.MD"
    if case.handle.fake_client:
        await case.store.update_document(doc.id, {"source_path": alias}, advance_version=False)
        expected = []
    elif (case.root / alias).exists():
        await case.store.update_document(doc.id, {"source_path": alias}, advance_version=False)
        expected = []
    else:
        case.overwrite(alias, B)
        expected = [alias]
    case.overwrite("other.md", C)
    report = await case.maintenance.verify_vault_source_files(include_unreferenced=True)
    assert [file.path for file in report.unreferenced_files] == [*expected, "other.md"]


@pytest.mark.parametrize("surface", ["rest", "mcp"])
async def test_failed_listing_reaches_caller(case, mpi_vault, monkeypatch, surface):
    services, config, _ = mpi_vault
    services.maintenance_service = case.maintenance
    binding = (
        DocumentStoreVaultSourceStore if case.handle.fake_client else FilesystemVaultSourceStore
    )

    def fail(*args, **kwargs):
        raise OSError("incomplete")

    monkeypatch.setattr(binding, "list_source_files", fail)
    if surface == "rest":
        app = create_app(config=config)
        app.state.vault_registry = {config.vault.id: services}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                f"/sage_vaults/{config.vault.id}/maintenance/verify-source-files",
                json={"include_unreferenced": True},
            )
        assert response.status_code == 503
        result = response.json()
    else:
        result = await mcp_server.verify_vault_source_files(
            vault_id=config.vault.id, include_unreferenced=True
        )
        if isinstance(result, str):
            result = json.loads(result)
    assert result.get("code", result.get("error")) == "vault_source_store_unavailable"
    assert "unreferenced_files" not in result


async def test_cleanup_loses_connection_before_marker_commit(case, monkeypatch):
    first = Seam(monkeypatch, ingestion, "_run_inspected_projection")
    checked, resume = asyncio.Event(), asyncio.Event()
    holders = case.store._registered_names

    async def fail_after_check(conn, path, resolve):
        names = await holders(conn, path, resolve)
        if not checked.is_set():
            assert not names
            await conn.close()
            checked.set()
            await resume.wait()
        return names

    monkeypatch.setattr(case.store, "_registered_names", fail_after_check)
    task = asyncio.create_task(case.ingest("x.md", A))
    try:
        async with asyncio.timeout(LIMIT):
            await first.reached.wait()
            task.cancel()
            await checked.wait()
            winner = await case.ingest("x.md", A)
    finally:
        resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert case.files() == {winner.source_path: A}
    assert await case.audit() == {}


async def test_cleanup_loses_connection_during_external_delete(case, monkeypatch):
    sessions = []
    session = case.store._retention_session

    @asynccontextmanager
    async def capture():
        async with session() as conn:
            sessions.append(conn)
            yield conn

    monkeypatch.setattr(case.store, "_retention_session", capture)
    first = Seam(monkeypatch, ingestion, "_run_inspected_projection")
    started, resume = threading.Event(), threading.Event()
    binding = (
        DocumentStoreVaultSourceStore if case.handle.fake_client else FilesystemVaultSourceStore
    )
    remove = binding.remove_created_source

    def held(*args, **kwargs):
        started.set()
        assert resume.wait(LIMIT)
        return remove(*args, **kwargs)

    monkeypatch.setattr(binding, "remove_created_source", held)
    task = asyncio.create_task(case.ingest("x.md", A))
    async with asyncio.timeout(LIMIT):
        await first.reached.wait()
        task.cancel()
        assert await asyncio.to_thread(started.wait, LIMIT)
        try:
            await sessions[-1].close()
            refused = await outcome(case.ingest("x.md", A))
            assert_refused(refused, "vault_source_store_unavailable", 503)
            assert await case.documents() == {}
            assert case.files() == {"imports/x.md": A}
            other = await case.ingest("unrelated.md", C)
            assert other.source_path == "imports/unrelated.md"
        finally:
            resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert case.files() == {other.source_path: C}
    retry = await case.ingest("x.md", B)
    assert retry.source_path == "imports/x.md"
    assert case.files() == {retry.source_path: B, other.source_path: C}


async def test_distinct_local_spellings_reach_real_audit(case):
    if case.handle.fake_client:
        pytest.skip("The hosted store folds these spellings.")
    kept = await case.ingest("strasse.md", A)
    other = "imports/straße.md"
    case.overwrite(other, B)
    if (case.root / kept.source_path).samefile(case.root / other):
        pytest.skip("This volume folds these spellings.")
    report = await case.maintenance.verify_vault_source_files(include_unreferenced=True)
    assert [file.path for file in report.unreferenced_files] == [other]


async def test_unlink_failure_after_placement(case, monkeypatch):
    if case.handle.fake_client:
        pytest.skip("Only filesystem retention stages a temporary file.")
    unlink = Path.unlink
    seen = []

    def fail_once(path, *args, **kwargs):
        if not seen and path.suffix == ".partial" and path.parent == case.root / "imports":
            seen.append(path)
            raise OSError("temporary unlink failed")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_once)
        with pytest.raises(OSError, match="temporary unlink failed"):
            await case.ingest("x.md", A)
    assert seen
    assert case.files() == {}
    retry = await case.ingest("x.md", B)
    assert retry.source_path == "imports/x.md"


@pytest.mark.parametrize("replacement", ["absent", "changed", "same", "wildcard", "missing_etag"])
async def test_uncertain_hosted_removal(case, monkeypatch, replacement):
    client = case.handle.fake_client
    if client is None:
        pytest.skip("Only a remote deletion can lose its response.")

    def uncertain(*args, **kwargs):
        raise VaultSourceStoreUnavailableError("imports/x.md", "recycle source")

    monkeypatch.setattr(client, "recycle_source", uncertain)
    with monkeypatch.context() as patch:

        async def fail(*args, **kwargs):
            raise RuntimeError("insert failed")

        patch.setattr(case.store, "insert_document", fail)
        with pytest.raises(RuntimeError, match="insert failed"):
            await case.ingest("x.md", A)
    if replacement == "absent":
        del client.sources["imports/x.md"]
    elif replacement == "changed":
        client.upload_source(case.maintenance._vault_id, "imports/x.md", case.deliver("x.md", B))
    if replacement in {"wildcard", "missing_etag"}:
        client._versions["imports/x.md"] = "*" if replacement == "wildcard" else None
    if replacement in {"same", "wildcard", "missing_etag"}:
        refused = await outcome(case.ingest("x.md", A))
        assert_refused(refused, "vault_source_store_unavailable", 503)
        assert await case.documents() == {}
    else:
        winner = await case.ingest("x.md", B)
        assert winner.source_path == "imports/x.md"
        assert case.files() == {winner.source_path: B}


async def test_wrapped_filesystem_comparison_uses_volume_identity(case, monkeypatch):
    if case.handle.fake_client:
        pytest.skip("Only a local volume can distinguish folded names.")
    doc = await case.ingest("mixed.md", A)
    case.overwrite("other.md", B)
    original = FilesystemVaultSourceStore.list_source_files

    def distinct(store, vault_id, root):
        files = original(store, vault_id, root)
        return [
            dataclasses.replace(file, path="imports/MIXED.MD") if file.path == "other.md" else file
            for file in files
        ]

    monkeypatch.setattr(FilesystemVaultSourceStore, "list_source_files", distinct)
    monkeypatch.setattr(Path, "samefile", lambda self, other: False)
    report = await case.maintenance.verify_vault_source_files(include_unreferenced=True)
    assert [file.path for file in report.unreferenced_files] == ["imports/MIXED.MD"]
    assert doc.source_path == "imports/mixed.md"


async def test_disconnected_cleanup_reclaims_stranded_marker(case, monkeypatch):
    """The removal completed but the database lost its reply to the final clear."""
    execute = case.store._execute

    async def lose_clear(sql, *args, **kwargs):
        if sql.startswith("DELETE FROM source_removals"):
            raise ConnectionError("lost marker clear")
        return await execute(sql, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(case.store, "_execute", lose_clear)
        path = _make_encrypted_pdf(case.inbox / "locked.pdf")
        refused = await outcome(case.ingest_file(path, SourceType.PDF))
        assert_refused(refused, "source_unreadable", 400)
        assert case.files() == {}
    async with case.store._pool.connection() as conn:
        rows = await conn.execute("SELECT source_path FROM source_removals")
        assert await rows.fetchall() == [("imports/locked.pdf",)]
    retry = await case.ingest("locked.pdf", A)
    assert retry.source_path == "imports/locked.pdf"
    assert case.files() == {retry.source_path: A}
    async with case.store._pool.connection() as conn:
        rows = await conn.execute("SELECT source_path FROM source_removals")
        assert await rows.fetchall() == []


@pytest.mark.parametrize("surface", ["rest", "mcp"])
async def test_unlisted_inventory_omitted_and_empty_scan_present(case, mpi_vault, surface):
    services, config, _ = mpi_vault
    services.maintenance_service = case.maintenance
    doc = await case.ingest("kept.md", A)
    app = create_app(config=config)
    app.state.vault_registry = {config.vault.id: services}

    async def report(**fields):
        if surface == "mcp":
            result = await mcp_server.verify_vault_source_files(vault_id=config.vault.id, **fields)
            return json.loads(result) if isinstance(result, str) else result
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                f"/sage_vaults/{config.vault.id}/maintenance/verify-source-files",
                json=fields,
            )
        assert response.status_code == 200
        return response.json()

    assert "unreferenced_files" not in await report()
    assert "unreferenced_files" not in await report(
        include_unreferenced=True, document_ids=[doc.id]
    )
    assert (await report(include_unreferenced=True))["unreferenced_files"] == []


@pytest.mark.parametrize("status", [202, 302, 400, 408, 429, 500, 502, 503, 504, 412, 204, None])
async def test_graph_delete_outcome_fences_reuse(case, monkeypatch, status):
    from tests.sage.test_vault_source_document_store import _client

    backend = case.handle.fake_client
    if backend is None:
        pytest.skip("Only the hosted binding issues an HTTP delete.")
    issued = []
    recycle = backend.recycle_source

    def respond(request):
        assert request.method == "DELETE"
        issued.append(request.headers["If-Match"])
        if status is None:
            raise httpx.ReadTimeout("lost reply", request=request)
        if len(issued) > 1:
            return httpx.Response(412)
        if status == 204:
            recycle(case.maintenance._vault_id, "imports/x.md", issued[0])
        return httpx.Response(status)

    graph = _client(respond)
    error = RuntimeError("failed insert")

    async def fail(*args, **kwargs):
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(backend, "recycle_source", graph.recycle_source)
        patch.setattr(case.store, "insert_document", fail)
        with pytest.raises(RuntimeError) as caught:
            await case.ingest("x.md", A)
        assert caught.value is error
    assert issued == ["1"]
    async with case.store._pool.connection() as conn:
        rows = await conn.execute("SELECT source_path, version FROM source_removals")
        markers = await rows.fetchall()
    if status in {204, 412}:
        assert not markers
        winner = await case.ingest("x.md", A)
        assert case.files() == {winner.source_path: A}
        return
    assert markers == [("imports/x.md", "1")]
    refused = await outcome(case.ingest("x.md", A))
    assert_refused(refused, "vault_source_store_unavailable", 503)
    assert await case.documents() == {}
    backend.recycle_source(case.maintenance._vault_id, "imports/x.md", issued[0])
    winner = await case.ingest("x.md", B)
    assert case.files() == {winner.source_path: B}


@pytest.mark.parametrize("stale", [0, 233])
async def test_inventory_measures_only_unreferenced_office_content(
    case, monkeypatch, tmp_path, stale
):
    from tests.sage.test_vault_source_document_store import _client

    backend = case.handle.fake_client
    if backend is None:
        pytest.skip("Only hosted Office copies are rewritten.")
    doc = await case.ingest("kept.md", A)
    office = _write_office_file(tmp_path, "office.docx", "Office")
    backend.upload_source(case.maintenance._vault_id, "office.docx", office)
    stored = case.files()["office.docx"]
    assert len(stored) > 233
    requests = []
    modified = "2026-12-27T12:00:00Z"

    def respond(request):
        path = request.url.path
        if path.endswith("/imports/kept.md"):
            return httpx.Response(200, json={"file": {}, "size": len(A)})
        if path.endswith("/office.docx"):
            return httpx.Response(
                200, json={"id": "office", "eTag": "2", "lastModifiedDateTime": modified}
            )
        if path.endswith("/imports:/children"):
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "name": "kept.md",
                            "file": {},
                            "size": len(A),
                            "lastModifiedDateTime": modified,
                        }
                    ]
                },
            )
        assert path.endswith("/office.docx:/content")
        requests.append(path)
        return httpx.Response(200, content=stored)

    def listing(request):
        if request.url.path.endswith("/imports:/children"):
            return respond(request)
        return httpx.Response(
            200,
            json={
                "value": [
                    {"name": "imports", "folder": {"childCount": 1}},
                    {
                        "name": "office.docx",
                        "id": "office",
                        "eTag": "2",
                        "file": {},
                        "size": stale,
                        "lastModifiedDateTime": modified,
                    },
                ]
            },
        )

    graph = _client(respond)
    inventory = _client(listing)
    metadata_sizes = []

    def listed(vault_id, *, strict):
        files = inventory.list_sources(vault_id, strict=strict)
        metadata_sizes.extend(file["size"] for file in files if file["path"] == "office.docx")
        return files

    monkeypatch.setattr(backend, "list_sources", listed)
    monkeypatch.setattr(backend, "source_item", graph.source_item)
    monkeypatch.setattr(backend, "open_source_bytes", graph.open_source_bytes)
    report = await case.maintenance.verify_vault_source_files(include_unreferenced=True)
    [left] = report.unreferenced_files
    assert metadata_sizes == [stale]
    assert (left.path, left.size) == ("office.docx", len(stored))
    assert len(requests) == 1
    assert report.total_documents_checked == 1
    assert case.files()[doc.source_path] == A


@pytest.mark.parametrize("fault", ["length", "changed", "missing", "unavailable"])
async def test_inventory_aborts_on_untrusted_size(case, monkeypatch, fault):
    from sage.vault_source_binding import OpenedSource

    backend = case.handle.fake_client
    if backend is None:
        pytest.skip("Only hosted sizes require measurement.")
    path = case.deliver("left.md", A)
    backend.upload_source(case.maintenance._vault_id, "left.md", path)
    opened = []

    def content(vault_id, name):
        opened.append(name)
        if fault == "unavailable":
            raise VaultSourceStoreUnavailableError(name, "stream source")
        if fault == "changed":
            backend._versions[name] = "new-version"
        if fault == "missing":
            del backend.sources[name]
        size = len(A) + (fault == "length")
        return OpenedSource(size, iter([A]), lambda: None)

    monkeypatch.setattr(backend, "open_source_bytes", content)
    with pytest.raises(VaultSourceStoreUnavailableError):
        await case.maintenance.verify_vault_source_files(include_unreferenced=True)
    assert opened == ["left.md"]


@pytest.mark.parametrize("spelling", ["home/x.md", "third/x.md"])
async def test_directory_alias_protects_registered_copy(case, monkeypatch, spelling):
    if case.handle.fake_client:
        pytest.skip("Only the filesystem has directory aliases.")
    (case.root / "home").mkdir()
    (case.root / "imports").symlink_to("home", target_is_directory=True)
    (case.root / "third").symlink_to("home", target_is_directory=True)
    first = Seam(monkeypatch, ingestion, "_run_inspected_projection")
    async with first.holding(case.ingest("x.md", A)) as task:
        assert (case.root / "home/x.md").read_bytes() == A
        winner = await case.ingest_file(spelling)
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (case.root / winner.source_path).read_bytes() == A
    assert await case.audit() == {}


async def test_alias_holder_recheck_finds_legacy_record(case, monkeypatch):
    if case.handle.fake_client:
        pytest.skip("Only the filesystem has directory aliases.")
    (case.root / "home").mkdir()
    (case.root / "imports").symlink_to("home", target_is_directory=True)
    (case.root / "third").symlink_to("home", target_is_directory=True)
    first = Seam(monkeypatch, ingestion, "_run_inspected_projection")
    async with first.holding(case.ingest("x.md", A)) as task:
        winner = await case.ingest_file("home/x.md")
        await case.store.update_document(
            winner.id, {"source_path": "./third//x.md"}, advance_version=False
        )
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (case.root / "home/x.md").read_bytes() == A
    assert await case.audit() == {}


async def test_inventory_resolves_ancestor_only(case):
    if case.handle.fake_client:
        pytest.skip("Only the filesystem has directory aliases.")
    (case.root / "home").mkdir()
    (case.root / "imports").symlink_to("home", target_is_directory=True)
    doc = await case.ingest("x.md", A)
    assert doc.source_path == "imports/x.md"
    (case.root / "home/copy.md").hardlink_to(case.root / "home/x.md")
    (case.root / "home/target.md").write_bytes(B)
    (case.root / "home/link.md").symlink_to("target.md")
    locations = case.maintenance._vault_source_store().source_locations(
        case.root, ["imports/link.md", "imports/x.md", "home/copy.md"]
    )
    assert locations == {
        "imports/link.md": "home/link.md",
        "imports/x.md": "home/x.md",
        "home/copy.md": "home/copy.md",
    }
    link = await case.ingest("linked.md", B)
    (case.root / link.source_path).unlink()
    await case.store.update_document(
        link.id, {"source_path": "imports/link.md"}, advance_version=False
    )
    report = await case.maintenance.verify_vault_source_files(
        include_unreferenced=True, check_hashes=True
    )
    assert [file.path for file in report.unreferenced_files] == ["home/copy.md", "home/target.md"]
    assert [(entry.document_id, entry.integrity_status) for entry in report.entries] == [
        (link.id, "symlinked")
    ]


async def test_alias_reservation_blocks_pending_removal(case, monkeypatch):
    if case.handle.fake_client:
        pytest.skip("Only the filesystem has directory aliases.")
    (case.root / "home").mkdir()
    (case.root / "imports").symlink_to("home", target_is_directory=True)
    started, resume = threading.Event(), threading.Event()
    remove = FilesystemVaultSourceStore.remove_created_source

    def hold(*args, **kwargs):
        started.set()
        assert resume.wait(LIMIT)
        return remove(*args, **kwargs)

    monkeypatch.setattr(FilesystemVaultSourceStore, "remove_created_source", hold)
    sessions = []
    session = case.store._retention_session

    @asynccontextmanager
    async def capture():
        async with session() as conn:
            sessions.append(conn)
            yield conn

    monkeypatch.setattr(case.store, "_retention_session", capture)
    first = Seam(monkeypatch, ingestion, "_run_inspected_projection")
    task = asyncio.create_task(case.ingest("x.md", A))
    try:
        async with asyncio.timeout(LIMIT):
            await first.reached.wait()
            task.cancel()
            assert await asyncio.to_thread(started.wait, LIMIT)
            await sessions[-1].close()
            refused = await outcome(case.ingest_file("home/x.md"))
            assert_refused(refused, "vault_source_store_unavailable", 503)
            assert await case.documents() == {}
    finally:
        resume.set()
        await asyncio.gather(task, return_exceptions=True)
    assert (case.root / "home/x.md").exists() is False


async def test_pending_legacy_alias_blocks_in_place_source(case, monkeypatch):
    if case.handle.fake_client:
        pytest.skip("Only the filesystem has directory aliases.")
    (case.root / "home").mkdir()
    (case.root / "third").symlink_to("home", target_is_directory=True)
    case.overwrite("home/x.md", A)
    async with case.store._pool.connection() as conn:
        await conn.execute(
            "INSERT INTO source_removals (path_key, source_path, version) VALUES (%s, %s, %s)",
            ("third/x.md", "third/x.md", "old-version"),
        )
    with case.maintenance._vault_source_store().removal_guard(case.root):
        refused = await outcome(case.ingest_file("home/x.md"))
    assert_refused(refused, "vault_source_store_unavailable", 503)
    assert await case.documents() == {}
    assert case.files() == {"home/x.md": A}


async def test_alias_registration_preserves_an_existing_missing_copy(case):
    if case.handle.fake_client:
        pytest.skip("Only the filesystem has directory aliases.")
    (case.root / "home").mkdir()
    (case.root / "imports").symlink_to("home", target_is_directory=True)
    first = await case.ingest("x.md", A)
    await case.store.update_document(first.id, {"source_path": "home/x.md"}, advance_version=False)
    (case.root / "home/x.md").unlink()
    new = await case.ingest("x.md", B)
    assert new.source_path != "imports/x.md"
    assert not (case.root / "home/x.md").exists()
    assert case.files() == {new.source_path.replace("imports/", "home/"): B}


async def test_cleanup_blocks_directory_alias_before_resolving_caller_path(case, monkeypatch):
    if case.handle.fake_client:
        pytest.skip("Only the filesystem has directory aliases.")
    (case.root / "home").mkdir()
    (case.root / "imports").symlink_to("home", target_is_directory=True)
    (case.root / "third").symlink_to("home", target_is_directory=True)
    first = Seam(monkeypatch, ingestion, "_run_inspected_projection")
    seam = Seam(monkeypatch, case.store, "_locked_path_holders")
    checked = []
    contained = case.ingestion._contained_local_source

    def record(*args, **kwargs):
        checked.append(True)
        return contained(*args, **kwargs)

    monkeypatch.setattr(case.ingestion, "_contained_local_source", record)
    task = asyncio.create_task(case.ingest("x.md", A))
    try:
        async with asyncio.timeout(LIMIT):
            await first.reached.wait()
            task.cancel()
            await seam.reached.wait()
            second = asyncio.create_task(case.ingest_file("third/x.md"))
            await blocked_on(case.store, seam.backend_pid, second)
            assert checked == []
            seam.release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            refused = await outcome(second)
            assert_refused(refused, "source_file_not_found", 404)
            assert checked == [True]
    finally:
        seam.release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert await case.documents() == {}
    assert case.files() == {}


async def test_alias_under_symlinked_storage_root(case):
    if case.handle.fake_client:
        pytest.skip("Only the filesystem has directory aliases.")
    actual = case.root.with_name("physical")
    case.root.rename(actual)
    case.root.symlink_to(actual, target_is_directory=True)
    (actual / "home").mkdir()
    (actual / "imports").symlink_to("home", target_is_directory=True)
    doc = await case.ingest("x.md", A)
    report = await case.maintenance.verify_vault_source_files(include_unreferenced=True)
    assert report.unreferenced_files == []
    assert (actual / doc.source_path).read_bytes() == A
    (actual / "home/other.md").write_bytes(B)
    report = await case.maintenance.verify_vault_source_files(include_unreferenced=True)
    assert [file.path for file in report.unreferenced_files] == ["home/other.md"]


@pytest.mark.parametrize("failure", ["write", "short", "close", "replaced", "edited"])
async def test_no_hard_link_claim_failure_releases_only_its_own_name(case, monkeypatch, failure):
    from contextlib import contextmanager

    from tests.sage.test_source_retention_overlap import without_links

    if case.handle.fake_client:
        pytest.skip("Only filesystem retention uses a temporary claim.")
    without_links(monkeypatch)
    original = Path.open
    target = case.root / "imports/x.md"
    error = OSError("claim failed")
    attempted = []
    replacement = []

    @contextmanager
    def claim():
        with original(target, "xb") as actual:
            attempted.append(target)
            if failure in {"write", "short"}:

                def fail_write(data):
                    write(data[:5])
                    if failure == "write":
                        raise error
                    return 5

                write = actual.write
                monkeypatch.setattr(actual, "write", fail_write)
            yield actual
        if failure == "replaced":
            # The replacement can even hold the same bytes. Its inode differs.
            replacement.append(target.read_bytes())
            other = case.deliver("replacement.md", replacement[0])
            os.replace(other, target)
        if failure == "edited":
            replacement.append(b"new")
            target.write_bytes(replacement[0])
        if failure in {"close", "replaced", "edited"}:
            raise error

    def opening(path, *args, **kwargs):
        if path == target and args == ("xb",):
            return claim()
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", opening)
        with pytest.raises(OSError) as caught:
            await case.ingest("x.md", A)
    assert attempted == [target]
    if failure != "short":
        assert caught.value is error
    assert await case.documents() == {}
    if failure in {"replaced", "edited"}:
        assert case.files() == {"imports/x.md": replacement[0]}
        return
    assert case.files() == {}
    retry = await case.ingest("x.md", B)
    assert retry.source_path == "imports/x.md"
    assert case.files() == {retry.source_path: B}

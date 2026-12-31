"""Directory scan and path-based ingest where caller and server share no filesystem.

Covers TEST-APP-BE-037, TEST-APP-BE-038 and TEST-BIS-026.

The SAGE application serves ``/app/scan`` and ``/app/ingest`` beside the Core
API under every deployment profile. Both take a path on the caller's machine,
so under the cloud profile they refuse it before anything is read. These tests
drive the composed SAGE application, whose vault registry is populated; the
standalone backend-for-frontend, which has none, is covered in
``test_bff_cloud_ingest.py``.

The profile is a call-time signal, so each test pins it around its calls
rather than around fixture setup.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

import sage.mcp_init as mcp_init
from sage.adapters.stubs import StubContentStore
from sage.api.errors import CallerFilesystemUnavailableError
from sage.app import _initialize_services, create_app
from sage.config import SageCoreConfig, VaultConfig
from sage.mcp_server import _vaults, bulk_ingest_document, list_directory
from sage.services import scan as scan_module
from sage.services.batch_ingest import BatchIngestService, FileDescriptor
from sage.services.transfer import reset_transfer_store
from tests.app.test_app_backend import _make_vault_config_dict
from tests.helpers.pipeline_wait import drain_vaults
from tests.sage.test_mcp_caller_fs_confinement import _stage_upload

_VAULT_ID = "example_vault"
_BASE = "https://sage.test.example"
_UPLOAD_ROUTE = "POST /sage_vaults/{vault_id}/documents:batch"


@contextlib.contextmanager
def _profile(name: str) -> Iterator[None]:
    saved = mcp_init._stack_config
    mcp_init.set_stack_config(SageCoreConfig(profile=name, transfer={"public_base_url": _BASE}))
    try:
        yield
    finally:
        mcp_init.set_stack_config(saved)


@pytest.fixture
async def sage_app(tmp_path: Path) -> AsyncIterator[SimpleNamespace]:
    """The composed SAGE application with one registered vault."""
    reset_transfer_store()
    config = VaultConfig.model_validate(
        _make_vault_config_dict(tmp_path, _VAULT_ID, "Example Vault")
    )
    app = create_app(config=config)
    await _initialize_services(app, config, content_store_factory=lambda _brain: StubContentStore())
    services = app.state.vault_registry[_VAULT_ID]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        try:
            yield SimpleNamespace(
                client=client, services=services, sources=Path(config.vault.storage_root)
            )
        finally:
            try:
                await drain_vaults(app.state.vault_registry)
            finally:
                services.close_timing()
                await services.close_storage()
                _vaults.pop(_VAULT_ID, None)
                reset_transfer_store()


@pytest.fixture
def ingested(sage_app: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The source of every per-file ingest that starts, which still runs."""
    started: list[str] = []
    real = sage_app.services.ingestion_service.ingest

    async def spy(request, *args, **kwargs):
        started.append(request.source)
        return await real(request, *args, **kwargs)

    monkeypatch.setattr(sage_app.services.ingestion_service, "ingest", spy)
    return started


@pytest.fixture
def inbox(tmp_path: Path) -> Path:
    """A directory outside the vault holding one ingestable file."""
    directory = tmp_path / "inbox"
    directory.mkdir()
    (directory / "note.md").write_text("# Note\n\nBody.")
    return directory


def _events(text: str) -> list[dict]:
    return [
        json.loads(line.removeprefix("data: "))
        for line in text.splitlines()
        if line.startswith("data: ")
    ]


def _parse(result: str | dict) -> dict:
    return result if isinstance(result, dict) else json.loads(result)


async def _document_count(sage_app: SimpleNamespace) -> int:
    return await sage_app.services.graph_store.get_total_document_count()


def _assert_refused(response, operation: str) -> dict:
    assert response.status_code == 501, response.text
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert body["code"] == "caller_filesystem_unavailable"
    assert body["detail"]["operation"] == operation
    assert _UPLOAD_ROUTE in body["detail"]["remedy"]
    return body


# ---------------------------------------------------------------------------
# TEST-APP-BE-037: directory scan
# ---------------------------------------------------------------------------


async def test_scan_is_refused_without_reading_the_directory(sage_app, inbox, monkeypatch):
    """The walk is spied on rather than inferred from the response, and an
    existing directory answers exactly as a missing one does."""
    walked: list[Path] = []
    real = scan_module._scan_files_sync

    def spy(directory, *args):
        walked.append(directory)
        return real(directory, *args)

    monkeypatch.setattr(scan_module, "_scan_files_sync", spy)

    bodies = []
    with _profile("cloud"):
        for directory in (inbox, inbox / "missing"):
            response = await sage_app.client.post(
                "/app/scan", json={"vault_id": _VAULT_ID, "directory": str(directory)}
            )
            bodies.append(_assert_refused(response, "list_directory"))

    assert bodies[0] == bodies[1]
    assert walked == []


async def test_scan_still_reads_a_local_directory(sage_app, inbox):
    with _profile("local"):
        found = await sage_app.client.post(
            "/app/scan", json={"vault_id": _VAULT_ID, "directory": f"'{inbox}'"}
        )
        missing = await sage_app.client.post(
            "/app/scan", json={"vault_id": _VAULT_ID, "directory": str(inbox / "missing")}
        )

    assert found.status_code == 200, found.text
    assert [f["file_path"] for f in found.json()["files"]] == [str(inbox / "note.md")]
    assert (missing.status_code, missing.json()["code"]) == (400, "invalid_directory")


async def test_mcp_scan_keeps_its_answers(inbox, sage_app):
    """The tool's remedy is its own, and it answers ahead of the vault lookup."""
    with _profile("cloud"):
        refused = _parse(await list_directory(_VAULT_ID, str(inbox)))
        unknown = _parse(await list_directory("no_such_vault", str(inbox)))
    with _profile("local"):
        found = _parse(await list_directory(_VAULT_ID, str(inbox)))
        missing = _parse(await list_directory(_VAULT_ID, str(inbox / "missing")))

    assert refused["error"] == unknown["error"] == "caller_filesystem_unavailable"
    assert refused["detail"]["remedy"] == (
        "enumerate the directory in the caller's environment and "
        "ingest each file by its absolute path via ingest_document"
    )
    assert [f["file_path"] for f in found["files"]] == [str(inbox / "note.md")]
    assert missing == {
        "error": "invalid_directory",
        "message": "Directory not found or not readable",
    }


# ---------------------------------------------------------------------------
# TEST-APP-BE-038: path-based ingest
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dry_run", [False, True])
async def test_ingest_is_refused_before_the_stream_opens(sage_app, inbox, ingested, dry_run):
    """A present file, a missing one and a vault-relative one answer alike."""
    (sage_app.sources / "resident.md").write_text("# Resident\n\nBody.")
    before = sorted(sage_app.sources.rglob("*"))

    bodies = []
    with _profile("cloud"):
        for path in (str(inbox / "note.md"), str(inbox / "missing.md"), "resident.md"):
            response = await sage_app.client.post(
                "/app/ingest",
                json={
                    "vault_id": _VAULT_ID,
                    "files": [{"file_path": path, "source_type": "markdown"}],
                    "dry_run": dry_run,
                },
            )
            bodies.append(_assert_refused(response, "bulk_ingest_document"))

    assert bodies[0] == bodies[1] == bodies[2]
    assert ingested == []
    assert await _document_count(sage_app) == 0
    assert sorted(sage_app.sources.rglob("*")) == before


async def test_ingest_still_reads_a_local_path(sage_app, inbox, ingested):
    with _profile("local"):
        response = await sage_app.client.post(
            "/app/ingest",
            json={
                "vault_id": _VAULT_ID,
                "files": [{"file_path": str(inbox / "note.md"), "source_type": "markdown"}],
            },
        )

    assert response.status_code == 200, response.text
    assert _events(response.text)[-1]["documents_created"]["new"] == 1
    assert ingested == [str(inbox / "note.md")]


# ---------------------------------------------------------------------------
# TEST-BIS-026: the batch runner
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("path", ["/srv/inbox/note.md", r"C:\inbox\note.md", r"\\host\share\n.md"])
async def test_runner_refuses_an_absolute_path_the_server_did_not_stage(
    sage_app, inbox, ingested, path, dry_run
):
    """One such entry refuses the batch before its first file, staged ones included."""
    staged = FileDescriptor(str(inbox / "note.md"), "markdown", server_staged=True)

    with _profile("cloud"), pytest.raises(CallerFilesystemUnavailableError) as refusal:
        await BatchIngestService().run(
            [staged, FileDescriptor(path, "markdown")], sage_app.services, dry_run=dry_run
        )

    assert _UPLOAD_ROUTE in refusal.value.detail["remedy"]
    assert ingested == []
    assert await _document_count(sage_app) == 0


async def test_an_upload_still_ingests(sage_app, ingested):
    with _profile("cloud"):
        response = await sage_app.client.post(
            f"/sage_vaults/{_VAULT_ID}/documents:batch",
            files=[("files", ("up.md", b"# Up\n\nBody.", "text/markdown"))],
            data={"metadata": json.dumps({"files": [{"source_type": "markdown"}]})},
        )

    assert response.status_code == 200, response.text
    summary = _events(response.text)[-1]
    assert summary["event_type"] == "summary"
    assert (summary["error_count"], summary["documents_created"]["new"]) == (0, 1)
    assert len(ingested) == 1


async def test_mcp_batch_keeps_its_deliveries(sage_app, inbox, ingested, monkeypatch):
    """An absolute path is answered with a recipe whose token then ingests, and
    a relative path is still read as the vault's own file. Only the redeemed
    entry reaches the runner as staged by the server."""
    staged: list[bool] = []
    real = BatchIngestService.run

    async def spy(self, files, *args, **kwargs):
        staged.extend(fd.server_staged for fd in files)
        return await real(self, files, *args, **kwargs)

    monkeypatch.setattr(BatchIngestService, "run", spy)
    (sage_app.sources / "resident.md").write_text("# Resident\n\nBody.")

    with _profile("cloud"):
        recipe = _parse(
            await bulk_ingest_document(
                _VAULT_ID, [{"file_path": str(inbox / "note.md"), "source_type": "markdown"}]
            )
        )
        assert recipe["status"] == "upload_required", recipe
        assert ingested == []

        token = recipe["uploads"][0]["token"]
        _stage_upload(token, (inbox / "note.md").read_bytes())
        result = _parse(
            await bulk_ingest_document(
                _VAULT_ID,
                [
                    {"transfer_token": token, "source_type": "markdown"},
                    {"file_path": "resident.md", "source_type": "markdown"},
                ],
            )
        )

    assert result.get("error_count") == 0, result
    assert result["documents_created"]["new"] == 2
    assert staged == [True, False]

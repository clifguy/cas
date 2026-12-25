"""Delivering, auditing and restoring stored files leaves the event loop free."""

import asyncio
import hashlib
import threading
from types import SimpleNamespace

import httpx
import pytest
import yaml

import sage.mcp_init as mcp_init
import sage.vault_source_binding as binding
from sage.api.errors import (
    DocumentNotFoundError,
    PipelineWorkInFlightError,
    VaultMigrationInFlightError,
)
from sage.app import create_app
from sage.config import RetrievalHealthConfig, StackTransferConfig
from sage.models.enums import SourceType
from sage.models.schemas import IngestRequest
from sage.services.documents import DocumentsService
from sage.services.maintenance import MaintenanceService
from sage.services.transfer import get_transfer_store, reset_transfer_store
from sage.services.utilities import UtilitiesService
from sage.vault_source_binding import DocumentStoreVaultSourceStore
from tests.helpers.pipeline_wait import await_pipeline_idle
from tests.helpers.slow_library import DELAY, HOLD, LIMIT, longest_stall, slow_library
from tests.helpers.writer_schedules import outcome
from tests.sage.test_reload_refused_mid_migration import config_writes, registry  # noqa: F401
from tests.sage.test_reload_refused_under_ingest import _replace


@pytest.fixture
def library(monkeypatch):
    return slow_library(monkeypatch)


BODY = b"# Held\n\nbody"


def digest(body):
    return "sha256:" + hashlib.sha256(body).hexdigest()


def request(path, **fields):
    return IngestRequest(source=str(path), source_type=SourceType.MARKDOWN, **fields)


@pytest.fixture
async def stored(library, ingestion_service, tmp_path):
    source = tmp_path / "held.md"
    source.write_bytes(BODY)
    result = await ingestion_service.ingest(request(source))
    await await_pipeline_idle(
        ingestion_service._store, result.document.id, service=ingestion_service
    )
    library.begun.clear()
    library.seen.clear()
    library.delay = DELAY
    return result.document.id


READS = {
    "inline": lambda docs, doc, path: docs.get_document_with_content(doc, True, None),
    "to a path": lambda docs, doc, path: docs.get_document_with_content(doc, False, str(path)),
    "content route": lambda docs, doc, path: docs.get_document_content(doc),
    "download url": lambda docs, doc, path: docs.get_document_download_url(doc),
}


@pytest.mark.parametrize("read", READS)
async def test_a_download_leaves_the_loop_free(read, stored, library, ingestion_service, tmp_path):
    documents = DocumentsService(ingestion_service._store, ingestion_service._config)
    _, gap = await longest_stall(READS[read](documents, stored, tmp_path / "out.md"))
    assert library.seen["GET"]
    assert gap < DELAY / 2


async def test_a_download_recipe_leaves_the_loop_free(
    stored, library, ingestion_service, tmp_path, monkeypatch
):
    monkeypatch.setattr(mcp_init, "caller_local_filesystem_reachable", lambda: False)
    config = mcp_init.get_stack_config().model_copy(
        update={"transfer": StackTransferConfig(public_base_url="https://sage.example.org")}
    )
    monkeypatch.setattr(mcp_init, "get_stack_config", lambda: config)
    documents = DocumentsService(ingestion_service._store, ingestion_service._config)
    recipe, gap = await longest_stall(
        documents.get_document_with_content(stored, False, "/caller/out.md")
    )
    assert recipe.content_size == len(BODY)
    assert gap < DELAY / 2


@pytest.fixture
def maintenance(ingestion_service):
    return MaintenanceService(
        vault_id=ingestion_service._config.vault.id,
        registry_service=None,
        graph_store=ingestion_service._store,
        content_store=ingestion_service._content_store,
        config=ingestion_service._config,
        ingestion_service=ingestion_service,
    )


async def test_an_audit_leaves_the_loop_free(stored, maintenance):
    report, gap = await longest_stall(maintenance.verify_vault_source_files(check_hashes=True))
    assert report.summary["healthy"] == 1
    assert gap < DELAY / 2


async def test_an_audit_judges_the_record_as_it_stands(
    stored, library, maintenance, ingestion_service
):
    """A file replaced with its record while the audit reads it is not a finding."""
    library.open.clear()
    audit = asyncio.create_task(maintenance.verify_vault_source_files(check_hashes=True))
    try:
        await library.reached("GET")
        (path,) = library.items
        library.items[path] = b"stamped"
        await ingestion_service._store.update_document(
            stored, {"stored_content_hash": digest(b"stamped")}, advance_version=False
        )
    finally:
        library.open.set()
    report = await asyncio.wait_for(audit, LIMIT)
    assert report.entries == []


@pytest.fixture
def damaged(stored, library):
    (path,) = library.items
    library.items[path] = b"damaged"
    return path


async def test_an_audit_does_not_report_a_document_that_is_gone(
    stored, damaged, library, maintenance, ingestion_service
):
    library.open.clear()
    audit = asyncio.create_task(maintenance.verify_vault_source_files(check_hashes=True))
    try:
        await library.reached("GET")
        await ingestion_service._store.remove_document(stored)
    finally:
        library.open.set()
    report = await asyncio.wait_for(audit, LIMIT)
    assert report.entries == []


async def test_a_restore_of_a_document_that_went_while_it_waited_writes_nothing(
    stored, damaged, library, maintenance, ingestion_service, tmp_path
):
    """The document is resolved first; another restore then has the turn."""
    async with maintenance._restore_lock:
        restore = asyncio.create_task(
            outcome(maintenance.restore_vault_source_file(str(tmp_path / "held.md")))
        )
        async with asyncio.timeout(LIMIT):
            while not maintenance._restore_lock._waiters:
                await asyncio.sleep(0.005)
        await ingestion_service._store.remove_document(stored)
    result = await asyncio.wait_for(restore, LIMIT)
    assert isinstance(result, DocumentNotFoundError)
    assert (library.seen["PUT"], library.items[damaged]) == (0, b"damaged")


async def test_a_restore_leaves_the_loop_free(stored, damaged, library, maintenance, tmp_path):
    restore = maintenance.restore_vault_source_file(str(tmp_path / "held.md"))
    report, gap = await longest_stall(restore)
    assert (report.status, library.items[damaged]) == ("restored", BODY)
    assert gap < DELAY / 2


@pytest.mark.parametrize("stamp", [b"", b" stamp"], ids=["kept as sent", "rewritten"])
async def test_overlapping_restores_write_once(
    stored, damaged, library, maintenance, tmp_path, stamp
):
    library.stamp = stamp
    source = str(tmp_path / "held.md")
    reports = await asyncio.wait_for(
        asyncio.gather(*(maintenance.restore_vault_source_file(source) for _ in range(2))), LIMIT
    )
    assert sorted(r.status for r in reports) == ["already_intact", "restored"]
    assert library.seen["PUT"] == 1


@pytest.fixture
async def rebuilt(registry, library, tmp_path):  # noqa: F811
    """A served vault with one document whose retained copy was damaged."""
    services = registry[1]["test_vault"]
    source = tmp_path / "held.md"
    source.write_bytes(BODY)
    ingestion = services.ingestion_service
    result = await ingestion.ingest(request(source))
    await await_pipeline_idle(ingestion._store, result.document.id, service=ingestion)
    library.begun.clear()
    (path,) = library.items
    library.items[path] = b"damaged"
    return services, source


async def _rival(how, registry_service, services):
    if how == "migrate":
        return await services.maintenance_service.migrate_vault()
    return await _replace(how, registry_service, services)


@pytest.mark.parametrize("how", ["migrate", "reload", "update"])
@pytest.mark.parametrize("phase", ["hashing", "reading", "writing"])
async def test_nothing_displaces_a_restore(
    rebuilt,
    registry,  # noqa: F811
    config_writes,  # noqa: F811
    library,
    monkeypatch,
    phase,
    how,
):
    """Refused from the first byte hashed to the last one written, then admitted."""
    services, source = rebuilt
    reached, release = threading.Event(), threading.Event()
    if phase == "hashing":
        real = binding.hash_file

        def held(path):
            reached.set()
            release.wait(HOLD)
            return real(path)

        monkeypatch.setattr(binding, "hash_file", held)
    elif phase == "reading":
        library.open.clear()
    else:
        put = DocumentStoreVaultSourceStore.write_source

        def held(*args, **kwargs):
            reached.set()
            release.wait(HOLD)
            return put(*args, **kwargs)

        monkeypatch.setattr(DocumentStoreVaultSourceStore, "write_source", held)
    restore = asyncio.create_task(
        services.maintenance_service.restore_vault_source_file(str(source))
    )
    try:
        if phase == "reading":
            await library.reached("GET")
        else:
            assert await asyncio.to_thread(reached.wait, LIMIT)
        result = await asyncio.wait_for(outcome(_rival(how, registry[0], services)), LIMIT)
    finally:
        library.open.set()
        release.set()
        [ended] = await asyncio.wait_for(asyncio.gather(restore, return_exceptions=True), LIMIT)
    assert isinstance(result, PipelineWorkInFlightError)
    assert config_writes == []
    assert registry[1]["test_vault"] is services
    assert ended.status == "restored"
    await _rival(how, registry[0], services)


async def test_a_cancelled_restore_holds_the_vault_until_its_transfer_ends(
    rebuilt,
    registry,  # noqa: F811
    library,
):
    services, source = rebuilt
    library.open.clear()
    restore = asyncio.create_task(
        services.maintenance_service.restore_vault_source_file(str(source))
    )
    try:
        await library.reached("GET")
        restore.cancel()
        await asyncio.sleep(0.05)
        results = [
            await asyncio.wait_for(outcome(_rival(how, registry[0], services)), LIMIT)
            for how in ("migrate", "reload")
        ]
    finally:
        library.open.set()
        [ended] = await asyncio.wait_for(asyncio.gather(restore, return_exceptions=True), LIMIT)
    assert [type(result) for result in results] == [PipelineWorkInFlightError] * 2
    assert isinstance(ended, asyncio.CancelledError)
    assert list(library.items.values()) == [BODY]
    await _rival("reload", registry[0], services)


async def test_a_restore_is_refused_during_a_migration(
    stored, damaged, library, maintenance, ingestion_service, tmp_path
):
    with ingestion_service.exclude_pipeline_work():
        result = await outcome(maintenance.restore_vault_source_file(str(tmp_path / "held.md")))
    assert isinstance(result, VaultMigrationInFlightError)
    assert library.items[damaged] == b"damaged"


async def test_a_transfer_download_leaves_the_loop_free(
    stored, library, ingestion_service, tmp_path, monkeypatch
):
    path = (await ingestion_service._store.get_document(stored)).source_path
    reset_transfer_store()
    minted = get_transfer_store().mint_download_source(
        "test_vault",
        document_id=stored,
        source_path=path,
        filename="held.md",
        content_hash=digest(BODY),
        content_size=len(BODY),
        ttl_seconds=60,
    )
    app = create_app()
    app.state.vault_registry = {"test_vault": SimpleNamespace(config=ingestion_service._config)}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        reply, gap = await longest_stall(
            client.get(
                f"/download/{minted.transfer_id}", headers={"X-Download-Token": minted.token}
            )
        )
    reset_transfer_store()
    assert (reply.status_code, reply.content) == (200, BODY)
    assert library.seen["GET"] > 1
    assert gap < DELAY / 2


async def test_a_retrieval_check_leaves_the_loop_free(library, ingestion_service, monkeypatch):
    config = ingestion_service._config
    config.retrieval_health = RetrievalHealthConfig(assertions_file="checks.yaml")
    library.items["vaults/test_vault/checks.yaml"] = yaml.safe_dump(
        {"assertions": [{"query": "q", "expected_document_id": "aaaaaaaa_hit", "top_k": 5}]}
    ).encode()
    library.delay = DELAY

    async def ranked(self, query, limit):
        return ["aaaaaaaa_hit"]

    monkeypatch.setattr(UtilitiesService, "_eval_ranked_document_ids", ranked)
    service = UtilitiesService(
        graph_store=ingestion_service._store,
        content_store=ingestion_service._content_store,
        embedding_provider=None,
        config=config,
    )
    report, gap = await longest_stall(service.eval_retrieval())
    assert (report.passed, report.assertion_count) == (True, 1)
    assert library.seen["GET"]
    assert gap < DELAY / 2

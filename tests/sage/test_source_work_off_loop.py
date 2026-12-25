"""Work on a document store's files leaves the event loop free."""

import asyncio
import contextlib
import tempfile
from pathlib import Path

import pytest

from sage.api.errors import DuplicateContentError
from sage.app import create_app
from sage.config import VaultConfig
from sage.models.enums import SourceType
from sage.models.schemas import IngestRequest
from sage.services.batch_ingest_stream import stream_uploaded_batch_ingest
from tests.helpers.pipeline_wait import await_pipeline_idle
from tests.helpers.slow_library import DELAY, LIMIT, longest_stall, slow_hashing, slow_library
from tests.sage.test_lost_client_runs import _run_of, _uploads


@pytest.fixture
def library(monkeypatch):
    return slow_library(monkeypatch)


def request(path, **fields):
    return IngestRequest(source=str(path), source_type=SourceType.MARKDOWN, **fields)


@pytest.fixture
async def stored(library, ingestion_service, tmp_path):
    source = tmp_path / "held.md"
    source.write_text("# Held\n\nbody")
    result = await ingestion_service.ingest(request(source))
    await await_pipeline_idle(
        ingestion_service._store, result.document.id, service=ingestion_service
    )
    library.begun.clear()
    library.seen.clear()
    library.delay = DELAY
    return result.document.id


async def test_an_upload_leaves_the_loop_free(library, ingestion_service, tmp_path):
    source = tmp_path / "new.md"
    source.write_text("# New\n\nbody")
    library.delay = DELAY
    result, gap = await longest_stall(ingestion_service.ingest(request(source)))
    assert library.seen["PUT"] == 1
    assert gap < DELAY / 2
    library.delay = 0.0
    await await_pipeline_idle(
        ingestion_service._store, result.document.id, service=ingestion_service
    )


async def test_overlapping_ingests_of_one_name_both_stay(library, ingestion_service, tmp_path):
    bodies = [b"# One\n\nfirst", b"# Two\n\nsecond"]
    sources = []
    for body in bodies:
        sources.append(tmp_path / body.decode()[2:5] / "same.md")
        sources[-1].parent.mkdir()
        sources[-1].write_bytes(body)
    library.delay = DELAY / 6
    results = await asyncio.wait_for(
        asyncio.gather(*(ingestion_service.ingest(request(source)) for source in sources)), LIMIT
    )
    library.delay = 0.0
    paths = [result.document.source_path for result in results]
    assert library.items == {
        f"vaults/test_vault/{path}": body for path, body in zip(paths, bodies, strict=True)
    }
    for result in results:
        await await_pipeline_idle(
            ingestion_service._store, result.document.id, service=ingestion_service
        )


async def test_a_reprojection_leaves_the_loop_free(stored, library, ingestion_service):
    _, gap = await longest_stall(ingestion_service.recompute_pipeline(stored))
    assert library.seen["GET"]
    assert gap < DELAY / 2
    library.delay = 0.0
    await await_pipeline_idle(ingestion_service._store, stored, service=ingestion_service)


@pytest.mark.parametrize("in_vault", [False, True])
@pytest.mark.parametrize("dry_run", [True, False])
async def test_hashing_a_delivered_file_leaves_the_loop_free(
    dry_run, in_vault, ingestion_service, tmp_path, monkeypatch
):
    """A file named by its own path, or by its place in the vault's local tree."""
    root = Path(ingestion_service._config.vault.storage_root).expanduser().resolve()
    source = (root / "imports" if in_vault else tmp_path) / "new.md"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("# New\n\nbody")
    name = "imports/new.md" if in_vault else source
    hashed = slow_hashing(monkeypatch)
    result, gap = await longest_stall(ingestion_service.ingest(request(name, dry_run=dry_run)))
    assert hashed
    assert gap < DELAY / 2
    if not dry_run:
        await await_pipeline_idle(
            ingestion_service._store, result.document.id, service=ingestion_service
        )


async def test_asking_whether_a_stored_copy_can_be_reused_leaves_the_loop_free(
    stored, library, ingestion_service, tmp_path
):
    """A forced ingest of the same content keeps the copy the store holds."""
    source = tmp_path / "held.md"
    _, gap = await longest_stall(ingestion_service.ingest(request(source, force=True)))
    assert library.seen["GET"]
    assert not library.seen["PUT"]
    assert gap < DELAY / 2
    library.delay = 0.0
    await await_pipeline_idle(ingestion_service._store, stored, service=ingestion_service)


@pytest.mark.parametrize("dry_run", [True, False])
async def test_looking_up_a_stored_source_leaves_the_loop_free(
    dry_run, stored, library, ingestion_service
):
    """A vault-relative name that only the store can answer for."""
    path = (await ingestion_service._store.get_document(stored)).source_path

    async def ingest():
        with pytest.raises(DuplicateContentError) if not dry_run else contextlib.nullcontext():
            await ingestion_service.ingest(request(path, dry_run=dry_run))

    _, gap = await longest_stall(ingest())
    assert library.seen["GET"]
    assert gap < DELAY / 2


async def test_a_cancelled_ingest_leaves_nothing_staged(
    stored, library, ingestion_service, tmp_path, monkeypatch
):
    """The staging directory stays until the thread that fills it has ended."""
    import sage.services.ingestion as ingestion

    made, real = [], ingestion.tempfile.mkdtemp

    def mkdtemp(**kwargs):
        made.append(Path(real(dir=tmp_path, **kwargs)))
        return str(made[-1])

    monkeypatch.setattr(ingestion.tempfile, "mkdtemp", mkdtemp)
    task = asyncio.create_task(ingestion_service.recompute_pipeline(stored))
    await library.reached("GET")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, LIMIT)
    seen = library.seen.total()
    await asyncio.sleep(DELAY * 1.5)
    assert library.seen.total() == seen
    assert made and not any(path.exists() for path in made)


async def test_shutdown_waits_for_a_lost_runs_transfer(
    library, minimal_vault_config_dict, tmp_path, monkeypatch
):
    """The file on its way is stored whole, no other is sent, and only then the stores close."""
    monkeypatch.setenv("SAGE_TEST_STUB_PROVIDERS", "1")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    config = VaultConfig.model_validate(minimal_vault_config_dict)
    app = create_app(config=config)
    seen = []
    async with asyncio.timeout(LIMIT):
        async with app.router.lifespan_context(app):
            services = app.state.vault_registry[config.vault.id]
            library.delay = DELAY
            stream = stream_uploaded_batch_ingest(_uploads(1, 2), services)
            await anext(stream)
            await library.reached("PUT")
            await stream.aclose()
            run, close = _run_of(services), services.close_storage

            async def closing():
                documents = await services.graph_store.list_all_documents()
                seen.append((run.done(), library.seen["PUT"], len(documents)))
                await close()

            monkeypatch.setattr(services, "close_storage", closing)
    assert seen == [(True, 1, 0)]
    assert list(library.items.values()) == [b"body 1"]
    assert library.begun == library.seen
    assert not list(tmp_path.glob("sage-*"))


async def test_stopping_the_worker_waits_for_its_transfer(stored, library, ingestion_service):
    """A document taken up again after a restart is read from the store by the worker."""
    await ingestion_service._store.update_document(
        stored, {"pipeline_status": "indexing_in_progress"}, processing_stage="indexing"
    )
    assert await ingestion_service.recover_incomplete_documents() == 1
    await library.reached("GET")
    await asyncio.wait_for(ingestion_service.stop_worker(), LIMIT)
    begun = library.begun.total()
    assert library.seen.total() == begun
    await asyncio.sleep(DELAY)
    assert library.begun.total() == begun
    document = await ingestion_service._store.get_document(stored)
    assert document.pipeline_status == "abstraction_interrupted"

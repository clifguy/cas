"""A vault is not reloaded while a request is ingesting into it.

A reload replaces the vault's services and closes the storage the old ones
hold. A request still running on them would fail with a raw pool error, or
leave a document that nothing advances. ``reload_vault`` and
``update_vault_config`` refuse with ``pipeline_work_in_flight`` instead, and
proceed once the request returns. Work already queued does not refuse: the
reload settles it at ``abstraction_interrupted``.
"""

import asyncio
import contextlib
import contextvars
import functools
import inspect
from pathlib import Path

import anyio
import pytest
import yaml

import sage.mcp_init as mcp_init
from sage.api.errors import (
    PipelineWorkInFlightError,
    RecomputePipelineAlreadyInFlightError,
    VaultNotFoundError,
)
from sage.models.enums import SourceType
from sage.models.error_contract import tool_error_schema
from sage.models.schemas import IngestRequest, UpdateVaultConfigRequest
from sage.services import batch_ingest
from sage.services import ingestion as ingestion_module
from sage.services.batch_ingest import BatchIngestService, FileDescriptor
from tests.helpers.pipeline_wait import drain_abstraction_queue
from tests.helpers.writer_schedules import Seam, outcome
from tests.sage.test_reload_refused_mid_migration import (  # noqa: F401
    _vault_section,
    app,
    client,
    config_writes,
    mcp_reload_vault,
    mcp_update_vault_config,
    mcp_vault,
    registry,
)

REQUEST = {"source": "a.md", "source_type": SourceType.MARKDOWN}
SEAMS = {
    "before_insert": ("graph_store", "insert_document", False),
    "after_insert": ("graph_store", "insert_document", True),
    "before_publish": ("content_store", "publish_processing", False),
}


@pytest.fixture
def source(tmp_vault_dir):
    (tmp_vault_dir / "sources" / "a.md").write_text("# A\n\nbody a.")


def _files(tmp_vault_dir, count: int) -> list[FileDescriptor]:
    files = []
    for i in range(count):
        path = tmp_vault_dir / f"b{i}.md"
        path.write_text(f"# B{i}\n\nbody {i}.")
        files.append(FileDescriptor(str(path), "markdown"))
    return files


async def _replace(how: str, service, services):
    if how == "reload":
        return await service.reload_vault("test_vault")
    section = services.vault_config_service.get_config()["vault"] | {"name": "Renamed"}
    return await services.vault_config_service.update_config(
        "test_vault", UpdateVaultConfigRequest(vault=section), force=False
    )


@pytest.mark.parametrize("how", ["reload", "update"])
@pytest.mark.parametrize("wait", [True, False])
@pytest.mark.parametrize("where", SEAMS)
async def test_refused_under_an_ingest_then_admitted(
    registry,  # noqa: F811
    source,
    monkeypatch,
    config_writes,  # noqa: F811
    where,
    wait,
    how,
):
    service, vaults = registry
    old = vaults["test_vault"]
    store, method, after = SEAMS[where]
    seam = Seam(monkeypatch, getattr(old, store), method, after=after)
    async with seam.holding(
        old.ingestion_service.ingest(IngestRequest(**REQUEST), wait_for_pipeline=wait)
    ) as writer:
        refused = await outcome(_replace(how, service, old))
        assert isinstance(refused, PipelineWorkInFlightError), refused
        assert refused.detail == {"vault_id": "test_vault"}
        assert vaults["test_vault"] is old
        assert config_writes == []
    result = await outcome(writer)
    assert not isinstance(result, BaseException), result
    await drain_abstraction_queue(old.ingestion_service)
    (document,) = await old.graph_store.list_all_documents()
    assert document.pipeline_status == "abstraction_complete"

    await _replace(how, service, old)
    assert vaults["test_vault"] is not old


@pytest.mark.parametrize("how", ["reload", "update", "list"])
async def test_a_vault_with_no_stored_configuration_outlives_its_ingest(
    registry,  # noqa: F811
    source,
    monkeypatch,
    caplog,
    how,
):
    """Rival: dropping the vault, and the storage the ingest writes through, at once."""
    service, vaults = registry
    old = vaults["test_vault"]
    provisioner = service._provisioner()

    async def absent(*args, **kwargs):
        return None

    async def gone(vault_id):
        return False

    async def act():
        return await (service.vault_list() if how == "list" else _replace(how, service, old))

    seam = Seam(monkeypatch, old.graph_store, "insert_document")
    async with seam.holding(old.ingestion_service.ingest(IngestRequest(**REQUEST))) as writer:
        monkeypatch.setattr(old, "from_declaration", True)
        monkeypatch.setattr(provisioner, "read_vault_config", absent)
        monkeypatch.setattr(service, "_provisioner", lambda: provisioner)
        with monkeypatch.context() as torn_down:
            torn_down.setattr(old.graph_store, "storage_present", gone)
            refused = await outcome(act())
        if how == "list":
            assert (refused.vaults, refused.unavailable_vaults) == ([], [])
            assert "eviction deferred" in caplog.text
            assert "Registry reconcile" not in caplog.text
        else:
            assert isinstance(refused, PipelineWorkInFlightError), refused
        assert vaults["test_vault"] is old
    result = await outcome(writer)
    assert not isinstance(result, BaseException), result
    await drain_abstraction_queue(old.ingestion_service)

    monkeypatch.setattr(old.graph_store, "storage_present", gone)
    ended = await outcome(act())
    if how == "list":
        assert (ended.vaults, ended.unavailable_vaults) == ([], [])
    else:
        assert isinstance(ended, VaultNotFoundError)
    assert "test_vault" not in vaults


@pytest.mark.parametrize("operation", ["recompute_pipeline", "reabstract"])
async def test_refused_while_a_repair_request_is_running(registry, source, monkeypatch, operation):  # noqa: F811
    service, vaults = registry
    old = vaults["test_vault"]
    ingestion = old.ingestion_service
    document = (await ingestion.ingest(IngestRequest(**REQUEST))).document
    target, held = (
        (old.graph_store, "update_document")
        if operation == "recompute_pipeline"
        else (ingestion, "_stamp_pipeline_status")
    )
    async with Seam(monkeypatch, target, held).holding(
        getattr(ingestion, operation)(document.id)
    ) as writer:
        with pytest.raises(PipelineWorkInFlightError):
            await service.reload_vault("test_vault")
    assert not isinstance(await outcome(writer), BaseException)
    await drain_abstraction_queue(ingestion)


@pytest.mark.parametrize("wait", [True, False])
@pytest.mark.parametrize("operation", ["recompute_pipeline", "reabstract"])
async def test_refused_while_a_re_ingest_shares_a_running_repairs_claim(
    registry,  # noqa: F811
    source,
    monkeypatch,
    operation,
    wait,
):
    """Rival: reading a claim that carries an attempt as work already queued.

    The re-ingest joins the claim and records its own attempt on it while the
    repair request still runs. A recompute is held while it reads the source,
    because it writes under the document's lock, which a re-ingest needs.
    """
    service, vaults = registry
    old = vaults["test_vault"]
    ingestion = old.ingestion_service
    document = (await ingestion.ingest(IngestRequest(**REQUEST))).document
    target, held = (
        (ingestion_module, "_run_inspected_projection")
        if operation == "recompute_pipeline"
        else (ingestion, "_stamp_pipeline_status")
    )
    async with Seam(monkeypatch, target, held).holding(
        getattr(ingestion, operation)(document.id)
    ) as writer:
        await ingestion.ingest(IngestRequest(**REQUEST, force=True), wait_for_pipeline=wait)
        async with asyncio.timeout(10):
            while ingestion._inflight[document.id].pending > 1:
                await asyncio.sleep(0.01)
        assert ingestion._inflight[document.id].processing_attempt is not None
        refused = await outcome(service.reload_vault("test_vault"))
        assert isinstance(refused, PipelineWorkInFlightError), refused
    ended = await outcome(writer)
    if operation == "recompute_pipeline":
        # The re-ingest's write overtook the attempt this call read.
        assert isinstance(ended, RecomputePipelineAlreadyInFlightError), ended
    else:
        assert not isinstance(ended, BaseException), ended
    await drain_abstraction_queue(ingestion)
    assert (await service.reload_vault("test_vault")).reloaded


@pytest.mark.parametrize("operation", ["recompute_pipeline", "reabstract"])
async def test_a_cancelled_repair_request_stops_refusing(registry, source, monkeypatch, operation):  # noqa: F811
    service, vaults = registry
    old = vaults["test_vault"]
    ingestion = old.ingestion_service
    document = (await ingestion.ingest(IngestRequest(**REQUEST))).document
    target, held = (
        (old.graph_store, "update_document")
        if operation == "recompute_pipeline"
        else (ingestion, "_stamp_pipeline_status")
    )
    seam = Seam(monkeypatch, target, held)
    writer = asyncio.create_task(getattr(ingestion, operation)(document.id))
    await asyncio.wait_for(seam.reached.wait(), 10)
    assert isinstance(await outcome(service.reload_vault("test_vault")), PipelineWorkInFlightError)
    writer.cancel()
    assert isinstance(await outcome(writer), asyncio.CancelledError)
    assert (await service.reload_vault("test_vault")).reloaded


async def test_refused_for_the_whole_of_a_batch(registry, tmp_vault_dir):  # noqa: F811
    """Rival: counting single ingests, which reads zero between two files."""
    service, vaults = registry
    old = vaults["test_vault"]
    refusals = []

    async def between_files(index, total, name, document_id):
        refusals.append(await outcome(service.reload_vault("test_vault")))

    summary = await BatchIngestService().run(
        _files(tmp_vault_dir, 3), old, infer_edges=False, on_file_done=between_files
    )
    assert (summary.docs_new, summary.error_count) == (3, 0), summary.errors
    assert [type(r) for r in refusals] == [PipelineWorkInFlightError] * 3
    assert (await service.reload_vault("test_vault")).reloaded


@pytest.mark.parametrize("how", ["reload", "update"])
async def test_an_ingest_that_starts_during_the_rebuild_is_not_torn_down(
    registry,  # noqa: F811
    source,
    monkeypatch,
    config_writes,  # noqa: F811
    how,
):
    """Rival: checking only before the replacement is built."""
    service, vaults = registry
    old = vaults["test_vault"]
    seam = Seam(monkeypatch, old.graph_store, "insert_document")
    initialize, started, built = mcp_init.initialize_services, [], []

    async def building(*args, **kwargs):
        started.append(asyncio.create_task(old.ingestion_service.ingest(IngestRequest(**REQUEST))))
        await asyncio.wait_for(seam.reached.wait(), 10)
        built.append(await initialize(*args, **kwargs))
        return built[0]

    monkeypatch.setattr(mcp_init, "initialize_services", building)
    refused = await outcome(_replace(how, service, old))
    seam.release.set()
    result = await outcome(started[0])
    assert isinstance(refused, PipelineWorkInFlightError), refused
    assert not isinstance(result, BaseException), result
    assert vaults["test_vault"] is old
    assert config_writes == []
    with pytest.raises(Exception):
        await built[0].graph_store.list_all_documents()


async def test_an_ingest_that_starts_after_the_config_commit_defers_the_reload(
    registry,  # noqa: F811
    source,
    monkeypatch,
    config_writes,  # noqa: F811
):
    service, vaults = registry
    old = vaults["test_vault"]
    seam = Seam(monkeypatch, old.graph_store, "insert_document")
    install, started = service.install_config_replacement, []

    async def installing(*args, **kwargs):
        started.append(asyncio.create_task(old.ingestion_service.ingest(IngestRequest(**REQUEST))))
        await asyncio.wait_for(seam.reached.wait(), 10)
        return await install(*args, **kwargs)

    monkeypatch.setattr(service, "install_config_replacement", installing)
    response = await outcome(_replace("update", service, old))
    seam.release.set()
    result = await outcome(started[0])
    assert not isinstance(result, BaseException), result
    assert response.status == "updated"
    assert config_writes == ["test_vault"]
    assert response.warnings == ["stored; call reload_vault when the running call returns"]
    assert vaults["test_vault"] is old
    await service.reload_vault("test_vault")
    assert vaults["test_vault"].config.vault.name == "Renamed"


async def test_a_call_that_starts_as_the_services_are_replaced_uses_the_new_ones(
    registry,  # noqa: F811
    monkeypatch,
):
    """Nothing runs between the last check and the replacement."""
    service, vaults = registry
    old = vaults["test_vault"]
    initialize, arrived, held = mcp_init.initialize_services, [], contextlib.ExitStack()

    def arrive():
        arrived.append(vaults["test_vault"])
        held.enter_context(arrived[0].ingestion_service.hold_services())

    async def building(*args, **kwargs):
        built = await initialize(*args, **kwargs)
        asyncio.get_running_loop().call_soon(arrive)
        return built

    monkeypatch.setattr(mcp_init, "initialize_services", building)
    with held:
        await service.reload_vault("test_vault")
        while not arrived:
            await asyncio.sleep(0)
        assert arrived == [vaults["test_vault"]]
        assert arrived[0] is not old


async def test_queued_work_still_settles_as_interrupted(registry, source, monkeypatch):  # noqa: F811
    """Control: a job the worker holds is documented to be dropped, not to refuse."""
    service, vaults = registry
    old = vaults["test_vault"]
    seam = Seam(monkeypatch, old.ingestion_service, "_stage2_indexing")
    await old.ingestion_service.ingest(IngestRequest(**REQUEST), wait_for_pipeline=False)
    await asyncio.wait_for(seam.reached.wait(), 10)
    assert (await service.reload_vault("test_vault")).reloaded
    (document,) = await vaults["test_vault"].graph_store.list_all_documents()
    assert document.pipeline_status == "abstraction_interrupted"


async def test_a_config_preview_is_answered_under_an_ingest(registry, source, monkeypatch):  # noqa: F811
    _, vaults = registry
    old = vaults["test_vault"]
    seam = Seam(monkeypatch, old.graph_store, "insert_document")
    async with seam.holding(old.ingestion_service.ingest(IngestRequest(**REQUEST))) as writer:
        section = old.vault_config_service.get_config()["vault"] | {"name": "Renamed"}
        preview = await old.vault_config_service.update_config(
            "test_vault", UpdateVaultConfigRequest(vault=section, dry_run=True), force=False
        )
        assert preview.status == "previewed"
    assert not isinstance(await outcome(writer), BaseException)


async def test_a_failed_ingest_stops_refusing(registry):  # noqa: F811
    """Control: the count is released on a refusal, so a reload is not blocked by it."""
    service, vaults = registry
    failed = await outcome(vaults["test_vault"].ingestion_service.ingest(IngestRequest(**REQUEST)))
    assert isinstance(failed, Exception)
    assert (await service.reload_vault("test_vault")).reloaded


@pytest.mark.parametrize("how", ["reload", "update"])
async def test_rest_reports_the_refusal(
    app,  # noqa: F811
    client,  # noqa: F811
    source,
    tmp_vault_dir,
    monkeypatch,
    config_writes,  # noqa: F811
    how,
):
    old = app.state.vault_registry["test_vault"]
    seam = Seam(monkeypatch, old.graph_store, "insert_document")
    async with seam.holding(old.ingestion_service.ingest(IngestRequest(**REQUEST))) as writer:
        if how == "reload":
            response = await client.post("/sage_vaults/test_vault/maintenance/reload")
        else:
            response = await client.put(
                "/sage_vaults/test_vault/config",
                json={"vault": _vault_section(tmp_vault_dir, "Renamed")},
            )
        assert response.status_code == 409, response.text
        assert response.json()["code"] == "pipeline_work_in_flight"
        assert response.json()["detail"] == {"vault_id": "test_vault"}
        assert app.state.vault_registry["test_vault"] is old
        assert config_writes == []
    assert not isinstance(await outcome(writer), BaseException)


@pytest.mark.parametrize("how", ["reload", "update"])
async def test_mcp_reports_the_refusal(
    mcp_vault,  # noqa: F811
    source,
    tmp_vault_dir,
    monkeypatch,
    config_writes,  # noqa: F811
    how,
):
    seam = Seam(monkeypatch, mcp_vault.graph_store, "insert_document")
    async with seam.holding(mcp_vault.ingestion_service.ingest(IngestRequest(**REQUEST))) as writer:
        if how == "reload":
            result = await mcp_reload_vault("test_vault")
        else:
            result = await mcp_update_vault_config(
                "test_vault", vault=_vault_section(tmp_vault_dir, "Renamed")
            )
        assert result["error"] == "pipeline_work_in_flight", result
        assert result["detail"] == {"vault_id": "test_vault"}
        assert config_writes == []
    assert not isinstance(await outcome(writer), BaseException)


@pytest.mark.parametrize("repeated", [False, True], ids=["once", "scope"])
@pytest.mark.parametrize("operation", ["ingest", "recompute_pipeline", "reabstract"])
async def test_refused_while_a_cancelled_calls_tidy_up_runs(
    registry,  # noqa: F811
    source,
    monkeypatch,
    operation,
    repeated,
):
    """Rival: lowering the count when the cancellation arrives, not when the call ends."""
    service, vaults = registry
    old = vaults["test_vault"]
    ingestion = old.ingestion_service
    if operation == "ingest":
        call = ingestion.ingest(IngestRequest(**REQUEST))
        seam = Seam(monkeypatch, old.graph_store, "insert_document", after=True)
    else:
        document = (await ingestion.ingest(IngestRequest(**REQUEST))).document
        call = getattr(ingestion, operation)(document.id)
        target, name = (
            (old.graph_store, "update_document")
            if operation == "recompute_pipeline"
            else (ingestion, "_stamp_pipeline_status")
        )
        seam = Seam(monkeypatch, target, name, after=True)
    tidy = Seam(monkeypatch, ingestion, "_requeue_from_checkpoint")
    scope = anyio.CancelScope()

    async def request():
        with scope:
            await call

    writer = asyncio.create_task(request() if repeated else call)
    await asyncio.wait_for(seam.reached.wait(), 10)
    if repeated:
        scope.cancel()
    else:
        writer.cancel()
    await asyncio.wait_for(tidy.reached.wait(), 10)
    refused = await outcome(service.reload_vault("test_vault"))
    assert isinstance(refused, PipelineWorkInFlightError), refused
    assert vaults["test_vault"] is old
    assert not writer.done()
    tidy.release.set()
    await asyncio.wait_for(asyncio.wait({writer}), 10)
    if repeated:
        assert writer.exception() is None and scope.cancelled_caught
    else:
        assert writer.cancelled()
    assert ingestion._service_holds == 0
    await drain_abstraction_queue(ingestion)
    (document,) = await old.graph_store.list_all_documents()
    assert document.pipeline_status == "abstraction_complete"
    assert (await service.reload_vault("test_vault")).reloaded


async def test_refused_while_a_cancelled_ingest_settles_its_predecessor(
    registry,  # noqa: F811
    source,
    tmp_vault_dir,
    monkeypatch,
):
    """The passages of the superseded document are written after the cancellation arrives."""
    service, vaults = registry
    old = vaults["test_vault"]
    ingestion = old.ingestion_service
    predecessor = (await ingestion.ingest(IngestRequest(**REQUEST))).document.id
    (tmp_vault_dir / "sources" / "next.md").write_text("# Next\n\nbody next.")
    stored = Seam(monkeypatch, old.graph_store, "insert_with_supersede_atomic", after=True)
    copying = Seam(
        monkeypatch,
        old.content_store,
        "update_chunk_metadata",
        when=lambda document_id, *args: document_id == predecessor,
    )
    request = IngestRequest(**REQUEST | {"source": "next.md"}, predecessor_id=predecessor)
    writer = asyncio.create_task(ingestion.ingest(request))
    await asyncio.wait_for(stored.reached.wait(), 10)
    writer.cancel()
    await asyncio.wait_for(copying.reached.wait(), 10)
    refused = await outcome(service.reload_vault("test_vault"))
    copying.release.set()
    assert isinstance(await outcome(writer), asyncio.CancelledError)
    assert isinstance(refused, PipelineWorkInFlightError), refused
    chunks = await old.content_store.get_all_chunks(predecessor)
    assert {chunk.lifecycle_status for chunk in chunks} == {"archived"}
    await drain_abstraction_queue(ingestion)
    assert (await service.reload_vault("test_vault")).reloaded


async def test_a_cancelled_batch_refuses_until_its_file_is_queued(
    registry,  # noqa: F811
    tmp_vault_dir,
    monkeypatch,
):
    service, vaults = registry
    old = vaults["test_vault"]
    ingestion = old.ingestion_service
    second = Seam(
        monkeypatch,
        old.graph_store,
        "insert_document",
        after=True,
        when=lambda doc, **kw: "b1" in doc.source_path,
    )
    tidy = Seam(monkeypatch, ingestion, "_requeue_from_checkpoint")
    run = asyncio.create_task(
        BatchIngestService().run(_files(tmp_vault_dir, 3), old, infer_edges=False)
    )
    await asyncio.wait_for(second.reached.wait(), 10)
    run.cancel()
    await asyncio.wait_for(tidy.reached.wait(), 10)
    refused = await outcome(service.reload_vault("test_vault"))
    assert isinstance(refused, PipelineWorkInFlightError), refused
    assert ingestion._service_holds == 2
    tidy.release.set()
    assert isinstance(await outcome(run), asyncio.CancelledError)
    assert ingestion._service_holds == 0
    assert (await service.reload_vault("test_vault")).reloaded


async def test_a_batch_refuses_through_its_link_phase(registry, tmp_vault_dir, monkeypatch):  # noqa: F811
    service, vaults = registry
    old = vaults["test_vault"]
    seen = []
    plan = batch_ingest.plan_batch_edges

    async def planning(*args, **kwargs):
        seen.append(await outcome(service.reload_vault("test_vault")))
        result = plan(*args, **kwargs)
        return await result if asyncio.iscoroutine(result) else result

    monkeypatch.setattr(batch_ingest, "plan_batch_edges", planning)
    summary = await BatchIngestService().run(_files(tmp_vault_dir, 2), old)
    assert (summary.docs_new, summary.error_count) == (2, 0)
    assert [type(r) for r in seen] == [PipelineWorkInFlightError]


async def test_a_migration_between_two_batch_files_is_admitted_as_before(registry, tmp_vault_dir):  # noqa: F811
    _, vaults = registry
    old = vaults["test_vault"]
    held = contextlib.ExitStack()

    async def between(index, total, name, document_id):
        if index == 0:
            held.enter_context(old.ingestion_service.exclude_pipeline_work())

    with held:
        summary = await BatchIngestService().run(
            _files(tmp_vault_dir, 2), old, infer_edges=False, on_file_done=between
        )
    assert summary.docs_new == 1
    assert [(e.file_index, e.code) for e in summary.errors] == [(1, "vault_migration_in_flight")]


async def test_a_batch_started_during_a_migration_answers_per_file(registry, tmp_vault_dir):  # noqa: F811
    _, vaults = registry
    old = vaults["test_vault"]
    with old.ingestion_service.exclude_pipeline_work():
        summary = await BatchIngestService().run(_files(tmp_vault_dir, 2), old, infer_edges=False)
    assert [e.code for e in summary.errors] == ["vault_migration_in_flight"] * 2


@pytest.mark.parametrize("held_first", [False, True])
async def test_work_a_service_owns_counts_after_its_client_left(
    registry,  # noqa: F811
    tmp_vault_dir,
    held_first,
):
    """A detached batch task: with no hold taken before it starts, one pass of the loop is open."""
    service, vaults = registry
    old = vaults["test_vault"]
    ingestion = old.ingestion_service
    between_files, go = asyncio.Event(), asyncio.Event()

    async def between(index, total, name, document_id):
        between_files.set()
        await go.wait()

    async def owned(hold):
        with hold:
            return await BatchIngestService().run(
                _files(tmp_vault_dir, 1), old, infer_edges=False, on_file_done=between
            )

    if held_first:
        stack = contextlib.ExitStack()
        stack.enter_context(ingestion.hold_services())
        task = asyncio.create_task(owned(stack.pop_all()))
    else:
        task = asyncio.create_task(owned(contextlib.nullcontext()))
    assert ingestion._service_holds == (1 if held_first else 0)
    await asyncio.wait_for(between_files.wait(), 10)
    refused = await outcome(service.reload_vault("test_vault"))
    assert isinstance(refused, PipelineWorkInFlightError), refused
    go.set()
    assert (await task).docs_new == 1
    assert ingestion._service_holds == 0


@pytest.mark.parametrize("how", ["reload", "update"])
async def test_nothing_is_built_for_a_call_already_running(registry, source, monkeypatch, how):  # noqa: F811
    """Rival: checking only at the swap, after storage has been opened for the replacement."""
    service, vaults = registry
    old = vaults["test_vault"]
    initialize, builds = mcp_init.initialize_services, []

    async def building(*args, **kwargs):
        builds.append(args)
        return await initialize(*args, **kwargs)

    monkeypatch.setattr(mcp_init, "initialize_services", building)
    seam = Seam(monkeypatch, old.graph_store, "insert_document")
    async with seam.holding(old.ingestion_service.ingest(IngestRequest(**REQUEST))) as writer:
        assert isinstance(await outcome(_replace(how, service, old)), PipelineWorkInFlightError)
        assert builds == []
    assert not isinstance(await outcome(writer), BaseException)


def test_both_published_lists_name_the_refusal():
    root = Path(__file__).parents[2] / "docs" / "fs"
    expected = {"migrate_vault", "reload_vault", "update_vault_config"}
    for name in ("sage/sage_core_api.openapi.yaml", "cas_app_api.openapi.yaml"):
        document = yaml.safe_load((root / name).read_text())
        table = document["components"]["schemas"]["ErrorResponse"]["x-mcp-tool-errors"]
        assert {t for t, codes in table.items() if "pipeline_work_in_flight" in codes} == expected
    for tool in expected:
        assert "PipelineWorkInFlightError" in str(tool_error_schema("", tool))


#: Set in the task that makes a call, and so in every task that call awaits. The
#: worker is started before it is set, so queued work does not carry it.
_CALLING = contextvars.ContextVar("calling", default=False)

HANDED_OVER = "handed over"


def _record_store_uses(monkeypatch, services) -> list[tuple[str, int]]:
    """Record each store method a marked call uses, and the count as it starts and ends."""
    ingestion, uses = services.ingestion_service, []

    def recorded(name, original):
        @functools.wraps(original)
        async def use(*args, **kwargs):
            if _CALLING.get():
                uses.append((name, ingestion._service_holds))
            try:
                return await original(*args, **kwargs)
            finally:
                if _CALLING.get():
                    uses.append((name, ingestion._service_holds))

        return use

    for store in (services.graph_store, services.content_store):
        for name, method in inspect.getmembers(store, inspect.iscoroutinefunction):
            if not name.startswith("_"):
                monkeypatch.setattr(store, name, recorded(name, method))
    enqueue = ingestion._enqueue_abstraction_job

    def handing_over(job):
        enqueue(job)
        if _CALLING.get():
            uses.append((HANDED_OVER, ingestion._service_holds))

    monkeypatch.setattr(ingestion, "_enqueue_abstraction_job", handing_over)
    return uses


@pytest.mark.parametrize("ending", ["returns", "cancelled"])
@pytest.mark.parametrize(
    ("call", "reads_first"),
    [
        ("ingest", set()),
        ("waited ingest", set()),
        ("superseding ingest", set()),
        ("forced re-ingest", set()),
        ("superseding forced re-ingest", set()),
        ("batch", set()),
        ("recompute_pipeline", {"get_document"}),
        ("reabstract", {"get_document", "has_chunks"}),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
async def test_a_call_uses_the_stores_only_while_it_is_counted(
    registry,  # noqa: F811
    source,
    tmp_vault_dir,
    monkeypatch,
    call,
    reads_first,
    ending,
):
    """What a call reads before it is counted is all it does uncounted; nothing follows its job."""
    _, vaults = registry
    old = vaults["test_vault"]
    ingestion = old.ingestion_service
    assert ingestion._service_holds == 0
    # The second document starts the worker, outside the call under test.
    held = (await ingestion.ingest(IngestRequest(**REQUEST))).document.id
    (tmp_vault_dir / "sources" / "head.md").write_text("# Head\n\nbody head.")
    head = await ingestion.ingest(
        IngestRequest(**REQUEST | {"source": "head.md"}), wait_for_pipeline=False
    )
    await drain_abstraction_queue(ingestion)
    (tmp_vault_dir / "sources" / "next.md").write_text("# Next\n\nbody next.")
    fields = {"predecessor_id": head.document.id} if "superseding" in call else {}

    def start():
        if call == "batch":
            return BatchIngestService().run(_files(tmp_vault_dir, 2), old)
        if call in ("recompute_pipeline", "reabstract"):
            return getattr(ingestion, call)(held)
        forced = "forced" in call
        request = IngestRequest(
            **REQUEST | {"source": "a.md" if forced else "next.md"}, force=forced, **fields
        )
        if call == "waited ingest":
            return ingestion.ingest(request, wait_for_pipeline=True)
        return ingestion.ingest_from_request(request)

    uses = _record_store_uses(monkeypatch, old)
    admission = {
        "superseding ingest": "insert_with_supersede_atomic",
        "superseding forced re-ingest": "supersede_atomic",
        "forced re-ingest": "update_document",
        "recompute_pipeline": "update_document",
        "reabstract": "update_document",
    }.get(call, "insert_document")
    seam = Seam(monkeypatch, old.graph_store, admission, after=True)

    async def marked():
        _CALLING.set(True)
        return await start()

    writer = asyncio.create_task(marked())
    await asyncio.wait_for(seam.reached.wait(), 10)
    if ending == "cancelled":
        writer.cancel()
    seam.release.set()
    result = await outcome(writer)
    assert isinstance(result, asyncio.CancelledError) == (ending == "cancelled"), result
    assert ingestion._service_holds == 0
    counted = next(i for i, (_, holds) in enumerate(uses) if holds)
    assert {name for name, _ in uses[:counted]} == reads_first
    assert all(holds for _, holds in uses[counted:]), uses[counted:]
    waits = call in ("waited ingest", "batch") and ending == "returns"
    assert (uses[-1][0] == HANDED_OVER) != waits, uses[-1]
    await drain_abstraction_queue(ingestion)

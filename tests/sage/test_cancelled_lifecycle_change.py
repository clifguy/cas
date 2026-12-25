"""A cancelled lifecycle change leaves a document and its passages in one state."""

import asyncio

import pytest

from sage.adapters.content_store_postgres import PostgresContentStore
from sage.adapters.stubs import StubContentStore
from sage.models.enums import SourceType
from sage.models.schemas import BulkLifecycleItem, BulkLifecycleRequest, IngestRequest
from tests.helpers.writer_schedules import LIMIT, Seam, blocked_on, outcome, queued_on
from tests.sage.test_cancelled_processing import _cancel_at, _cancel_in_a_scope, _slow_commit
from tests.sage.test_supersede_precondition_table_driven import _seed_file
from tests.sage.test_writer_reuse import _another_process, _force, _processed, vault  # noqa: F401

SETTLED = ("archived", {"archived"})
UNTOUCHED = ("active", {"active"})


@pytest.fixture(params=["memory", "postgres"])
def stub_content_store(request, pg_pool):
    """The passages the shared vault writes, over either store."""
    return StubContentStore() if request.param == "memory" else PostgresContentStore(pg_pool)


async def _state(vault, document_id):  # noqa: F811
    """The document's lifecycle state, and the states its passages and surface carry."""
    chunks = await vault.content.get_all_chunks(document_id)
    assert chunks, "control: the document must have passages"
    carried = {chunk.lifecycle_status for chunk in chunks}
    if isinstance(vault.content, PostgresContentStore):
        async with vault.content._pool.connection() as conn:
            rows = await conn.execute(
                "SELECT lifecycle_status FROM document_surface WHERE document_id = %s",
                (document_id,),
            )
            carried |= {row[0] for row in await rows.fetchall()}
    else:
        carried.add(vault.content._surfaces[document_id].lifecycle_status)
    return (await vault.store.get_document(document_id)).lifecycle_status, carried


def _superseding(vault, *, wait=False):  # noqa: F811
    _seed_file(vault.root, "next.md", "# next\n\nA new version.")
    request = IngestRequest(
        source="next.md", source_type=SourceType.MARKDOWN, predecessor_id=vault.old
    )
    return vault.ingestion.ingest(request, wait_for_pipeline=wait)


async def _finished(vault, name="next.md"):  # noqa: F811
    documents, _ = await vault.store.query_documents(limit=10)
    [document] = [d for d in documents if d.source_path.endswith(name)]
    await _processed(vault.store, vault.ingestion, document.id)
    assert vault.ingestion._inflight == {}


def _lifecycle(vault, action, *, dry_run=False):  # noqa: F811
    successor = {"successor_id": vault.new} if action == "supersede" else {}
    item = BulkLifecycleItem(document_id=vault.old, action=action, **successor)
    return vault.lifecycle.bulk_set_lifecycle(BulkLifecycleRequest(items=[item], dry_run=dry_run))


def _to_old(vault):  # noqa: F811
    return lambda document_id, *args, **kwargs: document_id == vault.old


@pytest.mark.parametrize("wait", [False, True])
@pytest.mark.parametrize("point", ["stored", "before its copy", "after its copy"])
async def test_a_cancelled_superseding_ingest_settles_the_predecessor(
    vault,  # noqa: F811
    monkeypatch,
    point,
    wait,
):
    if point == "stored":
        seam = Seam(monkeypatch, vault.store, "insert_with_supersede_atomic", after=True)
    else:
        seam = Seam(
            monkeypatch, vault.content, "update_chunk_metadata", after=point.startswith("after")
        )
    await _cancel_at(seam, _superseding(vault, wait=wait))
    assert await _state(vault, vault.old) == SETTLED, "settled before the cancellation is answered"
    await _finished(vault)
    found = await vault.content.search_bm25(
        "old.md", limit=10, filters={"lifecycle_status": "active"}
    )
    assert vault.old not in {hit.document_id for hit in found}
    kept = await vault.content.search_bm25("old.md", limit=10)
    assert vault.old in {hit.document_id for hit in kept}, "control: it is found unfiltered"


@pytest.mark.parametrize("point", ["uncommitted", "at the lock", "at the content lock"])
async def test_a_superseding_ingest_cancelled_before_its_commit_changes_nothing(
    vault,  # noqa: F811
    monkeypatch,
    point,
):
    if point == "uncommitted":
        seam = Seam(monkeypatch, vault.store, "_exec_insert_document", after=True)
        await _cancel_at(seam, _superseding(vault))
    elif point == "at the content lock":
        # Another service is storing the same bytes and has not committed.
        call = _superseding(vault)
        other = _another_process(vault)
        seam = Seam(monkeypatch, vault.store, "_exec_insert_document", after=True)
        same = IngestRequest(source="next.md", source_type=SourceType.MARKDOWN)
        async with seam.holding(other.ingest(same)) as first:
            writer = asyncio.create_task(call)
            await blocked_on(vault.store, seam.backend_pid, writer)
            writer.cancel()
            assert isinstance(await outcome(writer), asyncio.CancelledError)
            assert await _state(vault, vault.old) == UNTOUCHED
            assert vault.ingestion._inflight == {}
        stored = await outcome(first)
        await _processed(vault.store, other, stored.document.id)
    else:
        async with vault.ingestion._locks.lock(vault.old):
            writer = asyncio.create_task(_superseding(vault))
            await queued_on(vault.ingestion._locks._locks[vault.old], writer)
            writer.cancel()
            assert isinstance(await outcome(writer), asyncio.CancelledError)
    assert await _state(vault, vault.old) == UNTOUCHED
    kept = 3 if point == "at the content lock" else 2
    assert await vault.store.get_total_document_count() == kept
    assert vault.ingestion._inflight == {}


async def _cancel_through(monkeypatch, vault, call, *, at):  # noqa: F811
    """Cancel ``call`` once at ``at``, and on every pass while its cleanup copies the state."""
    copying = Seam(monkeypatch, vault.content, "update_chunk_metadata", when=_to_old(vault))
    writer = asyncio.create_task(call)
    async with asyncio.timeout(LIMIT):
        await at.reached.wait()
        writer.cancel()
        await copying.reached.wait()
        for _ in range(5):
            writer.cancel()
            await asyncio.sleep(0)
    assert copying.waiting and not writer.done()
    return copying, writer


def _held_after_its_commit(monkeypatch, vault, operation):  # noqa: F811
    """A change of the old document's state, and the point just after it is stored."""
    if operation == "ingest":
        at = Seam(monkeypatch, vault.store, "insert_with_supersede_atomic", after=True)
        return at, _superseding(vault)
    at = Seam(monkeypatch, vault.store, "update_document", after=True)
    return at, _lifecycle(vault, "archive")


@pytest.mark.parametrize("operation", ["ingest", "archive"])
async def test_cancelling_again_and_again_does_not_stop_the_copy(
    vault,  # noqa: F811
    monkeypatch,
    operation,
):
    at, call = _held_after_its_commit(monkeypatch, vault, operation)
    copying, writer = await _cancel_through(monkeypatch, vault, call, at=at)
    copying.release.set()
    assert isinstance(await outcome(writer), asyncio.CancelledError)
    assert await _state(vault, vault.old) == SETTLED
    if operation == "ingest":
        await _finished(vault)


@pytest.mark.parametrize("operation", ["ingest", "archive"])
async def test_a_later_change_waits_for_the_copy(vault, monkeypatch, operation):  # noqa: F811
    at, call = _held_after_its_commit(monkeypatch, vault, operation)
    copying, writer = await _cancel_through(monkeypatch, vault, call, at=at)
    later = asyncio.create_task(_lifecycle(vault, "reactivate"))
    await queued_on(vault.ingestion._locks._locks[vault.old], later)
    copying.release.set()
    assert isinstance(await outcome(writer), asyncio.CancelledError)
    assert (await later).results[0].status == "success"
    assert await _state(vault, vault.old) == UNTOUCHED


@pytest.mark.parametrize("fault", ["read", "copy"])
async def test_a_failed_copy_is_logged_and_the_new_document_still_finishes(
    vault,  # noqa: F811
    monkeypatch,
    caplog,
    fault,
):
    target, name = (
        (vault.store, "get_document")
        if fault == "read"
        else (vault.content, "update_chunk_metadata")
    )
    original, failed = getattr(target, name), []
    at = Seam(monkeypatch, vault.store, "insert_with_supersede_atomic", after=True)

    async def failing(document_id, *args, **kwargs):
        if document_id == vault.old and at.reached.is_set() and not failed:
            failed.append(document_id)
            raise ConnectionError("connection lost")
        return await original(document_id, *args, **kwargs)

    monkeypatch.setattr(target, name, failing)
    await _cancel_at(at, _superseding(vault))
    assert failed == [vault.old]
    [record] = [r for r in caplog.records if r.exc_info and vault.old in r.getMessage()]
    assert "connection lost" in str(record.exc_info[1])
    await _finished(vault)


async def test_a_document_purged_before_its_copy_is_left_alone(vault, monkeypatch, caplog):  # noqa: F811
    at, call = _held_after_its_commit(monkeypatch, vault, "archive")
    copies = Seam(monkeypatch, vault.content, "update_chunk_metadata", when=_to_old(vault))
    async with asyncio.timeout(LIMIT):
        async with at.holding(call) as writer:
            await vault.store.remove_document(vault.old)
            writer.cancel()
        assert isinstance(await outcome(writer), asyncio.CancelledError)
    assert not copies.reached.is_set()
    assert not [r for r in caplog.records if "search index update failed" in r.getMessage()]


async def test_a_cancelled_forced_reingest_settles_the_predecessor(vault, monkeypatch):  # noqa: F811
    seam = Seam(monkeypatch, vault.store, "supersede_atomic", after=True)
    call = vault.ingestion.ingest(_force(predecessor_id=vault.old), wait_for_pipeline=False)
    await _cancel_at(seam, call)
    assert await _state(vault, vault.old) == SETTLED
    await _finished(vault, "new.md")


@pytest.mark.parametrize("action", ["archive", "supersede"])
async def test_a_cancelled_lifecycle_change_settles_its_document(vault, monkeypatch, action):  # noqa: F811
    name = "update_document" if action == "archive" else "supersede_atomic"
    seam = Seam(monkeypatch, vault.store, name, after=True)
    await _cancel_at(seam, _lifecycle(vault, action))
    assert await _state(vault, vault.old) == SETTLED


async def test_a_cancelled_batch_starts_no_later_item(vault, monkeypatch, caplog):  # noqa: F811
    seam = Seam(monkeypatch, vault.store, "update_document", after=True)
    items = [BulkLifecycleItem(document_id=d, action="archive") for d in (vault.old, vault.new)]
    await _cancel_at(
        seam, vault.lifecycle.bulk_set_lifecycle(BulkLifecycleRequest(items=items, dry_run=False))
    )
    assert await _state(vault, vault.old) == SETTLED
    assert await _state(vault, vault.new) == UNTOUCHED
    assert "after its caller was cancelled" not in caplog.text


async def test_a_cancelled_preview_writes_nothing(vault, monkeypatch):  # noqa: F811
    update, copied = vault.content.update_chunk_metadata, []

    async def recording(document_id, metadata):
        copied.append(document_id)
        return await update(document_id, metadata)

    monkeypatch.setattr(vault.content, "update_chunk_metadata", recording)
    seam = Seam(monkeypatch, vault.store, "get_document", after=True, when=_to_old(vault))
    await _cancel_at(seam, _lifecycle(vault, "archive", dry_run=True))
    assert copied == []
    assert await _state(vault, vault.old) == UNTOUCHED


async def test_a_change_still_committing_when_its_call_is_cancelled_agrees_with_its_passages(
    vault,  # noqa: F811
):
    """Whether the commit lands or not, the passages carry the state it left."""
    async with _slow_commit(vault.store._pool, "archived", "lifecycle_status") as committing:
        await _cancel_in_a_scope(_lifecycle(vault, "archive"), committing)
        await committing(False)
        document, carried = await _state(vault, vault.old)
        assert carried == {document}

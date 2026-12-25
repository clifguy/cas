"""What holds at an ingest's commit: one document per content, and no commit left unprocessed.

The first part overlaps ingests of the same bytes. The second refuses a request
for what it alone rules out, before its file is kept. The third fails a write
that follows a stored change, which must then be a warning.
"""

import asyncio
import hashlib

import pytest

from sage.adapters.interfaces import ContentAlreadyHeld
from sage.adapters.stubs import StubGraphStore
from sage.models.enums import SourceType
from sage.models.schemas import (
    BulkLifecycleItem,
    BulkLifecycleRequest,
    BulkMetadataItem,
    BulkMetadataItemResult,
    BulkMetadataRequest,
    IngestRequest,
    IngestResponse,
    SetLifecycleRequest,
    SetLifecycleResponse,
)
from sage.source_adapters.base import SourceReadError
from tests.helpers.writer_schedules import (
    LIMIT,
    Seam,
    assert_refused,
    blocked_on,
    outcome,
    queued_on,
)
from tests.sage.test_supersede_precondition_table_driven import _seed_file
from tests.sage.test_writer_reuse import _another_process, _force, _processed, vault  # noqa: F401

BODY = "# same\n\nThe same bytes."


def _plain(source, **fields):
    return IngestRequest(source=source, source_type=SourceType.MARKDOWN, **fields)


async def _ids(vault):  # noqa: F811
    return {doc.id for doc in await vault.store.list_all_documents()}


# --- One document per content ----------------------------------------------


@pytest.mark.parametrize("second", ["same.md", "copy.md"])
@pytest.mark.parametrize("held", ["insert_document", "insert_with_supersede_atomic"])
async def test_content_that_landed_after_the_lookup_is_refused(vault, monkeypatch, held, second):  # noqa: F811
    """The first ingest has looked and found nothing; the second lands; the first is refused."""
    for name in ("same.md", second):
        _seed_file(vault.root, name, BODY)
    before = await _ids(vault)
    fields = {"predecessor_id": vault.old} if held == "insert_with_supersede_atomic" else {}
    seam = Seam(monkeypatch, vault.store, held)
    async with seam.holding(vault.ingestion.ingest(_plain("same.md", **fields))) as first:
        winner = await vault.ingestion.ingest(_plain(second))
    refused = await outcome(first)
    assert set(vault.ingestion._inflight) <= {winner.document.id}, "the refused call left a claim"
    serial = await outcome(vault.ingestion.ingest(_plain("same.md")))
    assert_refused(refused, "duplicate_content", 409, existing_document_id=winner.document.id)
    assert refused.detail == serial.detail
    assert await _ids(vault) - before == {winner.document.id}
    assert (await vault.store.get_document(vault.old)).lifecycle_status == "active"
    assert await vault.store.get_edges_by_target(vault.old, "supersedes") == []


@pytest.mark.parametrize("supersedes", [False, True])
async def test_same_content_waits_for_an_insert_that_has_not_committed(
    vault,  # noqa: F811
    monkeypatch,
    supersedes,
):
    _seed_file(vault.root, "same.md", BODY)
    before = await _ids(vault)
    seam = Seam(monkeypatch, vault.store, "_exec_insert_document", after=True)
    async with seam.holding(vault.ingestion.ingest(_plain("same.md"))) as first:
        fields = {"predecessor_id": vault.old} if supersedes else {}
        second = asyncio.create_task(vault.ingestion.ingest(_plain("same.md", **fields)))
        await blocked_on(vault.store, seam.backend_pid, second)
    winner = await outcome(first)
    assert_refused(
        await outcome(second), "duplicate_content", 409, existing_document_id=winner.document.id
    )
    assert await _ids(vault) - before == {winner.document.id}


@pytest.mark.parametrize("token", [False, True])
async def test_same_content_for_one_predecessor_in_one_process(vault, monkeypatch, token):  # noqa: F811
    """The second waits for the predecessor, finds it superseded, and is refused for that."""
    _seed_file(vault.root, "same.md", BODY)
    before = await _ids(vault)
    head = (await vault.store.get_document(vault.old)).version_token
    fields = {"expected_head_version": head} if token else {}
    request = _plain("same.md", predecessor_id=vault.old, **fields)
    seam = Seam(monkeypatch, vault.store, "insert_with_supersede_atomic")
    async with seam.holding(vault.ingestion.ingest(request)) as first:
        second = asyncio.create_task(vault.ingestion.ingest(request))
        await queued_on(vault.ingestion._locks.lock(vault.old), second)
    winner = await outcome(first)
    assert_refused(
        await outcome(second),
        "stale_chain_head" if token else "supersede_target_not_active",
        409,
        predecessor_id=vault.old,
    )
    assert await _ids(vault) - before == {winner.document.id}


async def test_same_content_for_one_predecessor_in_two_processes(vault, monkeypatch):  # noqa: F811
    _seed_file(vault.root, "same.md", BODY)
    before = await _ids(vault)
    elsewhere = _another_process(vault)
    request = _plain("same.md", predecessor_id=vault.old)
    seam = Seam(monkeypatch, vault.store, "insert_with_supersede_atomic")
    async with seam.holding(vault.ingestion.ingest(request)) as first:
        winner = await elsewhere.ingest(request)
    assert_refused(
        await outcome(first), "duplicate_content", 409, existing_document_id=winner.document.id
    )
    assert await _ids(vault) - before == {winner.document.id}
    assert vault.ingestion._inflight == {}


async def test_a_refused_duplicate_leaves_its_predecessor_as_it_was(vault, monkeypatch):  # noqa: F811
    _seed_file(vault.root, "same.md", BODY)
    elsewhere = _another_process(vault)
    request = _plain("same.md", predecessor_id=vault.old)
    seam = Seam(monkeypatch, vault.store, "insert_with_supersede_atomic")
    async with seam.holding(vault.ingestion.ingest(request)) as first:
        winner = await elsewhere.ingest(request)
        left = await vault.store.get_document(vault.old)
    await outcome(first)
    assert await vault.store.get_document(vault.old) == left
    edges = await vault.store.get_edges_by_target(vault.old, "supersedes")
    assert [edge.source_id for edge in edges] == [winner.document.id]


async def test_a_superseding_duplicate_waits_on_the_content_lock(vault, monkeypatch):  # noqa: F811
    _seed_file(vault.root, "same.md", BODY)
    elsewhere = _another_process(vault)
    request = _plain("same.md", predecessor_id=vault.old)
    seam = Seam(monkeypatch, vault.store, "_exec_insert_document", after=True)
    async with seam.holding(vault.ingestion.ingest(request)) as first:
        second = asyncio.create_task(elsewhere.ingest(request))
        await blocked_on(vault.store, seam.backend_pid, second)
        async with vault.store._pool.connection() as observer:
            rows = await observer.execute(
                "SELECT locktype FROM pg_locks"
                " WHERE NOT granted AND %s = ANY(pg_blocking_pids(pid))",
                (seam.backend_pid,),
            )
            kinds = [kind for (kind,) in await rows.fetchall()]
    await outcome(first)
    await outcome(second)
    assert kinds == ["advisory"]


@pytest.mark.parametrize("holders", ["one", "two, one superseded"])
async def test_a_late_refusal_matches_a_later_call(vault, monkeypatch, holders):  # noqa: F811
    _seed_file(vault.root, "same.md", BODY)
    seam = Seam(monkeypatch, vault.store, "insert_document")
    async with seam.holding(vault.ingestion.ingest(_plain("same.md"))) as first:
        winner = await vault.ingestion.ingest(_plain("same.md"))
        surviving = winner.document.id
        if holders != "one":
            # The superseded holder has the lower id and is the one the store
            # reports, so only the lookup's lifecycle preference names the other.
            retired = (await vault.store.get_document(surviving)).model_copy(
                update={"id": "00000000_retired", "lifecycle_status": "archived"}
            )
            await vault.store.insert_document(retired)
            refuse = vault.store._refuse_held_content

            async def naming_the_retired(conn, new_doc):
                try:
                    await refuse(conn, new_doc)
                except ContentAlreadyHeld as held:
                    raise ContentAlreadyHeld(
                        held.content_hash, retired.id, held.matched_hash_field
                    ) from held

            monkeypatch.setattr(vault.store, "_refuse_held_content", naming_the_retired)
    refused = await outcome(first)
    serial = await outcome(vault.ingestion.ingest(_plain("same.md")))
    assert_refused(refused, "duplicate_content", 409, existing_document_id=surviving)
    assert refused.detail == serial.detail


async def test_content_that_landed_as_a_retained_copy_is_refused(vault, monkeypatch):  # noqa: F811
    """A store that rewrites its copy at rest leaves these bytes under the second digest."""
    _seed_file(vault.root, "same.md", BODY)
    before = await _ids(vault)
    digest = "sha256:" + hashlib.sha256(BODY.encode()).hexdigest()
    seam = Seam(monkeypatch, vault.store, "insert_document")
    async with seam.holding(vault.ingestion.ingest(_plain("same.md"))) as first:
        await vault.store.update_document(vault.new, {"stored_content_hash": digest})
    assert_refused(
        await outcome(first),
        "duplicate_content",
        409,
        existing_document_id=vault.new,
        matched_hash_field="stored_content_hash",
    )
    assert await _ids(vault) == before


async def test_an_original_waits_for_its_rewritten_copy(vault, monkeypatch):  # noqa: F811
    """The two deliveries share only the digest of the retained copy."""
    seed = await vault.store.get_document(vault.new)
    original, copy_ = "sha256:" + "a" * 64, "sha256:" + "b" * 64
    delivered = seed.model_copy(
        update={
            "id": "00000001_original",
            "source_content_hash": original,
            "stored_content_hash": copy_,
        }
    )
    downloaded = seed.model_copy(
        update={
            "id": "00000002_copy",
            "source_content_hash": copy_,
            "stored_content_hash": copy_,
        }
    )
    seam = Seam(monkeypatch, vault.store, "_exec_insert_document", after=True)
    async with seam.holding(vault.store.insert_document(delivered, refuse_duplicate=True)):
        second = asyncio.create_task(vault.store.insert_document(downloaded, refuse_duplicate=True))
        await blocked_on(vault.store, seam.backend_pid, second)
    refusal = await outcome(second)
    assert isinstance(refusal, ContentAlreadyHeld)
    assert refusal.existing_document_id == delivered.id
    assert refusal.matched_hash_field == "stored_content_hash"


async def test_two_deliveries_of_one_file_wait_though_their_copies_differ(vault, monkeypatch):  # noqa: F811
    """A store that rewrites what it keeps gives each delivery a copy of its own."""
    seed = await vault.store.get_document(vault.new)
    first, second = (
        seed.model_copy(
            update={
                "id": f"0000000{n}_delivery",
                "source_content_hash": "sha256:" + "a" * 64,
                "stored_content_hash": "sha256:" + str(n) * 64,
            }
        )
        for n in (1, 2)
    )
    seam = Seam(monkeypatch, vault.store, "_exec_insert_document", after=True)
    async with seam.holding(vault.store.insert_document(first, refuse_duplicate=True)):
        waiting = asyncio.create_task(vault.store.insert_document(second, refuse_duplicate=True))
        await blocked_on(vault.store, seam.backend_pid, waiting)
    refusal = await outcome(waiting)
    assert isinstance(refusal, ContentAlreadyHeld)
    assert refusal.existing_document_id == first.id
    assert refusal.matched_hash_field == "source_content_hash"


async def test_an_insert_that_rolls_back_lets_the_waiting_one_in(vault, monkeypatch):  # noqa: F811
    _seed_file(vault.root, "same.md", BODY)
    before = await _ids(vault)
    seam = Seam(monkeypatch, vault.store, "_exec_insert_document", after=True)
    held = vault.store._exec_insert_document
    failed = []

    async def then_fail(*args, **kwargs):
        first_call = not seam.reached.is_set()
        await held(*args, **kwargs)
        if first_call:
            failed.append(True)
            raise RuntimeError("connection lost")

    monkeypatch.setattr(vault.store, "_exec_insert_document", then_fail)
    async with seam.holding(vault.ingestion.ingest(_plain("same.md"))) as first:
        second = asyncio.create_task(vault.ingestion.ingest(_plain("same.md")))
        await blocked_on(vault.store, seam.backend_pid, second)
    assert isinstance(await outcome(first), RuntimeError) and failed == [True]
    async with asyncio.timeout(LIMIT):
        result = await outcome(second)
    assert result.is_new
    assert await _ids(vault) - before == {result.document.id}


async def test_different_content_does_not_wait(vault, monkeypatch):  # noqa: F811
    _seed_file(vault.root, "same.md", BODY)
    _seed_file(vault.root, "other.md", "# other\n\nOther bytes.")
    seam = Seam(monkeypatch, vault.store, "_exec_insert_document", after=True)
    async with seam.holding(vault.ingestion.ingest(_plain("same.md"))) as first:
        assert (await vault.ingestion.ingest(_plain("other.md"))).is_new
    assert (await outcome(first)).is_new


async def test_a_forced_ingest_is_never_refused_as_a_duplicate(vault, monkeypatch):  # noqa: F811
    _seed_file(vault.root, "same.md", BODY)
    seam = Seam(monkeypatch, vault.store, "insert_document")
    async with seam.holding(vault.ingestion.ingest(_force("same.md"))) as first:
        assert (await vault.ingestion.ingest(_plain("same.md"))).is_new
    assert (await outcome(first)).is_new


async def test_the_same_content_in_another_vault_does_not_wait(vault):  # noqa: F811
    """A vault is a schema, while a Postgres advisory key covers the whole database."""
    _seed_file(vault.root, "same.md", BODY)
    digest = "sha256:" + hashlib.sha256(BODY.encode()).hexdigest()
    async with vault.store._pool.connection() as other:
        (schema,) = await (await other.execute("SELECT current_schema()")).fetchone()
        async with other.transaction(force_rollback=True):
            await other.execute("CREATE SCHEMA other_vault")
            await other.execute(f'SET LOCAL search_path TO other_vault, "{schema}", public')
            held = (await vault.store.get_document(vault.new)).model_copy(
                update={"source_content_hash": digest, "stored_content_hash": digest}
            )
            await vault.store._refuse_held_content(other, held)
            async with asyncio.timeout(LIMIT):
                result = await vault.ingestion.ingest(_plain("same.md"))
    assert result.is_new
    assert result.document.source_content_hash == digest


async def test_documents_already_sharing_content_are_left_alone(vault):  # noqa: F811
    twin = (await vault.store.get_document(vault.new)).model_copy(update={"id": "00000000_twin"})
    await vault.store.insert_document(twin)
    before = await vault.store.get_document(twin.id)
    await vault.store.initialize()
    result = await vault.ingestion.ingest(_force(document_id=vault.new))
    assert not result.is_new and result.document.id == vault.new
    assert await vault.store.get_document(twin.id) == before


async def test_the_stub_refuses_content_it_holds(vault):  # noqa: F811
    stub = StubGraphStore()
    held = await vault.store.get_document(vault.new)
    await stub.insert_document(held)
    again = held.model_copy(update={"id": "00000000_again"})
    with pytest.raises(ContentAlreadyHeld) as refusal:
        await stub.insert_document(again, refuse_duplicate=True)
    assert refusal.value.existing_document_id == held.id
    assert refusal.value.matched_hash_field == "source_content_hash"
    assert await stub.get_document(again.id) is None
    await stub.insert_document(again)


# --- A refused ingest leaves no file behind ---------------------------------


def _retained(vault):  # noqa: F811
    imports = vault.root / "sources" / "imports"
    return sorted(p.name for p in imports.rglob("*") if p.is_file()) if imports.exists() else []


@pytest.mark.parametrize("forced", [False, True])
async def test_metadata_its_type_refuses_is_refused_before_the_file_is_kept(
    vault,  # noqa: F811
    tmp_path,
    forced,
):
    source = tmp_path / "outside.md"
    source.write_text("# outside\n\nNew bytes.")
    before = _retained(vault)
    refused = await outcome(
        vault.ingestion.ingest(
            _plain(
                str(source),
                force=forced,
                metadata={"doc_type": "record"},
                tier3_metadata={"unknown": "x"},
            )
        )
    )
    assert_refused(refused, "tier3_schema_violation", 400)
    assert _retained(vault) == before


async def test_a_stale_head_is_refused_before_the_file_is_kept(vault, tmp_path):  # noqa: F811
    source = tmp_path / "outside.md"
    source.write_text("# outside\n\nNew bytes.")
    before = _retained(vault)
    refused = await outcome(
        vault.ingestion.ingest(
            _plain(str(source), predecessor_id=vault.old, expected_head_version="stale")
        )
    )
    assert_refused(refused, "stale_chain_head", 409)
    assert _retained(vault) == before


async def test_typed_metadata_is_refused_ahead_of_a_stale_head(vault, tmp_path):  # noqa: F811
    """The answer is the one the later checks give when both are wrong."""
    source = tmp_path / "outside.md"
    source.write_text("# outside\n\nNew bytes.")
    refused = await outcome(
        vault.ingestion.ingest(
            _plain(
                str(source),
                predecessor_id=vault.old,
                expected_head_version="stale",
                metadata={"doc_type": "record"},
                tier3_metadata={"unknown": "x"},
            )
        )
    )
    assert_refused(refused, "tier3_schema_violation", 400)


async def test_an_accepted_file_is_kept(vault, tmp_path):  # noqa: F811
    source = tmp_path / "outside.md"
    source.write_text("# outside\n\nNew bytes.")
    result = await vault.ingestion.ingest(
        _plain(str(source), metadata={"doc_type": "record"}, tier3_metadata={"ref": "x"})
    )
    assert result.is_new
    assert _retained(vault) == ["outside.md"]


async def test_typed_metadata_is_refused_ahead_of_an_unreadable_source(vault, tmp_path):  # noqa: F811
    source = tmp_path / "outside.md"
    source.write_bytes(b"# outside\n\n\xff\xfe\xff")
    unreadable = await outcome(vault.ingestion.ingest(_plain(str(source))))
    assert_refused(unreadable, "source_unreadable", 400)
    refused = await outcome(
        vault.ingestion.ingest(
            _plain(str(source), metadata={"doc_type": "record"}, tier3_metadata={"unknown": "x"})
        )
    )
    assert_refused(refused, "tier3_schema_violation", 400)


@pytest.mark.parametrize("held_by", ["old.md", "new.md"])
async def test_a_stale_head_is_refused_ahead_of_a_content_refusal(vault, held_by):  # noqa: F811
    refused = await outcome(
        vault.ingestion.ingest(
            _plain(held_by, predecessor_id=vault.old, expected_head_version="stale")
        )
    )
    assert_refused(refused, "stale_chain_head", 409, predecessor_id=vault.old)


async def test_a_forced_reuse_reports_an_unreadable_source_ahead_of_a_stale_head(
    vault,  # noqa: F811
    monkeypatch,
):
    def unreadable(*args, **kwargs):
        raise SourceReadError("no text in it")

    monkeypatch.setattr(vault.ingestion._adapters[SourceType.MARKDOWN], "project", unreadable)
    refused = await outcome(
        vault.ingestion.ingest(_force(predecessor_id=vault.old, expected_head_version="stale"))
    )
    assert_refused(refused, "source_unreadable", 400)


# --- No committed document left unprocessed --------------------------------


def _failing(monkeypatch, target, name, when=lambda *args, **kwargs: True):
    original = getattr(target, name)

    async def failing(*args, **kwargs):
        if when(*args, **kwargs):
            raise RuntimeError("connection lost")
        return await original(*args, **kwargs)

    monkeypatch.setattr(target, name, failing)
    return lambda: monkeypatch.setattr(target, name, original)


def _index_warnings(item):
    """An item's warnings, without the deprecation notices any item can carry."""
    return [warning for warning in item.warnings or [] if "recompute_pipeline" in warning]


def _is_retention(document_id, attempt, dimensions, **kwargs):
    return "source_retention" in dimensions


@pytest.mark.parametrize("wait", [False, True])
async def test_successor_is_processed_when_the_predecessor_index_is_not_updated(
    vault,  # noqa: F811
    monkeypatch,
    wait,
):
    _seed_file(vault.root, "next.md", "# next\n\nA new version.")
    restore = _failing(monkeypatch, vault.content, "update_chunk_metadata")
    result = await vault.ingestion.ingest(
        _plain("next.md", predecessor_id=vault.old), wait_for_pipeline=wait
    )
    (warning,) = result.warnings
    assert vault.old in warning and "recompute_pipeline" in warning
    assert "connection lost" not in warning
    await _processed(vault.store, vault.ingestion, result.document.id)
    assert (await vault.store.get_document(vault.old)).lifecycle_status == "archived"
    # The named repair works.
    statuses = {c.lifecycle_status for c in await vault.content.get_all_chunks(vault.old)}
    assert statuses == {"active"}
    restore()
    await vault.ingestion.recompute_pipeline(vault.old)
    await _processed(vault.store, vault.ingestion, vault.old)
    statuses = {c.lifecycle_status for c in await vault.content.get_all_chunks(vault.old)}
    assert statuses == {"archived"}


@pytest.mark.parametrize("wait", [False, True])
@pytest.mark.parametrize("forced", [False, True])
async def test_document_is_processed_when_retention_is_not_recorded(
    vault,  # noqa: F811
    monkeypatch,
    wait,
    forced,
):
    _seed_file(vault.root, "novel.md", "# novel\n\nNovel.")
    _failing(monkeypatch, vault.content, "publish_processing", _is_retention)
    request = _force() if forced else _plain("novel.md")
    result = await vault.ingestion.ingest(request, wait_for_pipeline=wait)
    (warning,) = result.warnings
    assert result.document.id in warning and "source_retention" in warning
    assert "connection lost" not in warning
    await _processed(vault.store, vault.ingestion, result.document.id)


async def _labels(vault, document_id):  # noqa: F811
    labels = {c.lifecycle_status for c in await vault.content.get_all_chunks(document_id)}
    return labels | {vault.content._surfaces[document_id].lifecycle_status}


def _publication(monkeypatch, vault, *, move, answer):  # noqa: F811
    """Answer the source-retention record with ``answer``, after newer work if ``move``."""
    publish = vault.content.publish_processing
    reached = []

    async def stand_in(document_id, attempt, dimensions, **kwargs):
        if "source_retention" not in dimensions:
            return await publish(document_id, attempt, dimensions, **kwargs)
        reached.append(document_id)
        if move:
            await vault.store.update_document(
                document_id,
                {"pipeline_status": "indexing_in_progress"},
                processing_stage="indexing",
            )
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(vault.content, "publish_processing", stand_in)
    return reached


async def test_an_overtaken_ingest_queues_nothing(vault, monkeypatch):  # noqa: F811
    _seed_file(vault.root, "novel.md", "# novel\n\nNovel.")
    reached = _publication(monkeypatch, vault, move=True, answer=False)
    result = await vault.ingestion.ingest(_plain("novel.md"), wait_for_pipeline=False)
    assert (reached, result.warnings) == ([result.document.id], [])
    assert result.is_new and vault.ingestion._inflight == {}


@pytest.mark.parametrize("forced", [False, True])
async def test_an_overtaken_ingest_still_names_the_predecessor(vault, monkeypatch, forced):  # noqa: F811
    _seed_file(vault.root, "next.md", "# next\n\nA new version.")
    _failing(monkeypatch, vault.content, "update_chunk_metadata")
    reached = _publication(monkeypatch, vault, move=True, answer=False)
    request = (_force if forced else _plain)(
        "new.md" if forced else "next.md", predecessor_id=vault.old
    )
    result = await vault.ingestion.ingest(request, wait_for_pipeline=False)
    assert reached == [result.document.id] and vault.ingestion._inflight == {}
    (warning,) = result.warnings
    assert vault.old in warning


async def test_an_overtaken_ingest_does_not_warn_about_retention(vault, monkeypatch, caplog):  # noqa: F811
    _seed_file(vault.root, "novel.md", "# novel\n\nNovel.")
    _publication(monkeypatch, vault, move=True, answer=RuntimeError("connection lost"))
    result = await vault.ingestion.ingest(_plain("novel.md"), wait_for_pipeline=False)
    assert (result.warnings, vault.ingestion._inflight) == ([], {})
    assert "connection lost" in caplog.text


@pytest.mark.parametrize("kind", ["index", "retention"])
async def test_a_warning_names_the_document_and_not_the_error(vault, monkeypatch, caplog, kind):  # noqa: F811
    _seed_file(vault.root, "next.md", "# next\n\nA new version.")
    if kind == "index":
        _failing(monkeypatch, vault.content, "update_chunk_metadata")
    else:
        _failing(monkeypatch, vault.content, "publish_processing", _is_retention)
    result = await vault.ingestion.ingest(_plain("next.md", predecessor_id=vault.old))
    named, wanted = (
        (vault.old, ("recompute_pipeline", "reprocessing_decision"))
        if kind == "index"
        else (result.document.id, ("processing_coverage", "source_retention"))
    )
    (warning,) = result.warnings
    assert all(word in warning for word in (named, *wanted))
    assert "connection lost" not in warning
    [record] = [r for r in caplog.records if r.exc_info and named in r.getMessage()]
    assert "connection lost" in str(record.exc_info[1])


@pytest.mark.parametrize("reason", [None, "Bring its search index into line"])
async def test_recompute_brings_a_named_predecessor_into_line(vault, monkeypatch, reason):  # noqa: F811
    _seed_file(vault.root, "next.md", "# next\n\nA new version.")
    restore = _failing(monkeypatch, vault.content, "update_chunk_metadata")
    result = await vault.ingestion.ingest(_plain("next.md", predecessor_id=vault.old))
    restore()
    assert vault.old in result.warnings[0]
    assert await _labels(vault, vault.old) == {"active"}
    if reason is not None:
        adapter = vault.ingestion._adapters[SourceType.MARKDOWN]
        monkeypatch.setattr(adapter, "VERSION", "99.0.0", raising=False)
        refused = await outcome(vault.ingestion.recompute_pipeline(vault.old))
        assert_refused(refused, "processing_allowance_unavailable", 409)
    await vault.ingestion.recompute_pipeline(vault.old, reprocessing_decision=reason)
    await _processed(vault.store, vault.ingestion, vault.old)
    assert await _labels(vault, vault.old) == {"archived"}


async def test_forced_supersede_reports_the_predecessor_index(vault, monkeypatch):  # noqa: F811
    _failing(monkeypatch, vault.content, "update_chunk_metadata")
    result = await vault.ingestion.ingest(_force(predecessor_id=vault.old))
    (warning,) = result.warnings
    assert vault.old in warning and "recompute_pipeline" in warning
    await _processed(vault.store, vault.ingestion, vault.new)


async def test_forced_supersede_of_a_document_in_progress_adds_no_warning(vault):  # noqa: F811
    """Only a failed step is carried over, not what the lifecycle call says of the predecessor."""
    await vault.store.update_document(vault.old, {"pipeline_status": "projection_complete"})
    result = await vault.ingestion.ingest(_force(predecessor_id=vault.old))
    assert result.warnings == []
    assert (await vault.store.get_document(vault.old)).lifecycle_status == "archived"
    await _processed(vault.store, vault.ingestion, vault.new)


async def test_lifecycle_batch_continues_past_a_failed_index_update(vault, monkeypatch):  # noqa: F811
    _failing(
        monkeypatch,
        vault.content,
        "update_chunk_metadata",
        when=lambda document_id, metadata: document_id == vault.old,
    )
    response = await vault.lifecycle.bulk_set_lifecycle(
        BulkLifecycleRequest(
            items=[
                BulkLifecycleItem(document_id=vault.old, action="archive"),
                BulkLifecycleItem(document_id=vault.new, action="archive"),
            ]
        )
    )
    first, second = response.results
    assert (first.status, second.status) == ("success", "success")
    (warning,) = _index_warnings(first)
    assert vault.old in warning
    assert _index_warnings(second) == []
    assert (await vault.store.get_document(vault.old)).lifecycle_status == "archived"


@pytest.mark.parametrize(
    "write, change",
    [
        ("update_chunk_metadata", {"project": "Other"}),
        ("update_document_surface_text", {"title": "Renamed"}),
        ("get_heading_paths", {"title": "Renamed"}),
    ],
)
async def test_metadata_batch_continues_past_a_failed_index_update(
    vault,  # noqa: F811
    monkeypatch,
    write,
    change,
):
    _failing(
        monkeypatch, vault.content, write, when=lambda document_id, *args: document_id == vault.old
    )
    response = await vault.metadata.bulk_update_metadata(
        BulkMetadataRequest(
            items=[BulkMetadataItem(document_id=i, **change) for i in (vault.old, vault.new)]
        )
    )
    first, second = response.results
    assert (first.status, second.status) == ("success", "success")
    (warning,) = _index_warnings(first)
    assert vault.old in warning
    assert _index_warnings(second) == []
    stored = await vault.store.get_document(vault.old)
    assert all(getattr(stored, key) == value for key, value in change.items())


async def test_dry_run_and_success_carry_no_index_warning(vault):  # noqa: F811
    _seed_file(vault.root, "novel.md", "# novel\n\nNovel.")
    plain = await vault.ingestion.ingest(_plain("novel.md"))
    assert plain.warnings == []
    preview = await vault.lifecycle._set_lifecycle(
        vault.old, SetLifecycleRequest(action="archive", dry_run=True)
    )
    done = await vault.lifecycle._set_lifecycle(vault.old, SetLifecycleRequest(action="archive"))
    assert preview.warnings is None and done.warnings is None


def test_warnings_descriptions_say_what_they_can_hold():
    for model in (IngestResponse, SetLifecycleResponse, BulkMetadataItemResult):
        assert "search" in model.model_fields["warnings"].description
        assert "index" in model.model_fields["warnings"].description
    assert "coverage" in IngestResponse.model_fields["warnings"].description


def test_the_ingest_description_offers_a_repair_for_the_search_index_only():
    """Nothing writes a lost retention record again, so its clause must not promise a repair."""
    clauses = IngestResponse.model_fields["warnings"].description.split(";")
    (index,) = [clause for clause in clauses if "search-index" in clause]
    (coverage,) = [clause for clause in clauses if "coverage" in clause]
    assert "repair" in index
    assert "repair" not in coverage and "recompute" not in coverage

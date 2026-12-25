"""What holds at an ingest's commit: one document per content.

The first half overlaps ingests of the same bytes. The second half refuses a
request for what it alone rules out, before its file is kept.
"""

import asyncio
import hashlib

import pytest

from sage.adapters.interfaces import ContentAlreadyHeld
from sage.adapters.stubs import StubGraphStore
from sage.models.enums import SourceType
from sage.models.schemas import IngestRequest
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
from tests.sage.test_writer_reuse import _another_process, _force, vault  # noqa: F401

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

"""One stored file belongs to one document's bytes.

A document's record can name a file that is missing, or that was edited inside
the vault. The name still belongs to that document: nothing else is stored
there, no other record takes it, and no restore writes other bytes over it.
"""

import asyncio
import hashlib
import json

import httpx
import pytest

from sage import mcp_server
from sage.adapters.interfaces import SourcePathHeld, source_path_key
from sage.adapters.stubs import StubGraphStore
from sage.app import create_app
from sage.models.enums import SourceType
from sage.models.schemas import IngestRequest
from tests.helpers.pipeline_wait import await_pipeline_idle
from tests.helpers.writer_schedules import LIMIT, Seam, assert_refused, blocked_on, outcome
from tests.sage.test_maintenance_service import _maintenance_for
from tests.sage.test_mcp_profile_invariance import _write_office_file
from tests.sage.test_mcp_profile_invariance import mpi_vault as mpi_vault
from tests.sage.test_supersede_precondition_table_driven import _seed_file
from tests.sage.test_writer_reuse import vault  # noqa: F401

filesystem = pytest.mark.parametrize("vault_source_backend", ["filesystem"], indirect=True)
document_store = pytest.mark.parametrize("vault_source_backend", ["document_store"], indirect=True)


def digest(body):
    return "sha256:" + hashlib.sha256(body).hexdigest()


class Case:
    """A vault over one binding, driven the way a caller drives it."""

    def __init__(self, services, config, handle, inbox):
        self.store, self.ingestion = services.graph_store, services.ingestion_service
        self.handle, self.root, self.inbox = handle, inbox.parent / "sources", inbox
        self.maintenance = _maintenance_for(
            services.graph_store, config, content_store=services.content_store
        )

    def deliver(self, name, body):
        """A caller's own file. Its folder is named for the bytes, so names can repeat."""
        path = self.inbox / digest(body)[7:15] / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        return path

    async def ingest(self, name, body, **fields):
        return await self.ingest_file(self.deliver(name, body), **fields)

    async def ingest_file(self, path, source_type=SourceType.MARKDOWN, **fields):
        request = IngestRequest(source=str(path), source_type=source_type, **fields)
        return (await self.ingestion.ingest(request, wait_for_pipeline=True)).document

    def files(self):
        if self.handle.fake_client is not None:
            return dict(self.handle.fake_client.sources)
        return {
            p.relative_to(self.root).as_posix(): p.read_bytes()
            for p in self.root.rglob("*")
            if p.is_file()
        }

    def lose(self, doc):
        if self.handle.fake_client is not None:
            del self.handle.fake_client.sources[doc.source_path]
        else:
            (self.root / doc.source_path).unlink()

    def overwrite(self, path, body):
        self.handle.write_retained_bytes(self.root, path, body)

    async def share(self, doc, other):
        """Leave ``doc`` naming the file ``other`` names, as older vaults hold them."""
        return await self.store.update_document(
            doc.id, {"source_path": other.source_path}, advance_version=False
        )

    async def restore(self, path, **fields):
        return await self.maintenance.restore_vault_source_file(str(path), **fields)

    async def audit(self):
        report = await self.maintenance.verify_vault_source_files(check_hashes=True)
        return {e.document_id: e for e in report.entries}

    async def documents(self):
        return {d.id: d for d in await self.store.list_all_documents()}


@pytest.fixture
def case(mpi_vault, tmp_path):
    services, config, handle = mpi_vault
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    case = Case(services, config, handle, inbox)
    assert str(case.root) == str(config.vault.storage_root)
    return case


A, B, C = b"# A\n\nAlpha bytes.", b"# B\n\nBravo bytes.", b"# C\n\nCharlie bytes."


# --- Choosing a name --------------------------------------------------------


async def test_two_missing_copies_come_back_under_separate_names(case):
    a, b = await case.ingest("a.md", A), await case.ingest("b.md", B)
    case.lose(a)
    case.lose(b)
    moved = await case.ingest("b.md", A, force=True, document_id=a.id)
    assert moved.id == a.id
    assert moved.source_path != b.source_path
    assert (await case.restore(case.deliver("b.md", B))).status == "restored"
    files = case.files()
    assert (files[moved.source_path], files[b.source_path]) == (A, B)
    assert await case.audit() == {}


@pytest.mark.parametrize("supersedes", [False, True])
@pytest.mark.parametrize("name", ["x.md", "X.MD"])
async def test_a_missing_copys_name_is_not_given_away(case, supersedes, name):
    kept = await case.ingest("x.md", A)
    fields = {}
    if supersedes:
        fields["predecessor_id"] = (await case.ingest("old.md", C)).id
    case.lose(kept)
    new = await case.ingest(name, B, **fields)
    assert source_path_key(new.source_path) != source_path_key(kept.source_path)
    assert case.files()[new.source_path] == B
    assert (await case.restore(case.deliver("x.md", A))).status == "restored"
    assert await case.audit() == {}


async def test_the_successor_does_not_take_its_predecessors_missing_name(case):
    old = await case.ingest("x.md", A)
    case.lose(old)
    new = await case.ingest("x.md", B, predecessor_id=old.id)
    assert new.source_path != old.source_path
    assert (await case.restore(case.deliver("x.md", A))).status == "restored"
    assert await case.audit() == {}


async def test_a_name_recorded_in_another_spelling_is_still_held(case):
    kept = await case.ingest("x.md", A)
    await case.store.update_document(
        kept.id, {"source_path": "./imports//x.md"}, advance_version=False
    )
    case.lose(kept)
    new = await case.ingest("x.md", B)
    assert source_path_key(new.source_path) != source_path_key("imports/x.md")


async def test_the_hashed_name_is_held_too(case):
    """The first name is taken by a file, and the next one by a record alone."""
    first, second = await case.ingest("x.md", A), await case.ingest("x.md", B)
    hashed = f"imports/x_{digest(C)[7:15]}.md"
    await case.store.update_document(second.id, {"source_path": hashed}, advance_version=False)
    new = await case.ingest("x.md", C)
    assert new.source_path not in (first.source_path, hashed)
    assert case.files()[new.source_path] == C
    assert hashed not in case.files()


async def test_a_missing_copy_returns_to_its_own_name(case):
    doc = await case.ingest("x.md", A)
    case.lose(doc)
    again = await case.ingest("x.md", A, force=True)
    assert (again.id, again.source_path) == (doc.id, doc.source_path)
    assert case.files() == {doc.source_path: A}


async def test_a_disambiguated_copy_returns_to_its_own_name(case):
    """The plain name is free again, and taking it would need the caller's word."""
    plain, doc = await case.ingest("x.md", A), await case.ingest("x.md", B)
    await case.store.update_document(plain.id, {"source_path": "imports/y.md"})
    case.lose(plain)
    case.lose(doc)
    again = await case.ingest("x.md", B, force=True)
    assert (again.id, again.source_path) == (doc.id, doc.source_path)
    assert case.files() == {doc.source_path: B}


async def test_an_identical_file_is_shared(case):
    doc = await case.ingest("x.md", A)
    twin = await case.ingest("y.md", B)
    await case.store.update_document(
        twin.id, {"source_content_hash": digest(A), "stored_content_hash": digest(A)}
    )
    case.lose(twin)
    shared = await case.ingest("x.md", A, force=True, document_id=twin.id)
    assert shared.source_path == doc.source_path
    assert case.files() == {doc.source_path: A}


async def test_a_name_held_with_the_same_bytes_is_not_filled_for_another(case):
    """A store that rewrites its copy would leave the other record's digest wrong."""
    doc, twin = await case.ingest("x.md", A), await case.ingest("y.md", B)
    await case.store.update_document(
        twin.id, {"source_content_hash": digest(A), "stored_content_hash": digest(A)}
    )
    case.lose(doc)
    case.lose(twin)
    moved = await case.ingest("x.md", A, force=True, document_id=twin.id)
    assert moved.source_path != doc.source_path
    assert doc.source_path not in case.files()


async def test_an_unpinned_reingest_that_would_move_stores_nothing(case):
    a, b = await case.ingest("a.md", A), await case.ingest("b.md", B)
    case.lose(a)
    case.lose(b)
    before = await case.documents()
    refused = await outcome(case.ingest("b.md", A, force=True))
    assert_refused(refused, "force_reingest_path_mismatch", 409, existing_source_path=a.source_path)
    assert source_path_key(refused.detail["new_source_path"]) != source_path_key(b.source_path)
    assert case.files() == {}
    assert await case.documents() == before


@pytest.mark.parametrize("supersedes", [False, True])
async def test_a_duplicate_whose_copy_is_missing_stores_nothing(case, supersedes):
    doc = await case.ingest("x.md", A)
    case.lose(doc)
    fields = {"predecessor_id": doc.id} if supersedes else {}
    refused = await outcome(case.ingest("z.md", A, **fields))
    if supersedes:
        assert_refused(refused, "identical_content_supersede", 409)
    else:
        assert_refused(refused, "duplicate_content", 409, existing_document_id=doc.id)
    assert case.files() == {}


# --- A file edited inside the vault -----------------------------------------


@filesystem
@pytest.mark.parametrize("supersedes", [False, True])
@pytest.mark.parametrize("absolute", [False, True])
async def test_a_file_edited_in_the_vault_is_copied_before_it_is_ingested(
    case, supersedes, absolute
):
    (case.root / "notes").mkdir()
    (case.root / "notes/x.md").write_bytes(A)
    old = await case.ingest_file("notes/x.md")
    assert old.source_path == "notes/x.md"
    (case.root / "notes/x.md").write_bytes(B)
    fields = {"predecessor_id": old.id} if supersedes else {}
    new = await case.ingest_file(case.root / "notes/x.md" if absolute else "notes/x.md", **fields)
    assert new.source_path == "imports/x.md"
    assert case.files() == {"notes/x.md": B, "imports/x.md": B}
    entry = (await case.audit())[old.id]
    assert (entry.integrity_status, entry.path_shared_with) == ("hash_mismatch", [])
    assert (await case.restore(case.deliver("x.md", A))).status == "restored"
    assert case.files() == {"notes/x.md": A, "imports/x.md": B}
    assert await case.audit() == {}


@filesystem
async def test_a_file_in_the_vault_that_no_record_names_stays_where_it_is(case):
    (case.root / "x.md").write_bytes(A)
    assert (await case.ingest_file("x.md")).source_path == "x.md"
    assert case.files() == {"x.md": A}


@filesystem
async def test_an_unforced_duplicate_edited_into_another_records_file_is_not_copied(case):
    (case.root / "x.md").write_bytes(A)
    held, doc = await case.ingest_file("x.md"), await case.ingest("b.md", B)
    (case.root / "x.md").write_bytes(B)
    refused = await outcome(case.ingest_file("x.md"))
    assert_refused(refused, "duplicate_content", 409, existing_document_id=doc.id)
    assert case.files() == {held.source_path: B, doc.source_path: B}


@document_store
async def test_a_stored_file_another_record_names_is_not_projected_in_place(case):
    """Nothing was delivered, so there are no bytes to store under another name."""
    held = await case.ingest("x.md", A)
    await case.store.update_document(
        held.id, {"source_path": "imports/X.md"}, advance_version=False
    )
    case.overwrite("imports/x.md", B)
    before = await case.documents()
    refused = await outcome(case.ingest_file("imports/x.md"))
    assert_refused(
        refused, "source_path_shared", 409, source_path="imports/x.md", other_document_ids=[held.id]
    )
    assert await case.documents() == before


# --- When the record is written ---------------------------------------------


def _plain(source, **fields):
    return IngestRequest(source=source, source_type=SourceType.MARKDOWN, **fields)


@pytest.mark.parametrize("second", ["insert", "supersede"])
async def test_two_ingests_of_a_file_edited_between_them(vault, monkeypatch, second):  # noqa: F811
    """Both chose the file before either was recorded; the edit made their bytes differ."""
    _seed_file(vault.root, "same.md", "# one\n\nFirst bytes.")
    fields = {"predecessor_id": vault.old} if second == "supersede" else {}
    write = "insert_with_supersede_atomic" if fields else "insert_document"
    seam = Seam(monkeypatch, vault.store, write)
    async with seam.holding(vault.ingestion.ingest(_plain("same.md", **fields))) as held:
        _seed_file(vault.root, "same.md", "# two\n\nSecond bytes.")
        winner = (await vault.ingestion.ingest(_plain("same.md"))).document
    before = await vault.store.get_document(vault.old)
    assert_refused(
        await outcome(held),
        "source_path_shared",
        409,
        source_path=winner.source_path,
        other_document_ids=[winner.id],
    )
    assert before.lifecycle_status == "active"


async def test_a_document_moved_to_a_file_edited_meanwhile(vault, monkeypatch):  # noqa: F811
    """The caller confirms the move, and another document takes the file first."""
    body = (vault.root / "sources/new.md").read_text()
    _seed_file(vault.root, "same.md", body)
    before = await vault.store.get_document(vault.new)
    seam = Seam(
        monkeypatch,
        vault.store,
        "update_document",
        when=lambda *_args, **fields: fields.get("processing_stage") == "indexing",
    )
    moving = _plain("same.md", force=True, document_id=vault.new)
    async with seam.holding(vault.ingestion.ingest(moving)) as held:
        _seed_file(vault.root, "same.md", "# two\n\nSecond bytes.")
        winner = (await vault.ingestion.ingest(_plain("same.md"))).document
    assert_refused(
        await outcome(held),
        "source_path_shared",
        409,
        source_path=winner.source_path,
        other_document_ids=[winner.id],
    )
    assert await vault.store.get_document(vault.new) == before
    _seed_file(vault.root, "again.md", body)
    again = _plain("again.md", force=True, document_id=vault.new)
    assert (await vault.ingestion.ingest(again)).document.source_path == "again.md"


def _row(seed, number, path, body):
    return seed.model_copy(
        update={
            "id": f"0000000{number}_row",
            "source_path": path,
            "source_content_hash": digest(body),
            "stored_content_hash": digest(body),
        }
    )


@pytest.mark.parametrize("write", ["insert", "supersede", "update"])
async def test_a_second_write_waits_for_the_path_and_is_refused(vault, monkeypatch, write):  # noqa: F811
    seed = await vault.store.get_document(vault.new)
    first, second = _row(seed, 1, "imports/n.md", A), _row(seed, 2, "imports/N.md", B)
    if write == "update":
        await vault.store.insert_document(_row(seed, 2, "imports/other.md", B))
    old = await vault.store.get_document(vault.old)
    before = {d.id: d for d in await vault.store.list_all_documents()}

    def writing():
        if write == "insert":
            return vault.store.insert_document(second, refuse_shared_path=True)
        if write == "update":
            return vault.store.update_document(
                second.id, {"source_path": second.source_path}, refuse_shared_path=True
            )
        transition = vault.ingestion._lifecycle_service.prepare_supersede(old, second.id)
        return vault.store.insert_with_supersede_atomic(
            second,
            old.id,
            transition.predecessor_updates,
            transition.edge,
            refuse_shared_path=True,
        )

    seam = Seam(monkeypatch, vault.store, "_exec_insert_document", after=True)
    async with seam.holding(vault.store.insert_document(first, refuse_shared_path=True)):
        waiting = asyncio.create_task(writing())
        await blocked_on(vault.store, seam.backend_pid, waiting)
    refusal = await outcome(waiting)
    assert isinstance(refusal, SourcePathHeld), refusal
    assert (refusal.source_path, refusal.document_ids) == (second.source_path, [first.id])
    after = {d.id: d for d in await vault.store.list_all_documents()}
    assert after.pop(first.id).source_path == first.source_path
    assert after == before


async def test_writes_to_different_paths_do_not_wait(vault, monkeypatch):  # noqa: F811
    seed = await vault.store.get_document(vault.new)
    first, second = _row(seed, 1, "imports/n.md", A), _row(seed, 2, "imports/m.md", B)
    seam = Seam(monkeypatch, vault.store, "_exec_insert_document", after=True)
    async with seam.holding(vault.store.insert_document(first, refuse_shared_path=True)):
        async with asyncio.timeout(LIMIT):
            await vault.store.insert_document(second, refuse_shared_path=True)
    assert await vault.store.get_document(second.id)


@pytest.mark.parametrize("backend", ["postgres", "stub"])
async def test_both_stores_answer_alike(vault, backend):  # noqa: F811
    seed = await vault.store.get_document(vault.new)
    store = vault.store if backend == "postgres" else StubGraphStore()
    spellings = ["d/n.md", "D/N.md", "./d//n.md", "d/caf\u00e9.md", "D/CAFE\u0301.md", "d/other.md"]
    for number, path in enumerate(spellings, 1):
        await store.insert_document(_row(seed, number, path, A))
    found = await store.find_source_path_holders(["d/N.md", "d/caf\u00e9.md", "d/none.md"])
    assert {key: [h.document_id for h in rows] for key, rows in found.items()} == {
        source_path_key("d/n.md"): ["00000001_row", "00000002_row", "00000003_row"],
        source_path_key("d/caf\u00e9.md"): ["00000004_row", "00000005_row"],
    }
    assert await store.find_source_path_holders([]) == {}
    row = found[source_path_key("d/n.md")][0]
    assert (row.source_content_hash, row.stored_content_hash) == (digest(A), digest(A))
    refused = _row(seed, 8, "d/N.md", B)
    with pytest.raises(SourcePathHeld) as held:
        await store.insert_document(refused, refuse_shared_path=True)
    assert held.value.document_ids == ["00000001_row", "00000002_row", "00000003_row"]
    assert await store.get_document(refused.id) is None
    await store.insert_document(_row(seed, 9, "d/N.md", A), refuse_shared_path=True)
    with pytest.raises(SourcePathHeld):
        await store.update_document(
            "00000006_row",
            {"source_path": "d/n.md", "source_content_hash": digest(B)},
            refuse_shared_path=True,
        )
    assert (await store.get_document("00000006_row")).source_path == "d/other.md"


# --- Restoring --------------------------------------------------------------


@pytest.mark.parametrize("content", ["the other's", "neither's", "none"])
async def test_a_restore_does_not_overwrite_another_documents_file(case, content):
    a, b = await case.ingest("a.md", A), await case.ingest("b.md", B)
    await case.share(a, b)
    if content == "neither's":
        case.overwrite(b.source_path, C)
    elif content == "none":
        case.lose(b)
    files, before = case.files(), await case.documents()
    refused = await outcome(case.restore(case.deliver("a.md", A)))
    assert_refused(
        refused, "source_path_shared", 409, source_path=b.source_path, other_document_ids=[b.id]
    )
    assert b.id in refused.message and "document_id" in refused.message
    assert (case.files(), await case.documents()) == (files, before)


async def test_a_shared_file_that_holds_the_documents_bytes_is_left_alone(case):
    a, b = await case.ingest("a.md", A), await case.ingest("b.md", B)
    await case.share(a, b)
    files = case.files()
    assert (await case.restore(case.deliver("b.md", B))).status == "already_intact"
    assert case.files() == files


@document_store
async def test_documents_with_the_same_bytes_are_restored_together(case, tmp_path):
    """The store rewrites its copy, so every record naming it needs the new digest."""
    path = _write_office_file(tmp_path, "s.docx", "Shared")
    first = await case.ingest_file(path, SourceType.DOCX)
    twin = first.model_copy(update={"id": "00000001_twin"})
    await case.store.insert_document(twin)
    stored = first.stored_content_hash
    case.overwrite(first.source_path, b"something else wrote here")
    assert set(await case.audit()) == {first.id, twin.id}
    report = await case.restore(path, document_id=first.id)
    assert (report.status, report.record_refreshed) == ("restored", True)
    assert report.stored_content_hash != stored
    documents = await case.documents()
    assert {d.stored_content_hash for d in documents.values()} == {report.stored_content_hash}
    assert await case.audit() == {}
    for doc_id in (first.id, twin.id):
        entry = await case.store.retained_package(doc_id)
        assert entry and entry["stored_hash"] == report.stored_content_hash


@document_store
async def test_a_shared_restore_cut_short_is_finished_by_the_next_one(case, tmp_path, monkeypatch):
    """The audit still reports the record that was not reached, and restoring it ends that."""
    path = _write_office_file(tmp_path, "s.docx", "Shared")
    first = await case.ingest_file(path, SourceType.DOCX)
    twin = first.model_copy(update={"id": "00000001_twin"})
    await case.store.insert_document(twin)
    case.overwrite(first.source_path, b"something else wrote here")
    update = case.store.update_document

    async def failing(doc_id, updates, **fields):
        if doc_id == twin.id and "stored_content_hash" in updates:
            raise RuntimeError("the store went away")
        return await update(doc_id, updates, **fields)

    with monkeypatch.context() as patched:
        patched.setattr(case.store, "update_document", failing)
        assert "went away" in str(await outcome(case.restore(path, document_id=first.id)))
    assert set(await case.audit()) == {twin.id}
    assert (await case.restore(path, document_id=twin.id)).status == "restored"
    assert await case.audit() == {}


@document_store
async def test_a_shared_file_found_intact_keeps_every_office_fingerprint(case, tmp_path):
    path = _write_office_file(tmp_path, "s.docx", "Shared")
    first = await case.ingest_file(path, SourceType.DOCX)
    twin = first.model_copy(update={"id": "00000001_twin"})
    await case.store.insert_document(twin)
    kept = await case.store.retained_package(first.id)
    await case.store.record_retained_package(twin.id, kept)
    assert (await case.restore(path, document_id=first.id)).status == "already_intact"
    assert kept
    assert await case.store.retained_package(first.id) == kept
    assert await case.store.retained_package(twin.id) == kept


@document_store
async def test_a_reingest_refused_for_moving_keeps_the_office_fingerprint(case, tmp_path):
    original = _write_office_file(tmp_path, "a.docx", "A")
    doc = await case.ingest_file(original, SourceType.DOCX)
    case.lose(doc)
    kept = await case.store.retained_package(doc.id)
    renamed = original.rename(original.with_name("renamed.docx"))
    refused = await outcome(case.ingest_file(renamed, SourceType.DOCX, force=True))
    assert_refused(refused, "force_reingest_path_mismatch", 409, existing_document_id=doc.id)
    assert kept
    assert await case.store.retained_package(doc.id) == kept


@document_store
async def test_a_refused_restore_keeps_the_office_fingerprint(case, tmp_path):
    original = _write_office_file(tmp_path, "a.docx", "A")
    a = await case.ingest_file(original, SourceType.DOCX)
    b = await case.ingest_file(_write_office_file(tmp_path, "b.docx", "B"), SourceType.DOCX)
    await case.share(a, b)
    kept = await case.store.retained_package(a.id)
    assert kept
    refused = await outcome(case.restore(original))
    assert_refused(refused, "source_path_shared", 409, other_document_ids=[b.id])
    assert await case.store.retained_package(a.id) == kept


# --- Finding a shared pair, and separating it -------------------------------


@pytest.mark.parametrize("holds", ["the other's", "neither's", "none"])
async def test_a_shared_pair_is_reported_and_can_be_separated(case, holds):
    a, b = await case.ingest("a.md", A), await case.ingest("b.md", B)
    case.lose(a)
    await case.share(a, b)
    if holds == "neither's":
        case.overwrite(b.source_path, C)
    elif holds == "none":
        case.lose(b)
    entries = await case.audit()
    assert entries[a.id].path_shared_with == [b.id]
    if holds == "the other's":
        assert set(entries) == {a.id}
    else:
        assert entries[b.id].path_shared_with == [a.id]
    moved = await case.ingest("a.md", A, force=True, document_id=a.id)
    assert (moved.id, moved.source_path != b.source_path) == (a.id, True)
    if b.id in await case.audit():
        assert (await case.audit())[b.id].path_shared_with == []
        await case.restore(case.deliver("b.md", B))
    assert await case.audit() == {}
    files = case.files()
    assert (files[moved.source_path], files[b.source_path]) == (A, B)


async def test_a_repair_under_the_shared_files_own_name(case):
    a, b = await case.ingest("a.md", A), await case.ingest("b.md", B)
    case.lose(a)
    await case.share(a, b)
    moved = await case.ingest("b.md", A, force=True, document_id=a.id)
    assert moved.source_path != b.source_path
    assert case.files() == {b.source_path: B, moved.source_path: A}


@pytest.mark.parametrize("named", ["by a file of the caller's", "by its stored path"])
async def test_an_unpinned_reingest_of_a_document_that_shares_its_file_says_so(case, named):
    """Even the one whose bytes the file holds: only a file of its own separates them."""
    a, b = await case.ingest("a.md", A), await case.ingest("b.md", B)
    case.lose(a)
    await case.share(a, b)
    files, before = case.files(), await case.documents()
    source = b.source_path if named == "by its stored path" else case.deliver("b.md", B)
    # A store that keeps no local file cannot tell whose bytes the stored one holds.
    unsaid = named == "by its stored path" and case.handle.fake_client is not None
    refused = await outcome(case.ingest_file(source, force=True))
    assert_refused(
        refused,
        "source_path_shared",
        409,
        source_path=b.source_path,
        other_document_ids=sorted([a.id, b.id]) if unsaid else [a.id],
    )
    remedy = "the document_id of one of them" if unsaid else f"document_id='{b.id}'"
    assert remedy in refused.message
    assert (case.files(), await case.documents()) == (files, before)
    moved = await case.ingest("b.md", B, force=True, document_id=b.id)
    assert (moved.id, moved.source_path != a.source_path) == (b.id, True)


@document_store
@pytest.mark.parametrize("pinned", [0, 1])
async def test_a_shared_stored_file_is_not_reread_for_either_document(case, pinned):
    """The file holds one document's bytes, and either could be given that text."""
    pair = [await case.ingest("a.md", A), await case.ingest("b.md", B)]
    case.lose(pair[0])
    await case.share(*pair)
    files, before = case.files(), await case.documents()
    refused = await outcome(
        case.ingest_file(pair[1].source_path, force=True, document_id=pair[pinned].id)
    )
    assert_refused(refused, "source_path_shared", 409, other_document_ids=[pair[1 - pinned].id])
    assert f"document_id='{pair[pinned].id}'" in refused.message
    assert (case.files(), await case.documents()) == (files, before)


@document_store
async def test_a_stored_file_only_same_bytes_share_is_reread(case):
    doc = await case.ingest("a.md", A)
    await case.store.insert_document(doc.model_copy(update={"id": "00000001_twin"}))
    again = await case.ingest_file(doc.source_path, force=True, document_id=doc.id)
    assert (again.id, again.source_path) == (doc.id, doc.source_path)


async def test_an_archived_document_is_separated_and_stays_archived(case):
    old = await case.ingest("x.md", A)
    new = await case.ingest("x.md", B, predecessor_id=old.id)
    case.lose(old)
    archived = await case.share(old, new)
    assert archived.lifecycle_status == "archived"
    assert (await case.audit())[old.id].path_shared_with == [new.id]
    moved = await case.ingest("x.md", A, force=True, document_id=old.id)
    assert (moved.id, moved.lifecycle_status) == (old.id, "archived")
    assert case.files() == {new.source_path: B, moved.source_path: A}
    assert await case.audit() == {}


async def test_documents_with_the_same_bytes_are_not_reported_as_sharing(case):
    doc = await case.ingest("x.md", A)
    await case.store.insert_document(doc.model_copy(update={"id": "00000001_twin"}))
    case.lose(doc)
    entries = await case.audit()
    assert set(entries) == {doc.id, "00000001_twin"}
    assert all(entry.path_shared_with == [] for entry in entries.values())


async def test_a_scoped_audit_names_a_partner_outside_its_scope(case):
    a, b = await case.ingest("a.md", A), await case.ingest("b.md", B)
    await case.share(a, b)
    report = await case.maintenance.verify_vault_source_files(True, document_ids=[a.id])
    assert [(e.document_id, e.path_shared_with) for e in report.entries] == [(a.id, [b.id])]


@pytest.mark.parametrize("surface", ["mcp", "rest"])
async def test_a_caller_can_find_and_separate_a_shared_pair(mpi_vault, tmp_path, case, surface):
    services, config, _handle = mpi_vault
    vault_id = config.vault.id
    app = create_app(config=config)
    services.maintenance_service = case.maintenance
    app.state.vault_registry = {vault_id: services}
    paths = {
        "ingest_document": "documents",
        "verify_vault_source_files": "maintenance/verify-source-files",
        "restore_vault_source_file": "maintenance/restore-source-file",
    }

    async def call(tool, **arguments):
        if surface == "mcp":
            result = await getattr(mcp_server, tool)(vault_id=vault_id, **arguments)
            return json.loads(result) if isinstance(result, str) else result
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            url = f"/sage_vaults/{vault_id}/{paths[tool]}"
            return (await client.post(url, json=arguments)).json()

    a, b = await case.ingest("a.md", A), await case.ingest("b.md", B)
    case.lose(a)
    await case.share(a, b)
    [entry] = (await call("verify_vault_source_files", check_hashes=True))["entries"]
    assert (entry["document_id"], entry["path_shared_with"]) == (a.id, [b.id])
    original = str(case.deliver("a.md", A))
    refused = await call("restore_vault_source_file", source=original)
    assert refused.get("code", refused.get("error")) == "source_path_shared"
    assert refused["detail"] == {"source_path": b.source_path, "other_document_ids": [b.id]}
    arguments = {"source": original, "source_type": "markdown", "force": True}
    moved = await call("ingest_document", **arguments, document_id=a.id)
    assert moved.get("document", moved)["id"] == a.id
    await await_pipeline_idle(case.store, a.id, service=case.ingestion)
    assert (await call("verify_vault_source_files", check_hashes=True))["entries"] == []

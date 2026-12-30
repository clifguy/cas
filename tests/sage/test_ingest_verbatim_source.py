"""A source the store keeps byte for byte is projected without being read back.

The document store hands some formats back rewritten, so an ingest normally
projects the copy it retained. For a format the binding declares verbatim, the
delivered bytes are projected instead, once the store's copy is confirmed.
"""

import asyncio
import hashlib
import io
import os
import shutil
from pathlib import Path

import docx
import openpyxl
import pptx
import pytest

from sage.api.errors import VaultSourceStoreUnavailableError
from sage.config import StackDocumentStoreConfig
from sage.models.enums import SourceType
from sage.models.schemas import IngestRequest
from sage.services import ingestion
from sage.source_adapters.docx_adapter import DocxAdapter
from sage.source_adapters.pptx_adapter import PptxAdapter
from sage.source_adapters.xlsx_adapter import XlsxAdapter
from sage.vault_source_binding import (
    DocumentStoreVaultSourceStore,
    FilesystemVaultSourceStore,
    SourceChangedError,
)
from sage.vault_source_document_store import SourceStoreRefusalError
from tests.helpers.fake_graph_client import FakeGraphClient
from tests.helpers.vault_source_selection import select_vault_source_binding

TEXT = "# Heading\n\nFirst paragraph.\n\n## Part\n\nSecond paragraph.\n"


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _source(root: Path, name: str, data: str | bytes = TEXT, folder: str = "in") -> Path:
    path = root / folder / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(data.encode() if isinstance(data, str) else data)
    return path


@pytest.fixture
def minimal_vault_config_dict(minimal_vault_config_dict):
    """The shared vault, with a type that accepts metadata read from a filename."""
    [note] = [
        t for t in minimal_vault_config_dict["document_types"]["doc_types"] if t["value"] == "note"
    ]
    note["metadata_schema"] = {"type": "object", "properties": {"adr_id": {"type": "string"}}}
    return minimal_vault_config_dict


@pytest.fixture
def fake(monkeypatch):
    return select_vault_source_binding(monkeypatch, "document_store")


@pytest.fixture
def staging(monkeypatch, tmp_path):
    """Where the service stages files, so a test can see what is left there."""
    root = tmp_path / "staging"
    root.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(root))
    return root


def _office(suffix: str) -> bytes:
    built = {"docx": docx.Document, "pptx": pptx.Presentation, "xlsx": openpyxl.Workbook}[suffix]()
    if suffix == "docx":
        built.add_paragraph("Body.")
    elif suffix == "xlsx":
        built.active["A1"] = "cell"
    else:
        built.slides.add_slide(built.slide_layouts[0]).shapes.title.text = "Slide"
    out = io.BytesIO()
    built.save(out)
    return out.getvalue()


# -- what the binding declares ------------------------------------------------


@pytest.mark.parametrize(
    ("name", "verbatim"),
    [
        ("imports/a.md", True),
        ("imports/a.MarkDown", True),
        ("imports/a.docx", False),
        ("imports/a.dotx", False),
        ("imports/a.pptx", False),
        ("imports/a.xlsx", False),
        ("imports/a.pdf", False),
        ("imports/a.csv", False),
        ("imports/a.md.docx", False),
        ("imports/md", False),
    ],
)
def test_the_document_store_declares_only_markdown_verbatim(name, verbatim):
    store = DocumentStoreVaultSourceStore(StackDocumentStoreConfig(), client=FakeGraphClient())
    assert store.keeps_verbatim(name) is verbatim
    assert FilesystemVaultSourceStore(Path("/unused")).keeps_verbatim(name) is True


# -- what a retention confirms ------------------------------------------------


def _retain(fake, source, delivered=None):
    store = DocumentStoreVaultSourceStore(StackDocumentStoreConfig(), client=fake)
    return store.retain_source("v", Path("/unused"), source, delivered)


def test_a_matching_store_hash_confirms_the_copy_unread(tmp_path):
    fake = FakeGraphClient()
    assert _retain(fake, _source(tmp_path, "a.md")) == "imports/a.md"
    assert (fake.source_reads, fake.source_hashes, fake.source_stats) == (0, 0, 1)


@pytest.mark.parametrize("reports", [True, False])
@pytest.mark.parametrize("alter", [lambda d: d[:-3], lambda d: b"X" + d[1:], lambda d: b""])
def test_a_copy_that_differs_is_refused_whether_or_not_the_store_hashes(tmp_path, alter, reports):
    fake = FakeGraphClient()
    fake.alter_upload, fake.reports_upload_hash = alter, reports
    with pytest.raises(SourceStoreRefusalError) as refused:
        _retain(fake, _source(tmp_path, "a.md"))
    assert refused.value.retryable is True
    assert fake.source_hashes == (0 if reports else 1)


def test_a_store_that_reports_no_hash_is_asked_for_the_content_hash(tmp_path):
    fake = FakeGraphClient()
    fake.reports_upload_hash = False
    assert _retain(fake, _source(tmp_path, "a.md")) == "imports/a.md"
    assert (fake.source_reads, fake.source_hashes) == (0, 1)


def test_a_source_that_no_longer_has_the_delivered_hash_is_not_kept(tmp_path):
    fake = FakeGraphClient()
    source = _source(tmp_path, "a.md")
    with pytest.raises(SourceChangedError):
        _retain(fake, source, _sha(b"what was delivered"))
    assert (fake.sources, fake.source_uploads) == ({}, 0)


def test_a_format_the_store_may_rewrite_is_not_held_to_what_was_sent(tmp_path):
    fake = FakeGraphClient()
    fake.alter_upload = lambda data: data + b"stamp"
    assert _retain(fake, _source(tmp_path, "a.csv", "a,b\n")) == "imports/a.csv"
    assert fake.source_hashes == 0


# -- what an ingest does with it ----------------------------------------------


async def test_a_fresh_markdown_ingest_never_reads_its_copy(
    ingestion_service, tmp_vault_dir, fake, staging
):
    result = await ingestion_service.ingest(
        IngestRequest(source=str(_source(tmp_vault_dir, "fresh.md")))
    )
    assert (fake.source_uploads, fake.source_reads, fake.source_hashes) == (1, 0, 0)
    assert fake.source_stats == 1  # The name was free; nothing is asked after the upload.
    doc = result.document
    assert fake.sources == {doc.source_path: TEXT.encode()}
    assert doc.source_content_hash == doc.stored_content_hash == _sha(TEXT.encode())
    assert list(staging.iterdir()) == []


@pytest.mark.parametrize(
    ("suffix", "adapter"), [("docx", DocxAdapter), ("pptx", PptxAdapter), ("xlsx", XlsxAdapter)]
)
async def test_an_office_ingest_still_reads_its_copy_back(
    ingestion_service, tmp_vault_dir, fake, suffix, adapter
):
    ingestion_service._adapters[SourceType(suffix)] = adapter()
    data = _office(suffix)
    result = await ingestion_service.ingest(
        IngestRequest(source=str(_source(tmp_vault_dir, f"a.{suffix}", data)))
    )
    doc = result.document
    assert fake.source_reads == 1
    assert doc.source_content_hash == _sha(data)
    assert doc.stored_content_hash == _sha(fake.sources[doc.source_path]) != _sha(data)


@pytest.mark.parametrize("reports", [True, False])
async def test_a_damaged_upload_is_refused_and_leaves_nothing(
    ingestion_service, tmp_vault_dir, fake, graph_store, staging, monkeypatch, reports
):
    recycle, removed = fake.recycle_source, []
    monkeypatch.setattr(fake, "recycle_source", lambda *a: (removed.append(a[1:]), recycle(*a)))
    fake.alter_upload, fake.reports_upload_hash = (lambda d: d[:-3]), reports
    source = _source(tmp_vault_dir, "bad.md")
    with pytest.raises(VaultSourceStoreUnavailableError) as refused:
        await ingestion_service.ingest(IngestRequest(source=str(source)))
    assert refused.value.detail["source_path"] == str(source)
    assert fake.source_uploads == 1
    assert fake.sources == {}
    assert removed == [("imports/bad.md", "1")]  # Not handed on to be removed again.
    assert (
        await graph_store.find_documents_by_hashes(
            [_sha(TEXT.encode())], prefer_lifecycle_statuses=[]
        )
        == {}
    )
    assert list(staging.iterdir()) == []


async def test_a_copy_that_cannot_be_confirmed_is_removed(
    ingestion_service, tmp_vault_dir, fake, staging
):
    fake.reports_upload_hash = False
    fake.refuse_hash = SourceStoreRefusalError(
        "busy", operation="hash source", target="v", retryable=True
    )
    source = _source(tmp_vault_dir, "unsure.md")
    with pytest.raises(VaultSourceStoreUnavailableError):
        await ingestion_service.ingest(IngestRequest(source=str(source)))
    assert (fake.source_uploads, fake.sources) == (1, {})
    fake.refuse_hash = None
    doc = (await ingestion_service.ingest(IngestRequest(source=str(source)))).document
    assert fake.sources == {doc.source_path: TEXT.encode()}
    assert list(staging.iterdir()) == []


@pytest.mark.parametrize("reports", [True, False])
@pytest.mark.parametrize("pinned", [True, False])
async def test_a_damaged_replacement_is_not_left_where_its_document_looks(
    ingestion_service_no_abstraction, tmp_vault_dir, fake, pinned, reports
):
    """A forced re-ingest writes to a path a document names, which cleanup never touches."""
    service = ingestion_service_no_abstraction
    source = _source(tmp_vault_dir, "lost.md")
    doc = (await service.ingest(IngestRequest(source=str(source)))).document
    request = IngestRequest(source=str(source), force=True, document_id=doc.id if pinned else None)
    fake.sources.clear()
    fake.alter_upload, fake.reports_upload_hash = (lambda d: d[:-20]), reports
    with pytest.raises(VaultSourceStoreUnavailableError):
        await service.ingest(request)
    assert fake.sources == {}

    fake.alter_upload = None
    again = (await service.ingest(request)).document
    assert again.id == doc.id
    assert fake.sources == {again.source_path: TEXT.encode()}
    assert again.stored_content_hash == _sha(TEXT.encode())


async def test_a_replacement_that_could_not_be_checked_is_not_removed(
    ingestion_service_no_abstraction, tmp_vault_dir, fake, monkeypatch
):
    """It may be good, and a retry that found it there may already be using it."""
    service = ingestion_service_no_abstraction
    source = _source(tmp_vault_dir, "unread.md")
    doc = (await service.ingest(IngestRequest(source=str(source)))).document
    request = IngestRequest(source=str(source), force=True)
    fake.sources.clear()
    removed = []
    monkeypatch.setattr(fake, "recycle_source", lambda *a: removed.append(a))
    fake.reports_upload_hash = False
    fake.refuse_hash = SourceStoreRefusalError(
        "busy", operation="hash source", target="v", retryable=True
    )
    with pytest.raises(VaultSourceStoreUnavailableError):
        await service.ingest(request)
    assert removed == []
    assert fake.sources == {doc.source_path: TEXT.encode()}

    again = (await service.ingest(request)).document
    assert (again.id, again.source_path) == (doc.id, doc.source_path)


async def test_a_damaged_copy_that_cannot_be_withdrawn_is_left_to_cleanup(
    ingestion_service, tmp_vault_dir, fake, monkeypatch, caplog
):
    fake.alter_upload = lambda d: d[:-3]
    recycle, tried = fake.recycle_source, []

    def fails_once(vault_id, source_path, version):
        tried.append((source_path, version))
        if len(tried) == 1:
            raise SourceStoreRefusalError("busy", operation="recycle source", target="v")
        recycle(vault_id, source_path, version)

    monkeypatch.setattr(fake, "recycle_source", fails_once)
    with pytest.raises(VaultSourceStoreUnavailableError):
        await ingestion_service.ingest(IngestRequest(source=str(_source(tmp_vault_dir, "s.md"))))
    assert tried == [("imports/s.md", "1")] * 2
    assert fake.sources == {}
    assert "Could not withdraw" in caplog.text


async def test_the_private_copy_is_gone_once_projection_is_done(
    ingestion_service, tmp_vault_dir, fake, staging, monkeypatch
):
    seen = []
    find = ingestion_service._store.find_documents_by_hashes

    async def after_projection(*args, **kwargs):
        seen.append(len(list(staging.iterdir())))
        return await find(*args, **kwargs)

    monkeypatch.setattr(ingestion_service._store, "find_documents_by_hashes", after_projection)
    await ingestion_service.ingest(IngestRequest(source=str(_source(tmp_vault_dir, "brief.md"))))
    assert seen == [1, 0]  # Before the file is kept, then after it is projected.


async def test_a_cancelled_ingest_leaves_no_copy(ingestion_service, tmp_vault_dir, fake, staging):
    loop, upload = asyncio.get_running_loop(), fake.upload_source
    staged = []

    def cancelled_midway(vault_id, source_path, source_file, **kwargs):
        loop.call_soon_threadsafe(task.cancel)
        staged.append(source_file.parent.parent)
        return upload(vault_id, source_path, source_file, **kwargs)

    fake.upload_source = cancelled_midway
    source = _source(tmp_vault_dir, "stopped.md")
    task = asyncio.create_task(ingestion_service.ingest(IngestRequest(source=str(source))))
    with pytest.raises(asyncio.CancelledError):
        await task
    assert staged == [staging]
    assert fake.sources == {}
    assert list(staging.iterdir()) == []


async def test_the_absent_hash_fallback_ingests_a_good_copy(ingestion_service, tmp_vault_dir, fake):
    fake.reports_upload_hash = False
    result = await ingestion_service.ingest(
        IngestRequest(source=str(_source(tmp_vault_dir, "ok.md")))
    )
    assert result.document.stored_content_hash == _sha(TEXT.encode())
    assert (fake.source_reads, fake.source_hashes) == (0, 1)


@pytest.mark.parametrize("collides", [False, True])
@pytest.mark.parametrize("text", [TEXT, "No heading, so the name is the title.\n"])
async def test_the_document_is_what_a_read_back_would_have_made(
    ingestion_service, tmp_vault_dir, fake, graph_store, monkeypatch, collides, text
):
    """The same file ingested both ways, down to what is derived from its name."""
    projected = []
    run = ingestion._run_inspected_projection

    async def recording(adapter, path, *args, **kwargs):
        projection = await run(adapter, path, *args, **kwargs)
        metadata = {k: v for k, v in projection.metadata.items() if k != "source_modified_at"}
        projected.append((path.name, projection.title, projection.text, metadata))
        return projection

    monkeypatch.setattr(ingestion, "_run_inspected_projection", recording)
    source = _source(tmp_vault_dir, "cas-adr-007_a-name.md", text)
    made = []
    for verbatim in (True, False):
        monkeypatch.setattr(
            DocumentStoreVaultSourceStore, "keeps_verbatim", lambda self, source_path, v=verbatim: v
        )
        fake.sources.clear()
        if collides:
            fake.sources["imports/cas-adr-007_a-name.md"] = b"another file"
        reads = fake.source_reads
        request = IngestRequest(source=str(source), metadata={"doc_type": "note"})
        doc = (await ingestion_service.ingest(request)).document
        assert fake.source_reads - reads == (0 if verbatim else 1)
        made.append(
            doc.model_dump(
                include={
                    "title",
                    "doc_type",
                    "tags",
                    "source_path",
                    "document_date",
                    "tier3_metadata",
                    "source_content_hash",
                    "stored_content_hash",
                    "adapter_version",
                }
            )
        )
        async with graph_store._pool.connection() as conn:
            await conn.execute("DELETE FROM documents WHERE id = %s", (doc.id,))
    assert made[0] == made[1]
    assert made[0]["tier3_metadata"]["adr_id"]
    assert projected[0] == projected[1]
    assert (made[0]["source_path"] != "imports/cas-adr-007_a-name.md") is collides
    assert projected[0][0] == Path(made[0]["source_path"]).name


async def test_a_file_changed_during_the_call_has_no_effect(
    ingestion_service, tmp_vault_dir, fake, monkeypatch
):
    source = _source(tmp_vault_dir, "moving.md")
    retain = ingestion_service._retain_or_reuse

    async def rewritten_first(*args, **kwargs):
        source.write_text("# Rewritten\n\nLater text.\n")
        return await retain(*args, **kwargs)

    monkeypatch.setattr(ingestion_service, "_retain_or_reuse", rewritten_first)
    doc = (await ingestion_service.ingest(IngestRequest(source=str(source)))).document
    assert fake.sources[doc.source_path] == TEXT.encode()
    assert doc.source_content_hash == doc.stored_content_hash == _sha(TEXT.encode())
    assert doc.title == "Heading"


async def test_a_file_changed_as_soon_as_it_is_copied_has_no_effect(
    ingestion_service, tmp_vault_dir, fake, monkeypatch
):
    source, copy = _source(tmp_vault_dir, "racing.md"), shutil.copyfile

    def copied_then_rewritten(src, dst, **kwargs):
        copy(src, dst, **kwargs)
        source.write_text("# Rewritten\n")

    monkeypatch.setattr(ingestion.shutil, "copyfile", copied_then_rewritten)
    doc = (await ingestion_service.ingest(IngestRequest(source=str(source)))).document
    assert source.read_text() == "# Rewritten\n"
    assert doc.source_content_hash == _sha(fake.sources[doc.source_path]) == _sha(TEXT.encode())


async def test_a_modified_time_is_never_taken_from_the_callers_file(
    ingestion_service, tmp_vault_dir, fake
):
    source = _source(tmp_vault_dir, "old.md")
    os.utime(source, (0, 0))
    doc = (await ingestion_service.ingest(IngestRequest(source=str(source)))).document
    assert doc.source_modified_at.year > 1970


async def test_a_reused_copy_is_read_from_the_store(
    ingestion_service_no_abstraction, tmp_vault_dir, fake
):
    ingestion_service = ingestion_service_no_abstraction
    source = _source(tmp_vault_dir, "again.md")
    first = (await ingestion_service.ingest(IngestRequest(source=str(source)))).document
    drifted = TEXT.replace("First", "Altered").encode()
    fake.sources[first.source_path] = drifted
    again = (await ingestion_service.ingest(IngestRequest(source=str(source), force=True))).document
    assert again.id == first.id
    assert (fake.source_uploads, fake.source_reads) == (1, 1)
    # The record goes on describing the copy it made, so an audit still sees the drift.
    assert again.stored_content_hash == _sha(TEXT.encode())


async def test_a_resident_source_is_read_from_the_store(ingestion_service, fake):
    fake.sources["imports/here.md"] = TEXT.encode()
    doc = (await ingestion_service.ingest(IngestRequest(source="imports/here.md"))).document
    assert doc.title == "Heading"
    assert (fake.source_uploads, fake.source_reads) == (0, 1)


async def test_a_recompute_reads_the_store(ingestion_service_no_abstraction, tmp_vault_dir, fake):
    service = ingestion_service_no_abstraction
    source = _source(tmp_vault_dir, "later.md")
    doc = (await service.ingest(IngestRequest(source=str(source)))).document
    assert fake.source_reads == 0
    source.unlink()
    await service.recompute_pipeline(doc.id)
    assert fake.source_reads >= 1


async def test_the_filesystem_binding_makes_no_private_copy(
    ingestion_service, tmp_vault_dir, monkeypatch, staging
):
    select_vault_source_binding(monkeypatch, "filesystem")

    def refuse(*args, **kwargs):
        raise AssertionError("staged a copy")

    monkeypatch.setattr("tempfile.mkdtemp", refuse)
    source = _source(tmp_vault_dir, "local.md")
    doc = (await ingestion_service.ingest(IngestRequest(source=str(source)))).document
    assert doc.stored_content_hash == _sha(TEXT.encode())

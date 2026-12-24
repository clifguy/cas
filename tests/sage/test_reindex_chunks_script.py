"""Tests for the reindex-chunks-with-heading-context batch script.

Exercises the script's core logic (``reindex_with_services``) with stub
fixtures rather than the full production initialization path. Verifies:

- Every document with stored chunks is re-indexed, whatever its
  ``adapter_version`` or source type.
- Re-indexing replaces chunk embeddings using ``heading_path + content``
  as embedder input (so semantic search reaches heading-only queries).
- Chunk ``content`` and ``heading_path`` fields are preserved unchanged.
- ``adapter_version`` on the document record is left as it was: the script
  does not re-project, so it cannot say which adapter shaped the passages.
- Dry-run mode does not mutate state.
"""

import hashlib
import re

import pytest

from sage.adapters.interfaces import Chunk, DocumentSurface
from sage.adapters.stubs import SeededEmbeddingProvider, StubContentStore
from sage.models.enums import PipelineStatus, SourceType
from sage.models.schemas import Document
from sage.source_adapters.docx_adapter import DocxAdapter
from scripts.reindex_chunks_with_heading_context import reindex_with_services
from tests.helpers.writer_schedules import Seam

_DOC_ID_RE = re.compile(r"^[0-9a-f]{8}_[a-z0-9_]+$")


async def _no_configuration(_doc):
    return {}


def _id(name: str) -> str:
    """Translate a short test name to a shape-conformant document ID.

    The ID validator in sage/models/schemas.py requires the pattern
    ^[0-9a-f]{8}_[a-z0-9_]+$. Test fixtures use short readable names
    like "doc_old"; this helper wraps them so the values still
    construct valid Document instances. Idempotent: an already-canonical
    id passes through unchanged so wrapping is safe to apply at every
    call site.
    """
    if _DOC_ID_RE.fullmatch(name):
        return name
    return f"{hashlib.sha256(name.encode()).hexdigest()[:8]}_{name}"


_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _sha(name: str) -> str:
    """Deterministic canonical Sha256 from a short test name.

    The Sha256Str validator requires `^sha256:[0-9a-f]{64}$`. Test
    fixtures historically used short readable strings like
    f"hash_{doc_id}" or "sha256:abc"; this helper maps any such
    name to a stable canonical Sha256. Idempotent.
    """
    if _SHA256_RE.fullmatch(name):
        return name
    return "sha256:" + hashlib.sha256(f"sage-test-hash:{name}".encode()).hexdigest()


class _RecordingEmbedder(SeededEmbeddingProvider):
    """Captures the texts passed to embed() and returns deterministic vectors."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[list[str]] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        # Deterministic per-text vector; first dim encodes hash to detect changes.
        return [[float(hash(t) % 10000) / 10000.0] + [0.0] * 767 for t in texts]


async def test_completed_reindex_second_run_is_an_exact_noop(graph_store, stub_content_store):
    doc = _make_doc(doc_id=_id("repeat"))
    await graph_store.insert_document(doc)
    await stub_content_store.index_chunks(
        doc.id,
        [
            Chunk(
                document_id=doc.id,
                heading_path="Authored",
                content="Exact source body.",
            )
        ],
    )
    embedder = _RecordingEmbedder()
    assert (
        await reindex_with_services(
            configuration_for=_no_configuration,
            graph=graph_store,
            store=stub_content_store,
            embedder=embedder,
            execute=True,
            batch_size=64,
        )
        == 0
    )
    before = await graph_store.get_document(doc.id)
    calls = len(embedder.calls)
    assert calls == 1
    assert (
        await reindex_with_services(
            configuration_for=_no_configuration,
            graph=graph_store,
            store=stub_content_store,
            embedder=embedder,
            execute=True,
            batch_size=64,
        )
        == 0
    )
    after = await graph_store.get_document(doc.id)
    assert len(embedder.calls) == calls
    assert after.processing_coverage == before.processing_coverage
    assert after.indexed_at == before.indexed_at


def _make_doc(
    *,
    doc_id: str,
    source_type: str = SourceType.DOCX.value,
    adapter_version: str = "0.1.0",
) -> Document:
    """Construct a minimal Document record for testing."""
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).isoformat()
    return Document(
        id=doc_id,
        title=f"doc {doc_id}",
        source_path=f"imports/{doc_id}.docx",
        source_type=source_type,
        source_content_hash=_sha("test"),
        adapter_version=adapter_version,
        created_by="test",
        last_modified_by="test",
        lifecycle_status="active",
        pipeline_status=PipelineStatus.ABSTRACTION_COMPLETE.value,
        created_at=now,
        updated_at=now,
    )


async def test_reindex_replaces_embeddings_with_heading_context_combined_text(
    graph_store, stub_content_store
):
    """The embedder is called with ``heading_path + content``; chunks are
    rewritten with new embeddings; adapter_version is left as it was."""
    # Set up an old-regime document with chunks indexed by content alone.
    doc = _make_doc(doc_id=_id("doc_old"), adapter_version="0.1.0")
    await graph_store.insert_document(doc)

    body = "Cryptographic accumulator seals govern each commit."
    heading = "Technical Description > Exemplary Marker"
    old_embedding = [0.1] * 768  # placeholder old-regime vector
    chunk = Chunk(
        document_id=doc.id,
        heading_path=heading,
        content=body,
        embedding=old_embedding,
        chunk_index=0,
    )
    await stub_content_store.index_chunks(doc.id, [chunk])

    embedder = _RecordingEmbedder()
    rc = await reindex_with_services(
        configuration_for=_no_configuration,
        graph=graph_store,
        store=stub_content_store,
        embedder=embedder,
        execute=True,
        batch_size=64,
    )
    assert rc == 0

    # Embedder received heading_path + content (not content alone).
    assert len(embedder.calls) == 1
    assert len(embedder.calls[0]) == 1
    embed_input = embedder.calls[0][0]
    assert heading in embed_input
    assert body in embed_input
    assert embed_input.startswith(heading)

    # Chunk content/heading_path preserved; embedding refreshed.
    chunks_after = await stub_content_store.get_all_chunks(doc.id)
    assert len(chunks_after) == 1
    assert chunks_after[0].content == body
    assert chunks_after[0].heading_path == heading
    assert chunks_after[0].embedding != old_embedding

    # Nothing was re-projected, so the record still names the adapter that
    # shaped these passages; a version-gated backfill still sees it as due.
    doc_after = await graph_store.get_document(doc.id)
    assert doc_after.adapter_version == "0.1.0"


async def test_reindex_selects_documents_by_chunks_not_version(graph_store, stub_content_store):
    """A document already at the current adapter VERSION is re-embedded too:
    the version is no longer the script's record of what it has done."""
    doc = _make_doc(doc_id=_id("doc_current"), adapter_version=DocxAdapter.VERSION)
    await graph_store.insert_document(doc)

    chunk = Chunk(
        document_id=doc.id,
        heading_path="H",
        content="body",
        embedding=[0.5] * 768,
        chunk_index=0,
    )
    await stub_content_store.index_chunks(doc.id, [chunk])

    embedder = _RecordingEmbedder()
    rc = await reindex_with_services(
        configuration_for=_no_configuration,
        graph=graph_store,
        store=stub_content_store,
        embedder=embedder,
        execute=True,
        batch_size=64,
    )
    assert rc == 0
    assert len(embedder.calls) == 1, embedder.calls
    assert (await stub_content_store.get_all_chunks(doc.id))[0].embedding != [0.5] * 768
    assert (await graph_store.get_document(doc.id)).adapter_version == DocxAdapter.VERSION


async def test_reindex_dry_run_does_not_mutate(graph_store, stub_content_store):
    """Dry run mode prints the plan but writes nothing."""
    doc = _make_doc(doc_id=_id("doc_dry"), adapter_version="0.1.0")
    await graph_store.insert_document(doc)

    chunk = Chunk(
        document_id=doc.id,
        heading_path="H",
        content="body",
        embedding=[0.7] * 768,
        chunk_index=0,
    )
    await stub_content_store.index_chunks(doc.id, [chunk])

    embedder = _RecordingEmbedder()
    rc = await reindex_with_services(
        configuration_for=_no_configuration,
        graph=graph_store,
        store=stub_content_store,
        embedder=embedder,
        execute=False,  # dry run
        batch_size=64,
    )
    assert rc == 0
    assert embedder.calls == []

    doc_after = await graph_store.get_document(doc.id)
    assert doc_after.adapter_version == "0.1.0"  # unchanged

    chunks_after = await stub_content_store.get_all_chunks(doc.id)
    assert chunks_after[0].embedding == [0.7] * 768  # unchanged


async def test_reindex_skips_documents_with_no_chunks(graph_store, stub_content_store):
    """A document with no stored chunks is silently skipped (no version bump,
    no embedder call). This avoids redundant work for projection-only docs."""
    doc = _make_doc(doc_id=_id("doc_empty"), adapter_version="0.1.0")
    await graph_store.insert_document(doc)
    # Intentionally do not call index_chunks; doc has no chunks.

    embedder = _RecordingEmbedder()
    rc = await reindex_with_services(
        configuration_for=_no_configuration,
        graph=graph_store,
        store=stub_content_store,
        embedder=embedder,
        execute=True,
        batch_size=64,
    )
    assert rc == 0
    assert embedder.calls == []

    doc_after = await graph_store.get_document(doc.id)
    # Version unchanged because no chunks were indexed; future re-ingest can fix.
    assert doc_after.adapter_version == "0.1.0"


async def test_reindex_preserves_chunk_doc_type(graph_store, stub_content_store):
    """Re-index must preserve ``chunk.doc_type``. A read→re-embed→write
    cycle that drops doc_type wipes the column for every chunk and breaks
    ``filters={"doc_type": ...}`` queries vault-wide. Regression guard for
    the live-data incident on 2026-05-04 (Example Portfolio).
    """
    doc = _make_doc(doc_id=_id("doc_dtype"), adapter_version="0.1.0")
    await graph_store.insert_document(doc)

    chunk = Chunk(
        document_id=doc.id,
        heading_path="H",
        content="body content",
        embedding=[0.0] * 768,
        chunk_index=0,
        doc_type="design_spec",
    )
    await stub_content_store.index_chunks(doc.id, [chunk])

    embedder = _RecordingEmbedder()
    rc = await reindex_with_services(
        configuration_for=_no_configuration,
        graph=graph_store,
        store=stub_content_store,
        embedder=embedder,
        execute=True,
        batch_size=64,
    )
    assert rc == 0

    chunks_after = await stub_content_store.get_all_chunks(doc.id)
    assert len(chunks_after) == 1
    assert chunks_after[0].doc_type == "design_spec", (
        "Re-index round-trip dropped chunk.doc_type. The content store's "
        "get_all_chunks must populate doc_type, and the script must not "
        "discard it before calling index_chunks."
    )


async def test_reindex_reembeds_whatever_the_source_type(graph_store, stub_content_store):
    """Re-embedding reads stored passages, never a source, so a document whose
    format has no adapter is re-embedded like any other."""
    doc = _make_doc(
        doc_id=_id("doc_email"),
        source_type=SourceType.EMAIL.value,
        adapter_version="0.1.0",
    )
    await graph_store.insert_document(doc)

    chunk = Chunk(
        document_id=doc.id,
        heading_path="H",
        content="body",
        embedding=[0.0] * 768,
        chunk_index=0,
    )
    await stub_content_store.index_chunks(doc.id, [chunk])

    embedder = _RecordingEmbedder()
    rc = await reindex_with_services(
        configuration_for=_no_configuration,
        graph=graph_store,
        store=stub_content_store,
        embedder=embedder,
        execute=True,
        batch_size=64,
    )
    assert rc == 0
    assert len(embedder.calls) == 1, embedder.calls
    assert (await graph_store.get_document(doc.id)).adapter_version == "0.1.0"


async def test_a_document_whose_passages_were_removed_after_the_plan_is_skipped(
    graph_store, stub_content_store, monkeypatch, capfd
):
    doc = _make_doc(doc_id=_id("emptied"))
    await graph_store.insert_document(doc)
    await stub_content_store.index_chunks(
        doc.id, [Chunk(document_id=doc.id, heading_path="Authored", content="Body.")]
    )
    reads = []
    seam = Seam(
        monkeypatch,
        stub_content_store,
        "get_all_chunks",
        # The first read is the plan's.
        when=lambda document_id: reads.append(document_id) or len(reads) == 2,
    )
    command = reindex_with_services(
        configuration_for=_no_configuration,
        graph=graph_store,
        store=stub_content_store,
        embedder=_RecordingEmbedder(),
        execute=True,
        batch_size=64,
    )
    async with seam.holding(command) as held:
        await stub_content_store.remove_document(doc.id)
    assert await held == 0
    out = capfd.readouterr().out
    assert "(no chunks)" in out and "0 document(s) re-indexed" in out and "1 skipped" in out


class _Record:
    """One document held in memory, for the store that keeps no evidence itself."""

    def __init__(self, doc):
        self.doc = doc

    async def get_document(self, _document_id):
        return self.doc

    async def update_document(self, _document_id, updates, **_kwargs):
        self.doc = self.doc.model_copy(update=updates)
        return self.doc


@pytest.mark.parametrize("backend", ["postgres", "stub"])
async def test_a_publish_under_an_older_record_version_writes_nothing(graph_store, backend):
    doc = _make_doc(doc_id=_id("versioned"))
    await graph_store.insert_document(doc)
    doc = await graph_store.get_document(doc.id)
    store, records = StubContentStore(), graph_store
    if backend == "stub":
        records = _Record(doc)
    store.bind_processing_store(records)
    attempt = await store.begin_processing_attempt(doc.id)
    if backend == "stub":
        await records.update_document(doc.id, {"version_token": "99"})
    else:
        await graph_store.update_document(doc.id, {"title": "Edited"})
    current = await records.get_document(doc.id)
    assert current.version_token != doc.version_token

    async def publish(token):
        surface = DocumentSurface(document_id=doc.id, matchable="Edited", orienting="")
        return await store.publish_processing(
            doc.id, attempt, {}, surface=surface, expected_version_token=token
        )

    assert await publish(doc.version_token) is False
    assert await records.get_document(doc.id) == current
    assert await publish(current.version_token) is True

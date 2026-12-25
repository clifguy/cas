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

import asyncio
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

    The passage starts with another type, so only the stored document's can be
    what is read back.
    """
    doc = _make_doc(doc_id=_id("doc_dtype"), adapter_version="0.1.0").model_copy(
        update={"doc_type": "design_spec"}
    )
    await graph_store.insert_document(doc)

    chunk = Chunk(
        document_id=doc.id,
        heading_path="H",
        content="body content",
        embedding=[0.0] * 768,
        chunk_index=0,
        doc_type="an_older_type",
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
        "Re-index did not write the document's doc_type to its passages."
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


# --- One document's error costs that document only -----------------------------

FAULT = ConnectionError("the embedder is unreachable")


class _FailingEmbedder(_RecordingEmbedder):
    """Fails on any text holding ``word``."""

    def __init__(self, word: str = "saffron") -> None:
        super().__init__()
        self.word = word

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if any(self.word in text for text in texts):
            raise FAULT
        return await super().embed(texts)


@pytest.fixture
async def three(graph_store, stub_content_store):
    """Three documents, one of which holds the word the embedder fails on."""
    ids = [_id(name) for name in ("first", "second", "third")]
    for doc_id, word in zip(ids, ("plain", "saffron", "plain"), strict=True):
        await graph_store.insert_document(_make_doc(doc_id=doc_id))
        await stub_content_store.index_chunks(
            doc_id,
            [
                Chunk(
                    document_id=doc_id, heading_path="Body", content=f"The {word} text of {doc_id}."
                )
            ],
        )
    return ids


def _run(graph_store, store, embedder, *, configuration_for=_no_configuration, reason=None):
    return reindex_with_services(
        graph=graph_store,
        store=store,
        embedder=embedder,
        configuration_for=configuration_for,
        execute=True,
        batch_size=64,
        reprocessing_decision=reason,
    )


def _counts(out: str) -> tuple[int, ...]:
    """Re-indexed, unchanged, skipped and failed."""
    [summary] = [line for line in out.splitlines() if line.startswith("Done.")]
    words = r"Done\. (\d+) document\(s\) re-indexed, (\d+) unchanged, (\d+) skipped, (\d+) failed, "
    match = re.match(words, summary)
    assert match, summary
    return tuple(int(n) for n in match.groups())


@pytest.mark.parametrize("fault", ["embedding", "row_read"])
async def test_one_failed_document_does_not_stop_the_rest(
    graph_store, stub_content_store, three, monkeypatch, capfd, fault
):
    embedder = _FailingEmbedder() if fault == "embedding" else _RecordingEmbedder()
    if fault == "row_read":
        read = graph_store.get_document

        async def unreadable(document_id):
            if document_id == three[1]:
                raise FAULT
            return await read(document_id)

        monkeypatch.setattr(graph_store, "get_document", unreadable)
    await _run(graph_store, stub_content_store, embedder)
    embedded = {text for call in embedder.calls for text in call}
    for doc_id in (three[0], three[2]):
        assert any(doc_id in text for text in embedded)
    lines = capfd.readouterr().out.splitlines()
    assert any(line.startswith("[") and three[1] in line and repr(FAULT) in line for line in lines)


async def test_the_summary_counts_and_lists_the_failed_document(
    graph_store, stub_content_store, three, monkeypatch, capfd
):
    # The third becomes current first and the first is under an abstract, so that
    # each of the four counts is used once.
    only_third = {three[0], three[1]}
    listing = graph_store.list_all_documents

    async def third():
        return [doc for doc in await listing() if doc.id not in only_third]

    with monkeypatch.context() as patched:
        patched.setattr(graph_store, "list_all_documents", third)
        assert await _run(graph_store, stub_content_store, _FailingEmbedder()) == 0
    fourth = _id("fourth")
    await graph_store.insert_document(_make_doc(doc_id=fourth))
    await stub_content_store.index_chunks(
        fourth, [Chunk(document_id=fourth, heading_path="Body", content="More plain text.")]
    )
    await graph_store.update_document(three[0], {"pipeline_status": "abstraction_in_progress"})
    capfd.readouterr()
    await _run(graph_store, stub_content_store, _FailingEmbedder())
    out = capfd.readouterr().out
    assert _counts(out) == (1, 1, 1, 1)
    summary = out[out.index("Done.") :]
    assert [three[1] in line and repr(FAULT) in line for line in summary.splitlines()].count(
        True
    ) == 1
    assert "Run this again" in summary and "recompute_pipeline" in summary


async def test_storage_is_reclaimed_after_a_failure(
    graph_store, stub_content_store, three, monkeypatch
):
    optimize, calls = stub_content_store.optimize, []

    async def counted(**kwargs):
        calls.append(kwargs)
        return await optimize(**kwargs)

    monkeypatch.setattr(stub_content_store, "optimize", counted)
    await _run(graph_store, stub_content_store, _FailingEmbedder())
    assert len(calls) == 1


async def test_a_failed_document_gives_a_non_zero_status(graph_store, stub_content_store, three):
    assert await _run(graph_store, stub_content_store, _FailingEmbedder()) == 1


async def test_an_error_on_every_document_is_not_reported_as_success(
    graph_store, stub_content_store, three, capfd
):
    handled = []

    async def unreachable(doc):
        handled.append(doc.id)
        raise FAULT

    status = await _run(
        graph_store, stub_content_store, _RecordingEmbedder(), configuration_for=unreachable
    )
    assert sorted(handled) == sorted(three)
    assert (status, _counts(capfd.readouterr().out)) == (1, (0, 0, 0, 3))


async def test_a_changed_scope_is_a_failure_that_names_the_option(
    graph_store, stub_content_store, three, capfd
):
    embedder = _RecordingEmbedder()
    assert await _run(graph_store, stub_content_store, embedder) == 0

    async def another(_doc):
        return {"selection": {"max_excerpts": 2}}

    capfd.readouterr()
    assert await _run(graph_store, stub_content_store, embedder, configuration_for=another) == 1
    out = capfd.readouterr().out
    assert _counts(out) == (0, 0, 0, 3)
    for line in (line for line in out.splitlines() if "embedding scope changed" in line):
        assert "--reprocessing-decision" in line
    assert "embedding scope changed" in out


async def test_a_run_with_only_skips_exits_zero(graph_store, stub_content_store, three, capfd):
    await stub_content_store.remove_document(three[1])
    await graph_store.update_document(three[0], {"pipeline_status": "abstraction_in_progress"})
    await graph_store.update_document(
        three[2],
        {"pipeline_status": "failed"},
        processing_stage="indexing",
        advance_processing_attempt=False,
    )
    assert await _run(graph_store, stub_content_store, _RecordingEmbedder(), reason="again") == 0
    assert "2 skipped" in capfd.readouterr().out


@pytest.mark.parametrize("error", [asyncio.CancelledError, KeyboardInterrupt])
async def test_an_interruption_stops_the_command(graph_store, stub_content_store, three, error):
    handled = []

    async def interrupted(doc):
        handled.append(doc.id)
        raise error

    with pytest.raises(error):
        await _run(
            graph_store, stub_content_store, _RecordingEmbedder(), configuration_for=interrupted
        )
    assert len(handled) == 1


async def test_a_listing_error_still_ends_the_run(
    graph_store, stub_content_store, three, monkeypatch
):
    async def unlisted():
        raise FAULT

    monkeypatch.setattr(graph_store, "list_all_documents", unlisted)
    with pytest.raises(ConnectionError):
        await _run(graph_store, stub_content_store, _RecordingEmbedder())


async def test_control_a_clean_run_exits_zero(graph_store, stub_content_store, three):
    for _ in range(2):
        assert await _run(graph_store, stub_content_store, _RecordingEmbedder()) == 0

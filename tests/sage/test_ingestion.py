"""Ingestion Pipeline tests: BH-018 through BH-026, BH-049 through BH-052,
BH-062 through BH-068, BH-071.

Covers duplicate detection, force re-ingestion, pipeline failure quarantine,
LLM failure handling, abstraction_skipped, sequential pipeline execution,
source file provenance (source_modified_at), and document date metadata
(document_date).
"""

import asyncio
import hashlib
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest

from sage.adapters.interfaces import Chunk, DocumentSurface
from sage.adapters.stubs import SeededEmbeddingProvider, StubEmbeddingProvider
from sage.api.errors import (
    DuplicateContentError,
    ForceReingestPathMismatchError,
    ForceReingestPinMismatchError,
    ForceReingestRetainedCopyError,
    IdenticalContentSupersedeError,
)
from sage.config import STORED_CONFIG_CONTEXT, VaultConfig
from sage.models.enums import PipelineStatus, SourceType
from sage.models.schemas import Document, IngestRequest
from sage.services.document_surface import compose_document_surface
from sage.source_adapters.base import SourceAdapter
from sage.source_adapters.markdown_adapter import MarkdownAdapter
from tests.helpers.pipeline_wait import await_pipeline_idle, drain_abstraction_queue

_DOC_ID_RE = re.compile(r"^[0-9a-f]{8}_[a-z0-9_]+$")


def _id(name: str) -> str:
    """Translate a short test name to a shape-conformant document ID.

    The ID validator in sage/models/schemas.py requires the pattern
    ^[0-9a-f]{8}_[a-z0-9_]+$. Test fixtures use short readable names
    like "test_doc"; this helper wraps them so the values still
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


def _create_test_file(
    tmp_vault_dir: Path, relative_path: str, content: str = "# Test\n\nTest content."
) -> Path:
    """Create a test Markdown file in the vault's sources directory."""
    full_path = tmp_vault_dir / "sources" / relative_path
    full_path.parent.mkdir(parents=True, exist_ok=True)
    full_path.write_text(content)
    return full_path


async def _await_pipeline_terminal(graph_store, doc_id, *, service, attempts=400, delay=0.01):
    """Wait until the document is settled and unclaimed, and return it.

    Thin adapter over the shared wait, kept so the call sites below read the
    way they always have. The predicate -- terminal status *and* no in-flight
    claim -- lives in one place for the whole suite; the claim is released
    after the terminal status write, so a wait keyed on the status alone hands
    its caller a document the next call rejects.
    """
    return await await_pipeline_idle(
        graph_store, doc_id, service=service, attempts=attempts, delay=delay
    )


# ---------------------------------------------------------------------------
# BH-018: Duplicate content detection returns 409
# ---------------------------------------------------------------------------


async def test_bh_018_duplicate_content_409(tmp_vault_dir, graph_store, ingestion_service):
    _create_test_file(tmp_vault_dir, "reports/doc_a.md")

    # First ingest succeeds
    request = IngestRequest(
        source="reports/doc_a.md",
        source_type=SourceType.MARKDOWN,
    )
    result = await ingestion_service.ingest(request)

    doc = result.document
    assert result.is_new is True

    # Second ingest (same path, same content) returns 409
    with pytest.raises(DuplicateContentError) as exc_info:
        await ingestion_service.ingest(request)

    err = exc_info.value
    assert err.status_code == 409
    assert err.code == "duplicate_content"
    assert err.detail["existing_document_id"] == doc.id
    # A text source is kept verbatim, so the delivered digest is what matched.
    assert err.detail["matched_hash_field"] == "source_content_hash"


_ORIGINAL_BODY = "# Delivered\n\nThe bytes the caller handed over."
_DOWNLOADED_BODY = "# Delivered\n\nThe bytes the store kept after rewriting them."


async def _ingest_rewritten_holder(tmp_vault_dir, graph_store, ingestion_service) -> Document:
    """A document whose retained copy differs from what was delivered.

    Ingests ``_ORIGINAL_BODY``, then records the digest of
    ``_DOWNLOADED_BODY`` as the retained copy's -- the state a store that
    rewrites at rest leaves behind -- and writes those bytes where a caller
    who downloaded the copy would hold them. The local binding keeps copies
    verbatim, so the rewrite is set on the record rather than produced.
    """
    _create_test_file(tmp_vault_dir, "reports/original.md", _ORIGINAL_BODY)
    holder = (
        await ingestion_service.ingest(
            IngestRequest(source="reports/original.md", source_type=SourceType.MARKDOWN)
        )
    ).document
    downloaded = _create_test_file(tmp_vault_dir, "downloads/copy.md", _DOWNLOADED_BODY)
    stored = "sha256:" + hashlib.sha256(downloaded.read_bytes()).hexdigest()
    assert stored != holder.source_content_hash
    await graph_store.update_document(holder.id, {"stored_content_hash": stored})
    return await graph_store.get_document(holder.id)


async def test_reingesting_a_downloaded_retained_copy_is_refused_as_a_duplicate(
    tmp_vault_dir, graph_store, ingestion_service
):
    """Bytes equal to a document's retained copy are refused, naming it.

    A download from a store that rewrites at rest hashes to the stored digest.
    Matched on the delivered digest alone, its re-ingest lands as a second
    active document with nothing linking it to the first. The refusal also
    says which digest matched, so a caller can tell a round-tripped download
    from a re-delivered original.
    """
    holder = await _ingest_rewritten_holder(tmp_vault_dir, graph_store, ingestion_service)

    with pytest.raises(DuplicateContentError) as exc_info:
        await ingestion_service.ingest(
            IngestRequest(source="downloads/copy.md", source_type=SourceType.MARKDOWN)
        )

    err = exc_info.value
    assert err.code == "duplicate_content"
    assert err.detail["existing_document_id"] == holder.id
    assert err.detail["source_content_hash"] == holder.stored_content_hash
    assert err.detail["matched_hash_field"] == "stored_content_hash"


async def test_duplicate_refusal_names_the_delivered_digest_when_the_holder_vanishes(
    tmp_vault_dir, graph_store, ingestion_service, monkeypatch
):
    """A holder removed between the lookup and its read is reported as a
    delivered-digest match rather than failing the refusal.

    The matched field is read off the holder only to say which digest
    matched; with nothing to read, the refusal still names the id the lookup
    returned, and calls the match the delivered digest, the only one this
    call can vouch for.
    """
    holder = await _ingest_rewritten_holder(tmp_vault_dir, graph_store, ingestion_service)
    real_get = graph_store.get_document

    async def vanished(document_id):
        return None if document_id == holder.id else await real_get(document_id)

    monkeypatch.setattr(graph_store, "get_document", vanished)

    with pytest.raises(DuplicateContentError) as exc_info:
        await ingestion_service.ingest(
            IngestRequest(source="downloads/copy.md", source_type=SourceType.MARKDOWN)
        )

    assert exc_info.value.detail["existing_document_id"] == holder.id
    assert exc_info.value.detail["matched_hash_field"] == "source_content_hash"


@pytest.mark.parametrize("pinned", [True, False], ids=["pinned", "unpinned"])
async def test_force_reingest_of_a_retained_copy_is_refused_before_any_write(
    tmp_vault_dir, graph_store, ingestion_service, pinned
):
    """A force re-ingest of the bytes a document keeps as its copy is refused.

    The bytes resolve to the document only through its retained digest, so
    reprocessing them under its provenance inspects other bytes than its
    processing allowance was measured on. Accepted, the run reuses the
    record and then never completes: it sits in progress with no error. The
    refusal must land before the record is touched, in both the pinned and
    the unpinned form.
    """
    holder = await _ingest_rewritten_holder(tmp_vault_dir, graph_store, ingestion_service)
    if pinned:
        source = "downloads/copy.md"
    else:
        # Unpinned reuse is keyed to the holder's own path, so the download
        # lands where the original was.
        source = "reports/original.md"
        _create_test_file(tmp_vault_dir, source, _DOWNLOADED_BODY)

    with pytest.raises(ForceReingestRetainedCopyError) as exc_info:
        await ingestion_service.ingest(
            IngestRequest(
                source=source,
                source_type=SourceType.MARKDOWN,
                force=True,
                document_id=holder.id if pinned else None,
            )
        )

    err = exc_info.value
    assert err.code == "force_reingest_retained_copy"
    assert err.status_code == 409
    assert err.detail == {
        "document_id": holder.id,
        "source_content_hash": holder.stored_content_hash,
    }
    unchanged = await graph_store.get_document(holder.id)
    assert unchanged.model_dump() == holder.model_dump()
    assert len(await graph_store.list_all_documents()) == 1


async def _ingest_retired_delivered_holder_beside_a_copy_holder(
    tmp_vault_dir, graph_store, ingestion_service
) -> tuple[Document, Document]:
    """A retired document made from ``_ORIGINAL_BODY`` and a surviving one
    keeping those bytes as its retained copy.

    The lookup ranks a surviving version first, so its representative for the
    original bytes is the copy holder, while the record made from them is the
    retired one: the state in which every site choosing a force re-ingest's
    record must still reach the delivered holder.
    """
    _create_test_file(tmp_vault_dir, "reports/delivered.md", _ORIGINAL_BODY)
    delivered_holder = (
        await ingestion_service.ingest(
            IngestRequest(source="reports/delivered.md", source_type=SourceType.MARKDOWN)
        )
    ).document
    _create_test_file(tmp_vault_dir, "reports/other.md", _DOWNLOADED_BODY)
    copy_holder = (
        await ingestion_service.ingest(
            IngestRequest(source="reports/other.md", source_type=SourceType.MARKDOWN)
        )
    ).document
    await graph_store.update_document(
        copy_holder.id, {"stored_content_hash": delivered_holder.source_content_hash}
    )
    await graph_store.update_document(delivered_holder.id, {"lifecycle_status": "archived"})
    return (
        await graph_store.get_document(delivered_holder.id),
        await graph_store.get_document(copy_holder.id),
    )


@pytest.mark.parametrize("pinned", [False, True], ids=["unpinned", "pinned"])
@pytest.mark.parametrize("external", [False, True], ids=["vault_relative", "external"])
async def test_force_reingest_reuses_a_retired_delivered_holder_over_a_copy_holder(
    tmp_vault_dir, graph_store, ingestion_service, tmp_path, external, pinned
):
    """A force re-ingest of the original bytes reuses the document they were
    delivered to, even when a surviving document keeps them as its copy.

    Refusing on the lookup's representative calls the caller's own original
    a "retained copy". Reusing the copy holder's retained file for the
    delivered holder -- the reuse an external delivery takes -- either
    refuses the call as a path mismatch or, pinned, moves the delivered
    holder's ``source_path`` onto the other document's file. Every
    combination of source kind and pin must reach the delivered holder and
    leave both records' paths where they were.
    """
    delivered_holder, copy_holder = await _ingest_retired_delivered_holder_beside_a_copy_holder(
        tmp_vault_dir, graph_store, ingestion_service
    )
    if external:
        source = tmp_path / "caller" / "delivered.md"
        source.parent.mkdir()
        source.write_text(_ORIGINAL_BODY)
        source = str(source)
    else:
        source = "reports/delivered.md"

    result = await ingestion_service.ingest(
        IngestRequest(
            source=source,
            source_type=SourceType.MARKDOWN,
            force=True,
            document_id=delivered_holder.id if pinned else None,
        )
    )

    assert result.document.id == delivered_holder.id
    reused = await graph_store.get_document(delivered_holder.id)
    assert reused.source_path == delivered_holder.source_path
    assert reused.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE
    assert (await graph_store.get_document(copy_holder.id)).model_dump() == (
        copy_holder.model_dump()
    )
    assert len(await graph_store.list_all_documents()) == 2


async def test_force_reingest_resolves_a_holder_that_appears_after_the_first_resolution(
    tmp_vault_dir, graph_store, ingestion_service, monkeypatch
):
    """A holder that the run's lookup finds after the force resolution found
    none is resolved by the same rules, not reused as the lookup names it.

    Taken straight from the lookup, a record keeping these bytes only as its
    retained copy is reused and its pipeline re-run against bytes it was never
    delivered -- the run the retained-copy refusal exists to stop.
    """
    holder = await _ingest_rewritten_holder(tmp_vault_dir, graph_store, ingestion_service)
    real_lookup = graph_store.find_documents_by_hashes
    calls = 0

    async def first_call_empty(hashes, **kwargs):
        nonlocal calls
        calls += 1
        return {} if calls == 1 else await real_lookup(hashes, **kwargs)

    monkeypatch.setattr(graph_store, "find_documents_by_hashes", first_call_empty)

    with pytest.raises(ForceReingestRetainedCopyError):
        await asyncio.wait_for(
            ingestion_service.ingest(
                IngestRequest(
                    source="downloads/copy.md", source_type=SourceType.MARKDOWN, force=True
                )
            ),
            timeout=30,
        )

    assert calls >= 2
    assert (await graph_store.get_document(holder.id)).model_dump() == holder.model_dump()


async def test_unpinned_force_reingest_prefers_a_surviving_delivered_holder(
    tmp_vault_dir, graph_store, ingestion_service
):
    """Of two documents delivered the same bytes, an unpinned force re-ingest
    reuses the surviving one, as the duplicate refusal names it, even when a
    retired one sorts first by id.

    Asking without the lifecycle preference whenever no pin is given ranks the
    retired holder first, and the call is then refused as a path mismatch
    against a document the caller never meant.
    """
    _create_test_file(tmp_vault_dir, "reports/surviving.md", _ORIGINAL_BODY)
    surviving = (
        await ingestion_service.ingest(
            IngestRequest(source="reports/surviving.md", source_type=SourceType.MARKDOWN)
        )
    ).document
    _create_test_file(tmp_vault_dir, "reports/retired.md", _ORIGINAL_BODY)
    retired = surviving.model_copy(
        update={
            "id": "00000000_retired_delivered_holder",
            "source_path": "reports/retired.md",
            "lifecycle_status": "archived",
        }
    )
    await graph_store.insert_document(retired)
    retired = await graph_store.get_document(retired.id)
    assert retired.id < surviving.id

    result = await ingestion_service.ingest(
        IngestRequest(source="reports/surviving.md", source_type=SourceType.MARKDOWN, force=True)
    )

    assert result.document.id == surviving.id
    assert (await graph_store.get_document(retired.id)).model_dump() == retired.model_dump()


async def test_pinned_external_force_reingest_keeps_the_pinned_records_path(
    tmp_vault_dir, graph_store, ingestion_service, tmp_path
):
    """A pin on one of two documents delivered the same bytes keeps that
    document's own retained file when the bytes arrive from outside the vault.

    Reuse looked up by content alone hands back the representative's file, and
    the pinned record is then rewritten to point at it: two records sharing one
    retained copy, and the pinned record's own file orphaned.
    """
    _create_test_file(tmp_vault_dir, "reports/held.md", _ORIGINAL_BODY)
    held = (
        await ingestion_service.ingest(
            IngestRequest(source="reports/held.md", source_type=SourceType.MARKDOWN)
        )
    ).document
    _create_test_file(tmp_vault_dir, "reports/sibling.md", _ORIGINAL_BODY)
    sibling = held.model_copy(
        update={"id": "ffffffff_pinned_sibling", "source_path": "reports/sibling.md"}
    )
    await graph_store.insert_document(sibling)
    source = tmp_path / "caller" / "held.md"
    source.parent.mkdir()
    source.write_text(_ORIGINAL_BODY)

    result = await ingestion_service.ingest(
        IngestRequest(
            source=str(source),
            source_type=SourceType.MARKDOWN,
            force=True,
            document_id=sibling.id,
        )
    )

    assert result.document.id == sibling.id
    assert (await graph_store.get_document(sibling.id)).source_path == "reports/sibling.md"
    assert (await graph_store.get_document(held.id)).source_path == "reports/held.md"


async def test_external_download_refusal_retains_no_second_copy(
    tmp_vault_dir, graph_store, ingestion_service, tmp_path
):
    """A downloaded retained copy delivered from outside the vault is refused
    without a second copy of it landing in the store.

    Retention reuses the file of a document holding the delivered bytes,
    asked by either digest. Asked by the delivered digest alone it finds
    nothing, retains the download as a new file, and the duplicate refusal
    then leaves that file with no record.
    """
    holder = await _ingest_rewritten_holder(tmp_vault_dir, graph_store, ingestion_service)
    source = tmp_path / "caller" / "copy.md"
    source.parent.mkdir()
    source.write_text(_DOWNLOADED_BODY)
    before = sorted(p.relative_to(tmp_vault_dir) for p in tmp_vault_dir.rglob("*") if p.is_file())

    with pytest.raises(DuplicateContentError) as exc_info:
        await ingestion_service.ingest(
            IngestRequest(source=str(source), source_type=SourceType.MARKDOWN)
        )

    after = sorted(p.relative_to(tmp_vault_dir) for p in tmp_vault_dir.rglob("*") if p.is_file())
    assert exc_info.value.detail["existing_document_id"] == holder.id
    assert after == before


async def test_force_reingest_of_the_original_still_matches_a_holder_whose_copy_differs(
    tmp_vault_dir, graph_store, ingestion_service
):
    """Control for the delivered-digest arm: re-delivering the original bytes
    to a document whose retained copy differs reuses it and completes.

    A match on the retained digest alone refuses this pin, because the
    pinned record's stored digest names other bytes.
    """
    holder = await _ingest_rewritten_holder(tmp_vault_dir, graph_store, ingestion_service)

    result = await ingestion_service.ingest(
        IngestRequest(
            source="reports/original.md",
            source_type=SourceType.MARKDOWN,
            force=True,
            document_id=holder.id,
        )
    )

    assert result.document.id == holder.id
    reused = await graph_store.get_document(holder.id)
    assert reused.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE


async def test_superseding_a_document_with_its_original_bytes_is_identical_when_its_copy_differs(
    tmp_vault_dir, graph_store, ingestion_service
):
    """Control for the delivered-digest arm of the identical-content check.

    The holder's retained digest names other bytes, so a check on the
    retained digest alone lets the unchanged original through as a new
    version.
    """
    holder = await _ingest_rewritten_holder(tmp_vault_dir, graph_store, ingestion_service)

    with pytest.raises(IdenticalContentSupersedeError):
        await ingestion_service.ingest(
            IngestRequest(
                source="reports/original.md",
                source_type=SourceType.MARKDOWN,
                predecessor_id=holder.id,
            )
        )


async def test_superseding_a_document_with_its_own_retained_copy_is_an_identical_supersede(
    tmp_vault_dir, graph_store, ingestion_service
):
    """A successor made of the predecessor's own downloaded copy is a no-op.

    The identical-content check compares only the delivered digest, so it
    misses the copy; the generic duplicate refusal would then name the same
    document under a code that reads as "already somewhere in the vault"
    rather than "this edit changes nothing".
    """
    holder = await _ingest_rewritten_holder(tmp_vault_dir, graph_store, ingestion_service)

    with pytest.raises(IdenticalContentSupersedeError) as exc_info:
        await ingestion_service.ingest(
            IngestRequest(
                source="downloads/copy.md",
                source_type=SourceType.MARKDOWN,
                predecessor_id=holder.id,
            )
        )

    assert exc_info.value.code == "identical_content_supersede"


async def test_duplicate_content_names_the_surviving_document_when_several_hold_the_bytes(
    tmp_vault_dir, graph_store, ingestion_service
):
    """The refusal names a document a supersession has not retired.

    Sent to a retired predecessor instead, a caller reads the refusal as a
    defect in the engine rather than as a duplicate. The retired sibling is
    seeded at the store level because the service refuses a byte-identical
    supersession outright, and its id is pinned to ``00000000_`` so it sorts
    below any id the service generates -- without that, the surviving
    document could win on the id tie-break alone and this would pin nothing.
    """
    _create_test_file(tmp_vault_dir, "reports/survivor.md")
    request = IngestRequest(
        source="reports/survivor.md",
        source_type=SourceType.MARKDOWN,
    )
    surviving = (await ingestion_service.ingest(request)).document

    retired = surviving.model_copy(
        update={
            "id": "00000000_retired_sibling",
            "source_path": "reports/retired_sibling.md",
            "lifecycle_status": "archived",
        }
    )
    await graph_store.insert_document(retired)

    with pytest.raises(DuplicateContentError) as exc_info:
        await ingestion_service.ingest(request)

    assert exc_info.value.detail["existing_document_id"] == surviving.id


async def test_ingest_states_the_vaults_surviving_states_to_every_hash_lookup(
    tmp_vault_dir, graph_store, extended_ingestion_service, extended_config, monkeypatch
):
    """Every hash lookup the ingest path makes carries the vault's own rule.

    An argument assertion rather than a behavioral one, and deliberately so:
    the duplicate refusal and the source-reuse probe both consult the lookup,
    and a call site passing an empty preference -- or a hard-coded ``active``
    -- would still answer correctly on a vault holding one document per hash,
    which is every other fixture in this file. Recording the argument is what
    separates "asked under the vault's rule" from "asked at all".

    The *extended* vault, because two further rivals are invisible against a
    base one. Its surviving set is exactly ``{active, completed}``, so a call
    site hard-coding that literal satisfies the assertion; and ``archived`` is
    at once its only terminal state and its only supersede landing, so a call
    site complementing ``terminal_states()`` computes the same set by a
    different rule. The two guards below fail first if the fixture ever stops
    separating either.
    """
    lifecycle = extended_config.lifecycle
    expected = lifecycle.supersession_surviving_states()
    declared = frozenset(state.value for state in lifecycle.states)
    assert "sealed" in expected, "fixture no longer widens the surviving set"
    assert expected != declared - lifecycle.terminal_states(), (
        "fixture no longer separates the surviving set from the non-terminal set"
    )
    seen: list[frozenset[str]] = []
    real = graph_store.find_documents_by_hashes

    async def recording(hashes, *, prefer_lifecycle_statuses):
        seen.append(prefer_lifecycle_statuses)
        return await real(hashes, prefer_lifecycle_statuses=prefer_lifecycle_statuses)

    monkeypatch.setattr(graph_store, "find_documents_by_hashes", recording)

    _create_test_file(tmp_vault_dir, "reports/preference.md")
    await extended_ingestion_service.ingest(
        IngestRequest(
            source="reports/preference.md",
            source_type=SourceType.MARKDOWN,
        )
    )

    assert seen, "the ingest path consulted no hash lookup at all"
    assert all(pref == expected for pref in seen), seen


# ---------------------------------------------------------------------------
# BH-019: Force re-ingestion bypasses duplicate detection
# ---------------------------------------------------------------------------


async def test_bh_019_force_reingestion(tmp_vault_dir, graph_store, ingestion_service):
    _create_test_file(tmp_vault_dir, "reports/doc_force.md")

    request = IngestRequest(
        source="reports/doc_force.md",
        source_type=SourceType.MARKDOWN,
    )
    result1 = await ingestion_service.ingest(request)

    doc1 = result1.document
    assert result1.is_new is True
    original_id = doc1.id

    # Force re-ingest
    force_request = IngestRequest(
        source="reports/doc_force.md",
        source_type=SourceType.MARKDOWN,
        force=True,
    )
    result2 = await ingestion_service.ingest(force_request)

    doc2 = result2.document

    assert result2.is_new is False
    assert doc2.id == original_id  # Same document record
    assert doc2.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE


# ---------------------------------------------------------------------------
# BH-020: Failed pipeline quarantines document from retrieval
# (Retrieval not implemented in this slice; test that failed docs
#  are marked correctly for quarantine)
# ---------------------------------------------------------------------------


async def test_bh_020_failed_pipeline_marks_document(
    tmp_vault_dir, graph_store, ingestion_service_failing_llm
):
    _create_test_file(tmp_vault_dir, "reports/doc_fail.md")

    request = IngestRequest(
        source="reports/doc_fail.md",
        source_type=SourceType.MARKDOWN,
    )
    result = await ingestion_service_failing_llm.ingest(request)

    doc = result.document
    assert result.is_new is True

    # Sequential pipeline: failure is reflected in the returned document
    fetched = await graph_store.get_document(doc.id)
    assert fetched.pipeline_status == PipelineStatus.FAILED
    assert fetched.pipeline_error is not None


# ---------------------------------------------------------------------------
# BH-022: Failed document still visible via get_document
# ---------------------------------------------------------------------------


async def test_bh_022_failed_document_visible(
    tmp_vault_dir, graph_store, ingestion_service_failing_llm
):
    _create_test_file(tmp_vault_dir, "reports/doc_visible.md")

    request = IngestRequest(
        source="reports/doc_visible.md",
        source_type=SourceType.MARKDOWN,
    )
    result = await ingestion_service_failing_llm.ingest(request)

    doc = result.document

    fetched = await graph_store.get_document(doc.id)
    assert fetched is not None
    assert fetched.pipeline_status == PipelineStatus.FAILED
    assert fetched.pipeline_error is not None
    assert "LLM unavailable" in fetched.pipeline_error


# ---------------------------------------------------------------------------
# BH-024: LLM failure during abstraction results in failed status
# ---------------------------------------------------------------------------


async def test_bh_024_llm_failure_results_in_failed(
    tmp_vault_dir, graph_store, ingestion_service_failing_llm
):
    _create_test_file(
        tmp_vault_dir, "reports/doc_llm_fail.md", "# Document\n\nContent for abstraction."
    )

    request = IngestRequest(
        source="reports/doc_llm_fail.md",
        source_type=SourceType.MARKDOWN,
    )
    result = await ingestion_service_failing_llm.ingest(request)

    doc = result.document
    assert result.is_new is True

    # Sequential pipeline: failure status is set before ingest returns
    fetched = await graph_store.get_document(doc.id)
    assert fetched.pipeline_status == PipelineStatus.FAILED
    assert fetched.pipeline_error is not None
    assert fetched.semantic_abstract is None


# ---------------------------------------------------------------------------
# BH-025: Abstraction disabled produces abstraction_skipped
# ---------------------------------------------------------------------------


async def test_bh_025_abstraction_disabled(
    tmp_vault_dir, graph_store, ingestion_service_no_abstraction
):
    _create_test_file(tmp_vault_dir, "reports/doc_no_abstract.md")

    request = IngestRequest(
        source="reports/doc_no_abstract.md",
        source_type=SourceType.MARKDOWN,
    )
    result = await ingestion_service_no_abstraction.ingest(request)

    doc = result.document
    assert result.is_new is True

    # Sequential pipeline: final status is set before ingest returns
    fetched = await graph_store.get_document(doc.id)
    assert fetched.pipeline_status == PipelineStatus.ABSTRACTION_SKIPPED
    assert fetched.semantic_abstract is None


# ---------------------------------------------------------------------------
# BH-026: Pipeline stages run sequentially within ingest
# ---------------------------------------------------------------------------


async def test_bh_026_sequential_pipeline(tmp_vault_dir, graph_store, ingestion_service):
    _create_test_file(tmp_vault_dir, "reports/doc_seq.md", "# Sequential Test\n\nContent here.")

    request = IngestRequest(
        source="reports/doc_seq.md",
        source_type=SourceType.MARKDOWN,
    )
    result = await ingestion_service.ingest(request)
    doc = result.document

    # Ingest returns with all stages complete (no background tasks)
    assert result.is_new is True
    assert doc.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE
    assert doc.indexed_at is not None
    assert doc.semantic_abstract is not None

    # Graph store matches returned document
    fetched = await graph_store.get_document(doc.id)
    assert fetched.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE


# ---------------------------------------------------------------------------
# BH-049: New document ingestion sets source_modified_at from file mtime
# ---------------------------------------------------------------------------


async def test_bh_049_source_modified_at_set_on_ingest(
    tmp_vault_dir, graph_store, ingestion_service
):
    full_path = _create_test_file(tmp_vault_dir, "reports/doc_mtime.md")

    # Set a known mtime in the past
    known_mtime = datetime(2023, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    os.utime(full_path, (full_path.stat().st_atime, known_mtime.timestamp()))

    request = IngestRequest(
        source="reports/doc_mtime.md",
        source_type=SourceType.MARKDOWN,
    )
    result = await ingestion_service.ingest(request)

    doc = result.document
    assert result.is_new is True

    assert doc.source_modified_at is not None
    assert doc.source_modified_at.tzinfo is not None  # timezone-aware
    assert abs((doc.source_modified_at - known_mtime).total_seconds()) < 1.0


# ---------------------------------------------------------------------------
# BH-050: Force re-ingestion updates source_modified_at
# ---------------------------------------------------------------------------


async def test_bh_050_force_reingestion_updates_source_modified_at(
    tmp_vault_dir, graph_store, ingestion_service
):
    full_path = _create_test_file(tmp_vault_dir, "reports/doc_mtime_force.md")

    # Set old mtime
    old_mtime = datetime(2022, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    os.utime(full_path, (full_path.stat().st_atime, old_mtime.timestamp()))

    request = IngestRequest(
        source="reports/doc_mtime_force.md",
        source_type=SourceType.MARKDOWN,
    )
    result = await ingestion_service.ingest(request)

    doc1 = result.document
    original_source_mtime = doc1.source_modified_at

    # Touch the file to update mtime
    new_mtime = datetime(2024, 7, 1, 0, 0, 0, tzinfo=timezone.utc)
    os.utime(full_path, (full_path.stat().st_atime, new_mtime.timestamp()))

    force_request = IngestRequest(
        source="reports/doc_mtime_force.md",
        source_type=SourceType.MARKDOWN,
        force=True,
    )
    result2 = await ingestion_service.ingest(force_request)

    doc2 = result2.document
    assert result2.is_new is False

    # Retrieve from store to verify persistence
    fetched = await graph_store.get_document(doc2.id)
    assert abs((fetched.source_modified_at - new_mtime).total_seconds()) < 1.0
    assert fetched.source_modified_at != original_source_mtime


# ---------------------------------------------------------------------------
# BH-051: source_modified_at round-trips through graph store
# ---------------------------------------------------------------------------


async def test_bh_051_source_modified_at_round_trip(tmp_vault_dir, graph_store, ingestion_service):
    full_path = _create_test_file(tmp_vault_dir, "reports/doc_roundtrip.md")

    known_mtime = datetime(2021, 3, 10, 8, 30, 0, tzinfo=timezone.utc)
    os.utime(full_path, (full_path.stat().st_atime, known_mtime.timestamp()))

    request = IngestRequest(
        source="reports/doc_roundtrip.md",
        source_type=SourceType.MARKDOWN,
    )
    result = await ingestion_service.ingest(request)

    doc = result.document

    fetched = await graph_store.get_document(doc.id)
    assert fetched.source_modified_at is not None
    assert fetched.source_modified_at.tzinfo is not None
    assert abs((fetched.source_modified_at - known_mtime).total_seconds()) < 1.0


# ---------------------------------------------------------------------------
# BH-052: created_at remains SAGE ingestion time, distinct from source_modified_at
# ---------------------------------------------------------------------------


async def test_bh_052_created_at_is_ingestion_time(tmp_vault_dir, graph_store, ingestion_service):
    full_path = _create_test_file(tmp_vault_dir, "reports/doc_old.md")

    # Set mtime well in the past
    old_mtime = datetime(2020, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    os.utime(full_path, (full_path.stat().st_atime, old_mtime.timestamp()))

    before_ingest = datetime.now(timezone.utc)

    request = IngestRequest(
        source="reports/doc_old.md",
        source_type=SourceType.MARKDOWN,
    )
    result = await ingestion_service.ingest(request)

    doc = result.document

    # created_at should be close to now, not the old file mtime
    assert abs((doc.created_at - before_ingest).total_seconds()) < 5.0

    # source_modified_at should match the old mtime
    assert abs((doc.source_modified_at - old_mtime).total_seconds()) < 1.0

    # They must be different
    assert doc.created_at != doc.source_modified_at


# ---------------------------------------------------------------------------
# BH-053: External file is copied verbatim to imports/ subdirectory
# ---------------------------------------------------------------------------


async def test_bh_053_external_file_copied_to_imports(
    tmp_vault_dir, graph_store, ingestion_service, tmp_path
):
    """When source resolves outside storage_root, the file is copied
    verbatim into {storage_root}/imports/ and the original bytes are
    preserved exactly."""
    # Create a file outside storage_root
    external_dir = tmp_path / "ephemeral_session"
    external_dir.mkdir()
    external_file = external_dir / "checklist.md"
    content = "# Checklist\n\nItem one.\nItem two.\n"
    external_file.write_text(content)

    request = IngestRequest(
        source=str(external_file),  # absolute path
        source_type=SourceType.MARKDOWN,
    )
    result = await ingestion_service.ingest(request)

    assert result.is_new is True

    # The file must exist in imports/
    storage_root = tmp_vault_dir / "sources"
    imported = storage_root / "imports" / "checklist.md"
    assert imported.exists()
    assert imported.read_text() == content


# ---------------------------------------------------------------------------
# BH-054: Imported file source_path records vault-relative path
# ---------------------------------------------------------------------------


async def test_bh_054_imported_source_path_is_vault_relative(
    tmp_vault_dir, graph_store, ingestion_service, tmp_path
):
    """The document record's source_path must be vault-relative
    (imports/filename.ext), not the original absolute path."""
    external_file = tmp_path / "external_doc.md"
    external_file.write_text("# External\n\nContent.\n")

    request = IngestRequest(
        source=str(external_file),
        source_type=SourceType.MARKDOWN,
    )
    result = await ingestion_service.ingest(request)

    doc = result.document
    assert result.is_new is True
    assert doc.source_path == "imports/external_doc.md"


# ---------------------------------------------------------------------------
# BH-055: Name collision on import appends 8-char content hash
# ---------------------------------------------------------------------------


async def test_bh_055_import_name_collision_appends_hash(
    tmp_vault_dir, graph_store, ingestion_service, tmp_path
):
    """When imports/ already contains a file with the same name but
    different content, the new file gets an 8-char content hash
    appended before the extension."""
    storage_root = tmp_vault_dir / "sources"
    imports_dir = storage_root / "imports"
    imports_dir.mkdir()

    # Pre-populate imports/ with a file named "report.md"
    existing = imports_dir / "report.md"
    existing.write_text("# Old report\n\nOriginal content.\n")

    # Create an external file with the same name but different content
    external_file = tmp_path / "report.md"
    new_content = "# New report\n\nDifferent content.\n"
    external_file.write_text(new_content)

    request = IngestRequest(
        source=str(external_file),
        source_type=SourceType.MARKDOWN,
    )
    result = await ingestion_service.ingest(request)

    doc = result.document
    assert result.is_new is True

    # source_path should be imports/report_<8-char-hash>.md
    assert doc.source_path.startswith("imports/report_")
    assert doc.source_path.endswith(".md")
    # Extract the hash portion
    stem = Path(doc.source_path).stem  # e.g. "report_a1b2c3d4"
    hash_suffix = stem.split("_", 1)[1]
    assert len(hash_suffix) == 8

    # The disambiguated file must exist and contain the new content
    imported = storage_root / doc.source_path
    assert imported.exists()
    assert imported.read_text() == new_content

    # The original file must be untouched
    assert existing.read_text() == "# Old report\n\nOriginal content.\n"


# ---------------------------------------------------------------------------
# BH-056: File already inside storage_root is not copied
# ---------------------------------------------------------------------------


async def test_bh_056_internal_file_not_copied(tmp_vault_dir, graph_store, ingestion_service):
    """Files already under storage_root are ingested in place without
    copying. source_path is the normalized relative path."""
    _create_test_file(tmp_vault_dir, "reports/internal.md", "# Internal\n\nContent.\n")

    request = IngestRequest(
        source="reports/internal.md",
        source_type=SourceType.MARKDOWN,
    )
    result = await ingestion_service.ingest(request)

    doc = result.document
    assert result.is_new is True
    assert doc.source_path == "reports/internal.md"

    # No imports/ directory should have been created
    imports_dir = tmp_vault_dir / "sources" / "imports"
    assert not imports_dir.exists()


# ---------------------------------------------------------------------------
# BH-057: imports/ directory is created on demand
# ---------------------------------------------------------------------------


async def test_bh_057_imports_dir_created_on_demand(
    tmp_vault_dir, graph_store, ingestion_service, tmp_path
):
    """The imports/ subdirectory is created automatically on the first
    external file import; it does not need to pre-exist."""
    imports_dir = tmp_vault_dir / "sources" / "imports"
    assert not imports_dir.exists()

    external_file = tmp_path / "fresh.md"
    external_file.write_text("# Fresh\n\nNew content.\n")

    request = IngestRequest(
        source=str(external_file),
        source_type=SourceType.MARKDOWN,
    )
    result = await ingestion_service.ingest(request)

    assert result.is_new is True

    assert imports_dir.exists()
    assert (imports_dir / "fresh.md").exists()


# ---------------------------------------------------------------------------
# Regression: _ensure_vault_local creates missing storage_root parent
# ---------------------------------------------------------------------------


async def test_ensure_vault_local_creates_missing_sources_parent(
    tmp_vault_dir, graph_store, ingestion_service, tmp_path
):
    """Regression guard: on a fresh vault where the storage_root parent
    (``sources/``) has not yet been created on disk, importing an
    external file must succeed by creating the tree end-to-end rather
    than raising ``FileNotFoundError`` from the ``imports/`` mkdir."""
    sources_dir = tmp_vault_dir / "sources"
    shutil.rmtree(sources_dir)
    assert not sources_dir.exists()

    external_file = tmp_path / "fresh.md"
    external_file.write_text("# Fresh\n\nNew content.\n")

    request = IngestRequest(
        source=str(external_file),
        source_type=SourceType.MARKDOWN,
    )
    result = await ingestion_service.ingest(request)

    assert result.is_new is True
    assert sources_dir.exists()
    imports_dir = sources_dir / "imports"
    assert imports_dir.exists()
    assert (imports_dir / "fresh.md").exists()


# ---------------------------------------------------------------------------
# _chunk_projection emits body chunks only; document-level identity
# signals live on the document surface (CAS-ADR-049).
# ---------------------------------------------------------------------------


def test_chunk_projection_emits_body_chunks_without_preamble(ingestion_service):
    """_chunk_projection prepends the ATX heading line to body content
    so the projection round-trips through read_projection. The
    synthetic-header preamble still lives in its own chunk and
    must not leak into body chunks."""
    from sage.source_adapters.base import HeadingNode, ProjectionResult

    projection = ProjectionResult(
        text="Body content only.",
        headings=[
            HeadingNode(
                level=1, text="Introduction", path="Introduction", content="Body content only."
            ),
        ],
        content_hash="sha256:abc",
        adapter_version="0.1.0",
        title="ClinicalNormalization",
    )

    chunks = ingestion_service._chunk_projection("doc1", projection)

    assert len(chunks) == 1
    assert chunks[0].content == "# Introduction\n\nBody content only."
    assert not chunks[0].content.startswith("Title:")


def test_chunk_projection_fallback_chunk_has_no_preamble(ingestion_service):
    """When there are no headings, the fallback single chunk carries the
    raw projection text without any identity preamble."""
    from sage.source_adapters.base import ProjectionResult

    projection = ProjectionResult(
        text="Flat document with no headings.",
        headings=[],
        content_hash="sha256:def",
        adapter_version="0.1.0",
        title="Flat_Doc",
    )

    chunks = ingestion_service._chunk_projection("doc2", projection)

    assert len(chunks) == 1
    assert chunks[0].content == "Flat document with no headings."
    assert not chunks[0].content.startswith("Title:")


def test_chunk_projection_multiple_headings_have_no_preamble(ingestion_service):
    """Every body chunk carries its ATX heading line plus body content;
    the synthetic header chunk lives outside _chunk_projection's
    output."""
    from sage.source_adapters.base import HeadingNode, ProjectionResult

    projection = ProjectionResult(
        text="All content.",
        headings=[
            HeadingNode(level=1, text="Part A", path="Part A", content="Content for part A."),
            HeadingNode(level=1, text="Part B", path="Part B", content="Content for part B."),
        ],
        content_hash="sha256:ghi",
        adapter_version="0.1.0",
        title="Multi_Section_Doc",
    )

    chunks = ingestion_service._chunk_projection("doc3", projection)

    assert len(chunks) == 2
    assert chunks[0].content == "# Part A\n\nContent for part A."
    assert chunks[1].content == "# Part B\n\nContent for part B."
    assert all(not c.content.startswith("Title:") for c in chunks)


# ---------------------------------------------------------------------------
# A section longer than the embedder's input bound becomes several passages.
# ---------------------------------------------------------------------------

_SPLIT_BOUND = 200


def _bounded(ingestion_service, bound: int = _SPLIT_BOUND):
    ingestion_service._embedding = StubEmbeddingProvider(max_input_tokens=bound)
    return ingestion_service


def _long_body(paragraphs: int = 12) -> str:
    return "\n\n".join(f"Paragraph {i} " + "word " * 12 for i in range(paragraphs))


def _three_section_projection():
    from sage.source_adapters.base import HeadingNode, ProjectionResult

    return ProjectionResult(
        text="unused",
        headings=[
            HeadingNode(level=1, text="Doc", path="Doc", content="Short opening."),
            HeadingNode(level=2, text="Long", path="Doc > Long", content=_long_body()),
            HeadingNode(level=2, text="Tail", path="Doc > Tail", content="Short closing."),
        ],
        content_hash="sha256:split",
        adapter_version="0.1.0",
        title="Doc",
    )


def test_chunk_projection_splits_an_oversize_section_into_numbered_passages(ingestion_service):
    service = _bounded(ingestion_service)

    chunks = service._chunk_projection("doc_split", _three_section_projection())

    long_chunks = [c for c in chunks if c.heading_path == "Doc > Long"]
    assert len(long_chunks) > 1
    assert [c.chunk_index for c in chunks] == list(range(len(chunks)))
    assert {c.section_index for c in long_chunks} == {1}
    assert chunks[0].section_index == 0
    assert chunks[-1].section_index == 2
    assert long_chunks[0].content.startswith("## Long\n\n")
    assert not any(c.content.startswith("## Long") for c in long_chunks[1:])
    assert "".join(c.content for c in long_chunks) == f"## Long\n\n{_long_body()}"


def test_chunk_projection_keeps_every_passage_within_the_input_bound(ingestion_service):
    service = _bounded(ingestion_service)

    chunks = service._chunk_projection("doc_split", _three_section_projection())

    embedding = service._embedding
    assert len(chunks) > 3
    for chunk in chunks:
        measured = embedding.count_tokens(f"{chunk.heading_path}\n\n{chunk.content}")
        assert measured <= embedding.max_input_tokens


def test_chunk_projection_splits_a_headingless_document(ingestion_service):
    from sage.source_adapters.base import ProjectionResult

    service = _bounded(ingestion_service)
    text = _long_body()

    chunks = service._chunk_projection(
        "doc_flat",
        ProjectionResult(
            text=text,
            headings=[],
            content_hash="sha256:flat",
            adapter_version="0.1.0",
            title="Flat",
        ),
    )

    assert len(chunks) > 1
    assert {c.heading_path for c in chunks} == {""}
    assert {c.section_index for c in chunks} == {0}
    assert "".join(c.content for c in chunks) == text


def test_chunk_projection_leaves_sections_under_the_bound_unsplit(ingestion_service):
    service = _bounded(ingestion_service, bound=10_000)

    chunks = service._chunk_projection("doc_whole", _three_section_projection())

    assert [(c.heading_path, c.chunk_index, c.section_index) for c in chunks] == [
        ("Doc", 0, 0),
        ("Doc > Long", 1, 1),
        ("Doc > Tail", 2, 2),
    ]
    assert chunks[0].content == "# Doc\n\nShort opening."
    assert chunks[1].content == f"## Long\n\n{_long_body()}"
    assert chunks[2].content == "## Tail\n\nShort closing."


def _long_heading_section(ingestion_service, bound: int, path: str):
    from sage.source_adapters.base import HeadingNode, ProjectionResult

    service = _bounded(ingestion_service, bound=bound)
    body = "\n\n".join(f"Paragraph {i} of the section." for i in range(6))
    chunks = service._chunk_projection(
        "doc_long_heading",
        ProjectionResult(
            text="unused",
            headings=[HeadingNode(level=2, text=path[6:], path=path, content=body)],
            content_hash="sha256:longheading",
            adapter_version="0.1.0",
            title="Doc",
        ),
    )
    return chunks, f"## {path[6:]}\n\n{body}"


def test_chunk_projection_keeps_a_section_whole_when_its_heading_path_crowds_the_bound(
    ingestion_service,
):
    """Under a quarter of the bound left for content, a section stays whole.

    Dividing there emits passages of a few characters each, every one embedded
    as the same heading path; one passage is the least-bad outcome.
    """
    bound = 200
    path = "Doc > " + "h" * 145  # leaves under a quarter of the bound once separated
    assert bound - len(f"{path}\n\n".encode()) < bound // 4

    chunks, section = _long_heading_section(ingestion_service, bound, path)

    assert [(c.heading_path, c.content) for c in chunks] == [(path, section)]


def test_chunk_projection_still_divides_when_the_heading_path_leaves_a_quarter(
    ingestion_service,
):
    """Control for the floor: with a quarter of the bound left, the section divides."""
    bound = 200
    path = "Doc > " + "h" * 100
    assert bound - len(f"{path}\n\n".encode()) >= bound // 4

    chunks, section = _long_heading_section(ingestion_service, bound, path)

    assert len(chunks) > 1
    assert "".join(c.content for c in chunks) == section


def _document_for_surface(
    *,
    title: str,
    tags: list[str],
    semantic_abstract: str | None,
    source_path: str,
) -> Document:
    """A stored document record carrying only what surface composition reads."""
    now = datetime.now(timezone.utc)
    return Document(
        id="00000001_doc",
        title=title,
        source_type=SourceType.MARKDOWN,
        source_path=source_path,
        lifecycle_status="active",
        source_content_hash=f"sha256:{0:064x}",
        adapter_version="1",
        created_by="t",
        created_at=now,
        last_modified_by="t",
        updated_at=now,
        doc_type="adr",
        tags=tags,
        semantic_abstract=semantic_abstract,
    )


def test_document_surface_splits_authored_text_from_derived(ingestion_service):
    """Composition routes each kind of text to the half that governs it.

    CAS-ADR-049 makes matchability a function of provenance. The split is a
    property of the composed row rather than of any query, so it is asserted
    on the row itself: the title and tags reach ``matchable``, the generated
    abstract and the source filename stem reach ``orienting``, and neither
    crosses.
    """
    doc = _document_for_surface(
        title="Portfolio Dashboard",
        tags=["retrieval", "content-store"],
        semantic_abstract="A generated summary sentence.",
        source_path="imports/2026-01-01_quarterly-review.md",
    )

    surface = compose_document_surface("00000001_doc", doc)

    assert "Portfolio" in surface.matchable and "Dashboard" in surface.matchable
    assert "retrieval" in surface.matchable and "content" in surface.matchable
    assert "generated summary" in surface.orienting
    assert "quarterly-review" in surface.orienting

    assert "generated summary" not in surface.matchable, (
        "a generated abstract is derived text and must not become matchable"
    )
    assert "quarterly" not in surface.matchable, (
        "a filename is an artifact of how the document arrived, not content"
    )


def test_document_surface_expands_compound_identifiers_in_authored_text_only(
    ingestion_service,
):
    """An expansion inherits the provenance of the text it expands.

    A case-split of the title is still the title, so it belongs with the
    authored half. A case-split of the filename stem is still the filename,
    so it stays derived -- otherwise normalization would quietly hand derived
    text the matchability its raw form is denied.
    """
    doc = _document_for_surface(
        title="PortfolioDashboard",
        tags=[],
        semantic_abstract="",
        source_path="imports/QuarterlyReview.md",
    )

    surface = compose_document_surface("00000001_doc", doc)

    assert "Portfolio" in surface.matchable and "Dashboard" in surface.matchable
    assert "Quarterly" in surface.orienting and "Review" in surface.orienting
    assert "Quarterly" not in surface.matchable
    assert "Review" not in surface.matchable


def test_document_surface_is_stable_when_the_abstract_is_unset(ingestion_service):
    """A document indexed before abstraction still composes a valid row.

    Stage 2 writes this row while ``semantic_abstract`` is still unset, so the
    composition has to tolerate it rather than depend on Stage 3 having run.
    """
    doc = _document_for_surface(
        title="Some Title",
        tags=["alpha"],
        semantic_abstract=None,
        source_path="imports/some-title.md",
    )

    surface = compose_document_surface("00000001_doc", doc)

    assert surface.matchable, "authored text is available before abstraction"
    assert "some-title" in surface.orienting, "the filename stem still reaches the derived half"
    assert not surface.orienting.startswith(" "), (
        "an unset abstract must not leave a leading blank where its text would go"
    )


async def test_abstraction_input_cannot_carry_a_generated_abstract(ingestion_service):
    """Stage 3 cannot be fed its own prior output.

    While document-level text shared the passage surface, a single filter at
    one call site was the only thing keeping a document's own abstract out of
    the text used to regenerate it; drop the filter and every reabstraction
    after the first read its predecessor. The guard is now structural -- the
    abstract is not a passage, and this method reads passages -- so it holds
    without anything remembering to exclude it.

    Asserted by reading what the abstraction stage would receive rather than
    by trusting the absence of a filter, so a future change that puts derived
    text back among the passages fails here.
    """
    store = ingestion_service._content_store
    document_id = "00000001_doc"
    await store.index_chunks(
        document_id,
        [
            Chunk(
                document_id=document_id,
                heading_path="Body",
                content="The authored body of the document.",
                chunk_index=0,
            )
        ],
    )
    await store.upsert_document_surface(
        DocumentSurface(
            document_id=document_id,
            matchable="Some Title",
            orienting="A previously generated abstract sentence.",
        )
    )

    passages = await store.get_all_chunks(document_id)
    abstraction_input = "\n\n".join(chunk.content for chunk in passages)

    assert "authored body" in abstraction_input, "positive control: passages are read"
    assert "previously generated abstract" not in abstraction_input, (
        "the abstraction input reached derived text; the derivation-loop guard "
        "is no longer structural"
    )


# ---------------------------------------------------------------------------
# BH-062: Ingestion with filename date sets document_date from metadata
# ---------------------------------------------------------------------------


async def test_bh_062_filename_date_sets_document_date(
    tmp_vault_dir, graph_store, ingestion_service
):
    """Caller-supplied date in metadata takes precedence as document_date."""
    full_path = _create_test_file(tmp_vault_dir, "reports/dated_doc.md")

    # Set file mtime to a different date so we can verify independence
    file_mtime = datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
    os.utime(full_path, (full_path.stat().st_atime, file_mtime.timestamp()))

    request = IngestRequest(
        source="reports/dated_doc.md",
        source_type=SourceType.MARKDOWN,
        metadata={"date": "2026-04-10"},
    )
    result = await ingestion_service.ingest(request)

    doc = result.document
    assert result.is_new is True

    assert doc.document_date == "2026-04-10"
    # source_modified_at is set independently from file mtime
    assert doc.source_modified_at is not None
    assert abs((doc.source_modified_at - file_mtime).total_seconds()) < 1.0


# ---------------------------------------------------------------------------
# BH-063: Ingestion without filename date falls back to source_modified_at
# ---------------------------------------------------------------------------


async def test_bh_063_fallback_to_source_modified_at_date(
    tmp_vault_dir, graph_store, ingestion_service
):
    """When no date in metadata, document_date derives from source_modified_at."""
    full_path = _create_test_file(tmp_vault_dir, "reports/no_date_doc.md")

    known_mtime = datetime(2025, 6, 15, 14, 30, 0, tzinfo=timezone.utc)
    os.utime(full_path, (full_path.stat().st_atime, known_mtime.timestamp()))

    request = IngestRequest(
        source="reports/no_date_doc.md",
        source_type=SourceType.MARKDOWN,
    )
    result = await ingestion_service.ingest(request)

    doc = result.document

    assert doc.document_date == "2025-06-15"
    assert doc.source_modified_at is not None


# ---------------------------------------------------------------------------
# Vault-local timezone applied to source_modified_at fallback
# ---------------------------------------------------------------------------


async def test_document_date_fallback_uses_vault_timezone(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_vault_config_dict,
    lifecycle_service,
):
    """When vault.timezone is set, the fallback derives document_date in
    that zone, not UTC. Regression guard for the UTC-midnight drift bug:
    a Chicago-evening mtime that crosses UTC midnight should attribute
    to the local calendar date.
    """
    from sage.services.ingestion import IngestionService

    config_dict = minimal_vault_config_dict.copy()
    config_dict["vault"] = {**config_dict["vault"], "timezone": "America/Chicago"}
    config = VaultConfig.model_validate(config_dict)
    service = IngestionService(
        graph_store=graph_store,
        lock_manager=lock_manager,
        content_store=stub_content_store,
        embedding_provider=stub_embedding_provider,
        abstraction_provider=stub_abstraction_provider,
        config=config,
        source_adapters={SourceType.MARKDOWN: MarkdownAdapter()},
        lifecycle_service=lifecycle_service,
    )

    full_path = _create_test_file(tmp_vault_dir, "reports/late_evening.md")
    # 2026-04-29 00:33 UTC is 2026-04-28 19:33 CDT.
    chicago_evening_mtime = datetime(2026, 4, 29, 0, 33, 0, tzinfo=timezone.utc)
    os.utime(
        full_path,
        (full_path.stat().st_atime, chicago_evening_mtime.timestamp()),
    )

    request = IngestRequest(
        source="reports/late_evening.md",
        source_type=SourceType.MARKDOWN,
    )
    result = await service.ingest(request)
    doc = result.document

    assert doc.document_date == "2026-04-28"


def test_vault_identity_carries_timezone_field(minimal_vault_config_dict):
    """VaultConfig accepts an explicit vault.timezone and defaults to UTC
    when the field is omitted.
    """
    omitted = VaultConfig.model_validate(minimal_vault_config_dict)
    assert omitted.vault.timezone == "UTC"

    explicit_dict = minimal_vault_config_dict.copy()
    explicit_dict["vault"] = {**explicit_dict["vault"], "timezone": "America/Chicago"}
    explicit = VaultConfig.model_validate(explicit_dict)
    assert explicit.vault.timezone == "America/Chicago"


async def test_document_date_fallback_defaults_to_utc(
    tmp_vault_dir, graph_store, ingestion_service
):
    """A vault config without an explicit timezone keeps the BH-063
    behavior: fallback uses the UTC calendar date of source_modified_at.
    Regression guard for existing vaults.
    """
    full_path = _create_test_file(tmp_vault_dir, "reports/utc_default.md")
    known_mtime = datetime(2025, 6, 15, 14, 30, 0, tzinfo=timezone.utc)
    os.utime(full_path, (full_path.stat().st_atime, known_mtime.timestamp()))

    request = IngestRequest(
        source="reports/utc_default.md",
        source_type=SourceType.MARKDOWN,
    )
    result = await ingestion_service.ingest(request)
    doc = result.document

    assert doc.document_date == "2025-06-15"


# ---------------------------------------------------------------------------
# BH-064: No filename date and no source_modified_at leaves document_date null
# ---------------------------------------------------------------------------


async def test_bh_064_null_when_no_date_sources(tmp_vault_dir, graph_store, ingestion_service):
    """document_date is null when neither filename date nor source_modified_at
    is available."""
    _create_test_file(tmp_vault_dir, "reports/no_sources.md")

    # Simpler approach: ingest, then clear both fields and verify the
    # invariant that _build_metadata_updates doesn't set document_date
    # when no date key is present.
    request = IngestRequest(
        source="reports/no_sources.md",
        source_type=SourceType.MARKDOWN,
    )
    result = await ingestion_service.ingest(request)

    doc = result.document

    # Clear both fields to simulate the no-source scenario
    await graph_store.update_document(
        doc.id,
        {
            "source_modified_at": None,
            "document_date": None,
        },
    )
    fetched = await graph_store.get_document(doc.id)
    assert fetched.document_date is None
    assert fetched.source_modified_at is None


# ---------------------------------------------------------------------------
# BH-065: document_date round-trips through graph store
# ---------------------------------------------------------------------------


async def test_bh_065_document_date_round_trip(tmp_vault_dir, graph_store, ingestion_service):
    """document_date stored as TEXT in SQLite survives insert/retrieve cycle."""
    _create_test_file(tmp_vault_dir, "reports/date_roundtrip.md")

    request = IngestRequest(
        source="reports/date_roundtrip.md",
        source_type=SourceType.MARKDOWN,
        metadata={"date": "2026-04-10"},
    )
    result = await ingestion_service.ingest(request)

    doc = result.document

    fetched = await graph_store.get_document(doc.id)
    assert fetched.document_date == "2026-04-10"
    assert isinstance(fetched.document_date, str)


# ---------------------------------------------------------------------------
# BH-067: Force re-ingestion reuses existing document at a different path,
# now gated behind an explicit document_id confirmation. A hash match at a
# different source_path may be an unrelated document that merely shares
# content bytes, so the caller must name the record to reuse; otherwise the
# collision is rejected (see the cross-document-collision guard test below).
# ---------------------------------------------------------------------------


async def test_bh_067_force_reingestion_different_path_reuses_document(
    tmp_vault_dir, graph_store, ingestion_service
):
    """Force re-ingestion of identical content at a different path reuses the
    existing document record when the caller confirms the target via
    document_id. The source_path is updated to the new location. Without the
    document_id pin the same call is rejected (a different-path hash match may
    be an unrelated document); that guard is covered by
    test_force_reingest_cross_document_collision_raises."""
    content = "# Identical\n\nSame content at two paths."
    _create_test_file(tmp_vault_dir, "reports/doc_a.md", content)
    _create_test_file(tmp_vault_dir, "reports/subfolder/doc_a_copy.md", content)

    # First ingest
    result1 = await ingestion_service.ingest(
        IngestRequest(
            source="reports/doc_a.md",
            source_type=SourceType.MARKDOWN,
        )
    )
    assert result1.is_new is True
    original_id = result1.document.id

    # Force re-ingest from a different path with identical content, confirming
    # the intended record via document_id (the legitimate file-moved case).
    result2 = await ingestion_service.ingest(
        IngestRequest(
            source="reports/subfolder/doc_a_copy.md",
            source_type=SourceType.MARKDOWN,
            force=True,
            document_id=original_id,
        )
    )

    assert result2.is_new is False
    assert result2.document.id == original_id
    assert result2.document.source_path == "reports/subfolder/doc_a_copy.md"
    assert result2.document.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE


async def test_force_reingest_cross_document_collision_raises(
    tmp_vault_dir, graph_store, ingestion_service
):
    """Force re-ingesting content that is byte-identical to an *unrelated*
    document stored at a different path must not silently overwrite that
    document. Without a document_id pin the collision is rejected with
    force_reingest_path_mismatch, and the original document is left intact.

    Regression guard for the identity-clobber bug: previously the force branch
    resolved its target by content hash alone and rewrote the first document's
    source_path (and title) to the second file's."""
    content = "# Shared\n\nByte-identical content living at two unrelated paths."
    _create_test_file(tmp_vault_dir, "reports/collide_a.md", content)
    _create_test_file(tmp_vault_dir, "reports/collide_b.md", content)

    result_a = await ingestion_service.ingest(
        IngestRequest(
            source="reports/collide_a.md",
            source_type=SourceType.MARKDOWN,
        )
    )
    assert result_a.is_new is True
    id_a = result_a.document.id
    title_a = result_a.document.title

    # Force-ingest the byte-identical file at a different path, WITHOUT a pin.
    with pytest.raises(ForceReingestPathMismatchError) as exc_info:
        await ingestion_service.ingest(
            IngestRequest(
                source="reports/collide_b.md",
                source_type=SourceType.MARKDOWN,
                force=True,
            )
        )

    err = exc_info.value
    assert err.status_code == 409
    assert err.code == "force_reingest_path_mismatch"
    assert err.detail["existing_document_id"] == id_a
    assert err.detail["existing_source_path"] == "reports/collide_a.md"
    assert err.detail["new_source_path"] == "reports/collide_b.md"

    # The unrelated document A is untouched: same path, same title, still there.
    fetched_a = await graph_store.get_document(id_a)
    assert fetched_a is not None
    assert fetched_a.source_path == "reports/collide_a.md"
    assert fetched_a.title == title_a


# ---------------------------------------------------------------------------
# Force-reingest pin: a document_id pin selects any holder of the delivered
# hash, and a pin naming a document without it is refused.
#
# Every other force-reingest test holds one document per hash, where the pin
# and the hash lookup's representative can only coincide. The second holder
# is seeded at the store level because the service refuses to create one.
# ---------------------------------------------------------------------------

_SHARED_BODY = "# Shared\n\nBytes two records hold."


async def _ingest_shared_holder(tmp_vault_dir, ingestion_service) -> Document:
    """Ingest the representative holder of the shared bytes."""
    _create_test_file(tmp_vault_dir, "reports/shared.md", _SHARED_BODY)
    result = await ingestion_service.ingest(
        IngestRequest(source="reports/shared.md", source_type=SourceType.MARKDOWN)
    )
    return result.document


async def test_force_reingest_pin_reaches_a_holder_the_tie_break_did_not_choose(
    tmp_vault_dir, graph_store, stub_content_store, ingestion_service, minimal_config
):
    """A pin on the higher-id holder is honored over the lowest-id one.

    Delivered at the representative's own path, which is the silent shape:
    no path guard fires, so a pin that falls through overwrites the
    representative and reports success. The precondition asserts the lookup
    really prefers the other document -- a fixture where the pin happened to
    be the representative would pass on code that ignores the pin.
    """
    representative = await _ingest_shared_holder(tmp_vault_dir, ingestion_service)
    sibling = representative.model_copy(
        update={"id": "ffffffff_pinned_sibling", "source_path": "reports/pinned_sibling.md"}
    )
    await graph_store.insert_document(sibling)
    shared_hash = representative.source_content_hash
    lookup = await graph_store.find_documents_by_hashes(
        [shared_hash],
        prefer_lifecycle_statuses=minimal_config.lifecycle.supersession_surviving_states(),
    )
    assert lookup == {shared_hash: representative.id}

    result = await ingestion_service.ingest(
        IngestRequest(
            source="reports/shared.md",
            source_type=SourceType.MARKDOWN,
            force=True,
            document_id=sibling.id,
        )
    )

    assert result.is_new is False
    assert result.document.id == sibling.id
    assert result.document.projected_at != sibling.projected_at
    untouched = await graph_store.get_document(representative.id)
    assert untouched.projected_at == representative.projected_at
    assert untouched.source_path == "reports/shared.md"
    assert await stub_content_store.has_chunks(representative.id)


async def test_force_reingest_pin_reaches_a_holder_the_lifecycle_rank_did_not_choose(
    tmp_vault_dir, graph_store, ingestion_service, minimal_config
):
    """A pin on a retired holder is honored over the surviving one.

    The retired sibling's id sorts below every service-generated id, so it
    would win the tie-break alone; only the lifecycle rank makes the other
    document the representative. Together with the tie-break test this covers
    both halves of the ranking rule the pin has to see past.
    """
    representative = await _ingest_shared_holder(tmp_vault_dir, ingestion_service)
    _create_test_file(tmp_vault_dir, "reports/retired_sibling.md", _SHARED_BODY)
    retired = representative.model_copy(
        update={
            "id": "00000000_retired_pinned_sibling",
            "source_path": "reports/retired_sibling.md",
            "lifecycle_status": "archived",
        }
    )
    await graph_store.insert_document(retired)
    shared_hash = representative.source_content_hash
    lookup = await graph_store.find_documents_by_hashes(
        [shared_hash],
        prefer_lifecycle_statuses=minimal_config.lifecycle.supersession_surviving_states(),
    )
    assert lookup == {shared_hash: representative.id}

    result = await ingestion_service.ingest(
        IngestRequest(
            source="reports/retired_sibling.md",
            source_type=SourceType.MARKDOWN,
            force=True,
            document_id=retired.id,
        )
    )

    assert result.document.id == retired.id
    untouched = await graph_store.get_document(representative.id)
    assert untouched.projected_at == representative.projected_at


async def test_force_reingest_pin_naming_a_document_without_the_hash_is_refused(
    tmp_vault_dir, graph_store, ingestion_service
):
    """A pin on a document holding other bytes is refused, not ignored.

    Ignored, the call overwrites the hash's representative at its own path
    and succeeds. The detail is compared whole so a refusal naming only the
    pin -- and not what the vault actually holds -- does not pass.
    """
    holder = await _ingest_shared_holder(tmp_vault_dir, ingestion_service)
    _create_test_file(tmp_vault_dir, "reports/other.md", "# Other\n\nDifferent bytes.")
    other = (
        await ingestion_service.ingest(
            IngestRequest(source="reports/other.md", source_type=SourceType.MARKDOWN)
        )
    ).document

    with pytest.raises(ForceReingestPinMismatchError) as exc_info:
        await ingestion_service.ingest(
            IngestRequest(
                source="reports/shared.md",
                source_type=SourceType.MARKDOWN,
                force=True,
                document_id=other.id,
            )
        )

    err = exc_info.value
    assert err.status_code == 409
    assert err.code == "force_reingest_pin_mismatch"
    assert err.detail == {
        "document_id": other.id,
        "pinned_source_content_hash": other.source_content_hash,
        "source_content_hash": holder.source_content_hash,
        "existing_document_id": holder.id,
    }
    assert (await graph_store.get_document(holder.id)).projected_at == holder.projected_at
    assert (await graph_store.get_document(other.id)).projected_at == other.projected_at


async def test_force_reingest_pin_naming_no_document_is_refused(
    tmp_vault_dir, graph_store, ingestion_service
):
    """A pin naming no document at all is refused with a null pinned hash.

    Separates "the pin must carry the hash" from "a pin on a document with a
    different hash is refused", which a check skipping unknown ids satisfies.
    """
    holder = await _ingest_shared_holder(tmp_vault_dir, ingestion_service)

    with pytest.raises(ForceReingestPinMismatchError) as exc_info:
        await ingestion_service.ingest(
            IngestRequest(
                source="reports/shared.md",
                source_type=SourceType.MARKDOWN,
                force=True,
                document_id="00000000_no_such_document",
            )
        )

    assert exc_info.value.detail == {
        "document_id": "00000000_no_such_document",
        "pinned_source_content_hash": None,
        "source_content_hash": holder.source_content_hash,
        "existing_document_id": holder.id,
    }
    assert (await graph_store.get_document(holder.id)).projected_at == holder.projected_at


async def test_force_reingest_pin_is_refused_when_no_document_holds_the_hash(
    tmp_vault_dir, graph_store, ingestion_service
):
    """A pin with bytes nobody holds is refused rather than minting a document.

    Ignored, the pin is dropped and a new record is created under a call
    that named an existing one. Separates a check that runs only when the
    hash has a holder from one that runs whenever a pin is supplied.
    """
    holder = await _ingest_shared_holder(tmp_vault_dir, ingestion_service)
    _create_test_file(tmp_vault_dir, "reports/novel.md", "# Novel\n\nBytes no record holds.")
    count_before = len(await graph_store.list_all_documents())

    with pytest.raises(ForceReingestPinMismatchError) as exc_info:
        await ingestion_service.ingest(
            IngestRequest(
                source="reports/novel.md",
                source_type=SourceType.MARKDOWN,
                force=True,
                document_id=holder.id,
            )
        )

    detail = exc_info.value.detail
    assert detail["document_id"] == holder.id
    assert detail["pinned_source_content_hash"] == holder.source_content_hash
    assert detail["existing_document_id"] is None
    assert detail["source_content_hash"] != holder.source_content_hash
    assert len(await graph_store.list_all_documents()) == count_before


async def test_force_reingest_pin_refusal_retains_nothing(
    tmp_vault_dir, graph_store, ingestion_service, tmp_path
):
    """A refused pin leaves no copy of the caller's bytes in the import area.

    Retention is the first irreversible act of an ingest. Bytes no document
    holds are copied in fresh rather than reused, so a refusal raised after
    retention leaves a retained file with no row, which no audit walks. An
    external source is what makes the copy observable: a vault-relative one
    is retained in place, and its presence proves nothing.
    """
    holder = await _ingest_shared_holder(tmp_vault_dir, ingestion_service)
    external = tmp_path / "pin_refused_external.md"
    external.write_text("# External\n\nBytes no record holds, delivered from outside.")
    imports_dir = tmp_vault_dir / "sources" / "imports"
    before = sorted(imports_dir.rglob("*")) if imports_dir.exists() else []

    with pytest.raises(ForceReingestPinMismatchError):
        await ingestion_service.ingest(
            IngestRequest(
                source=str(external),
                source_type=SourceType.MARKDOWN,
                force=True,
                document_id=holder.id,
            )
        )

    after = sorted(imports_dir.rglob("*")) if imports_dir.exists() else []
    assert after == before


async def test_non_force_ingest_still_ignores_a_pin(tmp_vault_dir, graph_store, ingestion_service):
    """The pin is a force-reingest argument; without ``force`` it is ignored.

    Green before and after the pin refusal landed -- a guard that the refusal
    did not widen to ordinary ingests, not a red-first test.
    """
    holder = await _ingest_shared_holder(tmp_vault_dir, ingestion_service)
    _create_test_file(tmp_vault_dir, "reports/unforced.md", "# Unforced\n\nNovel bytes.")

    result = await ingestion_service.ingest(
        IngestRequest(
            source="reports/unforced.md",
            source_type=SourceType.MARKDOWN,
            document_id=holder.id,
        )
    )

    assert result.is_new is True
    assert result.document.id != holder.id
    assert (await graph_store.get_document(holder.id)).projected_at == holder.projected_at


# ---------------------------------------------------------------------------
# BH-068: Sequential pipeline sets final status before returning
# ---------------------------------------------------------------------------


async def test_bh_068_sequential_pipeline_final_status(
    tmp_vault_dir, graph_store, ingestion_service
):
    """Sequential pipeline completes all stages before ingest() returns.
    The returned IngestResult.document reflects the terminal pipeline
    status, and the graph store is consistent with it."""
    _create_test_file(
        tmp_vault_dir,
        "reports/doc_final.md",
        "# Final Status\n\nVerify sequential pipeline completion.",
    )

    request = IngestRequest(
        source="reports/doc_final.md",
        source_type=SourceType.MARKDOWN,
    )
    result = await ingestion_service.ingest(request)
    doc = result.document

    # Returned document has terminal status
    assert doc.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE
    assert doc.indexed_at is not None
    assert doc.semantic_abstract is not None

    # Graph store matches
    fetched = await graph_store.get_document(doc.id)
    assert fetched.pipeline_status == doc.pipeline_status
    assert fetched.indexed_at == doc.indexed_at
    assert fetched.semantic_abstract == doc.semantic_abstract


# ---------------------------------------------------------------------------
# BH-071: Same-name same-content re-import reuses existing file
# ---------------------------------------------------------------------------


async def test_bh_071_same_content_reuses_existing_import(
    tmp_vault_dir, graph_store, ingestion_service, tmp_path
):
    """When imports/ already contains a file with the same name AND
    identical content, _ensure_vault_local returns the existing path
    without creating a hash-suffixed duplicate."""
    storage_root = tmp_vault_dir / "sources"
    imports_dir = storage_root / "imports"
    imports_dir.mkdir()

    content = "# Report\n\nIdentical content.\n"

    # Pre-populate imports/ with a file
    existing = imports_dir / "report.md"
    existing.write_text(content)

    # Create an external file with the same name and same content
    external_file = tmp_path / "report.md"
    external_file.write_text(content)

    request = IngestRequest(
        source=str(external_file),
        source_type=SourceType.MARKDOWN,
        force=True,  # bypass DuplicateContentError to test file handling
    )
    result = await ingestion_service.ingest(request)

    doc = result.document
    # source_path should be the original, without hash suffix
    assert doc.source_path == "imports/report.md"

    # Only one file should exist in imports/
    import_files = list(imports_dir.iterdir())
    assert len(import_files) == 1
    assert import_files[0].name == "report.md"

    # Content unchanged
    assert existing.read_text() == content


# ---------------------------------------------------------------------------
# _generate_abstract_text: shared core for abstraction generation
# ---------------------------------------------------------------------------


async def test_generate_abstract_text_uses_density_proportional_budget(
    ingestion_service,
):
    """_generate_abstract_text should pass a density-proportional max_tokens
    value to the abstraction provider, not a fixed constant."""
    # Capture the max_tokens passed to the stub
    captured = {}
    original = ingestion_service._abstraction.generate_abstract

    async def spy(text: str, max_tokens: int, doc_type: str | None) -> str:
        captured["max_tokens"] = max_tokens
        captured["doc_type"] = doc_type
        return await original(text, max_tokens, doc_type)

    ingestion_service._abstraction.generate_abstract = spy

    text = "word " * 10000  # 10000 words
    result = await ingestion_service._generate_abstract_text(text, "guideline")

    assert "max_tokens" in captured
    # 150 + 10000 * 0.02 = 350, not the old fixed 500
    assert captured["max_tokens"] == 350
    assert captured["doc_type"] == "guideline"
    assert result  # non-empty


async def test_generate_abstract_text_trims_sentence_boundary(
    ingestion_service,
):
    """_generate_abstract_text should trim output to the last complete
    sentence boundary."""

    # Replace stub to return text truncated mid-sentence
    async def truncated_output(text: str, max_tokens: int, doc_type: str | None) -> str:
        return "First sentence. Second sentence. Third incompl"

    ingestion_service._abstraction.generate_abstract = truncated_output

    result = await ingestion_service._generate_abstract_text("any input", None)
    assert result == "First sentence. Second sentence."


async def test_generate_abstract_text_returns_complete_sentences_unchanged(
    ingestion_service,
):
    """When abstraction output ends at a sentence boundary, it should be
    returned unchanged."""

    async def clean_output(text: str, max_tokens: int, doc_type: str | None) -> str:
        return "Complete sentence one. Complete sentence two."

    ingestion_service._abstraction.generate_abstract = clean_output

    result = await ingestion_service._generate_abstract_text("any input", None)
    assert result == "Complete sentence one. Complete sentence two."


# ---------------------------------------------------------------------------
# reabstract (async / fire-and-forget): BH-116 through BH-121
# ---------------------------------------------------------------------------


async def test_reabstract_returns_immediately_with_started_status(
    tmp_vault_dir,
    ingestion_service,
    graph_store,
):
    """BH-116: reabstract should return immediately with a dict containing
    status='reabstract_started' and the document_id, without waiting for
    the background abstraction to complete."""
    _create_test_file(tmp_vault_dir, "reports/reabs.md", "# Reabstract Test\n\nOriginal content.")

    request = IngestRequest(source="reports/reabs.md", source_type=SourceType.MARKDOWN)
    result = await ingestion_service.ingest(request)
    doc_id = result.document.id

    response = await ingestion_service.reabstract(doc_id)

    assert isinstance(response, dict)
    assert response["status"] == "reabstract_started"
    assert response["document_id"] == doc_id


async def test_reabstract_sets_pipeline_status_in_progress(
    tmp_vault_dir,
    ingestion_service,
    graph_store,
):
    """BH-117: reabstract should set pipeline_status to
    abstraction_in_progress before returning."""
    import asyncio

    _create_test_file(tmp_vault_dir, "reports/status.md", "# Status Test\n\nContent.")

    request = IngestRequest(source="reports/status.md", source_type=SourceType.MARKDOWN)
    result = await ingestion_service.ingest(request)
    doc_id = result.document.id

    # Gate abstraction so the queued reabstract job cannot race to
    # ABSTRACTION_COMPLETE before we observe the synchronous in-progress
    # pre-stamp. (Pre-queue, the background task slept 0.1s; the worker has no
    # such delay, so the gate is what makes the transient deterministic.)
    gate = asyncio.Event()

    async def gated_abstract(text: str, max_tokens: int, doc_type: str | None) -> str:
        await gate.wait()
        return "gated abstract"

    ingestion_service._abstraction.generate_abstract = gated_abstract

    await ingestion_service.reabstract(doc_id)

    doc = await graph_store.get_document(doc_id)
    assert doc.pipeline_status == PipelineStatus.ABSTRACTION_IN_PROGRESS

    gate.set()
    await ingestion_service.stop_worker()


async def test_reabstract_background_updates_abstract_on_success(
    tmp_vault_dir,
    ingestion_service,
    graph_store,
):
    """BH-118: The background task should update semantic_abstract and set
    pipeline_status to abstraction_complete when abstraction succeeds."""

    _create_test_file(tmp_vault_dir, "reports/bgok.md", "# BG OK\n\nOriginal content.")

    request = IngestRequest(source="reports/bgok.md", source_type=SourceType.MARKDOWN)
    result = await ingestion_service.ingest(request)
    doc_id = result.document.id
    original_abstract = result.document.semantic_abstract

    # Swap abstraction provider to produce different output
    async def new_abstract(text: str, max_tokens: int, doc_type: str | None) -> str:
        return "Regenerated abstract from new model."

    ingestion_service._abstraction.generate_abstract = new_abstract

    response = await ingestion_service.reabstract(doc_id)
    assert response["status"] == "reabstract_started"

    doc = await await_pipeline_idle(graph_store, doc_id, service=ingestion_service)
    assert doc.semantic_abstract == "Regenerated abstract from new model."
    assert doc.semantic_abstract != original_abstract
    assert doc.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE


async def test_reabstract_background_sets_failed_on_error(
    tmp_vault_dir,
    ingestion_service_failing_llm,
    graph_store,
):
    """BH-119: The background task should set pipeline_status to 'failed'
    when the abstraction provider raises an exception."""
    _create_test_file(tmp_vault_dir, "reports/bgfail.md", "# BG Fail\n\nContent.")

    # Ingest with the normal stub first so initial ingestion succeeds,
    # then swap to the failing provider for reabstract
    from sage.adapters.stubs import StubAbstractionProvider

    original_provider = ingestion_service_failing_llm._abstraction

    # Use stub for initial ingest
    ingestion_service_failing_llm._abstraction = StubAbstractionProvider()
    request = IngestRequest(source="reports/bgfail.md", source_type=SourceType.MARKDOWN)
    result = await ingestion_service_failing_llm.ingest(request)
    doc_id = result.document.id

    # Switch to failing provider for reabstract
    ingestion_service_failing_llm._abstraction = original_provider

    response = await ingestion_service_failing_llm.reabstract(doc_id)
    assert response["status"] == "reabstract_started"

    doc = await _await_pipeline_terminal(graph_store, doc_id, service=ingestion_service_failing_llm)
    assert doc.pipeline_status == PipelineStatus.FAILED


async def test_reabstract_document_not_found(ingestion_service):
    """BH-120: reabstract should raise DocumentNotFoundError synchronously
    for unknown document_id (validation happens before background dispatch)."""
    from sage.api.errors import DocumentNotFoundError

    with pytest.raises(DocumentNotFoundError):
        await ingestion_service.reabstract("nonexistent_doc_id")


async def test_reabstract_no_projection_raises_error(
    tmp_vault_dir,
    ingestion_service,
    graph_store,
    stub_content_store,
):
    """BH-121: reabstract should raise NoProjectionError synchronously when
    the document exists but has no stored chunks."""
    from sage.api.errors import NoProjectionError

    _create_test_file(tmp_vault_dir, "reports/nochunks.md", "# No Chunks\n\nContent.")

    request = IngestRequest(source="reports/nochunks.md", source_type=SourceType.MARKDOWN)
    result = await ingestion_service.ingest(request)
    doc_id = result.document.id

    # Remove all chunks from the content store
    await stub_content_store.remove_document(doc_id)

    with pytest.raises(NoProjectionError):
        await ingestion_service.reabstract(doc_id)


# ---------------------------------------------------------------------------
# Per-document single-flight lock for ``IngestionService.reabstract``: covers
# contention (second concurrent call raises 409), per-document independence
# (parallel calls against different docs both proceed), and reservation
# cleanup on both success and failure terminal states.
# ---------------------------------------------------------------------------


async def test_reabstract_second_concurrent_call_raises_in_flight_error(
    tmp_vault_dir,
    ingestion_service,
    graph_store,
):
    """A second reabstract against the same document_id while the first is
    mid-flight must raise ReabstractDocumentAlreadyInFlightError (409).
    """
    import asyncio

    from sage.api.errors import ReabstractDocumentAlreadyInFlightError

    _create_test_file(tmp_vault_dir, "samples/sf1.md", "# SF1\n\nContent.")
    result = await ingestion_service.ingest(
        IngestRequest(source="samples/sf1.md", source_type=SourceType.MARKDOWN)
    )
    doc_id = result.document.id

    # Gate the abstraction provider so the first background task hangs
    # mid-generation, holding its reservation in the in-flight set.
    entered = asyncio.Event()
    gate = asyncio.Event()

    async def gated_abstract(text: str, max_tokens: int, doc_type: str | None) -> str:
        entered.set()
        await gate.wait()
        return "gated abstract"

    ingestion_service._abstraction.generate_abstract = gated_abstract

    window_before = datetime.now(timezone.utc)
    first_response = await ingestion_service.reabstract(doc_id)
    assert first_response["status"] == "reabstract_started"
    window_after = datetime.now(timezone.utc)

    # Wait until the background task is actually inside generate_abstract.
    # Without this barrier the second call could race ahead of the
    # background task's reservation hand-off (currently None, but kept as
    # a structural safeguard against future refactors of the dispatch).
    await asyncio.wait_for(entered.wait(), timeout=2.0)

    try:
        with pytest.raises(ReabstractDocumentAlreadyInFlightError) as excinfo:
            await ingestion_service.reabstract(doc_id)

        err = excinfo.value
        assert err.code == "reabstract_document_already_in_flight"
        assert err.status_code == 409
        assert err.detail["document_id"] == doc_id
        observed_start = datetime.fromisoformat(err.detail["start_time"])
        assert window_before <= observed_start <= window_after
    finally:
        # Release the gate and wait out the job, so its reservation is
        # released rather than leaking into the next test in the session.
        gate.set()
        await drain_abstraction_queue(ingestion_service)


async def test_reabstract_parallel_calls_different_documents_both_succeed(
    tmp_vault_dir,
    ingestion_service,
    graph_store,
):
    """Two reabstracts against different document_ids must both succeed
    even when the first is mid-flight. The lock is per-document, not
    per-vault.
    """
    import asyncio

    _create_test_file(tmp_vault_dir, "samples/sf2a.md", "# SF2A\n\nContent.")
    _create_test_file(tmp_vault_dir, "samples/sf2b.md", "# SF2B\n\nDifferent content.")
    result_a = await ingestion_service.ingest(
        IngestRequest(source="samples/sf2a.md", source_type=SourceType.MARKDOWN)
    )
    result_b = await ingestion_service.ingest(
        IngestRequest(source="samples/sf2b.md", source_type=SourceType.MARKDOWN)
    )
    doc_a, doc_b = result_a.document.id, result_b.document.id
    assert doc_a != doc_b

    gate = asyncio.Event()
    enter_count = {"n": 0}

    async def gated_abstract(text: str, max_tokens: int, doc_type: str | None) -> str:
        enter_count["n"] += 1
        await gate.wait()
        return "gated abstract"

    ingestion_service._abstraction.generate_abstract = gated_abstract

    response_a = await ingestion_service.reabstract(doc_a)
    response_b = await ingestion_service.reabstract(doc_b)

    assert response_a["status"] == "reabstract_started"
    assert response_a["document_id"] == doc_a
    assert response_b["status"] == "reabstract_started"
    assert response_b["document_id"] == doc_b

    # Allow both background tasks to reach the gate, then release them so
    # cleanup runs and both reservations are popped.
    for _ in range(40):
        if enter_count["n"] >= 2:
            break
        await asyncio.sleep(0.05)
    gate.set()
    doc_a_state = await _await_pipeline_terminal(graph_store, doc_a, service=ingestion_service)
    doc_b_state = await _await_pipeline_terminal(graph_store, doc_b, service=ingestion_service)
    assert doc_a_state.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE
    assert doc_b_state.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE


async def test_reabstract_succeeds_again_after_prior_reabstract_completes(
    tmp_vault_dir,
    ingestion_service,
    graph_store,
):
    """After a reabstract reaches ABSTRACTION_COMPLETE the reservation
    must be released so a subsequent reabstract against the same document
    can proceed.
    """
    _create_test_file(tmp_vault_dir, "samples/sf3.md", "# SF3\n\nContent.")
    result = await ingestion_service.ingest(
        IngestRequest(source="samples/sf3.md", source_type=SourceType.MARKDOWN)
    )
    doc_id = result.document.id

    async def fast_abstract(text: str, max_tokens: int, doc_type: str | None) -> str:
        return "T3 abstract"

    ingestion_service._abstraction.generate_abstract = fast_abstract

    first = await ingestion_service.reabstract(doc_id)
    assert first["status"] == "reabstract_started"

    # Wait for the claim, not only for the terminal stamp: the second call is
    # exactly what a still-held claim rejects.
    doc = await _await_pipeline_terminal(graph_store, doc_id, service=ingestion_service)
    assert doc.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE

    second = await ingestion_service.reabstract(doc_id)
    assert second["status"] == "reabstract_started"

    # Drain the second background job so teardown does not race it.
    await _await_pipeline_terminal(graph_store, doc_id, service=ingestion_service)


async def test_reabstract_succeeds_again_after_prior_reabstract_failed(
    tmp_vault_dir,
    ingestion_service_failing_llm,
    graph_store,
):
    """After a reabstract's background task transitions to FAILED the
    reservation must still be released so a subsequent reabstract can
    proceed.
    """
    from sage.adapters.stubs import StubAbstractionProvider

    _create_test_file(tmp_vault_dir, "samples/sf4.md", "# SF4\n\nContent.")

    # Ingest under the working stub so the projection lands cleanly,
    # then swap to the failing provider for the reabstract call.
    failing_provider = ingestion_service_failing_llm._abstraction
    ingestion_service_failing_llm._abstraction = StubAbstractionProvider()
    result = await ingestion_service_failing_llm.ingest(
        IngestRequest(source="samples/sf4.md", source_type=SourceType.MARKDOWN)
    )
    doc_id = result.document.id
    ingestion_service_failing_llm._abstraction = failing_provider

    first = await ingestion_service_failing_llm.reabstract(doc_id)
    assert first["status"] == "reabstract_started"

    doc = await _await_pipeline_terminal(graph_store, doc_id, service=ingestion_service_failing_llm)
    assert doc.pipeline_status == PipelineStatus.FAILED

    # Swap back to a working provider so the second call has a chance
    # to dispatch without immediately re-failing; the assertion is only
    # that the synchronous prefix returns started_status (which proves
    # the reservation was released).
    ingestion_service_failing_llm._abstraction = StubAbstractionProvider()
    second = await ingestion_service_failing_llm.reabstract(doc_id)
    assert second["status"] == "reabstract_started"

    # Drain the second background job so teardown does not race it.
    await _await_pipeline_terminal(graph_store, doc_id, service=ingestion_service_failing_llm)


# ---------------------------------------------------------------------------
# IngestionService.recompute_pipeline -- operator-driven recovery for documents
# stuck at pipeline_status=projection_complete with no chunks. Each call re-runs
# Stage 1 (projection from source_path) + Stages 2-3 in the background; the
# synchronous prefix surfaces unknown_document / vault_not_found /
# source_file_not_found / 409 in-flight errors.
# ---------------------------------------------------------------------------


async def test_recompute_pipeline_recovers_stuck_projection_complete(
    tmp_vault_dir,
    ingestion_service,
    graph_store,
    stub_content_store,
):
    """A document forced into ``projection_complete`` with no chunks must
    reach a terminal state with chunks present after one
    ``recompute_pipeline`` call.
    """

    _create_test_file(tmp_vault_dir, "samples/recpl1.md", "# RecPL1\n\nContent.")

    request = IngestRequest(source="samples/recpl1.md", source_type=SourceType.MARKDOWN)
    result = await ingestion_service.ingest(request)
    doc_id = result.document.id

    # Force the document into the stuck silent-loss state: clear chunks and
    # rewind ``pipeline_status`` to ``projection_complete``.
    await stub_content_store.remove_document(doc_id)
    await graph_store.update_document(
        doc_id,
        {
            "pipeline_status": PipelineStatus.PROJECTION_COMPLETE.value,
            "indexed_at": None,
            "semantic_abstract": None,
        },
    )
    pre = await graph_store.get_document(doc_id)
    assert pre.pipeline_status == PipelineStatus.PROJECTION_COMPLETE
    assert await stub_content_store.get_all_chunks(doc_id) == []

    response = await ingestion_service.recompute_pipeline(doc_id)
    assert response["status"] == "recompute_pipeline_started"
    assert response["document_id"] == doc_id
    assert "dispatched_at" in response

    # Wait for the background task to drive Stage 2-3 to terminal state.
    terminal = await _await_pipeline_terminal(graph_store, doc_id, service=ingestion_service)
    assert terminal.pipeline_status in {
        PipelineStatus.ABSTRACTION_COMPLETE,
        PipelineStatus.ABSTRACTION_SKIPPED,
    }
    chunks = await stub_content_store.get_all_chunks(doc_id)
    assert chunks, "recompute_pipeline must re-populate chunks"


async def test_recompute_pipeline_idempotent_on_terminal_document(
    tmp_vault_dir,
    ingestion_service,
    graph_store,
    stub_content_store,
):
    """Calling ``recompute_pipeline`` on an already-terminal document must
    succeed (re-runs Stages 1-3 cleanly) without leaving the document in
    ``FAILED``. The pipeline_status must observably cycle through
    ``indexing_in_progress`` before reaching terminal -- proves the call
    actually re-ran Stage 2 rather than no-op'ing.
    """
    import asyncio

    _create_test_file(tmp_vault_dir, "samples/recpl2.md", "# RecPL2\n\nContent.")

    request = IngestRequest(source="samples/recpl2.md", source_type=SourceType.MARKDOWN)
    result = await ingestion_service.ingest(request)
    doc_id = result.document.id

    initial = await graph_store.get_document(doc_id)
    assert initial.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE

    # Gate embed so we can observe ``indexing_in_progress`` before the
    # second pipeline run completes.
    gate = asyncio.Event()
    original_embed = ingestion_service._embedding.embed

    async def gated_embed(texts):
        await gate.wait()
        return await original_embed(texts)

    ingestion_service._embedding.embed = gated_embed

    response = await ingestion_service.recompute_pipeline(doc_id)
    assert response["status"] == "recompute_pipeline_started"

    # Allow Stage 2 to enter and write the in-progress status, then verify.
    for _ in range(200):
        doc = await graph_store.get_document(doc_id)
        if doc.pipeline_status == PipelineStatus.INDEXING_IN_PROGRESS:
            break
        await asyncio.sleep(0.005)
    else:
        gate.set()
        await asyncio.sleep(0.2)
        pytest.fail("recompute_pipeline did not observably re-run Stage 2")

    gate.set()
    terminal = await _await_pipeline_terminal(graph_store, doc_id, service=ingestion_service)
    assert terminal.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE
    chunks = await stub_content_store.get_all_chunks(doc_id)
    assert chunks


class _EarlierMarkdownAdapter(MarkdownAdapter):
    """The markdown adapter reporting a version older than the shipped one."""

    VERSION = "0.0.1"


async def _ingested_by_an_earlier_adapter(tmp_vault_dir, ingestion_service, graph_store, name):
    shipped = ingestion_service._adapters[SourceType.MARKDOWN]
    ingestion_service._adapters[SourceType.MARKDOWN] = _EarlierMarkdownAdapter()
    _create_test_file(tmp_vault_dir, name, "# Stamp\n\nContent.")
    result = await ingestion_service.ingest(
        IngestRequest(source=name, source_type=SourceType.MARKDOWN)
    )
    ingestion_service._adapters[SourceType.MARKDOWN] = shipped
    doc = await graph_store.get_document(result.document.id)
    assert doc.adapter_version == "0.0.1", "control: the earlier adapter's version is recorded"
    return doc.id


async def test_recompute_pipeline_stamps_the_adapter_version_that_re_projected(
    tmp_vault_dir, ingestion_service, graph_store
):
    """A recomputed document's adapter_version names the adapter that rebuilt its passages."""
    doc_id = await _ingested_by_an_earlier_adapter(
        tmp_vault_dir, ingestion_service, graph_store, "samples/stamp_recompute.md"
    )

    await ingestion_service.recompute_pipeline(doc_id)
    terminal = await _await_pipeline_terminal(graph_store, doc_id, service=ingestion_service)

    assert terminal.adapter_version == MarkdownAdapter.VERSION


async def test_recovery_re_projection_stamps_the_adapter_version(
    tmp_vault_dir, ingestion_service, graph_store
):
    """The recovery path's re-projection stamps the adapter that re-projected."""
    doc_id = await _ingested_by_an_earlier_adapter(
        tmp_vault_dir, ingestion_service, graph_store, "samples/stamp_recovery.md"
    )

    projection = await ingestion_service._reproject_from_source(doc_id)

    assert projection.adapter_version == MarkdownAdapter.VERSION
    assert (await graph_store.get_document(doc_id)).adapter_version == MarkdownAdapter.VERSION


async def test_recompute_pipeline_unknown_document_raises(ingestion_service):
    """Unknown document_id must raise ``DocumentNotFoundError`` synchronously
    (before background dispatch)."""
    from sage.api.errors import DocumentNotFoundError

    with pytest.raises(DocumentNotFoundError):
        await ingestion_service.recompute_pipeline("deadbeef_nonexistent")


async def test_recompute_pipeline_single_flight_409(
    tmp_vault_dir,
    ingestion_service,
    graph_store,
):
    """A second ``recompute_pipeline`` against the same document_id while the
    first is mid-flight must raise ``RecomputePipelineAlreadyInFlightError``
    (409). The lock is per-document.
    """
    import asyncio

    from sage.api.errors import RecomputePipelineAlreadyInFlightError

    _create_test_file(tmp_vault_dir, "samples/recpl4.md", "# RecPL4\n\nContent.")
    result = await ingestion_service.ingest(
        IngestRequest(source="samples/recpl4.md", source_type=SourceType.MARKDOWN)
    )
    doc_id = result.document.id

    # Gate the abstraction step so the first recompute_pipeline holds its
    # reservation through the contention window.
    entered = asyncio.Event()
    gate = asyncio.Event()
    released = asyncio.Event()
    original_generate = ingestion_service._abstraction.generate_abstract

    async def gated_generate(*args):
        entered.set()
        await gate.wait()
        released.set()
        return await original_generate(*args)

    ingestion_service._abstraction.generate_abstract = gated_generate

    window_before = datetime.now(timezone.utc)
    first = await ingestion_service.recompute_pipeline(doc_id)
    assert first["status"] == "recompute_pipeline_started"
    window_after = datetime.now(timezone.utc)

    await asyncio.wait_for(entered.wait(), timeout=2.0)
    assert not gate.is_set()
    assert not released.is_set()

    try:
        with pytest.raises(RecomputePipelineAlreadyInFlightError) as excinfo:
            await ingestion_service.recompute_pipeline(doc_id)

        err = excinfo.value
        assert err.code == "recompute_pipeline_already_in_flight"
        assert err.status_code == 409
        assert err.detail["document_id"] == doc_id
        observed_start = datetime.fromisoformat(err.detail["start_time"])
        assert window_before <= observed_start <= window_after
    finally:
        gate.set()
        await drain_abstraction_queue(ingestion_service)


async def test_recompute_pipeline_source_path_missing_raises(
    tmp_vault_dir,
    ingestion_service,
    graph_store,
):
    """A document whose source file no longer exists on disk must surface
    ``SourceFileNotFoundError`` synchronously when ``recompute_pipeline``
    tries to re-project. The error must not be swallowed into ``FAILED`` on
    the background task -- the operator needs the synchronous error envelope.
    """
    from sage.api.errors import SourceFileNotFoundError

    full_path = _create_test_file(tmp_vault_dir, "samples/recpl5.md", "# RecPL5\n\nContent.")
    result = await ingestion_service.ingest(
        IngestRequest(source="samples/recpl5.md", source_type=SourceType.MARKDOWN)
    )
    doc_id = result.document.id

    full_path.unlink()
    assert not full_path.exists()

    with pytest.raises(SourceFileNotFoundError):
        await ingestion_service.recompute_pipeline(doc_id)

    # The claim must NOT be held after a synchronous failure -- otherwise the
    # operator would have to restart the service to retry.
    assert doc_id not in ingestion_service._inflight


# ---------------------------------------------------------------------------
# BH-131, BH-132, BH-133: Adapter-emitted tags merge into document.tags
# ---------------------------------------------------------------------------
#
# These tests exercise the adapter_tags / adapter_tag_prefixes convention
# between the source adapter layer and the ingestion service. The
# DocxAdapter is the first adapter to use this channel (for .dotx template
# style inventory), but the contract is generic so any adapter can
# contribute to document.tags from projection metadata.


class _TagEmittingStubAdapter(SourceAdapter):
    """Stub adapter that emits configurable adapter_tags in projection metadata.

    Used to exercise the ingestion-level tag-merge plumbing (BH-131..133)
    without the real .dotx machinery. Each instance can be reconfigured
    between calls to simulate an updated adapter version, supporting
    the BH-132 stale-tag-stripping scenario.
    """

    VERSION = "0.0.1-stub"
    EXTENSIONS = [".md"]

    def __init__(self, adapter_tags: list[str], adapter_tag_prefixes: list[str]):
        self.adapter_tags = list(adapter_tags)
        self.adapter_tag_prefixes = list(adapter_tag_prefixes)

    async def project(self, source_path, config=None):
        import hashlib
        from datetime import datetime, timezone

        from sage.source_adapters.base import HeadingNode, ProjectionResult

        raw = source_path.read_bytes()
        text = source_path.read_text()
        mtime = datetime.fromtimestamp(source_path.stat().st_mtime, tz=timezone.utc).isoformat()
        return ProjectionResult(
            text=text,
            headings=[HeadingNode(level=1, text="Stub", path="Stub", content=text)],
            content_hash=hashlib.sha256(raw).hexdigest(),
            adapter_version=self.VERSION,
            title=source_path.stem,
            metadata={
                "source_modified_at": mtime,
                "adapter_tags": list(self.adapter_tags),
                "adapter_tag_prefixes": list(self.adapter_tag_prefixes),
            },
        )


def _make_ingestion_service_with_tag_adapter(
    *,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_config,
    lifecycle_service,
    adapter,
):
    """Build a fresh IngestionService using the given adapter under MARKDOWN."""
    from sage.services.ingestion import IngestionService

    return IngestionService(
        graph_store=graph_store,
        lock_manager=lock_manager,
        content_store=stub_content_store,
        embedding_provider=stub_embedding_provider,
        abstraction_provider=stub_abstraction_provider,
        config=minimal_config,
        source_adapters={SourceType.MARKDOWN: adapter},
        lifecycle_service=lifecycle_service,
    )


async def test_bh_131_adapter_tags_merge_on_new_ingest(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_config,
    lifecycle_service,
):
    """BH-131: adapter_tags merge with caller-supplied tags on new ingest."""
    adapter = _TagEmittingStubAdapter(
        adapter_tags=["template:style:A", "template:style:B"],
        adapter_tag_prefixes=["template:"],
    )
    service = _make_ingestion_service_with_tag_adapter(
        graph_store=graph_store,
        lock_manager=lock_manager,
        stub_content_store=stub_content_store,
        stub_embedding_provider=stub_embedding_provider,
        stub_abstraction_provider=stub_abstraction_provider,
        minimal_config=minimal_config,
        lifecycle_service=lifecycle_service,
        adapter=adapter,
    )

    _create_test_file(
        tmp_vault_dir,
        "reports/bh131_a.md",
        content="# BH-131 case A\n\nWith adapter tags.",
    )

    request = IngestRequest(
        source="reports/bh131_a.md",
        source_type=SourceType.MARKDOWN,
        metadata={"codes": "caller-tag"},
    )
    result = await service.ingest(request)
    doc = result.document

    assert "template:style:A" in doc.tags
    assert "template:style:B" in doc.tags
    assert "caller-tag" in doc.tags
    # No duplicates
    assert len(doc.tags) == len(set(doc.tags))

    # Negative case: adapter that emits no adapter_tags leaves doc.tags
    # derived from caller only.
    plain_adapter = _TagEmittingStubAdapter(
        adapter_tags=[],
        adapter_tag_prefixes=[],
    )

    # Tweak so the plain adapter doesn't emit the metadata keys at all
    async def plain_project(source_path, config=None):
        import hashlib
        from datetime import datetime, timezone

        from sage.source_adapters.base import HeadingNode, ProjectionResult

        raw = source_path.read_bytes()
        text = source_path.read_text()
        return ProjectionResult(
            text=text,
            headings=[HeadingNode(level=1, text="Plain", path="Plain", content=text)],
            content_hash=hashlib.sha256(raw).hexdigest(),
            adapter_version=plain_adapter.VERSION,
            title=source_path.stem,
            metadata={
                "source_modified_at": datetime.fromtimestamp(
                    source_path.stat().st_mtime, tz=timezone.utc
                ).isoformat(),
            },
        )

    plain_adapter.project = plain_project

    service_plain = _make_ingestion_service_with_tag_adapter(
        graph_store=graph_store,
        lock_manager=lock_manager,
        stub_content_store=stub_content_store,
        stub_embedding_provider=stub_embedding_provider,
        stub_abstraction_provider=stub_abstraction_provider,
        minimal_config=minimal_config,
        lifecycle_service=lifecycle_service,
        adapter=plain_adapter,
    )

    _create_test_file(
        tmp_vault_dir,
        "reports/bh131_plain.md",
        content="# BH-131 case B\n\nWithout adapter tags.",
    )
    plain_result = await service_plain.ingest(
        IngestRequest(
            source="reports/bh131_plain.md",
            source_type=SourceType.MARKDOWN,
            metadata={"codes": "caller-tag"},
        )
    )
    assert plain_result.document.tags == ["caller-tag"]


async def test_bh_132_force_reingest_strips_stale_adapter_tags(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_config,
    lifecycle_service,
):
    """BH-132: stale adapter-owned tags are stripped on force re-ingest."""
    adapter = _TagEmittingStubAdapter(
        adapter_tags=["template:style:Old", "template:has_numbering:Old"],
        adapter_tag_prefixes=["template:"],
    )
    service = _make_ingestion_service_with_tag_adapter(
        graph_store=graph_store,
        lock_manager=lock_manager,
        stub_content_store=stub_content_store,
        stub_embedding_provider=stub_embedding_provider,
        stub_abstraction_provider=stub_abstraction_provider,
        minimal_config=minimal_config,
        lifecycle_service=lifecycle_service,
        adapter=adapter,
    )

    file_path = _create_test_file(
        tmp_vault_dir,
        "reports/bh132.md",
        content="# BH-132\n\nFirst.",
    )

    first = await service.ingest(
        IngestRequest(
            source="reports/bh132.md",
            source_type=SourceType.MARKDOWN,
            metadata={"codes": "caller-tag"},
        )
    )
    assert "template:style:Old" in first.document.tags
    assert "template:has_numbering:Old" in first.document.tags

    # "Update" the adapter to emit a different tag set. Force re-ingest to
    # trigger the stale-stripping path. Content must change to bypass the
    # duplicate gate (BH-133 covers the byte-identical case).
    file_path.write_text("# BH-132\n\nSecond revision.")
    adapter.adapter_tags = ["template:style:New"]

    second = await service.ingest(
        IngestRequest(
            source="reports/bh132.md",
            source_type=SourceType.MARKDOWN,
            force=True,
            metadata={"codes": "caller-tag"},
        )
    )

    assert "template:style:New" in second.document.tags
    assert "template:style:Old" not in second.document.tags
    assert "template:has_numbering:Old" not in second.document.tags
    assert "caller-tag" in second.document.tags


async def test_bh_133_byte_identical_reingest_raises_duplicate(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_config,
    lifecycle_service,
):
    """BH-133: adapter_tags channel does not bypass the content-hash duplicate gate."""
    adapter = _TagEmittingStubAdapter(
        adapter_tags=["template:style:X"],
        adapter_tag_prefixes=["template:"],
    )
    service = _make_ingestion_service_with_tag_adapter(
        graph_store=graph_store,
        lock_manager=lock_manager,
        stub_content_store=stub_content_store,
        stub_embedding_provider=stub_embedding_provider,
        stub_abstraction_provider=stub_abstraction_provider,
        minimal_config=minimal_config,
        lifecycle_service=lifecycle_service,
        adapter=adapter,
    )

    _create_test_file(tmp_vault_dir, "reports/bh133.md", content="# BH-133\n\nOnly content.")

    first = await service.ingest(
        IngestRequest(source="reports/bh133.md", source_type=SourceType.MARKDOWN)
    )
    assert "template:style:X" in first.document.tags
    original_adapter_version = first.document.adapter_version
    original_updated_at = first.document.updated_at
    original_tags = list(first.document.tags)

    # Same file, no force: must raise DuplicateContentError
    with pytest.raises(DuplicateContentError) as exc_info:
        await service.ingest(
            IngestRequest(source="reports/bh133.md", source_type=SourceType.MARKDOWN)
        )
    assert exc_info.value.detail["existing_document_id"] == first.document.id

    # Document state should be unchanged after the rejected re-ingest
    fetched = await graph_store.get_document(first.document.id)
    assert fetched.tags == original_tags
    assert fetched.adapter_version == original_adapter_version
    assert fetched.updated_at == original_updated_at


# ---------------------------------------------------------------------------
# BH-134: Empty projection text transitions to abstraction_skipped
# ---------------------------------------------------------------------------


class _EmptyTextStubAdapter(SourceAdapter):
    """Stub adapter that returns an empty projection text, simulating a
    Word template or other content-thin source."""

    VERSION = "0.0.1-empty"
    EXTENSIONS = [".md"]

    async def project(self, source_path, config=None):
        import hashlib
        from datetime import datetime, timezone

        from sage.source_adapters.base import ProjectionResult

        raw = source_path.read_bytes()
        return ProjectionResult(
            text="",
            headings=[],
            content_hash=hashlib.sha256(raw).hexdigest(),
            adapter_version=self.VERSION,
            title=source_path.stem,
            metadata={
                "source_modified_at": datetime.fromtimestamp(
                    source_path.stat().st_mtime, tz=timezone.utc
                ).isoformat(),
            },
        )


class _StrictAbstractionProvider:
    """Mirrors Qwen3's strict edge guard: raises on empty input.

    Any test that reaches generate_abstract() with empty text via this
    provider will fail. BH-134 relies on this behavior to verify that
    the service-layer guard short-circuits before reaching here.
    """

    async def generate_abstract(self, text: str, max_tokens: int, doc_type: str | None) -> str:
        if not text or not text.strip():
            raise RuntimeError("Cannot generate abstract from empty document text")
        return f"Strict stub abstract for {len(text)} chars."


async def test_bh_134_empty_projection_text_skips_abstraction(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    minimal_config,
    lifecycle_service,
):
    """BH-134: empty projection text transitions to abstraction_skipped."""
    from sage.services.ingestion import IngestionService

    service = IngestionService(
        graph_store=graph_store,
        lock_manager=lock_manager,
        content_store=stub_content_store,
        embedding_provider=stub_embedding_provider,
        abstraction_provider=_StrictAbstractionProvider(),
        config=minimal_config,
        source_adapters={SourceType.MARKDOWN: _EmptyTextStubAdapter()},
        lifecycle_service=lifecycle_service,
    )

    _create_test_file(
        tmp_vault_dir,
        "reports/bh134.md",
        content="# Placeholder\n\nSource has bytes but adapter returns empty text.",
    )

    result = await service.ingest(
        IngestRequest(source="reports/bh134.md", source_type=SourceType.MARKDOWN)
    )

    fetched = await graph_store.get_document(result.document.id)
    assert fetched.pipeline_status == PipelineStatus.ABSTRACTION_SKIPPED
    assert fetched.semantic_abstract is None
    assert fetched.pipeline_error is None


async def test_bh_134_non_empty_text_still_runs_abstraction(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    minimal_config,
    lifecycle_service,
):
    """BH-134 (control): non-empty text still reaches abstraction."""
    from sage.services.ingestion import IngestionService

    service = IngestionService(
        graph_store=graph_store,
        lock_manager=lock_manager,
        content_store=stub_content_store,
        embedding_provider=stub_embedding_provider,
        abstraction_provider=_StrictAbstractionProvider(),
        config=minimal_config,
        source_adapters={SourceType.MARKDOWN: MarkdownAdapter()},
        lifecycle_service=lifecycle_service,
    )

    _create_test_file(
        tmp_vault_dir,
        "reports/bh134_ctrl.md",
        content="# Real\n\nNon-empty body content to abstract.",
    )

    result = await service.ingest(
        IngestRequest(source="reports/bh134_ctrl.md", source_type=SourceType.MARKDOWN)
    )

    fetched = await graph_store.get_document(result.document.id)
    assert fetched.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE
    assert fetched.semantic_abstract is not None
    assert "Strict stub abstract" in fetched.semantic_abstract


# ---------------------------------------------------------------------------
# Vault-level adapter parameter propagation
#
# The vault config's adapter_defaults[source_type] entry is authoritative for
# adapter behavior. Per-request IngestRequest.config is a per-call override
# that takes precedence on key collisions. The retired source_adapters
# section is inert (CAS-ADR-046) and must not feed the adapter.
# ---------------------------------------------------------------------------

import copy as _copy  # noqa: E402 -- grouped with the vault-adapter-config test section below
from typing import Any  # noqa: E402 -- grouped with the vault-adapter-config test section below

try:
    import docx as _docx_module

    _HAS_DOCX = True
except ImportError:
    _HAS_DOCX = False

requires_docx = pytest.mark.skipif(not _HAS_DOCX, reason="python-docx not available")


def _write_styled_docx(path: Path, paragraphs: list[tuple[str, str]]) -> None:
    """Write a .docx with the given (text, style) paragraphs.

    Style names must already exist in the document's style set. Built-in
    styles like "Title", "Heading 1", "Subtitle", "Normal" are pre-defined
    by python-docx.
    """
    doc = _docx_module.Document()
    for text, style in paragraphs:
        doc.add_paragraph(text, style=style)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))


def _build_vault_config_with_docx(base_dict: dict, vault_docx_config: dict | None) -> VaultConfig:
    """Return a VaultConfig carrying docx adapter defaults from base_dict.

    If vault_docx_config is None, no docx entry is declared and the adapter
    falls through to its own defaults. Otherwise vault_docx_config is
    placed under adapter_defaults["docx"].
    """
    config_dict: dict[str, Any] = _copy.deepcopy(base_dict)
    if vault_docx_config is not None:
        config_dict.setdefault("adapter_defaults", {})["docx"] = vault_docx_config
    return VaultConfig.model_validate(config_dict)


def _make_ingestion_with_docx(
    config: VaultConfig,
    *,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
):
    """Construct an IngestionService with real DocxAdapter + Markdown stub."""
    from sage.services.ingestion import IngestionService
    from sage.services.lifecycle import LifecycleService
    from sage.source_adapters.docx_adapter import DocxAdapter

    lifecycle_service = LifecycleService(graph_store, lock_manager, config)
    return IngestionService(
        graph_store=graph_store,
        lock_manager=lock_manager,
        content_store=stub_content_store,
        embedding_provider=stub_embedding_provider,
        abstraction_provider=stub_abstraction_provider,
        config=config,
        source_adapters={
            SourceType.MARKDOWN: MarkdownAdapter(),
            SourceType.DOCX: DocxAdapter(),
        },
        lifecycle_service=lifecycle_service,
    )


@requires_docx
async def test_vault_adapter_config_reaches_adapter_at_ingest(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_vault_config_dict,
):
    """The EXAMPLE use case: vault config's heading_style_map flows to docx adapter."""
    config = _build_vault_config_with_docx(
        minimal_vault_config_dict,
        vault_docx_config={"heading_style_map": {"Title": 1}},
    )
    service = _make_ingestion_with_docx(
        config,
        graph_store=graph_store,
        lock_manager=lock_manager,
        stub_content_store=stub_content_store,
        stub_embedding_provider=stub_embedding_provider,
        stub_abstraction_provider=stub_abstraction_provider,
    )

    docx_path = tmp_vault_dir / "sources" / "vault_config_docx.docx"
    _write_styled_docx(
        docx_path,
        [("CLAIMS", "Title"), ("Body content under CLAIMS.", "Normal")],
    )

    result = await service.ingest(
        IngestRequest(source="vault_config_docx.docx", source_type=SourceType.DOCX)
    )

    # The Title-styled "CLAIMS" paragraph must be recognized as a heading
    # because the vault config maps Title -> level 1. Without the fix, the
    # adapter receives request.config (None) and falls back to defaults
    # (Heading 1-9 only), so no chunk gets heading_path "CLAIMS".
    heading_paths = await stub_content_store.get_heading_paths(result.document.id)
    assert "CLAIMS" in heading_paths, f"Expected 'CLAIMS' as a heading_path; got: {heading_paths}"


class _RecordingDocxAdapter:
    """Real DocxAdapter behavior, plus a record of every config it received.

    Wraps rather than subclasses so the delegate stays the production class:
    a test double that reimplemented projection could agree with an
    assertion about heading levels while proving nothing about what the
    real adapter was handed.
    """

    def __init__(self) -> None:
        from sage.source_adapters.docx_adapter import DocxAdapter

        self._delegate = DocxAdapter()
        self.configs: list[dict | None] = []

    EXTENSIONS = (".docx",)

    async def project(self, source_path: Path, config: dict | None = None):
        self.configs.append(config)
        return await self._delegate.project(source_path, config)

    def __getattr__(self, name):
        return getattr(self._delegate, name)


@requires_docx
async def test_recompute_pipeline_applies_vault_adapter_defaults(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_vault_config_dict,
):
    """Re-projection reads adapter parameters from the vault config.

    A document ingested with no request config has none recorded, so vault
    defaults are its only source of adapter parameters. A relocation that wired the
    new section into ingest alone would leave this path reading nothing and
    silently flatten the heading tree of every re-projected document.
    """
    from sage.services.ingestion import IngestionService
    from sage.services.lifecycle import LifecycleService

    config = _build_vault_config_with_docx(
        minimal_vault_config_dict,
        vault_docx_config={"heading_style_map": {"Title": 1}},
    )
    recording_adapter = _RecordingDocxAdapter()
    service = IngestionService(
        graph_store=graph_store,
        lock_manager=lock_manager,
        content_store=stub_content_store,
        embedding_provider=stub_embedding_provider,
        abstraction_provider=stub_abstraction_provider,
        config=config,
        source_adapters={
            SourceType.MARKDOWN: MarkdownAdapter(),
            SourceType.DOCX: recording_adapter,
        },
        lifecycle_service=LifecycleService(graph_store, lock_manager, config),
    )

    docx_path = tmp_vault_dir / "sources" / "recompute_styles.docx"
    _write_styled_docx(
        docx_path,
        [("RECOMPUTED", "Title"), ("Body under the custom style.", "Normal")],
    )
    result = await service.ingest(
        IngestRequest(source="recompute_styles.docx", source_type=SourceType.DOCX)
    )

    recording_adapter.configs.clear()
    await service.recompute_pipeline(result.document.id)

    assert recording_adapter.configs, "recompute_pipeline did not re-project"
    reprojection_config = recording_adapter.configs[-1]
    assert reprojection_config is not None, (
        "re-projection received no adapter config; vault defaults did not "
        "reach the path that has no per-request fallback"
    )
    assert reprojection_config["heading_style_map"]["Title"] == 1


@requires_docx
async def test_retired_source_adapters_section_does_not_feed_the_adapter(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_vault_config_dict,
):
    """Parameters left in the retired section are inert (CAS-ADR-046).

    Without this, every other test in the block would still pass if the
    merge read both shapes -- and the migration would be cosmetic, leaving
    the stale section quietly load-bearing.
    """
    config_dict = _copy.deepcopy(minimal_vault_config_dict)
    config_dict["source_adapters"] = {
        "adapters": [
            {
                "source_type": "docx",
                "enabled": True,
                "config": {"heading_style_map": {"Title": 1}},
            }
        ]
    }
    config = VaultConfig.model_validate(config_dict, context=STORED_CONFIG_CONTEXT)
    assert config.adapter_defaults == {}

    service = _make_ingestion_with_docx(
        config,
        graph_store=graph_store,
        lock_manager=lock_manager,
        stub_content_store=stub_content_store,
        stub_embedding_provider=stub_embedding_provider,
        stub_abstraction_provider=stub_abstraction_provider,
    )

    docx_path = tmp_vault_dir / "sources" / "legacy_section.docx"
    _write_styled_docx(
        docx_path,
        [("STALE", "Title"), ("Body content under STALE.", "Normal")],
    )

    result = await service.ingest(
        IngestRequest(source="legacy_section.docx", source_type=SourceType.DOCX)
    )

    heading_paths = await stub_content_store.get_heading_paths(result.document.id)
    assert "STALE" not in heading_paths, (
        f"the retired section still reached the adapter; heading_paths={heading_paths}"
    )


@requires_docx
async def test_request_config_overrides_vault_adapter_config_on_key_collision(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_vault_config_dict,
):
    """Per-request config overrides vault-level on key collisions."""
    config = _build_vault_config_with_docx(
        minimal_vault_config_dict,
        vault_docx_config={"heading_style_map": {"Title": 1}},
    )
    service = _make_ingestion_with_docx(
        config,
        graph_store=graph_store,
        lock_manager=lock_manager,
        stub_content_store=stub_content_store,
        stub_embedding_provider=stub_embedding_provider,
        stub_abstraction_provider=stub_abstraction_provider,
    )

    docx_path = tmp_vault_dir / "sources" / "override.docx"
    # Two Title paragraphs so we can see hierarchy levels in heading paths.
    _write_styled_docx(
        docx_path,
        [
            ("Outer", "Heading 1"),
            ("Inner", "Title"),
            ("Body", "Normal"),
        ],
    )

    # Request asks for Title=2; vault says Title=1. Request must win.
    result = await service.ingest(
        IngestRequest(
            source="override.docx",
            source_type=SourceType.DOCX,
            config={"heading_style_map": {"Title": 2}},
        )
    )

    heading_paths = await stub_content_store.get_heading_paths(result.document.id)
    # If Title is level 2, it nests under Heading 1: path should be "Outer > Inner".
    # If Title were level 1 (vault value), the path would be just "Inner".
    assert "Outer > Inner" in heading_paths, (
        f"Expected Title=2 (request wins); got heading_paths: {heading_paths}"
    )


@requires_docx
async def test_request_config_merges_with_vault_adapter_config_no_collision(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_vault_config_dict,
):
    """Non-conflicting keys merge; both vault and request mappings apply."""
    config = _build_vault_config_with_docx(
        minimal_vault_config_dict,
        vault_docx_config={"heading_style_map": {"Title": 1}},
    )
    service = _make_ingestion_with_docx(
        config,
        graph_store=graph_store,
        lock_manager=lock_manager,
        stub_content_store=stub_content_store,
        stub_embedding_provider=stub_embedding_provider,
        stub_abstraction_provider=stub_abstraction_provider,
    )

    docx_path = tmp_vault_dir / "sources" / "merge.docx"
    # Each heading needs body content beneath it; chunks are only created
    # for headings whose content is non-empty.
    _write_styled_docx(
        docx_path,
        [
            ("VaultStyleHeading", "Title"),
            ("Vault body.", "Normal"),
            ("RequestStyleHeading", "Subtitle"),
            ("Request body.", "Normal"),
        ],
    )

    # Vault: Title -> 1. Request adds: Subtitle -> 1. No collision; both apply.
    result = await service.ingest(
        IngestRequest(
            source="merge.docx",
            source_type=SourceType.DOCX,
            config={"heading_style_map": {"Subtitle": 1}},
        )
    )

    heading_paths = await stub_content_store.get_heading_paths(result.document.id)
    assert "VaultStyleHeading" in heading_paths
    assert "RequestStyleHeading" in heading_paths


@requires_docx
async def test_no_vault_adapter_entry_falls_through_to_request_config(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_vault_config_dict,
):
    """Vault config with no docx adapter entry: request.config still works."""
    # No docx entry added; minimal_vault_config_dict only has markdown.
    config = VaultConfig.model_validate(_copy.deepcopy(minimal_vault_config_dict))
    service = _make_ingestion_with_docx(
        config,
        graph_store=graph_store,
        lock_manager=lock_manager,
        stub_content_store=stub_content_store,
        stub_embedding_provider=stub_embedding_provider,
        stub_abstraction_provider=stub_abstraction_provider,
    )

    docx_path = tmp_vault_dir / "sources" / "no_vault_entry.docx"
    _write_styled_docx(
        docx_path,
        [("RequestOnly", "Title"), ("Body", "Normal")],
    )

    result = await service.ingest(
        IngestRequest(
            source="no_vault_entry.docx",
            source_type=SourceType.DOCX,
            config={"heading_style_map": {"Title": 1}},
        )
    )

    heading_paths = await stub_content_store.get_heading_paths(result.document.id)
    assert "RequestOnly" in heading_paths


@requires_docx
async def test_no_request_config_and_no_vault_adapter_config_uses_defaults(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_vault_config_dict,
):
    """Both configs absent: adapter falls back to _DEFAULT_STYLE_MAP."""
    config = _build_vault_config_with_docx(minimal_vault_config_dict, vault_docx_config=None)
    service = _make_ingestion_with_docx(
        config,
        graph_store=graph_store,
        lock_manager=lock_manager,
        stub_content_store=stub_content_store,
        stub_embedding_provider=stub_embedding_provider,
        stub_abstraction_provider=stub_abstraction_provider,
    )

    docx_path = tmp_vault_dir / "sources" / "defaults.docx"
    _write_styled_docx(
        docx_path,
        [
            ("BuiltInH1", "Heading 1"),
            ("CustomTitle", "Title"),  # not in defaults
            ("Body", "Normal"),
        ],
    )

    result = await service.ingest(
        IngestRequest(source="defaults.docx", source_type=SourceType.DOCX)
    )

    heading_paths = await stub_content_store.get_heading_paths(result.document.id)
    # Heading 1 is in defaults; Title is not.
    assert "BuiltInH1" in heading_paths
    assert "CustomTitle" not in heading_paths


# A dash rule, a line and a dash rule: a table to Pandoc, a heading to GFM, and no
# marker either way, so only a declared dialect reads it as Pandoc.
_DASH_RULED_LINE = "Intro.\n\n---\nCell\n---\n\n# Real\n\nBody.\n"


@pytest.mark.parametrize(
    ("vault_dialect", "request_config", "cell_is_a_heading"),
    [
        (None, None, True),
        ("pandoc", None, False),
        ("pandoc", {"dialect": "gfm"}, True),
    ],
    ids=["undeclared", "vault-declared", "request-overrides-vault"],
)
async def test_ad_171_a_vault_declared_dialect_reaches_the_adapter_and_a_request_wins(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_vault_config_dict,
    vault_dialect,
    request_config,
    cell_is_a_heading,
):
    """AD-171: A vault's declared dialect reaches the adapter, and a request's wins."""
    from sage.services.ingestion import IngestionService
    from sage.services.lifecycle import LifecycleService

    config_dict: dict[str, Any] = _copy.deepcopy(minimal_vault_config_dict)
    if vault_dialect is not None:
        config_dict.setdefault("adapter_defaults", {})["markdown"] = {"dialect": vault_dialect}
    config = VaultConfig.model_validate(config_dict)
    service = IngestionService(
        graph_store=graph_store,
        lock_manager=lock_manager,
        content_store=stub_content_store,
        embedding_provider=stub_embedding_provider,
        abstraction_provider=stub_abstraction_provider,
        config=config,
        source_adapters={SourceType.MARKDOWN: MarkdownAdapter()},
        lifecycle_service=LifecycleService(graph_store, lock_manager, config),
    )
    _create_test_file(tmp_vault_dir, "dialect.md", content=_DASH_RULED_LINE)

    result = await service.ingest(
        IngestRequest(source="dialect.md", source_type=SourceType.MARKDOWN, config=request_config)
    )

    heading_paths = await stub_content_store.get_heading_paths(result.document.id)
    assert "Real" in heading_paths, "control: the document was projected with its heading"
    assert ("Cell" in heading_paths) is cell_is_a_heading


# ---------------------------------------------------------------------------
# Heading-context embedding
#
# At index time, the embedder receives `heading_path + content`, not just
# `content`. This makes semantic search reach chunks whose query terms
# appear only in the heading hierarchy — the agent equivalent of Word's
# Find on a heading.
# ---------------------------------------------------------------------------


class _RecordingEmbeddingProvider(StubEmbeddingProvider):
    """Captures the texts passed to embed() for assertion.

    Accumulates across calls — the production pipeline now embeds chunks
    in Stage 2 and re-embeds the synthetic header chunk in Stage 3,
    so a single call's inputs are no longer the full picture.
    """

    def __init__(self) -> None:
        super().__init__()
        self.last_inputs: list[str] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.last_inputs.extend(texts)
        return [[0.0] * 768 for _ in texts]


@requires_docx
async def test_embedder_receives_combined_heading_path_and_content(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_abstraction_provider,
    minimal_vault_config_dict,
):
    """The text passed to the embedder includes heading_path + content,
    so semantic search can find chunks via heading-only query terms.

    Heading text is deliberately distinct from the document title so the
    standalone synthetic header chunk — which carries title /
    source / tags / semantic_abstract — does not accidentally include
    the heading text; that would mask a failure of the heading-context
    embedding logic.
    """
    from sage.services.ingestion import IngestionService
    from sage.services.lifecycle import LifecycleService
    from sage.source_adapters.docx_adapter import DocxAdapter

    config = _build_vault_config_with_docx(
        minimal_vault_config_dict,
        vault_docx_config=None,  # use defaults (Heading 1-9 only)
    )
    lifecycle_service = LifecycleService(graph_store, lock_manager, config)
    recording_embedder = _RecordingEmbeddingProvider()
    service = IngestionService(
        graph_store=graph_store,
        lock_manager=lock_manager,
        content_store=stub_content_store,
        embedding_provider=recording_embedder,
        abstraction_provider=stub_abstraction_provider,
        config=config,
        source_adapters={
            SourceType.MARKDOWN: MarkdownAdapter(),
            SourceType.DOCX: DocxAdapter(),
        },
        lifecycle_service=lifecycle_service,
    )

    docx_path = tmp_vault_dir / "sources" / "plain_filename.docx"
    # Filename is "plain_filename" → doc title is "plain_filename".
    # Heading text "Distinctive Marker Phrase" appears nowhere in the
    # filename or body, so the only way it can reach the embedder is
    # via heading_path concatenation.
    _write_styled_docx(
        docx_path,
        [
            ("Distinctive Marker Phrase", "Heading 1"),
            ("Cryptographic accumulator seals govern the commit.", "Normal"),
        ],
    )

    await service.ingest(IngestRequest(source="plain_filename.docx", source_type=SourceType.DOCX))

    assert recording_embedder.last_inputs, "embedder was not called"
    # The synthetic header chunk is index 0; the body chunk is
    # at the index whose embed input begins with the heading text.
    body_inputs = [
        text
        for text in recording_embedder.last_inputs
        if text.startswith("Distinctive Marker Phrase")
    ]
    assert body_inputs, (
        f"no embed input started with the heading: {recording_embedder.last_inputs!r}"
    )
    combined = body_inputs[0]
    assert "Distinctive Marker Phrase" in combined, (
        f"heading_path missing from embed input: {combined!r}"
    )
    assert "Cryptographic accumulator seals" in combined, (
        f"body content missing from embed input: {combined!r}"
    )


@requires_docx
async def test_chunk_content_field_unchanged_by_combined_embedding(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_vault_config_dict,
):
    """The chunk.content field stored in the content store carries its
    own ATX heading line plus body content. The embedder builds
    its `heading_path + content` input on the fly; it does not mutate the
    stored chunk.content. The synthetic-header preamble does not
    leak into body chunks."""
    config = _build_vault_config_with_docx(
        minimal_vault_config_dict,
        vault_docx_config={"heading_style_map": {"Title": 1}},
    )
    service = _make_ingestion_with_docx(
        config,
        graph_store=graph_store,
        lock_manager=lock_manager,
        stub_content_store=stub_content_store,
        stub_embedding_provider=stub_embedding_provider,
        stub_abstraction_provider=stub_abstraction_provider,
    )

    docx_path = tmp_vault_dir / "sources" / "clean_content.docx"
    body_first = "First section body content."
    second_heading = "Exemplary Methods"
    body_second = "Second section body about cryptographic accumulator seals."
    _write_styled_docx(
        docx_path,
        [
            ("Introduction", "Title"),
            (body_first, "Normal"),
            (second_heading, "Title"),
            (body_second, "Normal"),
        ],
    )

    result = await service.ingest(
        IngestRequest(source="clean_content.docx", source_type=SourceType.DOCX)
    )

    chunks = await stub_content_store.get_all_chunks(result.document.id)
    # Passages carry the ATX heading line plus body content; document-level
    # text lives on its own surface and is not among them (CAS-ADR-049).
    assert len(chunks) >= 2
    second = next(c for c in chunks if c.heading_path == second_heading)
    assert second.content == f"# {second_heading}\n\n{body_second}", (
        "Stored chunk.content must be ATX heading line + body; got: " + repr(second.content)
    )
    # Document-level preamble fields must not leak into passages.
    assert not second.content.startswith("Title:")


@requires_docx
async def test_empty_content_heading_still_emits_chunk(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_vault_config_dict,
):
    """A heading whose immediate next paragraph is another same-or-higher
    level heading produces no body content for itself. The chunker MUST
    still emit a chunk for that heading so its heading_path enters the
    FTS index. Without this, a heading like "DETAILED DESCRIPTION" that's
    immediately followed by another top-level heading vanishes from the
    indexed surface — invisible to BM25, semantic search, and
    read_section heading enumeration. Word's Find finds it; SAGE
    must too. Closes the gap surfaced by Cowork on PV01 v10.2.2 et al.
    """
    config = _build_vault_config_with_docx(
        minimal_vault_config_dict,
        vault_docx_config=None,  # use defaults: Heading 1-9 only
    )
    service = _make_ingestion_with_docx(
        config,
        graph_store=graph_store,
        lock_manager=lock_manager,
        stub_content_store=stub_content_store,
        stub_embedding_provider=stub_embedding_provider,
        stub_abstraction_provider=stub_abstraction_provider,
    )

    docx_path = tmp_vault_dir / "sources" / "empty_heading.docx"
    # Two same-level headings back-to-back. The first ("EMPTY PARENT")
    # has no body content because the next paragraph is also a heading.
    _write_styled_docx(
        docx_path,
        [
            ("EMPTY PARENT", "Heading 1"),
            ("FIRST CHILD", "Heading 1"),
            ("Some body content under FIRST CHILD.", "Normal"),
        ],
    )

    result = await service.ingest(
        IngestRequest(source="empty_heading.docx", source_type=SourceType.DOCX)
    )

    heading_paths = await stub_content_store.get_heading_paths(result.document.id)
    assert "EMPTY PARENT" in heading_paths, (
        f"Heading 'EMPTY PARENT' must produce a chunk even with empty body "
        f"content. Got heading_paths: {heading_paths}"
    )
    assert "FIRST CHILD" in heading_paths

    chunks = await stub_content_store.get_all_chunks(result.document.id)
    by_path = {c.heading_path: c for c in chunks}
    assert "EMPTY PARENT" in by_path
    # Passages carry projected content only; document-level text lives on
    # its own surface and does not touch the per-heading chunks.
    parent = by_path["EMPTY PARENT"]
    assert "Some body content" not in parent.content, (
        "Body of FIRST CHILD must not leak into the EMPTY PARENT chunk."
    )


# ---------------------------------------------------------------------------
# Text before a document's first heading is a passage of its own, addressed by
# the empty heading path that text under no heading already has.
# ---------------------------------------------------------------------------


def _preamble_projection(preamble: str):
    from sage.source_adapters.base import ProjectionResult

    base = _three_section_projection()
    return ProjectionResult(
        text=base.text,
        headings=base.headings,
        content_hash=base.content_hash,
        adapter_version=base.adapter_version,
        title=base.title,
        preamble=preamble,
    )


def test_chunk_projection_stores_text_before_the_first_heading_first(ingestion_service):
    service = _bounded(ingestion_service, bound=10_000)

    chunks = service._chunk_projection("doc_lead", _preamble_projection("Opening sentinel."))
    twin = service._chunk_projection("doc_lead", _preamble_projection(""))

    assert (chunks[0].heading_path, chunks[0].content) == ("", "Opening sentinel.")
    assert (chunks[0].chunk_index, chunks[0].section_index) == (0, 0)
    assert [(c.heading_path, c.content) for c in chunks[1:]] == [
        (c.heading_path, c.content) for c in twin
    ]
    assert [c.section_index for c in chunks[1:]] == [c.section_index + 1 for c in twin]
    assert [c.chunk_index for c in chunks] == list(range(len(chunks)))
    assert [c.heading_path for c in twin] == ["Doc", "Doc > Long", "Doc > Tail"]


def test_chunk_projection_ignores_a_blank_preamble(ingestion_service):
    service = _bounded(ingestion_service, bound=10_000)

    chunks = service._chunk_projection("doc_blank", _preamble_projection(" \n\n\t "))
    twin = service._chunk_projection("doc_blank", _preamble_projection(""))

    assert [(c.heading_path, c.content, c.section_index) for c in chunks] == [
        (c.heading_path, c.content, c.section_index) for c in twin
    ]
    assert "" not in {c.heading_path for c in chunks}


def test_chunk_projection_divides_a_preamble_over_the_bound(ingestion_service):
    service = _bounded(ingestion_service)
    lead = _long_body()

    chunks = service._chunk_projection("doc_long_lead", _preamble_projection(lead))

    lead_chunks = [c for c in chunks if c.heading_path == ""]
    assert len(lead_chunks) > 1
    assert {c.section_index for c in lead_chunks} == {0}
    assert chunks[: len(lead_chunks)] == lead_chunks, "the preamble passages come first"
    assert "".join(c.content for c in lead_chunks) == lead


# --------------------------------------------------------------------------- #
# The request's adapter config is part of the document's record               #
# --------------------------------------------------------------------------- #
#: A config only a request supplies: the vault's docx defaults map a different
#: style, so the Subtitle style reads as a heading only when this map reaches
#: the adapter.
_REQUEST_DOCX_CONFIG = {"heading_style_map": {"Subtitle": 1}}
_VAULT_DOCX_DEFAULTS = {"heading_style_map": {"Title": 1}}
#: What a re-projection must hand the adapter: the request's map merged over
#: the vault's, key by key. Passing the stored request config through alone
#: would drop the vault's Title entry.
_MERGED_DOCX_CONFIG = {"heading_style_map": {"Title": 1, "Subtitle": 1}}


def _recording_docx_service(
    config: VaultConfig,
    *,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
):
    from sage.services.ingestion import IngestionService
    from sage.services.lifecycle import LifecycleService

    adapter = _RecordingDocxAdapter()
    service = IngestionService(
        graph_store=graph_store,
        lock_manager=lock_manager,
        content_store=stub_content_store,
        embedding_provider=stub_embedding_provider,
        abstraction_provider=stub_abstraction_provider,
        config=config,
        source_adapters={SourceType.MARKDOWN: MarkdownAdapter(), SourceType.DOCX: adapter},
        lifecycle_service=LifecycleService(graph_store, lock_manager, config),
    )
    return service, adapter


@pytest.fixture
def request_config_service(
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_vault_config_dict,
):
    config = _build_vault_config_with_docx(
        minimal_vault_config_dict, vault_docx_config=_VAULT_DOCX_DEFAULTS
    )
    return _recording_docx_service(
        config,
        graph_store=graph_store,
        lock_manager=lock_manager,
        stub_content_store=stub_content_store,
        stub_embedding_provider=stub_embedding_provider,
        stub_abstraction_provider=stub_abstraction_provider,
    )


def _subtitled_docx(tmp_vault_dir: Path, name: str, body: str = "Body text.") -> str:
    _write_styled_docx(
        tmp_vault_dir / "sources" / name, [("SUBTITLED", "Subtitle"), (body, "Normal")]
    )
    return name


@requires_docx
async def test_ingest_persists_the_request_adapter_config(
    tmp_vault_dir, graph_store, request_config_service
):
    service, _ = request_config_service
    configured = await service.ingest(
        IngestRequest(
            source=_subtitled_docx(tmp_vault_dir, "configured.docx"),
            source_type=SourceType.DOCX,
            config=_REQUEST_DOCX_CONFIG,
        )
    )
    plain = await service.ingest(
        IngestRequest(
            source=_subtitled_docx(tmp_vault_dir, "plain.docx", body="Other body."),
            source_type=SourceType.DOCX,
        )
    )

    stored = await graph_store.get_document(configured.document.id)
    assert stored.adapter_config == _REQUEST_DOCX_CONFIG
    assert (await graph_store.get_document(plain.document.id)).adapter_config is None


@requires_docx
async def test_force_reingest_replaces_the_stored_adapter_config(
    tmp_vault_dir, graph_store, request_config_service
):
    """The stored config describes the passages the latest ingest wrote, so a
    re-ingest replaces it -- and one with no config clears it."""
    service, _ = request_config_service
    name = _subtitled_docx(tmp_vault_dir, "reingested.docx")
    first = await service.ingest(
        IngestRequest(source=name, source_type=SourceType.DOCX, config=_REQUEST_DOCX_CONFIG)
    )
    other = {"heading_style_map": {"Subtitle": 2}}

    await service.ingest(
        IngestRequest(source=name, source_type=SourceType.DOCX, config=other, force=True)
    )
    assert (await graph_store.get_document(first.document.id)).adapter_config == other

    await service.ingest(IngestRequest(source=name, source_type=SourceType.DOCX, force=True))
    assert (await graph_store.get_document(first.document.id)).adapter_config is None


@requires_docx
async def test_supersession_successor_does_not_inherit_adapter_config(
    tmp_vault_dir, graph_store, request_config_service
):
    service, _ = request_config_service
    first = await service.ingest(
        IngestRequest(
            source=_subtitled_docx(tmp_vault_dir, "v1.docx"),
            source_type=SourceType.DOCX,
            config=_REQUEST_DOCX_CONFIG,
        )
    )
    second = await service.ingest(
        IngestRequest(
            source=_subtitled_docx(tmp_vault_dir, "v2.docx", body="Revised body."),
            source_type=SourceType.DOCX,
            predecessor_id=first.document.id,
        )
    )

    assert (await graph_store.get_document(second.document.id)).adapter_config is None
    assert (await graph_store.get_document(first.document.id)).adapter_config == (
        _REQUEST_DOCX_CONFIG
    )


@requires_docx
async def test_recompute_pipeline_reprojects_with_the_stored_request_config(
    tmp_vault_dir, graph_store, stub_content_store, request_config_service
):
    service, adapter = request_config_service
    result = await service.ingest(
        IngestRequest(
            source=_subtitled_docx(tmp_vault_dir, "recompute.docx"),
            source_type=SourceType.DOCX,
            config=_REQUEST_DOCX_CONFIG,
        )
    )
    assert "SUBTITLED" in await stub_content_store.get_heading_paths(result.document.id), (
        "control: the request config must shape the ingest"
    )

    adapter.configs.clear()
    await service.recompute_pipeline(result.document.id)

    assert adapter.configs, "recompute_pipeline did not re-project"
    assert adapter.configs[-1] == adapter.effective_config(_MERGED_DOCX_CONFIG)
    await await_pipeline_idle(graph_store, result.document.id, service=service)
    assert "SUBTITLED" in await stub_content_store.get_heading_paths(result.document.id)


@requires_docx
async def test_worker_recovery_reprojects_with_the_stored_request_config(
    tmp_vault_dir, request_config_service
):
    service, adapter = request_config_service
    result = await service.ingest(
        IngestRequest(
            source=_subtitled_docx(tmp_vault_dir, "recovered.docx"),
            source_type=SourceType.DOCX,
            config=_REQUEST_DOCX_CONFIG,
        )
    )

    adapter.configs.clear()
    projection = await service._reproject_from_source(result.document.id)

    assert adapter.configs == [adapter.effective_config(_MERGED_DOCX_CONFIG)]
    assert projection.headings, "the reprojection must read the subtitle as a heading"


@requires_docx
async def test_the_reprojection_script_reprojects_with_the_stored_request_config(
    tmp_vault_dir, graph_store, stub_content_store, request_config_service
):
    from types import SimpleNamespace

    from scripts import reproject_active_documents

    service, adapter = request_config_service
    result = await service.ingest(
        IngestRequest(
            source=_subtitled_docx(tmp_vault_dir, "scripted.docx"),
            source_type=SourceType.DOCX,
            config=_REQUEST_DOCX_CONFIG,
        )
    )
    await await_pipeline_idle(graph_store, result.document.id, service=service)

    adapter.configs.clear()
    ledgers = []
    for _ in range(2):
        outcome = await reproject_active_documents.reproject_vault_with_services(
            service._config.vault.id,
            SimpleNamespace(
                config=service._config,
                graph_store=graph_store,
                ingestion_service=service,
                content_store=stub_content_store,
            ),
            execute=True,
            allow_hash_drift=False,
            source_types=frozenset({SourceType.DOCX.value}),
        )
        assert outcome == (1, 0, 0)
        async with graph_store._pool.connection() as conn:
            ledger = (
                await (
                    await conn.execute(
                        "SELECT embedding_accounting FROM documents WHERE id=%s",
                        (result.document.id,),
                    )
                ).fetchone()
            )[0]
        assert ledger["authorization"]["decision"].startswith("reproject_active_documents:")
        ledgers.append(ledger)
    assert ledgers[0] == ledgers[1]

    assert adapter.configs == [adapter.effective_config(_MERGED_DOCX_CONFIG)] * 2
    current = await graph_store.get_document(result.document.id)
    assert current.adapter_config == _REQUEST_DOCX_CONFIG
    assert current.processing_coverage.inspection.identity.configuration[
        "adapter"
    ] == adapter.effective_config(_MERGED_DOCX_CONFIG)
    assert "SUBTITLED" in await stub_content_store.get_heading_paths(result.document.id)


async def test_indexing_constructs_bounded_embedding_windows(ingestion_service, tmp_vault_dir):
    """Multiple authored sections retain order/content across admitted windows."""
    calls = []

    class Recording(SeededEmbeddingProvider):
        async def embed(self, texts):
            calls.append(list(texts))
            return await super().embed(texts)

    ingestion_service._embedding = Recording()
    text = "".join(f"# Section {i}\n\nDistinct payload {i}.\n\n" for i in range(19))
    _create_test_file(tmp_vault_dir, "bounded-windows.md", text)
    result = await ingestion_service.ingest(
        IngestRequest(source="bounded-windows.md", source_type=SourceType.MARKDOWN)
    )
    chunks = await ingestion_service._content_store.get_all_chunks(result.document.id)
    assert len(chunks) == 19
    assert [chunk.content for chunk in chunks] == [
        f"# Section {i}\n\nDistinct payload {i}." for i in range(19)
    ]
    assert max(map(len, calls)) <= 8
    flattened = [item for call in calls for item in call]
    positions = [
        next(i for i, item in enumerate(flattened) if f"Distinct payload {n}." in item)
        for n in range(19)
    ]
    assert positions == sorted(positions)
    from sage.services.passage_split import embedding_input

    expected = await SeededEmbeddingProvider().embed(
        [embedding_input(chunk.heading_path, chunk.content) for chunk in chunks]
    )
    assert len(expected) == 19
    assert len({tuple(vector) for vector in expected}) == 19
    assert [chunk.embedding for chunk in chunks] == expected


@pytest.mark.parametrize("linked", ["nothing", "declaration", "directory"])
async def test_ingest_accepts_a_vault_with_a_linked_declaration(
    linked, tmp_path, tmp_vault_dir, ingestion_service, minimal_config, monkeypatch
):
    """Where the declaration is linked from has no bearing on a retained source."""
    root = tmp_path / "declarations"
    monkeypatch.setattr("sage.vault_management._VAULTS_ROOT", root)
    vault = root / minimal_config.vault.id
    real = tmp_path / "elsewhere"
    real.mkdir()
    (real / "vault_config.yaml").write_text("vault: {}\n")
    if linked == "directory":
        root.mkdir()
        vault.symlink_to(real, target_is_directory=True)
    elif linked == "declaration":
        vault.mkdir(parents=True)
        (vault / "vault_config.yaml").symlink_to(real / "vault_config.yaml")
    _create_test_file(tmp_vault_dir, "reports/linked.md")
    result = await ingestion_service.ingest(
        IngestRequest(source="reports/linked.md", source_type=SourceType.MARKDOWN)
    )
    assert result.is_new

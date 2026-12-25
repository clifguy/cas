"""Composition of a document's document-level retrieval row (CAS-ADR-049).

One function, used by both writers: the indexing pipeline composes this row as
a document is ingested and again once its abstract is generated, and the
migration composes it for a vault provisioned before the surface existed.
Keeping the composition in one place is what stops a migrated vault and a
freshly ingested one from carrying different text under the same contract.
"""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable

from sage.adapters.interfaces import ContentStore, DocumentSurface, GraphStore
from sage.models.schemas import Document
from sage.services.passage_structure import indexed_structure
from sage.utils.text_normalization import expand_for_index

logger = logging.getLogger(__name__)


def source_path_stem(source_path: str | None) -> str:
    """Filename stem of a source path, without directories or extension."""
    return (source_path or "").rsplit("/", 1)[-1].rsplit(".", 1)[0]


def compose_document_surface(
    document_id: str,
    doc: Document,
    embedding: list[float] | None = None,
) -> DocumentSurface:
    """Build a document's document-level row, split by provenance.

    Authored text -- the title and tags -- goes to ``matchable``, widened to
    the renderings a caller might type so it satisfies a match however the
    separators and word boundaries were written. Derived text -- the generated
    abstract, the source filename stem, and that stem's expansion -- goes to
    ``orienting``, where it ranks and orients but never satisfies a match.

    The stem's expansion sits with the stem rather than with the title: an
    expansion inherits the provenance of the text it expands, and a filename is
    an artifact of how the document arrived.

    Args:
        document_id: The document this row belongs to.
        doc: The stored document record supplying title, tags, abstract, and
            source path.
        embedding: Vector for the semantic arm. A caller that has one already
            -- the migration, carrying a legacy row's vector forward -- passes
            it; the indexing pipeline computes one from the composed text.

    Returns:
        The row to hand to the content store.
    """
    stem = source_path_stem(doc.source_path)
    tags_line = ", ".join(doc.tags or [])

    matchable = " ".join(
        part for part in (expand_for_index(doc.title or ""), expand_for_index(tags_line)) if part
    )
    inventory = ""
    inspected = doc.processing_coverage.inspection
    if not doc.semantic_abstract and inspected.identity is not None:
        counts = ", ".join(f"{c.observed} {c.unit}" for c in inspected.counts)
        inventory = f"Derived inventory ({inspected.scope} inspected scope): {counts}."
    orienting = " ".join(
        part for part in (doc.semantic_abstract or inventory, stem, expand_for_index(stem)) if part
    )

    return DocumentSurface(
        document_id=document_id,
        matchable=matchable,
        orienting=orienting,
        embedding=embedding,
        doc_type=doc.doc_type,
        lifecycle_status=doc.lifecycle_status,
        project=doc.project,
        authored_embedding=embedding is None,
    )


def embedding_text(surface: DocumentSurface) -> str:
    """Text to embed for a document-level row.

    Only authored title/tag evidence may independently admit a semantic hit.
    Derived orientation remains in its ranking field for qualified documents.
    """
    return surface.matchable


async def settle_search_index(write: Awaitable[object], document_id: str) -> list[str]:
    """Await a search-index write that follows a stored change to a document.

    The change stands whatever happens here, so a failure must not reach the
    caller as the failure of the change. It is logged, and returned as a
    warning that names the document and the repair, never the error.
    """
    try:
        await write
    except Exception:
        logger.warning("search index update failed for document %s", document_id, exc_info=True)
        return [
            f"Document {document_id}: the change is stored, but its search index was not "
            "updated, so searches may still match it as it was. Run recompute_pipeline on it; "
            "if that is refused without a reprocessing_decision, send one."
        ]
    return []


@contextlib.asynccontextmanager
async def index_follows_a_cancelled_change(
    store: GraphStore, content: ContentStore | None, document_id: str
) -> AsyncIterator[None]:
    """Keep a document's passages in its lifecycle state if the change to it is cancelled.

    The state is stored first and copied to the passages after, so a cancellation
    can fall between the two. The stored record then says which state holds, whether
    or not the change landed, and the passages are given it before the cancellation
    goes on. Enter it under the document's lock, which keeps a later change out until
    the copy is made, and in an operation that a cancellation reaches once: a second
    one would stop the copy. A copy that fails is logged, and the cancellation still
    goes on. ``content`` is None when nothing is to be written.
    """

    async def copy_stored_state() -> None:
        doc = await store.get_document(document_id)
        if doc is not None:
            await content.update_chunk_metadata(
                document_id, {"lifecycle_status": doc.lifecycle_status}
            )

    try:
        yield
    except asyncio.CancelledError:
        if content is not None:
            await settle_search_index(copy_stored_state(), document_id)
        raise


async def refresh_derived_retrieval_text(
    content_store: ContentStore, document_id: str, doc: Document
) -> None:
    """Re-derive what the content store holds *about* a document from its record.

    A document's title and tags are authored text the retrieval binding
    indexes in two derived places (CAS-ADR-049): the document surface's
    matchable half, and -- because a passage's indexed structure is its
    heading path relative to the document -- every passage of the document.
    Both are computed from the record, so a record that changed leaves both
    describing a title nobody holds any more.

    The structure is re-derived through the same function ingest and the
    migration use, so every writer agrees. Only the keyword halves move;
    nothing is re-embedded, and a title or tags that changed are recorded in the
    document's coverage as having no vector.
    """
    surface = compose_document_surface(document_id, doc)
    await content_store.update_document_surface_text(
        document_id, surface.matchable, surface.orienting
    )
    paths = await content_store.get_heading_paths(document_id)
    if paths:
        await content_store.update_indexed_structure(
            document_id, [(path, indexed_structure(path, doc.title)) for path in paths]
        )
